"""Test degli endpoint di servizio per i bot (core/ops_views.py).

Eseguire con:  python manage.py test core.test_ops
"""

import os
import tempfile
from datetime import timedelta, timezone as dt_timezone
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from core.models import Gruppo, Notifica, Profilo


class OpsEndpointTests(TestCase):
    TOKEN = 'token-di-prova'

    def _get(self, url, token=TOKEN, **params):
        headers = {'HTTP_X_OPS_TOKEN': token} if token is not None else {}
        return self.client.get(url, params, **headers)

    def test_senza_ops_token_configurato_risponde_404(self):
        with mock.patch.dict(os.environ, {'OPS_TOKEN': ''}):
            self.assertEqual(self._get('/api/v1/ops/status/').status_code, 404)

    def test_token_errato_risponde_403(self):
        with mock.patch.dict(os.environ, {'OPS_TOKEN': self.TOKEN}):
            self.assertEqual(self._get('/api/v1/ops/status/', token='sbagliato').status_code, 403)
            self.assertEqual(self._get('/api/v1/ops/stats/', token=None).status_code, 403)

    def test_status(self):
        with mock.patch.dict(os.environ, {'OPS_TOKEN': self.TOKEN}):
            resp = self._get('/api/v1/ops/status/')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['db_ok'])
        self.assertIn('pending', data['migrations'])
        self.assertIn('commit', data)

    def test_stats_solo_numeri(self):
        get_user_model().objects.create_user('apicoltore', password='x')
        with mock.patch.dict(os.environ, {'OPS_TOKEN': self.TOKEN}):
            resp = self._get('/api/v1/ops/stats/', days=7)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['periodo_giorni'], 7)
        self.assertEqual(data['utenti']['totale'], 1)
        self.assertIn('ControlloArnia', data['modelli'])
        self.assertNotIn('apicoltore', resp.content.decode())

    def _stats(self, log_path=None, **params):
        env = {'OPS_TOKEN': self.TOKEN,
               'OPS_ERROR_LOG': log_path or os.path.join(tempfile.gettempdir(), 'manca-ops.log')}
        with mock.patch.dict(os.environ, env):
            resp = self._get('/api/v1/ops/stats/', **params)
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def _utente(self, nome, iscritto, ultimo_login=None):
        User = get_user_model()
        user = User.objects.create_user(nome, password='x')
        User.objects.filter(pk=user.pk).update(date_joined=iscritto, last_login=ultimo_login)
        return user

    def test_attivi_login_e_unione(self):
        now = timezone.now()
        scrive = self._utente('scrive', now - timedelta(days=400))
        self._utente('login', now - timedelta(days=400), ultimo_login=now - timedelta(days=2))
        notificato = self._utente('notificato', now - timedelta(days=400))
        self._utente('fermo', now - timedelta(days=400), ultimo_login=now - timedelta(days=90))
        Gruppo.objects.create(nome='g', creatore=scrive)
        # Il destinatario di una notifica non ha scritto nulla.
        Notifica.objects.create(utente=notificato, tipo='sistema', titolo='t', messaggio='m')

        data = self._stats(days=30)
        self.assertEqual(data['utenti']['attivi_periodo'], 1)
        self.assertEqual(data['utenti']['login_periodo'], 1)
        self.assertEqual(data['utenti']['login_o_attivi_periodo'], 2)
        self.assertEqual(data['modelli']['Notifica']['utenti_distinti_periodo'], 1)

    def test_coorti_per_mese_e_settimana(self):
        now = timezone.now()
        vecchio = now - timedelta(days=200)
        recente = now - timedelta(days=3)
        a = self._utente('a', vecchio, ultimo_login=now - timedelta(days=1))
        self._utente('b', vecchio, ultimo_login=now - timedelta(days=60))
        c = self._utente('c', vecchio)
        self._utente('d', recente)
        Gruppo.objects.create(nome='g1', creatore=a)
        Gruppo.objects.create(nome='g2', creatore=c)
        # Scrittura vecchia: fuori dalla finestra di 4 settimane.
        g_vecchio = Gruppo.objects.create(nome='g3', creatore=c)
        Gruppo.objects.filter(pk=g_vecchio.pk).update(data_creazione=now - timedelta(days=100))

        data = self._stats(days=7)
        coorti = data['coorti']
        self.assertEqual(coorti['granularita'], 'mese')
        self.assertEqual(coorti['finestra_giorni'], 28)
        righe = {r['coorte']: r for r in coorti['righe']}
        mese_vecchio = timezone.localtime(vecchio).strftime('%Y-%m')
        self.assertEqual(righe[mese_vecchio], {
            'coorte': mese_vecchio, 'iscritti': 3, 'login': 1,
            'scrittura': 2, 'login_o_scrittura': 2,
        })
        mese_recente = timezone.localtime(recente).strftime('%Y-%m')
        self.assertEqual(righe[mese_recente]['iscritti'], 1)
        self.assertEqual(righe[mese_recente]['login_o_scrittura'], 0)
        self.assertEqual(sum(r['iscritti'] for r in coorti['righe']), 4)
        self.assertEqual(list(righe), sorted(righe))

        settimane = self._stats(coorti='settimana')['coorti']
        self.assertEqual(settimane['granularita'], 'settimana')
        anno, sett, _ = timezone.localtime(vecchio).date().isocalendar()
        riga = next(r for r in settimane['righe'] if r['coorte'] == f'{anno}-W{sett:02d}')
        self.assertEqual(riga['iscritti'], 3)

    def test_chat_ai_contatori_di_oggi(self):
        now = timezone.now()
        u1 = self._utente('u1', now)
        u2 = self._utente('u2', now)
        u3 = self._utente('u3', now)
        domani = now + timedelta(hours=5)
        Profilo.objects.filter(utente=u1).update(
            ai_chat_today=4, ai_voice_today=1, ai_requests_reset_at=domani)
        Profilo.objects.filter(utente=u2).update(
            ai_chat_today=2, ai_voice_today=0, ai_requests_reset_at=domani)
        # Contatori di ieri non ancora azzerati: non contano.
        Profilo.objects.filter(utente=u3).update(
            ai_chat_today=9, ai_voice_today=9, ai_requests_reset_at=now - timedelta(hours=1))

        chat = self._stats()['chat_ai']
        self.assertFalse(chat['periodo_disponibile'])
        self.assertEqual(chat['oggi'], {
            'messaggi_chat': 6, 'utenti_chat': 2, 'richieste_voce': 1, 'utenti_voce': 1,
        })

    def test_errori_5xx_dal_log(self):
        oggi = timezone.now().astimezone(dt_timezone.utc)
        ieri = (oggi - timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
        vecchio = (oggi - timedelta(days=40)).strftime('%Y-%m-%d %H:%M:%S')
        righe = [
            f'{vecchio},100: Internal Server Error: /api/v1/token/refresh/',
            f'{ieri},100: Internal Server Error: /api/v1/token/refresh/',
            'Traceback (most recent call last):',
            '  File "x.py", line 1, in <module>',
            f'{ieri},200: Service Unavailable: /api/v1/apiari/',
            f'{ieri},300: Unauthorized: /api/v1/users/me/',
            f'{ieri},400: Not Found: /favicon.ico',
            f'{ieri},500: Error running WSGI application',
        ]
        with tempfile.NamedTemporaryFile('w', suffix='.log', delete=False, encoding='utf-8') as fh:
            fh.write('\n'.join(righe) + '\n')
            path = fh.name
        try:
            data = self._stats(log_path=path, days=30)
            err = data['errori_5xx']
            self.assertTrue(err['disponibile'])
            self.assertEqual(err['totale'], 2)
            self.assertEqual(err['per_tipo'], {'500 Internal Server Error': 1,
                                               '503 Service Unavailable': 1})
            self.assertEqual(err['per_giorno'], {ieri[:10]: 2})
            self.assertTrue(err['copre_periodo'])
            # Solo conteggi: nessun percorso nella risposta.
            self.assertNotIn('/api/v1/', str(err))

            # Periodo piu' lungo del log: il conteggio e' parziale.
            err = self._stats(log_path=path, days=60)['errori_5xx']
            self.assertEqual(err['totale'], 3)
            self.assertFalse(err['copre_periodo'])
        finally:
            os.unlink(path)

    def test_errori_5xx_senza_log(self):
        err = self._stats()['errori_5xx']
        self.assertEqual(err, {'disponibile': False, 'motivo': 'error log assente'})

    def test_errors_filtra_per_since_e_tiene_i_traceback(self):
        righe = [
            '2026-11-18 09:00:00,100: vecchio errore',
            '2026-11-18 10:00:00,200: Traceback (most recent call last):',
            '  File "x.py", line 1, in <module>',
            '2026-11-18 10:00:00,300: ValueError: nuovo',
        ]
        with tempfile.NamedTemporaryFile('w', suffix='.log', delete=False, encoding='utf-8') as fh:
            fh.write('\n'.join(righe) + '\n')
            path = fh.name
        try:
            env = {'OPS_TOKEN': self.TOKEN, 'OPS_ERROR_LOG': path}
            with mock.patch.dict(os.environ, env):
                resp = self._get('/api/v1/ops/errors/', since='2026-11-18 09:30:00')
            data = resp.json()
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(data['lines'], righe[1:])
            self.assertEqual(data['last_ts'], '2026-11-18 10:00:00')
        finally:
            os.unlink(path)
