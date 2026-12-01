"""Endpoint di servizio per i bot di gestione (apiary-ops).

Tre endpoint in sola lettura, pensati per essere interrogati dalla sentinella
che gira sul PC di casa:

- ``GET /api/v1/ops/status/``  commit in produzione, stato DB e migrazioni
- ``GET /api/v1/ops/errors/``  righe nuove dell'error log del web server
- ``GET /api/v1/ops/stats/``   statistiche d'uso aggregate (nessun dato personale)

Autenticazione: header ``X-Ops-Token`` uguale alla variabile d'ambiente
``OPS_TOKEN`` (nel ``.env`` di produzione). Se ``OPS_TOKEN`` non è impostata
gli endpoint rispondono 404, come se non esistessero.
"""

import hmac
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone as dt_timezone
from http import HTTPStatus
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.db import models as dj_models
from django.db.models import Sum
from django.db.migrations.executor import MigrationExecutor
from django.http import Http404, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

DEFAULT_ERROR_LOG = '/var/log/cible99.pythonanywhere.com.error.log'
# Quanti byte leggere dalla coda del log: basta per qualche centinaio di righe.
ERROR_LOG_TAIL_BYTES = 256 * 1024
# Le righe dell'error log di PythonAnywhere iniziano con "2026-11-18 10:21:33,512: ".
_TS_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:,\d+)?:')


def _check_token(request):
    expected = os.environ.get('OPS_TOKEN', '')
    if not expected:
        raise Http404()
    received = request.headers.get('X-Ops-Token', '')
    if not hmac.compare_digest(received.encode(), expected.encode()):
        return JsonResponse({'detail': 'token non valido'}, status=403)
    return None


def _git(*args):
    try:
        out = subprocess.run(
            ['git', *args], cwd=settings.BASE_DIR, capture_output=True,
            text=True, timeout=10,
        )
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _migrations_info():
    info = {'pending': [], 'conflicts': {}, 'error': None}
    try:
        executor = MigrationExecutor(connection)
        loader = executor.loader
        conflicts = loader.detect_conflicts()
        info['conflicts'] = {app: sorted(names) for app, names in conflicts.items()}
        if not conflicts:
            targets = loader.graph.leaf_nodes()
            plan = executor.migration_plan(targets)
            info['pending'] = [f'{m.app_label}.{m.name}' for m, _backwards in plan]
    except Exception as exc:  # il DB potrebbe non rispondere: lo riportiamo
        info['error'] = str(exc)[:500]
    return info


@require_GET
def ops_status(request):
    denied = _check_token(request)
    if denied:
        return denied

    db_ok = True
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
    except Exception:
        db_ok = False

    return JsonResponse({
        'ok': db_ok,
        'time': timezone.now().isoformat(),
        'commit': _git('rev-parse', 'HEAD'),
        'commit_date': _git('log', '-1', '--format=%cI'),
        'branch': _git('rev-parse', '--abbrev-ref', 'HEAD'),
        'db_ok': db_ok,
        'debug': settings.DEBUG,
        'migrations': _migrations_info() if db_ok else None,
    })


def _parse_since(value):
    if not value:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(value[:19], fmt)
        except ValueError:
            continue
    return None


@require_GET
def ops_errors(request):
    """Righe dell'error log successive a ``since`` (formato ``YYYY-MM-DD HH:MM:SS``).

    Le righe senza timestamp (continuazioni di traceback) seguono la riga
    datata che le precede.
    """
    denied = _check_token(request)
    if denied:
        return denied

    path = Path(os.environ.get('OPS_ERROR_LOG', DEFAULT_ERROR_LOG))
    since = _parse_since(request.GET.get('since'))
    try:
        max_lines = max(1, min(int(request.GET.get('max', 300)), 2000))
    except ValueError:
        max_lines = 300

    if not path.exists():
        return JsonResponse({'lines': [], 'last_ts': None, 'missing': str(path)})

    size = path.stat().st_size
    with path.open('rb') as fh:
        if size > ERROR_LOG_TAIL_BYTES:
            fh.seek(size - ERROR_LOG_TAIL_BYTES)
            fh.readline()  # scarta la riga tagliata a metà
        raw = fh.read().decode('utf-8', errors='replace')

    selected = []
    last_ts = None
    keep = since is None
    for line in raw.splitlines():
        match = _TS_RE.match(line)
        if match:
            ts = datetime.strptime(match.group(1), '%Y-%m-%d %H:%M:%S')
            last_ts = match.group(1)
            keep = since is None or ts > since
        if keep:
            selected.append(line)

    truncated = len(selected) > max_lines
    return JsonResponse({
        'lines': selected[-max_lines:],
        'truncated': truncated,
        'last_ts': last_ts,
        'size': size,
    })


# Statistiche 5xx: quanto leggere al massimo dalla coda dell'error log.
ERROR_LOG_STATS_MAX_BYTES = 16 * 1024 * 1024
# Django scrive nell'error log ogni risposta >= 400 come
# "<timestamp>: <reason phrase>: <path>" (django.request, log_response).
_REASON_5XX = {s.phrase: s.value for s in HTTPStatus if 500 <= s.value < 600}
_RESPONSE_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:,\d+)?: ([A-Za-z][A-Za-z -]*?): /')

# Finestra fissa per coorti e "attivi recenti": le ultime 4 settimane.
FINESTRA_COORTI = timedelta(days=28)
# Modelli il cui campo utente è il destinatario, non l'autore: i record li crea
# il sistema (notifiche automatiche, comunicazioni a tutti) e non contano
# come scritture dell'utente.
_NON_SCRITTURE = {'Notifica'}


def _creation_field(model):
    for field in model._meta.get_fields():
        if isinstance(field, (dj_models.DateTimeField, dj_models.DateField)) and getattr(field, 'auto_now_add', False):
            return field.name
    return None


def _user_fk(model, user_model):
    for field in model._meta.get_fields():
        if isinstance(field, dj_models.ForeignKey) and field.related_model is user_model:
            return field.name
    return None


def _autori(model, created, user_fk, since):
    """Id degli utenti che hanno creato record di ``model`` da ``since``."""
    return set(model.objects.filter(**{f'{created}__gte': since})
               .exclude(**{f'{user_fk}__isnull': True})
               .values_list(user_fk, flat=True).distinct())


def _chiave_coorte(date_joined, granularita):
    giorno = timezone.localtime(date_joined).date()
    if granularita == 'settimana':
        anno, settimana, _ = giorno.isocalendar()
        return f'{anno}-W{settimana:02d}'
    return f'{giorno.year}-{giorno.month:02d}'


def _coorti(User, granularita, login_da, scrittori):
    """Utenti per settimana (ISO) o mese di iscrizione, con l'attività recente.

    ``login_da``: inizio della finestra per il login; ``scrittori``: id degli
    utenti con almeno una scrittura nella stessa finestra.
    """
    coorti = {}
    for uid, joined, last_login in User.objects.values_list('id', 'date_joined', 'last_login'):
        riga = coorti.setdefault(_chiave_coorte(joined, granularita), {
            'iscritti': 0, 'login': 0, 'scrittura': 0, 'login_o_scrittura': 0,
        })
        riga['iscritti'] += 1
        login = last_login is not None and last_login >= login_da
        scrittura = uid in scrittori
        riga['login'] += login
        riga['scrittura'] += scrittura
        riga['login_o_scrittura'] += login or scrittura
    return [{'coorte': chiave, **coorti[chiave]} for chiave in sorted(coorti)]


def _chat_ai(now):
    """Messaggi AI di oggi dai contatori giornalieri del profilo.

    Non esiste un modello con i singoli messaggi: i contatori ``ai_*_today``
    si azzerano a mezzanotte UTC e contano solo le richieste fatte con la
    chiave condivisa (non quelle con chiave Gemini personale). Per questo il
    conteggio sul periodo non è disponibile.
    """
    from .models import Profilo

    validi = Profilo.objects.filter(ai_requests_reset_at__gt=now)
    totali = validi.aggregate(chat=Sum('ai_chat_today'), voce=Sum('ai_voice_today'))
    return {
        'periodo_disponibile': False,
        'oggi': {
            'messaggi_chat': totali['chat'] or 0,
            'utenti_chat': validi.filter(ai_chat_today__gt=0).count(),
            'richieste_voce': totali['voce'] or 0,
            'utenti_voce': validi.filter(ai_voice_today__gt=0).count(),
        },
        'nota': 'nessun modello dei messaggi: solo contatori di oggi (UTC), '
                'chiave condivisa; le richieste con chiave personale non sono contate',
    }


def _errori_5xx(since):
    """Risposte 5xx registrate da Django nell'error log dopo ``since``.

    Conta le righe ``<timestamp>: <reason phrase 5xx>: <path>``. Non vede gli
    errori che non passano da Django (502/504 del proxy, worker uccisi) né i
    file di log già ruotati: ``copre_periodo`` dice se il log letto inizia
    prima di ``since``.
    """
    path = Path(os.environ.get('OPS_ERROR_LOG', DEFAULT_ERROR_LOG))
    if not path.exists():
        return {'disponibile': False, 'motivo': 'error log assente'}

    since_utc = since.astimezone(dt_timezone.utc).replace(tzinfo=None)
    size = path.stat().st_size
    totale = 0
    per_tipo = {}
    per_giorno = {}
    primo_ts = None
    with path.open('rb') as fh:
        if size > ERROR_LOG_STATS_MAX_BYTES:
            fh.seek(size - ERROR_LOG_STATS_MAX_BYTES)
            fh.readline()  # scarta la riga tagliata a metà
        for raw in fh:
            line = raw.decode('utf-8', errors='replace')
            if primo_ts is None:
                ts_match = _TS_RE.match(line)
                if ts_match:
                    primo_ts = ts_match.group(1)
            match = _RESPONSE_RE.match(line)
            if not match or match.group(2) not in _REASON_5XX:
                continue
            if datetime.strptime(match.group(1), '%Y-%m-%d %H:%M:%S') < since_utc:
                continue
            totale += 1
            tipo = f'{_REASON_5XX[match.group(2)]} {match.group(2)}'
            per_tipo[tipo] = per_tipo.get(tipo, 0) + 1
            giorno = match.group(1)[:10]
            per_giorno[giorno] = per_giorno.get(giorno, 0) + 1

    copre = primo_ts is not None and datetime.strptime(primo_ts, '%Y-%m-%d %H:%M:%S') <= since_utc
    return {
        'disponibile': True,
        'totale': totale,
        'per_tipo': per_tipo,
        'per_giorno': dict(sorted(per_giorno.items())),
        'log_dal': primo_ts,
        'copre_periodo': copre,
    }


@require_GET
def ops_stats(request):
    """Statistiche d'uso aggregate. Nessun dato personale: solo numeri.

    Parametri: ``days`` (default 30, 1-366) definisce il periodo;
    ``coorti`` = ``mese`` (default) o ``settimana`` sceglie la granularità
    delle coorti di iscrizione.

    Definizioni:

    - ``utenti.attivi_periodo``: utenti che nel periodo hanno creato almeno un
      record in un modello di ``core`` con un campo utente (FK a User) e una
      data di creazione automatica (``auto_now_add``). Sono "scritture".
      Conta il primo campo utente del modello (es. ``utente``, ``proprietario``,
      ``creatore``). Esclusi i modelli in ``_NON_SCRITTURE`` (``Notifica``: il
      campo utente è il destinatario), che restano comunque in ``modelli``.
      Le modifiche a record esistenti non contano.
    - ``utenti.login_periodo``: utenti con ``last_login`` nel periodo. Il campo
      si aggiorna al login dal sito, all'emissione del token JWT e, al massimo
      una volta l'ora, a ogni chiamata API autenticata
      (``core.authentication.JWTAuthenticationWithActivity``).
    - ``utenti.login_o_attivi_periodo``: unione dei due insiemi.
    - ``coorti``: utenti per mese o settimana ISO di iscrizione (ora locale),
      con quanti hanno fatto login, una scrittura, o l'uno o l'altra nelle
      ultime 4 settimane (finestra fissa, indipendente da ``days``).
    - ``chat_ai``: solo i contatori di oggi, vedi ``_chat_ai``.
    - ``errori_5xx``: risposte 5xx dall'error log nel periodo, vedi ``_errori_5xx``.
    """
    denied = _check_token(request)
    if denied:
        return denied

    try:
        days = max(1, min(int(request.GET.get('days', 30)), 366))
    except ValueError:
        days = 30
    granularita = 'settimana' if request.GET.get('coorti') == 'settimana' else 'mese'
    now = timezone.now()
    since = now - timedelta(days=days)
    since_7 = now - timedelta(days=7)
    since_coorti = now - FINESTRA_COORTI

    User = get_user_model()
    login_ids = set(User.objects.filter(last_login__gte=since).values_list('id', flat=True))
    users = {
        'totale': User.objects.count(),
        'nuovi_periodo': User.objects.filter(date_joined__gte=since).count(),
        'login_periodo': len(login_ids),
        'login_7_giorni': User.objects.filter(last_login__gte=since_7).count(),
    }

    per_model = {}
    attivi = set()
    scrittori_coorti = set()
    for model in apps.get_app_config('core').get_models():
        entry = {'totale': model.objects.count()}
        created = _creation_field(model)
        if created:
            entry['nuovi_periodo'] = model.objects.filter(**{f'{created}__gte': since}).count()
            user_fk = _user_fk(model, User)
            if user_fk:
                ids = _autori(model, created, user_fk, since)
                entry['utenti_distinti_periodo'] = len(ids)
                if model.__name__ not in _NON_SCRITTURE:
                    attivi |= ids
                    scrittori_coorti |= _autori(model, created, user_fk, since_coorti)
        per_model[model.__name__] = entry

    users['attivi_periodo'] = len(attivi)
    users['login_o_attivi_periodo'] = len(attivi | login_ids)
    return JsonResponse({
        'periodo_giorni': days,
        'generato': now.isoformat(),
        'utenti': users,
        'coorti': {
            'granularita': granularita,
            'finestra_giorni': FINESTRA_COORTI.days,
            'righe': _coorti(User, granularita, since_coorti, scrittori_coorti),
        },
        'chat_ai': _chat_ai(now),
        'errori_5xx': _errori_5xx(since),
        'modelli': per_model,
    })
