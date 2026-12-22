import logging
import uuid
from rest_framework import viewsets, permissions, filters, status
from rest_framework.decorators import action, api_view, parser_classes, permission_classes
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from decimal import Decimal, InvalidOperation
from django.core.exceptions import ValidationError
from django.db import transaction
from rest_framework.exceptions import PermissionDenied
from django.db.models import Q
from django.utils import timezone
from django.shortcuts import get_object_or_404
from datetime import datetime, timedelta, date
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.urls import reverse

from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from .models import (
    Apiario, Arnia, Colonia, Nucleo, ControlloNucleo, ControlloArnia,
    Regina, StoriaRegine, Fioritura, FiorituraConferma,
    TrattamentoSanitario, TipoTrattamento, Melario, Smielatura, SmielaturaMelario,
    Gruppo, MembroGruppo, InvitoGruppo, DatiMeteo, PrevisioneMeteo, MeteoGiornaliero,
    Pagamento, QuotaUtente,
    Attrezzatura, SpesaAttrezzatura, ManutenzioneAttrezzatura,
    Invasettamento, Cliente, Vendita, DettaglioVendita,
    AnalisiTelaino, ApiarioMapLayout, SystemAiQuota,
    PreferenzaMaturazione, Maturatore, ContenitoreStoccaggio,
    GIORNI_MATURAZIONE_DEFAULTS,
    VarroaCheckpoint, PesataMelario, Alimentazione, NomadismoEvent,
    Notifica,
)

from .serializers import (
    ApiarioSerializer, ApiarioCommunitySerializer, ArniaSerializer,
    ColoniaListSerializer, ColoniaDetailSerializer,
    ColoniaChiudiSerializer, ColoniaSpostaSerializer,
    ControlloArniaDetailSerializer, ControlloArniaListSerializer,
    ReginaSerializer, StoriaRegineSerializer, ReginaGenealogySerializer,
    FiorituraSerializer, FiorituraConfermaSerializer,
    TrattamentoSanitarioSerializer, TipoTrattamentoSerializer,
    MelarioSerializer, SmielaturaSerializer, GruppoSerializer,
    MembroGruppoSerializer, InvitoGruppoSerializer, UserSerializer,
    PagamentoSerializer, QuotaUtenteSerializer,
    AttrezzaturaSerializer, SpesaAttrezzaturaSerializer,
    ManutenzioneAttrezzaturaSerializer,
    InvasettamentoSerializer, ClienteSerializer, VenditaSerializer,
    DettaglioVenditaSerializer,
    AnalisiTelainoSerializer, ApiarioMapLayoutSerializer, MeteoGiornalieroSerializer,
    NucleoSerializer, ControlloNucleoSerializer,
    PreferenzaMaturazionSerializer, MatutatoreSerializer, ContenitoreStoccaggioSerializer,
    VarroaCheckpointSerializer,
    PesataMelarioSerializer, AlimentazioneSerializer, NomadismoEventSerializer,
    NotificaSerializer,
    ApiarioVisitatoreSerializer, ArniaVisitatoreSerializer,
)
from .decorators import vede_dettagli_apiario
from .permessi_api import (
    VerificaRiferimentiMixin, verifica_riferimenti,
    SCRITTURA, LETTURA, GRUPPO, GRUPPO_ADMIN, PROPRIO, ATTREZZATURA, CLIENTE,
)
from .storia_regine import apri_storia, chiudi_storia, chiudi_storia_colonia

logger = logging.getLogger(__name__)


# --- Helper: queryset apiari accessibili (FIX #10 - DRY) ---
def get_apiari_accessibili(user):
    """
    Restituisce il queryset degli apiari accessibili a un utente:
    - apiari di cui è proprietario
    - apiari condivisi con i gruppi di cui è membro
    """
    apiari_propri = Apiario.objects.filter(proprietario=user)
    gruppi_utente = Gruppo.objects.filter(membri=user)
    apiari_condivisi = Apiario.objects.filter(
        gruppo__in=gruppi_utente,
        condiviso_con_gruppo=True
    ).exclude(proprietario=user)
    # order_by esplicito: la paginazione DRF richiede un queryset ordinato
    return (apiari_propri | apiari_condivisi).distinct().order_by('id')


def get_gruppi_utente(user):
    """Restituisce i gruppi di cui l'utente è membro."""
    return Gruppo.objects.filter(membri=user)


# --- Permessi personalizzati ---

class IsOwnerOrReadOnly(permissions.BasePermission):
    """
    Permesso che consente solo al proprietario di un oggetto di modificarlo.
    """
    def has_object_permission(self, request, view, obj):
        # Permessi di lettura sono consentiti a tutti
        if request.method in permissions.SAFE_METHODS:
            return True

        # Controllo se l'oggetto ha un attributo proprietario
        if hasattr(obj, 'proprietario'):
            return obj.proprietario == request.user
        elif hasattr(obj, 'utente'):
            return obj.utente == request.user
        elif hasattr(obj, 'creatore'):
            return obj.creatore == request.user

        return False


class IsOwnerOrGroupRole(permissions.BasePermission):
    """
    FIX #3 - Permesso basato sul ruolo nel gruppo.
    - Il proprietario della risorsa può sempre modificare.
    - I membri del gruppo con ruolo 'admin' o 'editor' possono modificare risorse condivise.
    - I 'viewer' possono solo leggere (SAFE_METHODS).
    - Utenti non proprietari e non in un gruppo non possono modificare.
    """
    def has_object_permission(self, request, view, obj):
        user = request.user

        # Permessi di lettura sono sempre consentiti (il queryset già filtra la visibilità)
        if request.method in permissions.SAFE_METHODS:
            return True

        # Il proprietario/utente/creatore può sempre modificare
        if hasattr(obj, 'proprietario') and obj.proprietario == user:
            return True
        if hasattr(obj, 'utente') and obj.utente == user:
            return True
        if hasattr(obj, 'creatore') and obj.creatore == user:
            return True

        # Per risorse condivise, controlla il ruolo nel gruppo
        # Risorse legate a un apiario (Arnia -> apiario, ControlloArnia -> arnia -> apiario, etc.)
        apiario = None
        gruppo = None

        if hasattr(obj, 'apiario') and obj.apiario:
            apiario = obj.apiario
        elif hasattr(obj, 'arnia') and obj.arnia and hasattr(obj.arnia, 'apiario'):
            apiario = obj.arnia.apiario
        elif hasattr(obj, 'colonia') and obj.colonia:
            # Regina, Melario, TrattamentoSanitario, etc. legati a Colonia
            colonia = obj.colonia
            if hasattr(colonia, 'utente') and colonia.utente == user:
                return True
            if hasattr(colonia, 'apiario') and colonia.apiario:
                apiario = colonia.apiario
        elif hasattr(obj, 'attrezzatura') and obj.attrezzatura:
            # Per manutenzioni di attrezzature condivise
            if obj.attrezzatura.condiviso_con_gruppo and obj.attrezzatura.gruppo:
                gruppo = obj.attrezzatura.gruppo

        # Il proprietario dell'apiario può sempre modificare le risorse collegate
        # (Arnia non ha un campo proprietario proprio: l'ownership passa dall'apiario)
        if apiario and apiario.proprietario == user:
            return True

        if apiario and apiario.condiviso_con_gruppo and apiario.gruppo:
            gruppo = apiario.gruppo

        # Se l'oggetto stesso ha un campo gruppo diretto (Pagamento, SpesaAttrezzatura, etc.)
        if gruppo is None and hasattr(obj, 'gruppo') and obj.gruppo:
            gruppo = obj.gruppo

        if gruppo:
            try:
                membro = MembroGruppo.objects.get(utente=user, gruppo=gruppo)
                return membro.ruolo in ['admin', 'editor']
            except MembroGruppo.DoesNotExist:
                return False

        return False

class ApiarioViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire gli apiari.
    """
    serializer_class = ApiarioSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'gruppo': GRUPPO}
    filter_backends = [filters.SearchFilter]
    search_fields = ['nome', 'posizione']

    def get_queryset(self):
        """
        Filtra gli apiari in base all'utente autenticato.
        Restituisce gli apiari di cui l'utente è proprietario o
        che sono condivisi con i gruppi di cui l'utente è membro.
        Per le azioni di sola lettura include anche gli apiari pubblici.
        """
        base_qs = get_apiari_accessibili(self.request.user)
        if getattr(self, 'action', None) in (
            'retrieve', 'arnie', 'controlli', 'meteo',
            'meteo_giornaliero', 'meteo_giornaliero_stats',
        ):
            return Apiario.objects.filter(
                Q(pk__in=base_qs) | Q(visibilita_mappa='pubblico')
            ).distinct()
        return base_qs

    def retrieve(self, request, *args, **kwargs):
        """
        Dettaglio di un apiario. Chi lo vede solo perche' pubblico (ne'
        proprietario ne' membro del gruppo) riceve una versione ridotta,
        senza note e gruppo.
        """
        apiario = self.get_object()
        if vede_dettagli_apiario(request.user, apiario):
            serializer = self.get_serializer(apiario)
        else:
            serializer = ApiarioVisitatoreSerializer(
                apiario, context=self.get_serializer_context()
            )
        return Response(serializer.data)

    @action(detail=True, methods=['get'])
    def arnie(self, request, pk=None):
        """
        Restituisce tutte le arnie associate a un apiario.
        Senza le note delle arnie per chi vede l'apiario solo perche' pubblico.
        """
        apiario = self.get_object()
        arnie = Arnia.objects.filter(apiario=apiario)
        if vede_dettagli_apiario(request.user, apiario):
            serializer = ArniaSerializer(arnie, many=True)
        else:
            serializer = ArniaVisitatoreSerializer(arnie, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'])
    def controlli(self, request, pk=None):
        """
        Restituisce i controlli recenti delle arnie di un apiario.

        ?days=<n> (default 30). ?detail=1 restituisce i campi completi, come
        /arnie/{id}/controlli/, solo sugli apiari accessibili all'utente
        (propri o condivisi col gruppo); sugli apiari solo pubblici e senza il
        parametro la risposta resta quella breve.
        """
        apiario = self.get_object()
        # Recupera i controlli degli ultimi 30 giorni (default)
        days = request.query_params.get('days', 30)
        try:
            days = int(days)
        except ValueError:
            days = 30
            
        since_date = timezone.now() - timedelta(days=days)
        
        # Recupera tutte le arnie dell'apiario
        arnie = Arnia.objects.filter(apiario=apiario)
        arnie_ids = [arnia.id for arnia in arnie]
        
        # Recupera i controlli recenti per queste arnie
        controlli = ControlloArnia.objects.filter(
            arnia__in=arnie_ids,
            data__gte=since_date
        ).select_related(
            'colonia__apiario', 'arnia__apiario', 'utente'
        ).order_by('-data')

        # ?detail=1: stessi campi di /arnie/{id}/controlli/, cosi' l'app allinea
        # la cache di tutto l'apiario con una sola richiesta invece di una per arnia.
        # Gli apiari solo pubblici restano sulla risposta breve: l'app la
        # riconosce e ripiega sulle singole arnie.
        vuole_dettaglio = request.query_params.get('detail') in ('1', 'true')
        if vuole_dettaglio and get_apiari_accessibili(request.user).filter(
            pk=apiario.pk
        ).exists():
            serializer = ControlloArniaDetailSerializer(
                ControlloArnia.con_peso_precedente(controlli), many=True
            )
        else:
            serializer = ControlloArniaListSerializer(controlli, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'])
    def meteo(self, request, pk=None):
        """
        Restituisce i dati meteo recenti di un apiario.
        """
        apiario = self.get_object()
        # Ultimi dati meteo (default ultime 24 ore)
        hours = request.query_params.get('hours', 24)
        try:
            hours = int(hours)
        except ValueError:
            hours = 24
            
        since_date = timezone.now() - timedelta(hours=hours)
        
        # Recupera i dati meteo più recenti
        dati_meteo = DatiMeteo.objects.filter(
            apiario=apiario,
            data__gte=since_date
        ).order_by('-data')
        
        # Serializzatore semplice per i dati meteo
        data = [{
            'data': dm.data,
            'temperatura': dm.temperatura,
            'umidita': dm.umidita,
            'pressione': dm.pressione,
            'velocita_vento': dm.velocita_vento,
            'direzione_vento': dm.direzione_vento,
            'descrizione': dm.descrizione,
            'icona': dm.icona,
            'pioggia': dm.pioggia
        } for dm in dati_meteo]
        
        return Response(data)
    
    @action(detail=True, methods=['get'])
    def previsioni(self, request, pk=None):
        """
        Restituisce le previsioni meteo per un apiario.
        """
        apiario = self.get_object()
        
        # Recupera le previsioni future
        previsioni = PrevisioneMeteo.objects.filter(
            apiario=apiario,
            data_riferimento__gte=timezone.now()
        ).order_by('data_riferimento')
        
        # Serializzatore semplice per le previsioni
        data = [{
            'data_previsione': p.data_previsione,
            'data_riferimento': p.data_riferimento,
            'temperatura': p.temperatura,
            'temperatura_min': p.temperatura_min,
            'temperatura_max': p.temperatura_max,
            'umidita': p.umidita,
            'pressione': p.pressione,
            'velocita_vento': p.velocita_vento,
            'direzione_vento': p.direzione_vento,
            'probabilita_pioggia': p.probabilita_pioggia,
            'descrizione': p.descrizione,
            'icona': p.icona
        } for p in previsioni]

        return Response(data)

    # ------------------------------------------------------------------
    # MeteoGiornaliero: dataset per modelli ML predittivi
    # ------------------------------------------------------------------

    def _parse_range(self, request, apiario):
        """Legge ?start=YYYY-MM-DD&end=YYYY-MM-DD con default sensati."""
        from datetime import date, timedelta
        oggi = date.today()
        default_end = oggi - timedelta(days=1)
        default_start = default_end - timedelta(days=365)
        try:
            start = date.fromisoformat(request.query_params.get('start')) \
                if request.query_params.get('start') else default_start
        except ValueError:
            start = default_start
        try:
            end = date.fromisoformat(request.query_params.get('end')) \
                if request.query_params.get('end') else default_end
        except ValueError:
            end = default_end
        if apiario.data_creazione:
            start = max(start, apiario.data_creazione.date())
        return start, end

    @action(detail=True, methods=['get'], url_path='meteo-giornaliero')
    def meteo_giornaliero(self, request, pk=None):
        """Lista paginata del dataset meteo giornaliero per un apiario.

        Query params:
          start (YYYY-MM-DD), default: 365 giorni fa
          end   (YYYY-MM-DD), default: ieri
        """
        apiario = self.get_object()
        start, end = self._parse_range(request, apiario)
        qs = MeteoGiornaliero.objects.filter(
            apiario=apiario, data__gte=start, data__lte=end,
        ).order_by('data')
        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = MeteoGiornalieroSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = MeteoGiornalieroSerializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get'], url_path='meteo-giornaliero/stats')
    def meteo_giornaliero_stats(self, request, pk=None):
        """Aggregati sul range richiesto: medie, totali e GDD cumulato."""
        from django.db.models import Avg, Sum, Min, Max, Count
        apiario = self.get_object()
        start, end = self._parse_range(request, apiario)
        qs = MeteoGiornaliero.objects.filter(
            apiario=apiario, data__gte=start, data__lte=end,
        )
        agg = qs.aggregate(
            giorni=Count('id'),
            temp_min=Min('temp_min'),
            temp_max=Max('temp_max'),
            temp_media=Avg('temp_mean'),
            precip_totale=Sum('precip_mm'),
            precip_hours_totale=Sum('precip_hours'),
            umidita_media=Avg('umidita_media'),
            vento_medio=Avg('vento_medio'),
            ore_sole_totale=Sum('ore_sole'),
            radiazione_totale=Sum('radiazione_mj'),
            gdd_cumulato=Sum('gdd_base10'),
        )
        agg['start'] = start.isoformat()
        agg['end'] = end.isoformat()
        return Response(agg)

    @action(detail=True, methods=['post'], url_path='meteo-giornaliero/backfill')
    def meteo_giornaliero_backfill(self, request, pk=None):
        """Trigger manuale del backfill per un singolo apiario.

        Body (opzionale): {"max_days": 365}. Idempotente.
        Riservato al proprietario per evitare abusi.
        """
        from datetime import date, timedelta
        from .meteo_archive_utils import aggiorna_meteo_apiario

        apiario = self.get_object()
        if apiario.proprietario != request.user:
            return Response(
                {"detail": "Solo il proprietario può lanciare il backfill."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if not apiario.has_coordinates() or not apiario.monitoraggio_meteo:
            return Response(
                {"detail": "Apiario senza coordinate o monitoraggio_meteo disabilitato."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        oggi = date.today()
        ieri = oggi - timedelta(days=1)
        start = apiario.data_creazione.date() if apiario.data_creazione else (ieri - timedelta(days=365))
        max_days = request.data.get('max_days') if isinstance(request.data, dict) else None
        if max_days:
            try:
                start = max(start, oggi - timedelta(days=int(max_days)))
            except (TypeError, ValueError):
                pass

        result = aggiorna_meteo_apiario(apiario, start, ieri)
        result['start'] = start.isoformat()
        result['end'] = ieri.isoformat()
        return Response(result)

    # Aggiungi alla classe ApiarioViewSet
    @action(detail=True, methods=['put'])
    def condivisione(self, request, pk=None):
        """
        Gestisce la condivisione dell'apiario con un gruppo.
        """
        apiario = self.get_object()
        
        # Verifica che l'utente sia il proprietario dell'apiario
        if apiario.proprietario != request.user:
            return Response(
                {"detail": "Solo il proprietario può modificare le impostazioni di condivisione."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Ottieni i dati dalla richiesta
        gruppo_id = request.data.get('gruppo')
        condiviso = request.data.get('condiviso_con_gruppo', False)
        
        # Verifica gruppo
        if gruppo_id:
            try:
                gruppo = Gruppo.objects.get(pk=gruppo_id)
                
                # Verifica che l'utente sia membro del gruppo
                if not MembroGruppo.objects.filter(utente=request.user, gruppo=gruppo).exists():
                    return Response(
                        {"detail": "Non sei membro di questo gruppo."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                
                # Aggiorna l'apiario
                apiario.gruppo = gruppo
                apiario.condiviso_con_gruppo = condiviso
                apiario.save()
            except Gruppo.DoesNotExist:
                return Response(
                    {"detail": "Gruppo non trovato."},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            # Rimuovi condivisione
            apiario.gruppo = None
            apiario.condiviso_con_gruppo = False
            apiario.save()
        
        serializer = self.get_serializer(apiario)
        return Response(serializer.data)

    @action(detail=True, methods=['get', 'put'])
    def map_layout(self, request, pk=None):
        """
        GET: Restituisce il layout della mappa dell'apiario.
        PUT: Salva il layout della mappa (posizioni arnie + elementi decorativi).
        """
        apiario = self.get_object()
        layout, _ = ApiarioMapLayout.objects.get_or_create(apiario=apiario)

        if request.method == 'GET':
            serializer = ApiarioMapLayoutSerializer(layout)
            return Response(serializer.data)

        # PUT
        layout_json = request.data.get('layout_json', '{}')
        layout.layout_json = layout_json
        layout.save()
        serializer = ApiarioMapLayoutSerializer(layout)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def community(self, request):
        """
        Restituisce gli apiari pubblici (visibilita_mappa='pubblico') di altri utenti,
        con coordinate valide, per la visualizzazione sulla mappa community.
        Esclude gli apiari già accessibili all'utente (propri o di gruppo).

        Le coordinate sono offuscate server-side (vedi ApiarioCommunitySerializer):
        l'endpoint NON espone mai la posizione precisa degli apiari di terzi.
        """
        accessibili_ids = get_apiari_accessibili(request.user).values_list('id', flat=True)
        apiari = Apiario.objects.filter(
            visibilita_mappa='pubblico',
            latitudine__isnull=False,
            longitudine__isnull=False,
        ).exclude(id__in=accessibili_ids)
        serializer = ApiarioCommunitySerializer(
            apiari, many=True, context={'request': request}
        )
        return Response(serializer.data)


class NucleoViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """API endpoint per gestire i nuclei (mini-arnie convertibili)."""
    serializer_class = NucleoSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'apiario': SCRITTURA}

    def get_queryset(self):
        return Nucleo.objects.filter(
            apiario__in=get_apiari_accessibili(self.request.user)
        )

    @action(detail=True, methods=['post'])
    def converti_in_arnia(self, request, pk=None):
        """
        Converte il nucleo in un'arnia completa.
        Se il nucleo ha una Colonia attiva, la sposta nell'arnia appena creata
        (aggiorna colonia.arnia e azzera colonia.nucleo).
        """
        nucleo = self.get_object()
        if nucleo.arnia is not None:
            return Response(
                {'detail': 'Questo nucleo è già stato convertito in arnia.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        data_inst = request.data.get(
            'data_installazione',
            timezone.now().date().isoformat(),
        )
        try:
            arnia = Arnia.objects.create(
                apiario=nucleo.apiario,
                numero=nucleo.numero,
                colore='altro',
                colore_hex=nucleo.colore_hex,
                data_installazione=data_inst,
                note=nucleo.note or '',
                attiva=True,
            )
        except Exception as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        nucleo.arnia = arnia
        nucleo.data_conversione = timezone.now().date()
        nucleo.attiva = False
        nucleo.save()

        # Sposta la colonia attiva del nucleo nella nuova arnia
        colonia_attiva = Colonia.objects.filter(
            nucleo=nucleo, stato='attiva', data_fine__isnull=True
        ).first()
        if colonia_attiva:
            colonia_attiva.arnia  = arnia
            colonia_attiva.nucleo = None
            colonia_attiva.save(update_fields=['arnia', 'nucleo'])

        return Response(
            ArniaSerializer(arnia, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=['get', 'post'], url_path='controlli')
    def controlli(self, request, pk=None):
        """Lista e creazione controlli per un nucleo."""
        nucleo = self.get_object()
        if request.method == 'GET':
            qs = ControlloNucleo.objects.filter(nucleo=nucleo).order_by('-data')
            serializer = ControlloNucleoSerializer(qs, many=True)
            return Response(serializer.data)

        # POST – crea nuovo controllo
        data = request.data.copy()
        data['nucleo'] = nucleo.pk
        serializer = ControlloNucleoSerializer(data=data)
        if serializer.is_valid():
            verifica_riferimenti(
                request.user, serializer.validated_data, {'colonia': SCRITTURA})
            serializer.save(utente=request.user, nucleo=nucleo)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['get'], url_path='colonia_attiva')
    def colonia_attiva(self, request, pk=None):
        """Restituisce la colonia attualmente attiva in questo nucleo (se esiste)."""
        nucleo = self.get_object()
        colonia = Colonia.objects.filter(
            nucleo=nucleo, stato='attiva', data_fine__isnull=True
        ).first()
        if not colonia:
            return Response(
                {'detail': 'Nessuna colonia attiva in questo nucleo.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(ColoniaDetailSerializer(colonia, context={'request': request}).data)

    @action(detail=True, methods=['get'], url_path='storia_colonie')
    def storia_colonie(self, request, pk=None):
        """Restituisce tutte le colonie che hanno abitato questo nucleo."""
        nucleo = self.get_object()
        colonie = Colonia.objects.filter(nucleo=nucleo).order_by('-data_inizio')
        return Response(ColoniaListSerializer(colonie, many=True, context={'request': request}).data)


# Funzione helper per inviare email di invito (a livello di modulo, non dentro una classe)
def invia_email_invito(invito):
    """Funzione per inviare email di invito"""
    subject = f"Invito a unirti al gruppo {invito.gruppo.nome} su Gestione Apiario"

    # Costruisci l'URL per accettare l'invito
    accept_url = reverse('api-attiva-invito', kwargs={'token': invito.token})

    # Contesto per il template
    context = {
        'invito': invito,
        'accept_url': accept_url,
    }

    # Renderizza l'HTML dell'email
    html_message = render_to_string('email/invito_gruppo.html', context)
    plain_message = strip_tags(html_message)

    # Invia l'email
    send_mail(
        subject,
        plain_message,
        'noreply@gestioneapiario.it',  # Indirizzo mittente
        [invito.email],
        html_message=html_message,
        fail_silently=False,
    )


class ArniaViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le arnie.
    """
    serializer_class = ArniaSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    # In creazione l'apiario lo controlla perform_create (messaggi propri)
    riferimenti = {'apiario': SCRITTURA, 'attrezzatura': ATTREZZATURA}
    filter_backends = [filters.SearchFilter]
    search_fields = ['numero', 'apiario__nome', 'nfc_id']

    def get_queryset(self):
        """
        Filtra le arnie in base agli apiari accessibili all'utente.
        Supporta il parametro opzionale ?apiario=<id> (usato dal form
        trattamenti dell'app, che finora riceveva le arnie di tutti gli apiari).
        """
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        qs = Arnia.objects.filter(apiario__in=apiari_accessibili).order_by('id')
        apiario_id = self.request.query_params.get('apiario')
        if apiario_id and apiario_id.isdigit():
            qs = qs.filter(apiario_id=int(apiario_id))
        return qs

    def perform_create(self, serializer):
        user = self.request.user
        verifica_riferimenti(
            user, serializer.validated_data, {'attrezzatura': ATTREZZATURA})
        apiario = serializer.validated_data.get('apiario')
        if apiario is None:
            raise PermissionDenied("Devi specificare un apiario.")
        if apiario.proprietario == user:
            serializer.save()
            return
        if apiario.condiviso_con_gruppo and apiario.gruppo:
            try:
                membro = MembroGruppo.objects.get(utente=user, gruppo=apiario.gruppo)
                if membro.ruolo in ['admin', 'editor']:
                    serializer.save()
                    return
                raise PermissionDenied("Non hai i permessi per aggiungere arnie in questo gruppo.")
            except MembroGruppo.DoesNotExist:
                raise PermissionDenied("Non sei membro del gruppo che ha accesso a questo apiario.")
        raise PermissionDenied("Non hai accesso a questo apiario.")

    @action(detail=True, methods=['get'])
    def controlli(self, request, pk=None):
        """
        Restituisce i controlli di un'arnia specifica.
        """
        arnia = self.get_object()
        # Filtro opzionale per periodo di tempo
        days = request.query_params.get('days', 90)  # Default: ultimi 90 giorni
        try:
            days = int(days)
        except ValueError:
            days = 90
            
        since_date = timezone.now() - timedelta(days=days)
        
        controlli = ControlloArnia.con_peso_precedente(ControlloArnia.objects.filter(
            arnia=arnia,
            data__gte=since_date
        )).select_related(
            'colonia__apiario', 'arnia__apiario', 'utente'
        ).order_by('-data')

        serializer = ControlloArniaDetailSerializer(controlli, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'])
    def regina(self, request, pk=None):
        """
        Restituisce i dati della regina associata all'arnia.
        """
        arnia = self.get_object()
        regina = Regina.objects.filter(
            colonia__arnia=arnia,
            colonia__stato='attiva',
            colonia__data_fine__isnull=True,
        ).first()
        if not regina:
            return Response(
                {"detail": "Nessuna regina associata a questa arnia."},
                status=status.HTTP_404_NOT_FOUND
            )
        serializer = ReginaSerializer(regina)
        return Response(serializer.data)

    @action(detail=True, methods=['get'], url_path='colonia_attiva')
    def colonia_attiva(self, request, pk=None):
        """Restituisce la colonia attualmente attiva in questa arnia (se esiste)."""
        arnia = self.get_object()
        colonia = Colonia.objects.filter(
            arnia=arnia, stato='attiva', data_fine__isnull=True
        ).first()
        if not colonia:
            return Response(
                {'detail': 'Nessuna colonia attiva in questa arnia.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(ColoniaDetailSerializer(colonia, context={'request': request}).data)

    @action(detail=True, methods=['get'], url_path='storia_colonie')
    def storia_colonie(self, request, pk=None):
        """Restituisce tutte le colonie che hanno abitato questa arnia, ordinate per data."""
        arnia = self.get_object()
        colonie = Colonia.objects.filter(arnia=arnia).order_by('-data_inizio')
        return Response(ColoniaListSerializer(colonie, many=True, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def converti_in_nucleo(self, request, pk=None):
        """
        Converte l'arnia in un nucleo, disattivando l'arnia originale.
        Se l'arnia ha una colonia attiva, la sposta nel nucleo creato.
        """
        arnia = self.get_object()

        if not arnia.attiva:
            return Response(
                {'detail': 'Questa arnia è già stata convertita in nucleo.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            nucleo = Nucleo.objects.create(
                apiario=arnia.apiario,
                numero=arnia.numero,
                colore_hex=arnia.colore_hex,
                data_installazione=arnia.data_installazione,
                note=arnia.note or '',
                attiva=True,
                data_conversione=timezone.now().date(),
            )
        except Exception as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        arnia.attiva = False
        arnia.save()

        # Sposta la colonia attiva nell'arnia verso il nuovo nucleo
        colonia_attiva = Colonia.objects.filter(
            arnia=arnia, stato='attiva', data_fine__isnull=True
        ).first()
        if colonia_attiva:
            colonia_attiva.nucleo = nucleo
            colonia_attiva.arnia  = None
            colonia_attiva.save(update_fields=['arnia', 'nucleo'])

        return Response(
            NucleoSerializer(nucleo, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )

class ControlloArniaViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """API endpoint per gestire i controlli delle arnie/colonie."""
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'arnia': SCRITTURA, 'colonia': SCRITTURA}
    filter_backends = [filters.SearchFilter]
    search_fields = ['arnia__numero', 'colonia__apiario__nome']

    def get_serializer_class(self):
        if self.action == 'list':
            return ControlloArniaListSerializer
        return ControlloArniaDetailSerializer

    def get_queryset(self):
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        # Filtra per colonia.apiario (nuovo) con fallback su arnia.apiario (legacy)
        return ControlloArnia.con_peso_precedente(ControlloArnia.objects.filter(
            Q(colonia__apiario__in=apiari_accessibili) |
            Q(colonia__isnull=True, arnia__apiario__in=apiari_accessibili)
        ).distinct())


class ReginaViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """API endpoint per gestire le regine."""
    serializer_class = ReginaSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {
        'colonia': SCRITTURA, 'arnia': SCRITTURA, 'regina_madre': LETTURA,
    }
    filter_backends = [filters.SearchFilter]
    search_fields = ['colonia__apiario__nome', 'razza']

    def get_queryset(self):
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        return Regina.objects.filter(
            colonia__apiario__in=apiari_accessibili
        ).distinct()

    def perform_create(self, serializer):
        # Una regina deve essere collegata a una Colonia. Se il client invia
        # solo l'arnia, il serializer risolve/crea la Colonia attiva. Senza
        # nessuno dei due rifiutiamo: niente record orfani.
        colonia = serializer.validated_data.get('colonia')
        arnia   = serializer.validated_data.get('arnia')
        if not colonia and not arnia:
            from rest_framework.exceptions import ValidationError as DRFValidationError
            raise DRFValidationError(
                {'colonia': "Specificare 'colonia' oppure 'arnia' per collegare la regina."}
            )
        self.verifica_riferimenti(serializer)
        apri_storia(serializer.save())

    @action(detail=True, methods=['get'])
    def genealogy(self, request, pk=None):
        """Restituisce la genealogia completa di una regina."""
        regina = self.get_object()
        serializer = ReginaGenealogySerializer(regina)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def sostituisci(self, request, pk=None):
        """
        Chiude la StoriaRegine attiva della regina e la stacca dalla colonia,
        pronto per inserirne una nuova.

        La regina non viene cancellata: lo storico ha una FK CASCADE verso di
        lei, quindi cancellarla faceva sparire anche la sostituzione appena
        registrata (e la regina come madre nella genealogia). Staccata, esce
        dagli elenchi e dal conteggio delle regine attive ma resta nello storico.
        Payload: { motivo_fine: str, data_fine: str (YYYY-MM-DD, optional) }
        """
        from datetime import date as date_class
        regina = self.get_object()
        motivo_fine = request.data.get('motivo_fine', 'sostituzione')
        data_fine_str = request.data.get('data_fine')
        try:
            data_fine = date_class.fromisoformat(data_fine_str) if data_fine_str else timezone.now().date()
        except ValueError:
            data_fine = timezone.now().date()

        colonia_id = regina.colonia_id
        chiudi_storia(regina, data_fine, motivo_fine)
        regina.colonia = None
        regina.save(update_fields=['colonia'])
        return Response(
            {'detail': 'Regina sostituita con successo.', 'colonia': colonia_id},
            status=status.HTTP_200_OK,
        )


class StoriaRegineViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """API endpoint per gestire la storia delle regine nelle colonie."""
    serializer_class = StoriaRegineSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'colonia': SCRITTURA, 'regina': SCRITTURA}

    def get_queryset(self):
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        return StoriaRegine.objects.filter(
            colonia__apiario__in=apiari_accessibili
        ).distinct()


class ColoniaViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le colonie (ciclo di vita delle popolazioni di api).
    Endpoint principali:
      GET  /api/v1/colonie/                     — lista colonie dell'utente
      POST /api/v1/colonie/                     — crea nuova colonia per un'arnia/nucleo
      GET  /api/v1/colonie/{id}/                — dettaglio colonia
      GET  /api/v1/colonie/{id}/controlli/      — controlli della colonia
      GET  /api/v1/colonie/{id}/regina/         — regina attiva
      POST /api/v1/colonie/{id}/chiudi/         — chiude il ciclo di vita
      POST /api/v1/colonie/{id}/sposta_contenitore/ — sposta in altra arnia/nucleo
    """
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    filter_backends = [filters.SearchFilter]
    search_fields = ['apiario__nome', 'arnia__numero', 'nucleo__numero', 'stato']
    riferimenti = {
        'apiario': SCRITTURA, 'arnia': SCRITTURA, 'nucleo': SCRITTURA,
        'colonia_origine': LETTURA, 'colonia_successore': LETTURA,
    }

    def get_serializer_class(self):
        if self.action == 'list':
            return ColoniaListSerializer
        if self.action == 'chiudi':
            return ColoniaChiudiSerializer
        if self.action == 'sposta_contenitore':
            return ColoniaSpostaSerializer
        return ColoniaDetailSerializer

    def get_queryset(self):
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        return Colonia.objects.filter(apiario__in=apiari_accessibili)

    def perform_create(self, serializer):
        from rest_framework.exceptions import ValidationError as DRFValidationError
        arnia  = serializer.validated_data.get('arnia')
        nucleo = serializer.validated_data.get('nucleo')
        if arnia:
            apiario = arnia.apiario
        elif nucleo:
            apiario = nucleo.apiario
        else:
            raise DRFValidationError("Specificare 'arnia' o 'nucleo'.")
        self.verifica_riferimenti(serializer)
        if self._colonia_attiva_in(arnia=arnia, nucleo=nucleo).exists():
            # Un box ospita una sola colonia viva: una seconda colonia attiva
            # compariva come doppione in ogni elenco e ne duplicava la regina
            # nelle statistiche.
            raise DRFValidationError(
                "Il contenitore ha già una colonia attiva: chiudila o spostala "
                "prima di crearne una nuova."
            )
        serializer.save(utente=self.request.user, apiario=apiario)

    @staticmethod
    def _colonia_attiva_in(arnia=None, nucleo=None):
        filtro = {'arnia': arnia} if arnia else {'nucleo': nucleo}
        return Colonia.objects.filter(stato='attiva', data_fine__isnull=True, **filtro)

    @action(detail=True, methods=['get'], url_path='controlli')
    def controlli(self, request, pk=None):
        """Lista i controlli di questa colonia."""
        colonia = self.get_object()
        days = request.query_params.get('days', 0)
        qs = ControlloArnia.objects.filter(colonia=colonia)
        try:
            days = int(days)
        except (ValueError, TypeError):
            days = 0
        if days > 0:
            since = timezone.now().date() - timedelta(days=days)
            qs = qs.filter(data__gte=since)
        qs = ControlloArnia.con_peso_precedente(qs).order_by('-data')
        return Response(ControlloArniaDetailSerializer(qs, many=True, context={'request': request}).data)

    @action(detail=True, methods=['get'], url_path='regina')
    def regina(self, request, pk=None):
        """Restituisce la regina attiva della colonia."""
        colonia = self.get_object()
        try:
            r = colonia.regina
            return Response(ReginaSerializer(r, context={'request': request}).data)
        except Regina.DoesNotExist:
            return Response(
                {'detail': 'Nessuna regina associata a questa colonia.'},
                status=status.HTTP_404_NOT_FOUND,
            )

    @action(detail=True, methods=['post'], url_path='chiudi')
    def chiudi(self, request, pk=None):
        """
        Chiude il ciclo di vita della colonia.
        Payload (ColoniaChiudiSerializer):
          stato              — motivo di fine (morta, venduta, unita, ecc.)
          data_fine          — data di fine (default: oggi)
          motivo_fine        — testo libero
          note_fine
          colonia_successore — id Colonia ricevente (se stato='unita')
        """
        from datetime import date as date_class
        colonia = self.get_object()
        if not colonia.is_attiva():
            return Response(
                {'detail': 'La colonia è già chiusa.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = ColoniaChiudiSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data
        verifica_riferimenti(request.user, d, {'colonia_successore': LETTURA})

        colonia.stato              = d['stato']
        colonia.data_fine          = d.get('data_fine') or timezone.now().date()
        colonia.motivo_fine        = d.get('motivo_fine', '')
        colonia.note_fine          = d.get('note_fine', '')
        colonia.colonia_successore = d.get('colonia_successore')
        # Libera il contenitore fisico (l'arnia/nucleo torna disponibile)
        colonia.arnia  = None
        colonia.nucleo = None
        colonia.save()
        chiudi_storia_colonia(colonia)

        return Response(
            ColoniaDetailSerializer(colonia, context={'request': request}).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='sposta_contenitore')
    def sposta_contenitore(self, request, pk=None):
        """
        Sposta la colonia in un nuovo contenitore fisico (arnia o nucleo).
        Usato per nomadismo, riunificazione su box diverso, ecc.
        Payload (ColoniaSpostaSerializer):
          arnia  — id Arnia destinazione (mutualmente esclusivo con nucleo)
          nucleo — id Nucleo destinazione
          data_spostamento
          note
        """
        colonia = self.get_object()
        if not colonia.is_attiva():
            return Response(
                {'detail': 'Solo le colonie attive possono essere spostate.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = ColoniaSpostaSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data
        verifica_riferimenti(
            request.user, d, {'arnia': SCRITTURA, 'nucleo': SCRITTURA})

        occupata = self._colonia_attiva_in(
            arnia=d.get('arnia'), nucleo=d.get('nucleo'),
        ).exclude(pk=colonia.pk).exists()
        if occupata:
            return Response(
                {'detail': 'Il contenitore di destinazione ha già una colonia attiva.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        colonia.arnia  = d.get('arnia')
        colonia.nucleo = d.get('nucleo')
        # `apiario` è denormalizzato: se il box di destinazione sta in un altro
        # apiario la colonia deve seguirlo, altrimenti resta elencata nel vecchio.
        colonia.apiario = (colonia.arnia or colonia.nucleo).apiario
        if d.get('note'):
            colonia.note = ((colonia.note or '') + '\n' + d['note']).strip()
        colonia.save(update_fields=['arnia', 'nucleo', 'apiario', 'note'])

        return Response(
            ColoniaDetailSerializer(colonia, context={'request': request}).data,
            status=status.HTTP_200_OK,
        )


class FiorituraViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le fioriture.
    """
    serializer_class = FiorituraSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'apiario': SCRITTURA}
    filter_backends = [filters.SearchFilter]
    search_fields = ['pianta', 'apiario__nome']

    def get_queryset(self):
        user = self.request.user
        apiari_accessibili = get_apiari_accessibili(user)
        # Fioriture proprie/di gruppo + fioriture pubbliche della community
        proprie = (
            Fioritura.objects.filter(apiario__in=apiari_accessibili) |
            Fioritura.objects.filter(apiario__isnull=True, creatore=user)
        )
        pubbliche = Fioritura.objects.filter(pubblica=True)
        return (proprie | pubbliche).distinct()

    @action(detail=False, methods=['get'])
    def attive(self, request):
        """Restituisce solo le fioriture attive (in corso)."""
        oggi = timezone.now().date()
        fioriture = self.get_queryset().filter(
            data_inizio__lte=oggi
        ).filter(
            Q(data_fine__isnull=True) | Q(data_fine__gte=oggi)
        )
        serializer = self.get_serializer(fioriture, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def community(self, request):
        """Fioriture pubbliche di tutta la community, attive."""
        oggi = timezone.now().date()
        fioriture = Fioritura.objects.filter(pubblica=True).filter(
            data_inizio__lte=oggi
        ).filter(
            Q(data_fine__isnull=True) | Q(data_fine__gte=oggi)
        ).order_by('-data_creazione')
        serializer = self.get_serializer(fioriture, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def vicine(self, request):
        """
        Fioriture (proprie + pubbliche) vicine a una coordinata.
        Query params: lat, lng, raggio_km (default 20)
        """
        try:
            lat = float(request.query_params.get('lat', 0))
            lng = float(request.query_params.get('lng', 0))
            raggio_km = float(request.query_params.get('raggio_km', 20))
        except (ValueError, TypeError):
            return Response({'error': 'Parametri lat, lng, raggio_km non validi'}, status=400)

        import math

        def haversine_approx(lat1, lon1, lat2, lon2):
            """Distanza approssimativa in km tra due coordinate."""
            R = 6371
            dlat = math.radians(lat2 - lat1)
            dlon = math.radians(lon2 - lon1)
            a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
            return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))

        # Filtro approssimativo con bounding box (1° lat ≈ 111 km)
        delta_lat = raggio_km / 111.0
        delta_lng = raggio_km / (111.0 * math.cos(math.radians(lat)))

        candidati = self.get_queryset().filter(
            latitudine__gte=lat - delta_lat,
            latitudine__lte=lat + delta_lat,
            longitudine__gte=lng - delta_lng,
            longitudine__lte=lng + delta_lng,
        )

        # Filtro preciso con haversine
        vicine = [f for f in candidati if haversine_approx(lat, lng, float(f.latitudine), float(f.longitudine)) <= raggio_km]
        serializer = self.get_serializer(vicine, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def conferma(self, request, pk=None):
        """Conferma/aggiorna la propria segnalazione su una fioritura."""
        fioritura = self.get_object()
        data = {
            'fioritura': fioritura.id,
            'intensita': request.data.get('intensita'),
            'nota': request.data.get('nota', ''),
        }
        # Aggiorna se già esiste
        existing = FiorituraConferma.objects.filter(fioritura=fioritura, utente=request.user).first()
        if existing:
            serializer = FiorituraConfermaSerializer(existing, data=data, partial=True, context={'request': request})
        else:
            serializer = FiorituraConfermaSerializer(data=data, context={'request': request})

        if serializer.is_valid():
            serializer.save()
            fioritura_serializer = self.get_serializer(fioritura)
            return Response(fioritura_serializer.data)
        return Response(serializer.errors, status=400)

    @action(detail=True, methods=['delete'])
    def rimuovi_conferma(self, request, pk=None):
        """Rimuove la propria conferma da una fioritura."""
        fioritura = self.get_object()
        deleted, _ = FiorituraConferma.objects.filter(fioritura=fioritura, utente=request.user).delete()
        if deleted:
            return Response({'status': 'conferma rimossa'})
        return Response({'status': 'nessuna conferma trovata'}, status=404)


class FiorituraConfermaViewSet(viewsets.ReadOnlyModelViewSet):
    """Conferme fioriture - solo lettura (la scrittura avviene tramite FiorituraViewSet.conferma)"""
    serializer_class = FiorituraConfermaSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return FiorituraConferma.objects.filter(utente=self.request.user)


class TrattamentoSanitarioViewSet(viewsets.ModelViewSet):
    """
    API endpoint per gestire i trattamenti sanitari.
    """
    serializer_class = TrattamentoSanitarioSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    filter_backends = [filters.SearchFilter]
    search_fields = ['apiario__nome', 'tipo_trattamento__nome', 'stato']

    def get_queryset(self):
        """
        Filtra i trattamenti in base agli apiari accessibili all'utente.
        Supporta il parametro opzionale ?apiario=<id> per filtrare per apiario.
        """
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        qs = TrattamentoSanitario.objects.filter(
            apiario__in=apiari_accessibili
        ).select_related(
            'apiario', 'apiario__gruppo', 'tipo_trattamento', 'utente'
        ).prefetch_related('colonie', 'arnie')
        apiario_id = self.request.query_params.get('apiario')
        if apiario_id:
            qs = qs.filter(apiario__id=apiario_id)
        return qs
    
    @action(detail=False, methods=['get'])
    def attivi(self, request):
        """
        Restituisce i trattamenti non cancellati che non sono ancora terminati
        (programmati o in corso in base alle date).
        """
        today = timezone.now().date()
        trattamenti = self.get_queryset().exclude(stato='annullato').filter(
            Q(data_fine__isnull=True) | Q(data_fine__gte=today)
        )
        serializer = self.get_serializer(trattamenti, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def annulla(self, request, pk=None):
        """Annulla il trattamento. Unico cambio stato manuale consentito."""
        trattamento = self.get_object()
        if trattamento.stato == 'annullato':
            return Response(
                {'detail': 'Il trattamento è già annullato.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        trattamento.stato = 'annullato'
        trattamento.save(update_fields=['stato'])
        return Response(self.get_serializer(trattamento).data)

    @action(detail=False, methods=['post'], url_path='create_from_voice')
    def create_from_voice(self, request):
        """
        Crea un nuovo trattamento da un comando vocale.
        Payload: { arnia_id: int, tipo_trattamento: str, data_inizio: str, note: str }
        """
        arnia_id = request.data.get('arnia_id')
        tipo_trattamento_nome = request.data.get('tipo_trattamento')

        if not arnia_id or not tipo_trattamento_nome:
            return Response({'detail': 'Dati mancanti.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            arnia = Arnia.objects.get(pk=arnia_id)
            apiario = arnia.apiario
            if not IsOwnerOrGroupRole().has_object_permission(request, self, apiario):
                raise PermissionDenied()
        except Arnia.DoesNotExist:
            return Response({'detail': 'Arnia non trovata.'}, status=status.HTTP_404_NOT_FOUND)
        except PermissionDenied:
            return Response({'detail': 'Non hai i permessi per questa arnia.'}, status=status.HTTP_403_FORBIDDEN)

        tipo_trattamento, _ = TipoTrattamento.objects.get_or_create(
            nome__iexact=tipo_trattamento_nome,
            defaults={'nome': tipo_trattamento_nome.capitalize()}
        )

        data = {
            'apiario': apiario.id,
            'tipo_trattamento': tipo_trattamento.id,
            'data_inizio': request.data.get('data_inizio', timezone.now().date().isoformat()),
            'note': request.data.get('note', ''),
            'arnie': [arnia.id],
        }

        serializer = self.get_serializer(data=data)
        if serializer.is_valid():
            self.perform_create(serializer)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'])
    def split(self, request, pk=None):
        """
        Rimuove un sottoinsieme di arnie dal trattamento in corso e crea un nuovo
        record 'completato' per quelle arnie con data_fine = data_rimozione.

        Payload: { "arnie": [int, ...], "data_rimozione": "YYYY-MM-DD" }

        Caso d'uso: l'apicoltore mette strisce a N arnie e ne toglie a un sottoinsieme
        prima delle altre. Lo split lascia il trattamento attivo per le arnie residue.

        Se le arnie rimosse coincidono con tutte le arnie del trattamento, il record
        originale viene completato anziché creare uno split.

        Response: { "original": <trattamento>, "split_off": <trattamento|null> }
        """
        from django.db import transaction

        trattamento = self.get_object()

        if trattamento.stato_effettivo not in ('programmato', 'in_corso'):
            return Response(
                {'detail': "Lo split è consentito solo su trattamenti programmati o in corso."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        arnie_ids = request.data.get('arnie')
        data_rimozione_str = request.data.get('data_rimozione')

        if not isinstance(arnie_ids, list) or not arnie_ids:
            return Response(
                {'detail': "Campo 'arnie' richiesto: lista non vuota di id arnia."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            arnie_ids = [int(a) for a in arnie_ids]
        except (TypeError, ValueError):
            return Response({'detail': "'arnie' deve contenere id interi."}, status=status.HTTP_400_BAD_REQUEST)

        if not data_rimozione_str:
            return Response({'detail': "Campo 'data_rimozione' richiesto."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            data_rimozione = datetime.strptime(data_rimozione_str, '%Y-%m-%d').date()
        except ValueError:
            return Response(
                {'detail': "Formato 'data_rimozione' non valido (atteso YYYY-MM-DD)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if data_rimozione < trattamento.data_inizio:
            return Response(
                {'detail': "La data di rimozione non può precedere la data di inizio del trattamento."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        arnie_correnti = set(trattamento.arnie.values_list('id', flat=True))
        if not arnie_correnti:
            return Response(
                {'detail': "Il trattamento non ha una lista esplicita di arnie. Modificalo prima dello split."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        arnie_da_rimuovere = set(arnie_ids)
        non_appartenenti = arnie_da_rimuovere - arnie_correnti
        if non_appartenenti:
            return Response(
                {'detail': f"Arnie non appartenenti al trattamento: {sorted(non_appartenenti)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            # Caso 1: rimuovo TUTTE le arnie → chiudo l'originale con data_fine.
            if arnie_da_rimuovere == arnie_correnti:
                trattamento.data_fine = data_rimozione
                trattamento.save()
                original_data = self.get_serializer(trattamento).data
                return Response({'original': original_data, 'split_off': None}, status=status.HTTP_200_OK)

            # Caso 2: split parziale → crea record figlio con data_fine = data_rimozione.
            # stato_effettivo sarà derivato automaticamente dalle date.
            split_off = TrattamentoSanitario.objects.create(
                apiario=trattamento.apiario,
                tipo_trattamento=trattamento.tipo_trattamento,
                utente=trattamento.utente,
                data_inizio=trattamento.data_inizio,
                data_fine=data_rimozione,
                metodo_applicazione=trattamento.metodo_applicazione,
                note=trattamento.note,
                blocco_covata_attivo=trattamento.blocco_covata_attivo,
                data_inizio_blocco=trattamento.data_inizio_blocco,
                data_fine_blocco=trattamento.data_fine_blocco,
                metodo_blocco=trattamento.metodo_blocco,
                note_blocco=trattamento.note_blocco,
            )
            split_off.arnie.set(arnie_da_rimuovere)
            # Mirror sulle colonie: se le arnie rimosse hanno colonie associate nel trattamento,
            # spostiamo anche quelle sul record figlio.
            colonie_da_spostare = list(
                trattamento.colonie.filter(arnia_id__in=arnie_da_rimuovere)
                .values_list('id', flat=True)
            ) if hasattr(trattamento, 'colonie') else []
            if colonie_da_spostare:
                split_off.colonie.set(colonie_da_spostare)
                trattamento.colonie.remove(*colonie_da_spostare)

            # Rimuovi le arnie dal record originale (resta in_corso/programmato).
            trattamento.arnie.remove(*arnie_da_rimuovere)
            trattamento.save()  # triggera ricalcolo data_fine_sospensione se necessario

        original_data = self.get_serializer(trattamento).data
        split_off_data = self.get_serializer(split_off).data
        return Response(
            {'original': original_data, 'split_off': split_off_data},
            status=status.HTTP_201_CREATED,
        )

class TipoTrattamentoViewSet(viewsets.ModelViewSet):
    """
    API endpoint per gestire i tipi di trattamento.
    """
    queryset = TipoTrattamento.objects.all()
    serializer_class = TipoTrattamentoSerializer
    permission_classes = [permissions.IsAuthenticated]

class MelarioViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire i melari.
    """
    serializer_class = MelarioSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'colonia': SCRITTURA}
    filter_backends = [filters.SearchFilter]
    search_fields = ['colonia__apiario__nome', 'stato']

    def get_queryset(self):
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        qs = Melario.objects.filter(
            colonia__apiario__in=apiari_accessibili
        ).select_related(
            'colonia', 'colonia__arnia', 'colonia__apiario', 'colonia__apiario__gruppo'
        ).distinct()
        # Filtro opzionale ?ids=1,2,3 per re-fetch puntuale di un sottoinsieme
        # (es. client dopo DELETE di una smielatura, per leggere lo stato vero
        # dei melari ripristinati dal signal pre_delete invece di assumerlo).
        ids_param = self.request.query_params.get('ids')
        if ids_param:
            try:
                ids = [int(x) for x in ids_param.split(',') if x.strip()]
            except ValueError:
                ids = []
            if ids:
                qs = qs.filter(pk__in=ids)
        return qs

class SmielaturaViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le smielature.
    """
    serializer_class = SmielaturaSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    # I melari collegati passano a 'smielato': e' una scrittura anche su di loro
    riferimenti = {'apiario': SCRITTURA, 'melari': SCRITTURA}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['apiario__nome', 'tipo_miele']
    ordering_fields = ['data', 'quantita_miele']
    ordering = ['-data']  # Ordinamento predefinito

    def get_queryset(self):
        """
        Filtra le smielature in base agli apiari accessibili all'utente.

        Query param `?attive=true`: nasconde le smielature archiviate o
        esaurite (kg_residui ≤ 0). Default: tutte (per compat e per stats
        annuali in app).
        """
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        qs = Smielatura.objects.filter(
            apiario__in=apiari_accessibili
        ).select_related('apiario', 'apiario__gruppo', 'utente')
        attive = self.request.query_params.get('attive')
        if attive in ('1', 'true', 'True'):
            from django.db.models import F
            qs = qs.filter(archiviata=False).filter(kg_trasferiti__lt=F('quantita_miele'))
        return qs

    @action(detail=True, methods=['post'])
    def archivia(self, request, pk=None):
        """Archivia/sblocca manualmente una smielatura.

        Body opzionale: `{"archiviata": true|false}`. Se omesso toggla.
        """
        s = self.get_object()
        target = request.data.get('archiviata')
        s.archiviata = (not s.archiviata) if target is None else bool(target)
        s.save(update_fields=['archiviata'])
        return Response(SmielaturaSerializer(s, context={'request': request}).data)

    @action(detail=True, methods=['get', 'put'])
    def ripartizione(self, request, pk=None):
        """Kg di miele attribuiti a ciascun melario (e quindi a ciascuna colonia).

        GET: righe con melario, arnia, colonia, kg e se il valore è manuale.
        PUT: `{"righe": [{"melario": 12, "kg_miele": 8.5}, ...]}` fissa a mano
        i kg di alcuni melari; `kg_miele: null` riporta la riga al calcolo
        automatico. I melari non manuali si dividono il resto.
        """
        from .cantina import ripartisci_kg_smielatura
        s = self.get_object()

        if request.method == 'PUT':
            righe = request.data.get('righe')
            if not isinstance(righe, list):
                return Response({'error': 'Campo "righe" mancante.'},
                                status=status.HTTP_400_BAD_REQUEST)
            esistenti = {
                r.melario_id: r
                for r in SmielaturaMelario.objects.filter(smielatura=s)
            }
            valori = {}
            for riga in righe:
                try:
                    melario_id = int(riga.get('melario'))
                except (TypeError, ValueError, AttributeError):
                    return Response({'error': 'Melario non valido.'},
                                    status=status.HTTP_400_BAD_REQUEST)
                if melario_id not in esistenti:
                    return Response(
                        {'error': f'Il melario {melario_id} non fa parte di questa smielatura.'},
                        status=status.HTTP_400_BAD_REQUEST)
                kg = riga.get('kg_miele')
                if kg is None or kg == '':
                    valori[melario_id] = None
                    continue
                try:
                    kg = Decimal(str(kg).replace(',', '.')).quantize(Decimal('0.01'))
                except (InvalidOperation, ValueError):
                    return Response({'error': 'Kg non validi.'},
                                    status=status.HTTP_400_BAD_REQUEST)
                if kg < 0:
                    return Response({'error': 'I kg non possono essere negativi.'},
                                    status=status.HTTP_400_BAD_REQUEST)
                valori[melario_id] = kg

            # Somma dei manuali dopo la modifica: non può superare il raccolto.
            totale_manuale = Decimal('0')
            for melario_id, r in esistenti.items():
                if melario_id in valori:
                    totale_manuale += valori[melario_id] or Decimal('0')
                elif r.kg_manuale and r.kg_miele is not None:
                    totale_manuale += r.kg_miele
            if totale_manuale > Decimal(s.quantita_miele) + Decimal('0.01'):
                return Response(
                    {'error': f'I kg inseriti ({totale_manuale}) superano il raccolto '
                              f'della smielatura ({s.quantita_miele} kg).'},
                    status=status.HTTP_400_BAD_REQUEST)

            with transaction.atomic():
                for melario_id, kg in valori.items():
                    SmielaturaMelario.objects.filter(pk=esistenti[melario_id].pk).update(
                        kg_miele=kg, kg_manuale=kg is not None)
                ripartisci_kg_smielatura(s)

        righe = SmielaturaMelario.objects.filter(smielatura=s).select_related(
            'melario', 'colonia', 'colonia__arnia', 'colonia__nucleo',
            'melario__colonia', 'melario__colonia__arnia', 'melario__colonia__nucleo',
        ).order_by('id')
        out = []
        for r in righe:
            colonia = r.colonia or r.melario.colonia
            out.append({
                'melario': r.melario_id,
                'melario_numero': r.melario.numero_progressivo or r.melario_id,
                'numero_telaini': r.melario.numero_telaini,
                'tipo_melario': r.melario.tipo_melario,
                'colonia': colonia.id if colonia else None,
                'arnia_numero': colonia.arnia.numero if colonia and colonia.arnia_id else None,
                'colonia_display': colonia.contenitore_display() if colonia else None,
                'kg_miele': float(r.kg_miele) if r.kg_miele is not None else None,
                'kg_manuale': r.kg_manuale,
            })
        return Response({
            'smielatura': s.id,
            'quantita_miele': float(s.quantita_miele),
            'righe': out,
        })

# Modifica il GruppoViewSet esistente aggiungendo le nuove azioni
class GruppoViewSet(viewsets.ModelViewSet):
    """
    API endpoint per gestire i gruppi.
    """
    serializer_class = GruppoSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [filters.SearchFilter]
    search_fields = ['nome', 'descrizione']

    def get_queryset(self):
        """
        Restituisce i gruppi di cui l'utente è membro.
        """
        user = self.request.user
        return Gruppo.objects.filter(membri=user).order_by('id')

    def perform_create(self, serializer):
        """
        FIX #2 - Auto-aggiunge il creatore come membro admin del gruppo.
        Allinea il comportamento API con le web views (views.py gestione_gruppi).
        """
        gruppo = serializer.save(creatore=self.request.user)
        MembroGruppo.objects.create(
            utente=self.request.user,
            gruppo=gruppo,
            ruolo='admin'
        )

    def destroy(self, request, *args, **kwargs):
        """
        FIX #8 - Solo il creatore del gruppo può eliminarlo via API.
        Allinea il comportamento API con il Flutter UI (che mostra il
        bottone delete solo al creatore) e le web views.
        """
        gruppo = self.get_object()
        if gruppo.creatore != request.user:
            return Response(
                {"detail": "Solo il creatore del gruppo può eliminarlo."},
                status=status.HTTP_403_FORBIDDEN
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=['patch'], url_path='immagine',
            parser_classes=[MultiPartParser, FormParser])
    def immagine(self, request, pk=None):
        """
        PATCH /api/v1/gruppi/{id}/immagine/ — aggiorna l'immagine del gruppo.
        Solo admin o editor del gruppo possono modificarla.
        """
        gruppo = self.get_object()
        try:
            membro = MembroGruppo.objects.get(utente=request.user, gruppo=gruppo)
            if membro.ruolo not in ('admin', 'editor'):
                return Response(
                    {"detail": "Solo admin e editor possono modificare l'immagine del gruppo."},
                    status=status.HTTP_403_FORBIDDEN
                )
        except MembroGruppo.DoesNotExist:
            return Response(
                {"detail": "Non sei membro di questo gruppo."},
                status=status.HTTP_403_FORBIDDEN
            )
        if 'immagine' not in request.FILES:
            return Response(
                {"detail": "Nessun file immagine fornito."},
                status=status.HTTP_400_BAD_REQUEST
            )
        try:
            immagine_profilo = gruppo.immagine_profilo
        except Exception:
            from .models import ImmagineProfilo
            immagine_profilo = ImmagineProfilo.objects.create(gruppo=gruppo)
        immagine_profilo.immagine = request.FILES['immagine']
        immagine_profilo.save()
        serializer = GruppoSerializer(gruppo, context={'request': request})
        return Response(serializer.data)

    @action(detail=True, methods=['get'])
    def membri(self, request, pk=None):
        """
        Restituisce i membri di un gruppo.
        FIX #6 - Verifica che l'utente sia membro del gruppo.
        """
        gruppo = self.get_object()
        # Il queryset già filtra per membri, ma verifica esplicitamente
        if not MembroGruppo.objects.filter(utente=request.user, gruppo=gruppo).exists():
            return Response(
                {"detail": "Non sei membro di questo gruppo."},
                status=status.HTTP_403_FORBIDDEN
            )
        membri = MembroGruppo.objects.filter(gruppo=gruppo)
        serializer = MembroGruppoSerializer(membri, many=True, context={'request': request})
        return Response(serializer.data)

    @action(detail=True, methods=['get'])
    def inviti(self, request, pk=None):
        """
        Restituisce gli inviti attivi per un gruppo.
        """
        gruppo = self.get_object()
        
        # Verifica che l'utente sia admin del gruppo
        try:
            membro = MembroGruppo.objects.get(utente=request.user, gruppo=gruppo)
            if membro.ruolo != 'admin':
                return Response(
                    {"detail": "Solo gli amministratori possono vedere gli inviti."},
                    status=status.HTTP_403_FORBIDDEN
                )
        except MembroGruppo.DoesNotExist:
            return Response(
                {"detail": "Non sei membro di questo gruppo."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        inviti = InvitoGruppo.objects.filter(
            gruppo=gruppo,
            stato='inviato',
            data_scadenza__gte=timezone.now()
        )
        
        serializer = InvitoGruppoSerializer(inviti, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['post'])
    def invita(self, request, pk=None):
        """
        Crea un nuovo invito per il gruppo.
        """
        gruppo = self.get_object()
        
        # Verifica che l'utente sia admin del gruppo
        try:
            membro = MembroGruppo.objects.get(utente=request.user, gruppo=gruppo)
            if membro.ruolo != 'admin':
                return Response(
                    {"detail": "Solo gli amministratori possono inviare inviti."},
                    status=status.HTTP_403_FORBIDDEN
                )
        except MembroGruppo.DoesNotExist:
            return Response(
                {"detail": "Non sei membro di questo gruppo."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Validazione dati
        email = request.data.get('email')
        ruolo_proposto = request.data.get('ruolo_proposto', 'viewer')
        
        if not email:
            return Response(
                {"detail": "Email non specificata."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Verifica che non esista già un invito attivo
        invito_esistente = InvitoGruppo.objects.filter(
            email=email,
            gruppo=gruppo,
            stato='inviato',
            data_scadenza__gte=timezone.now()
        ).exists()
        
        if invito_esistente:
            return Response(
                {"detail": "Esiste già un invito attivo per questa email."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Crea il nuovo invito
        invito = InvitoGruppo(
            gruppo=gruppo,
            email=email,
            ruolo_proposto=ruolo_proposto,
            invitato_da=request.user,
            token=uuid.uuid4(),
            data_scadenza=timezone.now() + timedelta(days=7)
        )
        invito.save()
        
        # FIX #12 - Invia email di invito con logging errori
        try:
            invia_email_invito(invito)
        except Exception as e:
            # Non fallire se l'email non può essere inviata, ma logga l'errore
            logger.error(f"Errore invio email invito a {email} per gruppo {gruppo.nome}: {e}")
        
        serializer = InvitoGruppoSerializer(invito)
        return Response(serializer.data, status=status.HTTP_201_CREATED)
    
    @action(detail=True, methods=['delete'], url_path='inviti/(?P<invito_id>[^/.]+)')
    def annulla_invito(self, request, pk=None, invito_id=None):
        """
        Annulla un invito esistente.
        """
        gruppo = self.get_object()
        
        # Verifica che l'utente sia admin del gruppo
        try:
            membro = MembroGruppo.objects.get(utente=request.user, gruppo=gruppo)
            if membro.ruolo != 'admin':
                return Response(
                    {"detail": "Solo gli amministratori possono annullare gli inviti."},
                    status=status.HTTP_403_FORBIDDEN
                )
        except MembroGruppo.DoesNotExist:
            return Response(
                {"detail": "Non sei membro di questo gruppo."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Ottieni l'invito specifico
        try:
            invito = InvitoGruppo.objects.get(pk=invito_id, gruppo=gruppo)
        except InvitoGruppo.DoesNotExist:
            return Response(
                {"detail": "Invito non trovato."},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Aggiorna lo stato dell'invito
        invito.stato = 'scaduto'
        invito.save()
        
        return Response(status=status.HTTP_204_NO_CONTENT)
    
    @action(detail=True, methods=['put', 'delete'], url_path='membri/(?P<membro_id>[^/.]+)')
    def gestisci_membro(self, request, pk=None, membro_id=None):
        """
        Gestione di un membro del gruppo (modifica ruolo o rimozione).
        """
        gruppo = self.get_object()
        
        # Verifica che l'utente sia admin del gruppo o stia gestendo se stesso
        try:
            membro_richiedente = MembroGruppo.objects.get(utente=request.user, gruppo=gruppo)
            is_admin = membro_richiedente.ruolo == 'admin'
        except MembroGruppo.DoesNotExist:
            return Response(
                {"detail": "Non sei membro di questo gruppo."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Ottieni il membro specifico
        try:
            membro = MembroGruppo.objects.get(pk=membro_id, gruppo=gruppo)
        except MembroGruppo.DoesNotExist:
            return Response(
                {"detail": "Membro non trovato."},
                status=status.HTTP_404_NOT_FOUND
            )
        
        is_self_operation = membro.utente == request.user
        
        # Non permettere la modifica del ruolo del creatore del gruppo
        if membro.utente == gruppo.creatore and membro.ruolo == 'admin' and not is_self_operation:
            return Response(
                {"detail": "Non puoi modificare il ruolo del creatore del gruppo."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Gestione PUT (aggiornamento ruolo)
        if request.method == 'PUT':
            # FIX #1 - Solo gli admin possono modificare i ruoli.
            # Le self-operation sono permesse solo per auto-demotarsi (non auto-promuoversi).
            if not is_admin and not is_self_operation:
                return Response(
                    {"detail": "Solo gli amministratori possono modificare i ruoli altrui."},
                    status=status.HTTP_403_FORBIDDEN
                )

            ruolo = request.data.get('ruolo')
            if not ruolo:
                return Response(
                    {"detail": "Ruolo non specificato."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Valida che il ruolo sia tra quelli consentiti
            ruoli_validi = [r[0] for r in MembroGruppo.RUOLO_CHOICES]
            if ruolo not in ruoli_validi:
                return Response(
                    {"detail": f"Ruolo non valido. Ruoli consentiti: {', '.join(ruoli_validi)}"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # FIX #1 - Prevenzione privilege escalation:
            # Un non-admin non può auto-promuoversi
            if is_self_operation and not is_admin:
                ruoli_ordine = {'viewer': 0, 'editor': 1, 'admin': 2}
                ruolo_attuale = ruoli_ordine.get(membro.ruolo, 0)
                ruolo_nuovo = ruoli_ordine.get(ruolo, 0)
                if ruolo_nuovo > ruolo_attuale:
                    return Response(
                        {"detail": "Non puoi auto-promuoverti a un ruolo superiore."},
                        status=status.HTTP_403_FORBIDDEN
                    )

            # Aggiorna il ruolo del membro
            membro.ruolo = ruolo
            membro.save()

            serializer = MembroGruppoSerializer(membro, context={'request': request})
            return Response(serializer.data)
        
        # Gestione DELETE (rimozione membro)
        elif request.method == 'DELETE':
            if not (is_admin or is_self_operation):
                return Response(
                    {"detail": "Solo gli amministratori possono rimuovere membri dal gruppo."},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Se è l'ultimo amministratore e si sta rimuovendo
            if is_self_operation and membro.ruolo == 'admin':
                admin_count = MembroGruppo.objects.filter(gruppo=gruppo, ruolo='admin').count()
                if admin_count <= 1:
                    # Trova un altro membro da promuovere ad admin
                    altro_membro = MembroGruppo.objects.filter(gruppo=gruppo).exclude(utente=request.user).first()
                    if altro_membro:
                        altro_membro.ruolo = 'admin'
                        altro_membro.save()
                    else:
                        # Se non ci sono altri membri, elimina il gruppo
                        gruppo.delete()
                        return Response(
                            {"detail": "Gruppo eliminato perché non ha più membri."},
                            status=status.HTTP_204_NO_CONTENT
                        )
            
            # Rimuovi il membro
            membro.delete()
            
            return Response(status=status.HTTP_204_NO_CONTENT)
    
    @action(detail=True, methods=['get'])
    def apiari(self, request, pk=None):
        """
        Restituisce gli apiari condivisi con il gruppo.
        """
        gruppo = self.get_object()
        
        # Verifica che l'utente sia membro del gruppo
        try:
            MembroGruppo.objects.get(utente=request.user, gruppo=gruppo)
        except MembroGruppo.DoesNotExist:
            return Response(
                {"detail": "Non sei membro di questo gruppo."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Ottieni gli apiari condivisi con il gruppo
        apiari = Apiario.objects.filter(
            gruppo=gruppo,
            condiviso_con_gruppo=True
        )
        
        serializer = ApiarioSerializer(apiari, many=True)
        return Response(serializer.data)

class PagamentoViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire i pagamenti.
    """
    serializer_class = PagamentoSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'gruppo': GRUPPO}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['descrizione', 'utente__username']
    ordering_fields = ['data', 'importo']
    ordering = ['-data']  # Ordinamento predefinito per data decrescente

    def get_queryset(self):
        """
        Filtra i pagamenti in base all'utente autenticato e ai gruppi.
        """
        user = self.request.user
        pagamenti_propri = Pagamento.objects.filter(utente=user)
        gruppi_utente = get_gruppi_utente(user)
        pagamenti_gruppo = Pagamento.objects.filter(
            gruppo__in=gruppi_utente
        ).exclude(utente=user)
        return (pagamenti_propri | pagamenti_gruppo).distinct()
    
    # Prefissi delle descrizioni generate automaticamente dal signal
    # `spesa_attrezzatura_post_save_pagamento`. Servono a riconoscere (e
    # scartare) i pagamenti che i client fino alla build 19 creavano a mano
    # subito dopo aver registrato la spesa attrezzatura.
    _PREFISSI_PAGAMENTO_AUTO = (
        'Acquisto attrezzatura:',
        'Manutenzione attrezzatura:',
        'Spesa attrezzatura (',
    )

    def perform_create(self, serializer):
        """Usa utente specificato nel payload (per pagamenti a nome di altri membri),
        con fallback all'utente autenticato se non indicato.

        Se il payload è il pagamento-gemello di una spesa attrezzatura già
        registrata (client vecchi), non creiamo nulla: restituiamo il pagamento
        esistente, quello collegato alla spesa.
        """
        self.verifica_riferimenti(serializer)
        data = serializer.validated_data
        utente = data.get('utente', self.request.user)

        descrizione = data.get('descrizione') or ''
        if descrizione.startswith(self._PREFISSI_PAGAMENTO_AUTO):
            candidati = Pagamento.objects.filter(
                spesa_attrezzatura__isnull=False,
                importo=data.get('importo'),
                data=data.get('data'),
            )
            # Il pagante indicato dal client vecchio può essere `pagato_da`
            # della spesa e non l'utente che l'ha registrata: accettiamo il
            # match su entrambi i ruoli.
            gemello = candidati.filter(
                Q(utente=utente)
                | Q(spesa_attrezzatura__utente=utente)
                | Q(spesa_attrezzatura__pagato_da=utente)
            ).first()

            gruppo = data.get('gruppo')
            if gemello is None and gruppo is not None:
                # Spesa di gruppo pagata da un altro membro: i client fino alla
                # build 19 scrivevano il pagante solo qui e mai sulla spesa,
                # quindi il match sui ruoli sopra fallisce. Riconosciamo il
                # gemello dal gruppo e recuperiamo il pagante sulla spesa: il
                # signal riallinea il pagamento già collegato.
                gemello = candidati.filter(spesa_attrezzatura__gruppo=gruppo).first()
                if gemello is not None:
                    spesa = gemello.spesa_attrezzatura
                    if not spesa.pagato_da_id and spesa.utente_id != utente.id:
                        spesa.pagato_da = utente
                        spesa.save(update_fields=['pagato_da'])
                        gemello.refresh_from_db()

            if gemello is not None:
                serializer.instance = gemello
                return

        serializer.save(utente=utente)

class QuotaUtenteViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le quote utente.
    """
    serializer_class = QuotaUtenteSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    # In creazione il gruppo lo controlla perform_create (stesso criterio)
    riferimenti = {'gruppo': GRUPPO_ADMIN}
    
    def get_queryset(self):
        """
        Filtra le quote in base all'utente autenticato e ai gruppi.
        """
        user = self.request.user
        
        # Quote dell'utente
        quote_proprie = QuotaUtente.objects.filter(utente=user)
        
        # Quote dei gruppi di cui l'utente è admin
        gruppi_admin = Gruppo.objects.filter(
            membri=user,
            membrogruppo__ruolo='admin'
        )
        quote_gruppo = QuotaUtente.objects.filter(
            gruppo__in=gruppi_admin
        )
        
        return (quote_proprie | quote_gruppo).distinct().order_by('id')
    
    def perform_create(self, serializer):
        """Validazione aggiuntiva prima del salvataggio"""
        # Verifica che la percentuale sia valida (0-100)
        percentuale = serializer.validated_data.get('percentuale', 0)
        if percentuale < 0 or percentuale > 100:
            raise ValidationError({"percentuale": "La percentuale deve essere compresa tra 0 e 100"})
        
        # Se c'è un gruppo, verifica che l'utente sia admin
        gruppo = serializer.validated_data.get('gruppo')
        if gruppo:
            is_admin = MembroGruppo.objects.filter(
                utente=self.request.user,
                gruppo=gruppo,
                ruolo='admin'
            ).exists()
            
            if not is_admin:
                raise ValidationError({"gruppo": "Puoi gestire le quote solo per i gruppi di cui sei amministratore"})
        
        serializer.save()


class AttrezzaturaViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le attrezzature.
    """
    serializer_class = AttrezzaturaSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'gruppo': GRUPPO, 'apiario': SCRITTURA}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['nome', 'descrizione', 'marca', 'modello']
    ordering_fields = ['nome', 'data_acquisto', 'prezzo_acquisto', 'stato']
    ordering = ['nome']

    def get_queryset(self):
        user = self.request.user
        proprie = Attrezzatura.objects.filter(proprietario=user)
        gruppi_utente = get_gruppi_utente(user)
        condivise = Attrezzatura.objects.filter(
            condiviso_con_gruppo=True,
            gruppo__in=gruppi_utente
        ).exclude(proprietario=user)
        return (proprie | condivise).distinct()

    def perform_create(self, serializer):
        from django.contrib.auth.models import User as DjangoUser
        self.verifica_riferimenti(serializer)
        attrezzatura = serializer.save(proprietario=self.request.user)
        if attrezzatura.prezzo_acquisto and attrezzatura.prezzo_acquisto > 0:
            pagato_da = None
            pagato_da_id = self.request.data.get('pagato_da')
            if pagato_da_id:
                try:
                    pagato_da = DjangoUser.objects.get(pk=pagato_da_id)
                except DjangoUser.DoesNotExist:
                    pass
            SpesaAttrezzatura.objects.create(
                attrezzatura=attrezzatura,
                gruppo=attrezzatura.gruppo if attrezzatura.condiviso_con_gruppo else None,
                tipo='acquisto',
                descrizione=f"Acquisto: {attrezzatura.nome}",
                importo=attrezzatura.prezzo_acquisto,
                data=attrezzatura.data_acquisto or timezone.now().date(),
                fornitore=attrezzatura.fornitore,
                utente=self.request.user,
                pagato_da=pagato_da,
            )


class SpesaAttrezzaturaViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le spese attrezzatura.
    """
    serializer_class = SpesaAttrezzaturaSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'attrezzatura': ATTREZZATURA, 'gruppo': GRUPPO}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['descrizione', 'tipo']
    ordering_fields = ['data', 'importo']
    ordering = ['-data']

    def get_queryset(self):
        user = self.request.user
        proprie = SpesaAttrezzatura.objects.filter(utente=user)
        gruppi_utente = get_gruppi_utente(user)
        di_gruppo = SpesaAttrezzatura.objects.filter(
            gruppo__in=gruppi_utente
        ).exclude(utente=user)
        return (proprie | di_gruppo).distinct()

    def perform_create(self, serializer):
        """Registra la spesa, scartando i doppioni dei client vecchi.

        Fino alla build 19 l'app creava la spesa d'acquisto subito dopo
        l'attrezzatura, ma `AttrezzaturaViewSet.perform_create` l'ha già
        registrata: il risultato erano due spese identiche e l'importo contato
        due volte nel bilancio. Se nei 5 minuti precedenti esiste già una spesa
        d'acquisto identica per la stessa attrezzatura, restituiamo quella.
        """
        self.verifica_riferimenti(serializer)
        data = serializer.validated_data
        attrezzatura = data.get('attrezzatura')
        if attrezzatura is not None and data.get('tipo') == 'acquisto':
            gemella = SpesaAttrezzatura.objects.filter(
                utente=self.request.user,
                attrezzatura=attrezzatura,
                tipo='acquisto',
                importo=data.get('importo'),
                data=data.get('data'),
                data_creazione__gte=timezone.now() - timedelta(minutes=5),
            ).first()
            if gemella is not None:
                serializer.instance = gemella
                return

        serializer.save(utente=self.request.user)


class ManutenzioneAttrezzaturaViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le manutenzioni attrezzatura.
    """
    serializer_class = ManutenzioneAttrezzaturaSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'attrezzatura': ATTREZZATURA}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['descrizione', 'tipo', 'eseguito_da']
    ordering_fields = ['data_programmata', 'data_esecuzione', 'costo']
    ordering = ['-data_programmata']

    def get_queryset(self):
        user = self.request.user
        proprie = ManutenzioneAttrezzatura.objects.filter(
            attrezzatura__proprietario=user
        )
        gruppi_utente = get_gruppi_utente(user)
        condivise = ManutenzioneAttrezzatura.objects.filter(
            attrezzatura__condiviso_con_gruppo=True,
            attrezzatura__gruppo__in=gruppi_utente
        ).exclude(attrezzatura__proprietario=user)
        return (proprie | condivise).distinct()

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        serializer.save(utente=self.request.user)


class InvasettamentoViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire gli invasettamenti.
    """
    serializer_class = InvasettamentoSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    # I kg vengono scalati dalla smielatura o dal contenitore di origine
    riferimenti = {'smielatura': SCRITTURA, 'contenitore': PROPRIO}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['tipo_miele', 'lotto']
    ordering_fields = ['data', 'numero_vasetti']
    ordering = ['-data']

    def get_queryset(self):
        from django.db.models import Q, F
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        # `utente=...`: un lotto che ha perso sia la smielatura sia il
        # contenitore (eliminati, FK a NULL) resta del suo proprietario.
        qs = Invasettamento.objects.filter(
            Q(utente=self.request.user) |
            Q(smielatura__apiario__in=apiari_accessibili) |
            Q(contenitore__utente=self.request.user)
        ).select_related(
            'smielatura', 'smielatura__apiario', 'smielatura__apiario__gruppo',
            'contenitore', 'utente'
        ).distinct()
        # Query param `?disponibili=true`: solo lotti con vasetti residui.
        if self.request.query_params.get('disponibili') in ('1', 'true', 'True'):
            qs = qs.filter(numero_vasetti__gt=F('numero_vasetti_venduti'))
        return qs

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        serializer.save(utente=self.request.user)

    def perform_destroy(self, instance):
        """Eliminando un lotto il miele non ancora venduto torna da dove veniva."""
        from .cantina import kg_vasetti, sposta_kg_trasferiti, stato_contenitore
        with transaction.atomic():
            kg = kg_vasetti(instance.formato_vasetto, instance.vasetti_disponibili)
            if kg > 0 and instance.contenitore_id:
                c = ContenitoreStoccaggio.objects.select_for_update().get(
                    pk=instance.contenitore_id)
                c.kg_attuali = Decimal(c.kg_attuali) + kg
                c.stato = stato_contenitore(c.kg_attuali, c.capacita_kg)
                c.save(update_fields=['kg_attuali', 'stato'])
            elif kg > 0 and instance.smielatura_id and instance.kg_scalati_smielatura > 0:
                sposta_kg_trasferiti(
                    instance.smielatura_id, -min(kg, instance.kg_scalati_smielatura))
            instance.delete()

    @action(detail=False, methods=['post'])
    def vendi(self, request):
        """Marca come venduti N vasetti di un dato (tipo_miele, formato).

        LEGACY: usato dalle versioni dell'app che creavano la vendita e poi
        scaricavano i vasetti con una chiamata separata. Le versioni nuove
        inviano le righe dentro la vendita (vedi VenditaSerializer), che
        scarica i lotti nella stessa transazione e sa ripristinarli.

        Body: `{"tipo_miele": "...", "formato_vasetto": 500, "quantita": 12}`.
        Distribuzione FIFO sui lotti dell'utente con vasetti disponibili.
        Restituisce la lista dei lotti aggiornati.
        """
        tipo = request.data.get('tipo_miele')
        formato = request.data.get('formato_vasetto')
        qta = int(request.data.get('quantita', 0))
        if not tipo or not formato or qta <= 0:
            return Response(
                {'error': 'tipo_miele, formato_vasetto e quantita > 0 sono richiesti.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from django.db.models import F
        lotti = list(self.get_queryset().filter(
            tipo_miele=tipo, formato_vasetto=int(formato),
            numero_vasetti__gt=F('numero_vasetti_venduti'),
        ).order_by('data', 'id'))  # FIFO

        disponibili_tot = sum(l.vasetti_disponibili for l in lotti)
        if qta > disponibili_tot:
            return Response(
                {'error': f'Disponibili: {disponibili_tot}, richiesti: {qta}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        rimanenti = qta
        aggiornati = []
        for lotto in lotti:
            if rimanenti <= 0:
                break
            disp = lotto.vasetti_disponibili
            preso = min(disp, rimanenti)
            lotto.numero_vasetti_venduti += preso
            if lotto.numero_vasetti_venduti >= lotto.numero_vasetti:
                lotto.stato = 'venduto'
            lotto.save(update_fields=['numero_vasetti_venduti', 'stato'])
            rimanenti -= preso
            aggiornati.append(lotto)

        ser = InvasettamentoSerializer(aggiornati, many=True, context={'request': request})
        return Response({'venduti': qta, 'lotti': ser.data})


class PreferenzaMaturazionViewSet(viewsets.ModelViewSet):
    """Preferenze giorni maturazione per tipo miele, per utente."""
    serializer_class = PreferenzaMaturazionSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return PreferenzaMaturazione.objects.filter(utente=self.request.user)

    @action(detail=False, methods=['get'])
    def defaults(self, request):
        """Restituisce i valori di default per tipo miele."""
        return Response(GIORNI_MATURAZIONE_DEFAULTS)

    @action(detail=False, methods=['get'])
    def for_tipo(self, request):
        """Ritorna i giorni per un tipo specifico (preferenza utente o default)."""
        tipo = request.query_params.get('tipo_miele', '')
        try:
            pref = PreferenzaMaturazione.objects.get(utente=request.user, tipo_miele__iexact=tipo)
            return Response({'tipo_miele': tipo, 'giorni': pref.giorni_maturazione, 'custom': True})
        except PreferenzaMaturazione.DoesNotExist:
            giorni = GIORNI_MATURAZIONE_DEFAULTS.get(tipo.lower(), 21)
            return Response({'tipo_miele': tipo, 'giorni': giorni, 'custom': False})


class MatutatoreViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """Maturatori del miele."""
    serializer_class = MatutatoreSerializer
    permission_classes = [permissions.IsAuthenticated]
    # I kg del maturatore vengono scalati dalla smielatura di origine
    riferimenti = {'smielatura': SCRITTURA}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['nome', 'tipo_miele']
    ordering_fields = ['data_inizio', 'kg_attuali']
    ordering = ['-data_inizio']

    def get_queryset(self):
        return Maturatore.objects.filter(utente=self.request.user)

    @action(detail=True, methods=['post'])
    def trasferisci(self, request, pk=None):
        """Trasferisci miele dal maturatore a N contenitori di stoccaggio."""
        self.get_object()  # permessi / 404
        contenitori_data = request.data.get('contenitori', [])
        if not contenitori_data:
            return Response({'error': 'Nessun contenitore specificato.'}, status=status.HTTP_400_BAD_REQUEST)

        # Decimal e non float: i kg si sommano e si sottraggono più volte e
        # gli errori di arrotondamento lasciavano maturatori con 0.0000001 kg
        # mai "svuotati".
        cent = Decimal('0.01')
        righe = []
        try:
            for c in contenitori_data:
                kg = Decimal(str(c.get('kg_attuali', c.get('capacita_kg', 0)))).quantize(cent)
                cap = Decimal(str(c.get('capacita_kg', kg))).quantize(cent)
                righe.append((c, kg, cap))
        except (InvalidOperation, ValueError, TypeError):
            return Response({'error': 'Quantità non valida.'}, status=status.HTTP_400_BAD_REQUEST)
        if any(kg <= 0 for _, kg, _ in righe):
            return Response({'error': 'Ogni contenitore deve avere una quantità maggiore di zero.'},
                            status=status.HTTP_400_BAD_REQUEST)
        kg_totale = sum((kg for _, kg, _ in righe), Decimal('0'))

        from datetime import date
        from .cantina import TOLLERANZA_KG
        # Transazione unica con lock sul maturatore: o nascono tutti i
        # contenitori e il maturatore cala, o non succede niente.
        with transaction.atomic():
            maturatore = Maturatore.objects.select_for_update().get(pk=pk)
            if kg_totale > Decimal(maturatore.kg_attuali) + TOLLERANZA_KG:
                return Response(
                    {'error': f'Quantità ({kg_totale}kg) supera il disponibile ({maturatore.kg_attuali}kg).'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            creati = []
            for c, kg, cap in righe:
                cap = max(cap, kg)
                contenitore = ContenitoreStoccaggio.objects.create(
                    utente=request.user,
                    nome=c.get('nome', ''),
                    tipo=c.get('tipo', 'secchio'),
                    capacita_kg=cap,
                    kg_attuali=kg,
                    tipo_miele=maturatore.tipo_miele,
                    maturatore=maturatore,
                    data_riempimento=date.today(),
                    stato='pieno' if kg >= cap else 'parziale',
                )
                creati.append(contenitore.id)

            maturatore.kg_attuali = max(Decimal('0'), Decimal(maturatore.kg_attuali) - kg_totale)
            if maturatore.kg_attuali == 0:
                maturatore.stato = 'svuotato'
            maturatore.save()

        return Response({
            'contenitori_creati': len(creati),
            'kg_trasferiti': float(kg_totale),
            'maturatore_kg_rimanenti': float(maturatore.kg_attuali),
        })


class ContenitoreStoccaggioViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """Contenitori di stoccaggio miele (secchi, bidoni, fusti)."""
    serializer_class = ContenitoreStoccaggioSerializer
    permission_classes = [permissions.IsAuthenticated]
    riferimenti = {'maturatore': PROPRIO}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['nome', 'tipo_miele', 'tipo']
    ordering_fields = ['data_riempimento', 'kg_attuali']
    ordering = ['-data_riempimento']

    def get_queryset(self):
        return ContenitoreStoccaggio.objects.filter(utente=self.request.user)

    @action(detail=True, methods=['post'])
    def invasetta(self, request, pk=None):
        """Crea un invasettamento da questo contenitore, scalando i kg."""
        self.get_object()  # permessi / 404
        try:
            formato = int(request.data.get('formato_vasetto', 500))
            numero = int(request.data.get('numero_vasetti', 0))
        except (TypeError, ValueError):
            return Response({'error': 'Formato o numero vasetti non validi.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if numero <= 0 or formato <= 0:
            return Response({'error': 'Numero vasetti non valido.'}, status=status.HTTP_400_BAD_REQUEST)

        from datetime import date
        from .cantina import kg_vasetti, stato_contenitore, TOLLERANZA_KG
        kg_usati = kg_vasetti(formato, numero)
        with transaction.atomic():
            contenitore = ContenitoreStoccaggio.objects.select_for_update().get(pk=pk)
            if kg_usati > Decimal(contenitore.kg_attuali) + TOLLERANZA_KG:
                return Response(
                    {'error': f'Quantità ({kg_usati}kg) supera il disponibile ({contenitore.kg_attuali}kg).'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            invasettamento = Invasettamento.objects.create(
                utente=request.user,
                data=request.data.get('data') or date.today(),
                smielatura=None,
                contenitore=contenitore,
                tipo_miele=contenitore.tipo_miele,
                formato_vasetto=formato,
                numero_vasetti=numero,
                lotto=request.data.get('lotto') or '',
                note=request.data.get('note', ''),
            )
            contenitore.kg_attuali = max(Decimal('0'), Decimal(contenitore.kg_attuali) - kg_usati)
            contenitore.stato = stato_contenitore(contenitore.kg_attuali, contenitore.capacita_kg)
            contenitore.save()

        return Response(InvasettamentoSerializer(invasettamento, context={'request': request}).data, status=status.HTTP_201_CREATED)


class ClienteViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire i clienti.
    Restituisce i clienti propri + quelli condivisi con i gruppi dell'utente.
    """
    serializer_class = ClienteSerializer
    permission_classes = [permissions.IsAuthenticated]
    riferimenti = {'gruppo': GRUPPO}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['nome', 'email', 'telefono']
    ordering_fields = ['nome']
    ordering = ['nome']

    def get_queryset(self):
        user = self.request.user
        gruppi = get_gruppi_utente(user)
        propri = Cliente.objects.filter(utente=user)
        condivisi = Cliente.objects.filter(gruppo__in=gruppi).exclude(utente=user)
        return (propri | condivisi).distinct().select_related('utente', 'gruppo')

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        serializer.save(utente=self.request.user)


class VenditaViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le vendite.
    Restituisce le vendite proprie + quelle condivise con i gruppi dell'utente.
    """
    serializer_class = VenditaSerializer
    permission_classes = [permissions.IsAuthenticated]
    riferimenti = {'gruppo': GRUPPO, 'cliente': CLIENTE}
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['cliente__nome', 'acquirente_nome', 'canale', 'note']
    ordering_fields = ['data']
    ordering = ['-data']

    def get_queryset(self):
        user = self.request.user
        gruppi = get_gruppi_utente(user)
        proprie = Vendita.objects.filter(utente=user)
        condivise = Vendita.objects.filter(gruppo__in=gruppi).exclude(utente=user)
        return (proprie | condivise).distinct().select_related('utente', 'gruppo', 'cliente')

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        serializer.save(utente=self.request.user)

    @action(detail=True, methods=['post'])
    def aggiungi_dettaglio(self, request, pk=None):
        """Aggiunge un dettaglio alla vendita."""
        vendita = self.get_object()
        serializer = DettaglioVenditaSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(vendita=vendita)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['delete'], url_path='dettaglio/(?P<dettaglio_id>[^/.]+)')
    def rimuovi_dettaglio(self, request, pk=None, dettaglio_id=None):
        """Rimuove un dettaglio dalla vendita."""
        vendita = self.get_object()
        try:
            dettaglio = DettaglioVendita.objects.get(pk=dettaglio_id, vendita=vendita)
            dettaglio.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except DettaglioVendita.DoesNotExist:
            return Response(
                {"detail": "Dettaglio non trovato."},
                status=status.HTTP_404_NOT_FOUND
            )


class AnalisiTelainoViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    API endpoint per gestire le analisi dei telaini.
    """
    serializer_class = AnalisiTelainoSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'arnia': SCRITTURA, 'colonia': SCRITTURA}
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['data', 'data_registrazione']
    ordering = ['-data', '-data_registrazione']

    def get_queryset(self):
        """
        Filtra le analisi in base alle arnie accessibili all'utente.
        Supporta filtro per arnia con ?arnia=<id>.
        """
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        arnie_accessibili = Arnia.objects.filter(apiario__in=apiari_accessibili)
        queryset = AnalisiTelaino.objects.filter(arnia__in=arnie_accessibili)

        arnia_id = self.request.query_params.get('arnia')
        if arnia_id:
            queryset = queryset.filter(arnia_id=arnia_id)

        return queryset

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        serializer.save(utente=self.request.user)


from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError, AuthenticationFailed as JWTAuthFailed
from rest_framework.exceptions import APIException
from django.contrib.auth import get_user_model
from django.db import IntegrityError

class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    """
    Custom token serializer che aggiunge informazioni dell'utente.
    Supporta login sia con username che con email.
    Restituisce codici di errore distinti per utente non trovato vs password errata.
    """
    def validate(self, attrs):
        from django.contrib.auth import get_user_model
        UserModel = get_user_model()
        username_or_email = attrs.get(self.username_field, '')

        # Risolvi email → username, con errore specifico se non trovata
        if '@' in username_or_email:
            try:
                user = UserModel.objects.get(email__iexact=username_or_email)
                attrs[self.username_field] = user.username
            except UserModel.DoesNotExist:
                raise JWTAuthFailed(
                    detail={'detail': 'Nessun account trovato con questa email.', 'code': 'user_not_found'}
                )
            except UserModel.MultipleObjectsReturned:
                pass  # email duplicata: la validazione standard gestirà
        else:
            if not UserModel.objects.filter(username=username_or_email).exists():
                raise JWTAuthFailed(
                    detail={'detail': 'Nessun account trovato con questo username.', 'code': 'user_not_found'}
                )

        # Utente trovato: se super() fallisce, la password è errata
        try:
            return super().validate(attrs)
        except Exception:
            raise JWTAuthFailed(
                detail={'detail': 'Password errata.', 'code': 'wrong_password'}
            )

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        # Aggiungi dati personalizzati al token
        token['username'] = user.username
        token['email'] = user.email
        return token

class CustomTokenObtainPairView(TokenObtainPairView):
    """
    Custom token view per gestire meglio gli errori
    """
    serializer_class = CustomTokenObtainPairSerializer
    
    def post(self, request, *args, **kwargs):
        try:
            return super().post(request, *args, **kwargs)
        except APIException:
            # Errori HTTP normali (401, 400, ecc.) — DRF li gestisce da solo
            raise
        except Exception:
            logger.exception("Errore imprevisto nel login con token")
            return Response(
                {"detail": "Errore interno del server. Riprova più tardi."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

class CustomTokenRefreshSerializer(TokenRefreshSerializer):
    """
    Custom token refresh serializer
    """
    def validate(self, attrs):
        try:
            return super().validate(attrs)
        except TokenError as e:
            # Token malformato, scaduto, di tipo sbagliato o gia' in blacklist
            # (gia' usato per un rinnovo precedente: i token ruotano)
            raise InvalidToken(
                f"Token di rinnovo non valido ({e}). Effettua nuovamente il login."
            )
        except get_user_model().DoesNotExist:
            # simplejwt 5.5 cerca l'utente del token con .get(): se l'account
            # e' stato eliminato solleva DoesNotExist, che diventava un 500
            raise InvalidToken(
                "Utente del token non trovato. Effettua nuovamente il login."
            )
        except IntegrityError:
            # Due refresh concorrenti con lo stesso token: l'altro lo ha gia'
            # messo in blacklist/ruotato (vincoli unici su OutstandingToken.jti
            # e BlacklistedToken.token)
            logger.info("Refresh token concorrente: token gia' ruotato da un'altra richiesta")
            raise InvalidToken(
                "Token gia' rinnovato da un'altra richiesta. Effettua nuovamente il login."
            )

class CustomTokenRefreshView(TokenRefreshView):
    """
    Custom token refresh view per gestire meglio gli errori
    """
    serializer_class = CustomTokenRefreshSerializer
    
    def post(self, request, *args, **kwargs):
        try:
            return super().post(request, *args, **kwargs)
        except APIException:
            # Token scaduto/blacklistato (InvalidToken) → 401 gestito da DRF,
            # non va trasformato in un 500
            raise
        except Exception:
            # Errore davvero imprevisto (es. database): traceback nel log.
            # Il token non va nel messaggio.
            logger.exception("Errore imprevisto nel refresh del token")

            # Restituisci una risposta più utile
            return Response(
                {"detail": "Si è verificato un errore durante il refresh del token. Effettua nuovamente il login."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

# Endpoint per la sincronizzazione
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def sync_data(request):
    """
    Endpoint per sincronizzare i dati dell'app mobile.
    Restituisce i dati accessibili all'utente.
    """
    try:
        # Timestamp ultima sincronizzazione
        last_sync = request.query_params.get('last_sync', None)
        if last_sync:
            try:
                last_sync_date = datetime.fromisoformat(last_sync.replace('Z', '+00:00'))
            except ValueError:
                return Response(
                    {"detail": "Formato timestamp non valido. Usa ISO 8601 (YYYY-MM-DDTHH:MM:SS.sssZ)."},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            # Se non specificato, imposta una data passata (7 giorni fa)
            last_sync_date = timezone.now() - timedelta(days=7)

        # FIX #10 - Usa helper centralizzato per apiari accessibili
        user = request.user
        apiari_accessibili = get_apiari_accessibili(user)
        gruppi_utente = get_gruppi_utente(user)

        # Recupera i dati accessibili all'utente, senza filtrare per data
        # per evitare problemi con campi che potrebbero non esistere
        apiari = apiari_accessibili
        arnie_accessibili = Arnia.objects.filter(apiario__in=apiari_accessibili)
        arnie = arnie_accessibili
        controlli = ControlloArnia.con_peso_precedente(
            ControlloArnia.objects.filter(arnia__in=arnie_accessibili)
        )

        try:
            regine = Regina.objects.filter(colonia__apiario__in=apiari_accessibili)
        except Exception as e:
            regine = []
            logger.error(f"Errore durante il recupero delle regine: {e}")
        
        try:
            fioriture = (
                Fioritura.objects.filter(apiario__in=apiari_accessibili) |
                Fioritura.objects.filter(apiario__isnull=True, creatore=user)
            ).distinct()
        except Exception as e:
            fioriture = []
            logger.error(f"Errore durante il recupero delle fioriture: {e}")
        
        try:
            trattamenti = TrattamentoSanitario.objects.filter(apiario__in=apiari_accessibili)
        except Exception as e:
            trattamenti = []
            logger.error(f"Errore durante il recupero dei trattamenti: {e}")
        
        try:
            melari = Melario.objects.filter(colonia__apiario__in=apiari_accessibili)
        except Exception as e:
            melari = []
            logger.error(f"Errore durante il recupero dei melari: {e}")
        
        try:
            smielature = Smielatura.objects.filter(apiario__in=apiari_accessibili)
        except Exception as e:
            smielature = []
            logger.error(f"Errore durante il recupero delle smielature: {e}")
        try:
            pagamenti = (
                Pagamento.objects.filter(utente=user) |
                Pagamento.objects.filter(gruppo__in=gruppi_utente)
            ).distinct()
        except Exception as e:
            pagamenti = []
            logger.error(f"Errore durante il recupero dei pagamenti: {e}")

        try:
            # FIX #4 - Allinea con QuotaUtenteViewSet: quote gruppo visibili solo agli admin
            gruppi_admin = Gruppo.objects.filter(
                membri=user,
                membrogruppo__ruolo='admin'
            )
            quote = (
                QuotaUtente.objects.filter(utente=user) |
                QuotaUtente.objects.filter(gruppo__in=gruppi_admin)
            ).distinct()
        except Exception as e:
            quote = []
            logger.error(f"Errore durante il recupero delle quote: {e}")

        # Serializza i dati
        data = {
            'timestamp': timezone.now().isoformat(),
            'apiari': ApiarioSerializer(apiari, many=True).data,
            'arnie': ArniaSerializer(arnie, many=True).data,
            'controlli': ControlloArniaDetailSerializer(controlli, many=True).data,
            'regine': ReginaSerializer(regine, many=True).data if regine else [],
            'fioriture': FiorituraSerializer(fioriture, many=True).data if fioriture else [],
            'trattamenti': TrattamentoSanitarioSerializer(trattamenti, many=True).data if trattamenti else [],
            'melari': MelarioSerializer(melari, many=True).data if melari else [],
            'smielature': SmielaturaSerializer(smielature, many=True).data if smielature else [],
            'pagamenti': PagamentoSerializer(pagamenti, many=True).data if pagamenti else [],
            'quote': QuotaUtenteSerializer(quote, many=True).data if quote else [],
        }
        
        return Response(data)
    
    except Exception as e:
        # Log l'errore e restituisci una risposta generica (senza dettagli interni)
        logger.error(f"Errore durante la sincronizzazione per {request.user.username}: {str(e)}")
        return Response(
            {"detail": "Errore durante la sincronizzazione. Riprova più tardi."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser, JSONParser])
def current_user(request):
    """
    GET: restituisce i dati dell'utente corrente (inclusa gemini_api_key e profile_image).
    PATCH: aggiorna first_name, last_name, email, gemini_api_key, immagine (multipart).
    """
    user = request.user

    if request.method == 'PATCH':
        user_fields = ('first_name', 'last_name', 'email')
        user_dirty = False
        for field in user_fields:
            if field in request.data:
                setattr(user, field, request.data[field])
                user_dirty = True
        if user_dirty:
            user.save(update_fields=[f for f in user_fields if f in request.data])

        if 'gemini_api_key' in request.data:
            try:
                profilo = user.profilo
                profilo.gemini_api_key = request.data['gemini_api_key']
                profilo.save(update_fields=['gemini_api_key'])
            except Exception:
                pass

        if 'immagine' in request.FILES:
            try:
                profilo = user.profilo
                profilo.immagine = request.FILES['immagine']
                profilo.save()
            except Exception:
                pass

    serializer = UserSerializer(user, context={'request': request})
    return Response(serializer.data)


def _ai_usage_snapshot(user):
    """Contatori AI giornalieri autoritativi + residui, nello shape atteso dal
    client (AiQuotaService). Riusato da chat_ai_api(record_only), record_voice_call
    e gemini_proxy per restituire la quota aggiornata senza un GET aggiuntivo."""
    from .models import AI_TIER_LIMITS, AI_TIER_FREE
    from .models import Profilo
    chat_today = voice_today = total_today = stats_today = 0
    ai_tier = AI_TIER_FREE
    try:
        # Rilegge dal DB: `user.profilo` può essere in cache sulla request con
        # i valori precedenti all'incremento appena fatto.
        profilo = Profilo.objects.get(utente=user)
        ai_tier = profilo.ai_tier or AI_TIER_FREE
        now = timezone.now()
        if profilo.ai_requests_reset_at and profilo.ai_requests_reset_at > now:
            chat_today = profilo.ai_chat_today
            voice_today = profilo.ai_voice_today
            total_today = profilo.ai_requests_today
            stats_today = profilo.ai_stats_today
    except Exception:
        pass
    limits = AI_TIER_LIMITS.get(ai_tier, AI_TIER_LIMITS[AI_TIER_FREE])
    return {
        'chat_today': chat_today,
        'voice_today': voice_today,
        'total_today': total_today,
        'usage': {
            'chat_today': chat_today,
            'voice_today': voice_today,
            'total_today': total_today,
            'stats_today': stats_today,
        },
        'remaining': {
            'chat': max(0, limits['chat'] - chat_today),
            'voice': max(0, limits['voice'] - voice_today),
            'total': max(0, limits['total'] - total_today),
            'stats': max(0, limits['stats'] - stats_today),
        },
    }


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def gemini_proxy(request):
    """
    Proxy autenticato verso Gemini. Il client invia il payload generateContent
    GREZZO (contents/tools/systemInstruction/generationConfig); il backend
    inietta la chiave server-side (personale dell'utente se presente, altrimenti
    quella di sistema) e inoltra a Gemini con rotazione modelli.

    Esiste per UN motivo di sicurezza: la chiave Gemini condivisa NON deve più
    essere compilata nel binario dell'app (web/APK), dove finiva esposta e
    veniva sospesa da Google. Con il proxy una chiave compromessa si ruota
    cambiando una env var sul server, senza rilasciare un aggiornamento app.

    La quota è contata QUI, lato server: non ci si può fidare della telemetria
    inviata dal client (basterebbe non mandarla per usare la chiave condivisa
    senza limiti). Con la chiave condivisa:
      - ogni chiamata prenota un posto sul tetto grezzo giornaliero
        (reserve_proxy_call), anche i giri intermedi di function calling;
      - la risposta finale (senza functionCall) consuma un'unità chat/voice.
    Gli endpoint di telemetria (chat_ai_api record_only / record_voice_call)
    restano per compatibilità ma non incrementano più nulla.

    Payload: {"feature": "chat"|"voice", "payload": {...}, "models": [...]?}
    `models` è accettato solo come sottoinsieme di GEMINI_MODELS.
    200: risposta Gemini grezza (con "candidates", ...).
    429: {"error", "quota_exceeded": true, "tier_limits"}.
    502: {"error", "detail"} per errori upstream Gemini.
    """
    from .ai_views import _get_user_api_key, gemini_service
    from .ai_services import reserve_proxy_call, record_proxy_success, GEMINI_MODELS

    feature = request.data.get('feature', 'chat')
    if feature not in ('chat', 'voice'):
        feature = 'chat'

    payload = request.data.get('payload')
    if not isinstance(payload, dict) or 'contents' not in payload:
        return Response({'error': 'payload Gemini mancante o non valido'}, status=400)

    allowed, quota_error, tier_limits = reserve_proxy_call(request.user, call_type=feature)
    if not allowed:
        return Response({
            'error': quota_error,
            'quota_exceeded': True,
            'tier_limits': tier_limits,
        }, status=429)

    user_api_key = _get_user_api_key(request.user)
    # Il client può solo restringere/riordinare i modelli previsti dal server:
    # non può far usare alla chiave condivisa un modello arbitrario (più caro).
    requested_models = request.data.get('models')
    models = None
    if isinstance(requested_models, list):
        models = [m for m in requested_models if m in GEMINI_MODELS] or None
    # L'audio multimodale (voice) richiede più tempo della chat testuale.
    timeout = 90 if feature == 'voice' else 30

    success, data, http_status, model_used = gemini_service.generate_raw(
        payload, models=models, timeout=timeout, api_key=user_api_key,
    )

    if success:
        if not user_api_key:
            record_proxy_success(request.user, feature, data)
        # Restituisce la risposta Gemini GREZZA al top level così il parser
        # client esistente (response['candidates']) funziona invariato.
        return Response(data)

    # Rate limit upstream: mappa a 429 quota_exceeded per coerenza col gating
    # client (ApiService lancia QuotaExceededException sul 429).
    if http_status == 429:
        return Response({
            'error': 'Limite Gemini raggiunto, riprova più tardi',
            'quota_exceeded': True,
            'tier_limits': tier_limits,
            'detail': str(data)[:300],
        }, status=429)

    return Response({
        'error': f'Errore Gemini (status {http_status})',
        'detail': str(data)[:500],
    }, status=502)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def chat_ai_api(request):
    """
    Endpoint AI chat compatibile con JWT (app mobile).
    Payload: {"message": "...", "history": [{"role": "user|model", "text": "..."}]}
    """
    from .ai_views import _build_user_context, _get_user_api_key, BEE_SYSTEM_PROMPT, gemini_service
    from .ai_services import increment_ai_quota, check_ai_quota

    # ── Sola telemetria (compatibilità) ─────────────────────────────────────
    # Il client chiama qui con record_only=true dopo aver invocato Gemini
    # altrove. Non incrementa più nulla: con la chiave condivisa la chiamata è
    # già stata contata dal proxy, con quella personale non consuma il tier.
    # Restituisce solo i contatori autoritativi, così il client si riallinea.
    if request.data.get('record_only'):
        return Response(_ai_usage_snapshot(request.user))

    # ── Verifica quota tier ────────────────────────────────────────────────
    allowed, quota_error, tier_limits = check_ai_quota(request.user, call_type='chat')
    if not allowed:
        return Response({
            'error': quota_error,
            'quota_exceeded': True,
            'tier_limits': tier_limits,
        }, status=429)

    CHART_INSTRUCTIONS = """

Capacità grafiche (usa solo se richiesto dall'utente):
Puoi suggerire la generazione di grafici includendo nella risposta uno di questi tag:
[GENERA_GRAFICO:popolazione:arniaId:mesi] — andamento telaini nel tempo
[GENERA_GRAFICO:salute:apiarioId:0] — stato di salute comparativo arnie
[GENERA_GRAFICO:trattamenti:apiarioId:0] — efficacia trattamenti
[GENERA_GRAFICO:produzione:apiarioId:anni] — produzione miele
Inserisci il tag UNA SOLA VOLTA nella risposta quando l'utente chiede esplicitamente un grafico."""

    message = request.data.get('message', '').strip()
    history = request.data.get('history', [])

    if not message:
        return Response({'error': 'Messaggio vuoto'}, status=400)

    user_ctx = _build_user_context(user=request.user)
    system = BEE_SYSTEM_PROMPT + CHART_INSTRUCTIONS
    if user_ctx:
        system += f"\n\nDati utente:\n{user_ctx}"

    messages = []
    for h in history[-12:]:
        role = h.get('role', 'user')
        text = h.get('text', '')
        if role in ('user', 'model') and text:
            messages.append({'role': role, 'text': text})
    messages.append({'role': 'user', 'text': message})

    user_api_key = _get_user_api_key(request.user)
    try:
        response_text, model_used = gemini_service.generate(
            messages, system_prompt=system, temperature=0.7, max_tokens=800,
            api_key=user_api_key,
        )
        increment_ai_quota(request.user, used_personal_key=bool(user_api_key), call_type='chat')
        return Response({'response': response_text, 'model': model_used})
    except Exception as e:
        return Response({'error': str(e)}, status=500)


# ── AI Quota helpers ──────────────────────────────────────────────────────────
# increment_ai_quota e AI_DAILY_LIMIT sono ora in ai_services.py
from .ai_services import AI_DAILY_LIMIT


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def ai_quota(request):
    """
    Restituisce le informazioni sulla quota AI giornaliera con dettagli tier.
    """
    from .models import AI_TIER_LIMITS, AI_TIER_FREE

    now = timezone.now()

    personal_key_set = False
    personal_requests = 0
    personal_reset_at = None
    ai_tier = AI_TIER_FREE
    chat_today = 0
    voice_today = 0
    stats_today = 0
    try:
        profilo = request.user.profilo
        personal_key_set = bool(profilo.gemini_api_key)
        ai_tier = profilo.ai_tier or AI_TIER_FREE
        if profilo.ai_requests_reset_at and profilo.ai_requests_reset_at > now:
            personal_requests = profilo.ai_requests_today
            personal_reset_at = profilo.ai_requests_reset_at.isoformat()
            chat_today = profilo.ai_chat_today
            voice_today = profilo.ai_voice_today
            stats_today = profilo.ai_stats_today
    except Exception:
        pass

    system_requests = 0
    system_reset_at = None
    try:
        quota = SystemAiQuota.objects.get(pk=1)
        if quota.reset_at and quota.reset_at > now:
            system_requests = quota.requests_today
            system_reset_at = quota.reset_at.isoformat()
    except SystemAiQuota.DoesNotExist:
        pass

    tier_limits = AI_TIER_LIMITS.get(ai_tier, AI_TIER_LIMITS[AI_TIER_FREE])

    return Response({
        'personal_key_set': personal_key_set,
        'active_key': 'personal' if personal_key_set else 'system',
        'daily_limit': AI_DAILY_LIMIT,
        'ai_tier': ai_tier,
        'tier_limits': tier_limits,
        'all_tier_limits': AI_TIER_LIMITS,
        'usage': {
            'chat_today': chat_today,
            'voice_today': voice_today,
            'total_today': personal_requests,
            'stats_today': stats_today,
        },
        'remaining': {
            'chat': max(0, tier_limits['chat'] - chat_today),
            'voice': max(0, tier_limits['voice'] - voice_today),
            'total': max(0, tier_limits['total'] - personal_requests),
            'stats': max(0, tier_limits['stats'] - stats_today),
        },
        'personal': {
            'requests_today': personal_requests,
            'reset_at': personal_reset_at,
        },
        'system': {
            'requests_today': system_requests,
            'reset_at': system_reset_at,
        },
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def record_voice_call(request):
    """
    Ex telemetria delle chiamate Gemini voice fatte dal client. Il conteggio
    ora avviene nel proxy (chiave condivisa); con la chiave personale le
    chiamate non consumano il tier. Resta per compatibilità con le app già
    installate e restituisce i contatori correnti.

    Payload opzionale: {"model": "gemini-2.5-flash"}
    Risposta 200: {"voice_today": N, "usage": {"chat_today": ..., "voice_today": N,
                                              "total_today": ...},
                   "remaining": {"chat": ..., "voice": ..., "total": ...}}
    """
    # Compatibilità: non incrementa più nulla (vedi gemini_proxy). Restituisce
    # i contatori autoritativi nello stesso formato di prima.
    snapshot = _ai_usage_snapshot(request.user)
    snapshot['model'] = request.data.get('model')
    return Response(snapshot)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def request_ai_upgrade(request):
    """
    Riceve una richiesta di upgrade tier AI dall'app e invia notifica email all'admin.
    Payload: {"requested_tier": "apicoltore"|"professionale", "message": "..."}
    """
    from .models import AI_TIER_CHOICES, AI_TIER_LIMITS

    requested_tier = request.data.get('requested_tier', '')
    user_message = request.data.get('message', '')
    valid_tiers = [t[0] for t in AI_TIER_CHOICES]

    if requested_tier not in valid_tiers:
        return Response(
            {'error': f'Tier non valido. Opzioni: {valid_tiers}'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    user = request.user
    current_tier = 'free'
    try:
        current_tier = user.profilo.ai_tier or 'free'
    except Exception:
        pass

    if valid_tiers.index(requested_tier) <= valid_tiers.index(current_tier):
        return Response(
            {'error': 'Il tier richiesto deve essere superiore a quello attuale.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    limits = AI_TIER_LIMITS.get(requested_tier, {})
    subject = f'[Apiary] Richiesta upgrade AI: {user.username} → {requested_tier}'
    body = (
        f'Utente: {user.username} ({user.email})\n'
        f'Piano attuale: {current_tier}\n'
        f'Piano richiesto: {requested_tier}\n'
        f'Limiti del piano: chat={limits.get("chat")}, '
        f'voice={limits.get("voice")}, total={limits.get("total")}\n'
    )
    if user_message:
        body += f'\nMessaggio utente:\n{user_message}\n'

    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=None,  # usa DEFAULT_FROM_EMAIL
            recipient_list=['michele.bertoncini@gmail.com'],
            fail_silently=False,
        )
    except Exception as e:
        logger.error(f'Errore invio email upgrade: {e}')
        return Response(
            {'error': 'Richiesta registrata ma invio email fallito. Ti contatteremo comunque.'},
            status=status.HTTP_201_CREATED,
        )

    return Response({
        'success': True,
        'message': 'Richiesta di upgrade inviata! Ti contatteremo a breve.',
    }, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def activate_ai_code(request):
    """
    Attiva un codice di accesso per sbloccare un tier AI.
    Payload: {"code": "TESTER123"}
    """
    from .models import ActivationCode, AI_TIER_CHOICES

    code_str = (request.data.get('code') or '').strip().upper()
    if not code_str:
        return Response(
            {'error': 'Codice mancante.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        activation = ActivationCode.objects.get(code__iexact=code_str)
    except ActivationCode.DoesNotExist:
        return Response(
            {'error': 'Codice non valido.'},
            status=status.HTTP_404_NOT_FOUND,
        )

    if not activation.is_valid:
        return Response(
            {'error': 'Codice scaduto o già utilizzato al massimo.'},
            status=status.HTTP_410_GONE,
        )

    # Apply the tier upgrade. Il codice viene riletto con lock dentro una
    # transazione: due richieste simultanee non possono superare max_uses.
    from django.db import transaction
    from .models import Profilo
    valid_tiers = [t[0] for t in AI_TIER_CHOICES]
    with transaction.atomic():
        activation = ActivationCode.objects.select_for_update().get(pk=activation.pk)
        if not activation.is_valid:
            return Response(
                {'error': 'Codice scaduto o già utilizzato al massimo.'},
                status=status.HTTP_410_GONE,
            )

        profilo = Profilo.objects.select_for_update().get(utente=request.user)
        current_idx = valid_tiers.index(profilo.ai_tier) if profilo.ai_tier in valid_tiers else 0
        target_idx = valid_tiers.index(activation.target_tier) if activation.target_tier in valid_tiers else 0

        if target_idx <= current_idx:
            return Response(
                {'error': f'Il tuo piano attuale ({profilo.ai_tier}) è già uguale o superiore.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        profilo.ai_tier = activation.target_tier
        profilo.save(update_fields=['ai_tier'])

        activation.times_used += 1
        activation.save(update_fields=['times_used'])

    logger.info(
        f'Activation code {code_str} used by {request.user.username} '
        f'→ tier {activation.target_tier}'
    )

    return Response({
        'success': True,
        'message': f'Piano aggiornato a {activation.target_tier}!',
        'tier': activation.target_tier,
    })


# Aggiungi queste funzioni di vista API per gestire gli inviti
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def inviti_ricevuti(request):
    """
    Restituisce gli inviti ricevuti dall'utente corrente.
    """
    # Ottieni inviti attivi per l'email dell'utente
    inviti = InvitoGruppo.objects.filter(
        email=request.user.email,
        stato='inviato',
        data_scadenza__gte=timezone.now()
    )
    
    serializer = InvitoGruppoSerializer(inviti, many=True)
    return Response({"results": serializer.data})

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def accetta_invito(request, token):
    """
    Accetta un invito di gruppo tramite token.
    """
    try:
        invito = InvitoGruppo.objects.get(token=token)
    except InvitoGruppo.DoesNotExist:
        return Response(
            {"detail": "Invito non valido o scaduto."},
            status=status.HTTP_404_NOT_FOUND
        )
    
    # Verifica validità
    if not invito.is_valid():
        return Response(
            {"detail": "Invito scaduto o già utilizzato."},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Verifica che l'invito sia destinato all'utente corrente
    if invito.email != request.user.email:
        return Response(
            {"detail": "Questo invito è destinato a un altro indirizzo email."},
            status=status.HTTP_403_FORBIDDEN
        )

    # FIX #7 - Verifica che l'utente non sia già membro del gruppo
    if MembroGruppo.objects.filter(utente=request.user, gruppo=invito.gruppo).exists():
        # Aggiorna comunque lo stato dell'invito
        invito.stato = 'accettato'
        invito.save()
        return Response({"detail": "Sei già membro di questo gruppo."})

    # Crea relazione membro-gruppo
    MembroGruppo.objects.create(
        utente=request.user,
        gruppo=invito.gruppo,
        ruolo=invito.ruolo_proposto
    )

    # Aggiorna stato invito
    invito.stato = 'accettato'
    invito.save()

    return Response({"detail": "Invito accettato con successo."})

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def rifiuta_invito(request, token):
    """
    Rifiuta un invito di gruppo tramite token.
    """
    try:
        invito = InvitoGruppo.objects.get(token=token)
    except InvitoGruppo.DoesNotExist:
        return Response(
            {"detail": "Invito non valido o scaduto."},
            status=status.HTTP_404_NOT_FOUND
        )
    
    # Verifica validità
    if not invito.is_valid():
        return Response(
            {"detail": "Invito scaduto o già utilizzato."},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Verifica che l'invito sia destinato all'utente corrente
    if invito.email != request.user.email:
        return Response(
            {"detail": "Questo invito è destinato a un altro indirizzo email."},
            status=status.HTTP_403_FORBIDDEN
        )
    
    # Aggiorna stato invito
    invito.stato = 'rifiutato'
    invito.save()
    
    return Response({"detail": "Invito rifiutato con successo."})

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def meteo_by_location(request):
    """Restituisce dati meteo correnti per latitudine e longitudine (Open-Meteo)."""
    import requests as _requests
    from .meteo_utils import descrizione_da_wmo_code, icona_da_wmo_code

    lat = request.query_params.get('lat')
    lon = request.query_params.get('lon')

    if not lat or not lon:
        return Response(
            {"detail": "Parametri lat e lon richiesti."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return Response(
            {"detail": "Parametri lat/lon non validi."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    non_disponibile = Response({"detail": "Servizio meteo non disponibile."},
                               status=status.HTTP_502_BAD_GATEWAY)
    try:
        r = _requests.get('https://api.open-meteo.com/v1/forecast', params={
            'latitude': lat_f,
            'longitude': lon_f,
            'current': 'temperature_2m,relative_humidity_2m,weather_code,is_day',
            'wind_speed_unit': 'ms',
            'timezone': 'auto',
        }, timeout=15)
    except _requests.RequestException as e:
        # Timeout o rete: è il servizio esterno a mancare, non un errore nostro.
        logger.warning("Open-Meteo non raggiungibile (meteo_by_location): %s",
                       e.__class__.__name__)
        return non_disponibile
    if r.status_code != 200:
        livello = logging.INFO if r.status_code == 429 else logging.WARNING
        logger.log(livello, "Open-Meteo HTTP %s (meteo_by_location)", r.status_code)
        return non_disponibile
    try:
        payload = r.json()
    except ValueError:
        logger.warning("Open-Meteo: risposta non JSON (meteo_by_location)")
        return non_disponibile
    data = payload.get('current') if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        data = {}
    weather_code = data.get('weather_code')
    is_day = bool(data.get('is_day', 1))
    return Response({
        'temperature': data.get('temperature_2m'),
        'humidity': data.get('relative_humidity_2m'),
        'description': descrizione_da_wmo_code(weather_code, is_day=is_day),
        'icon': icona_da_wmo_code(weather_code, is_day=is_day),
    })


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def register_user(request):
    """Registrazione nuovo utente via API REST (usata dall'app mobile)."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError as DjangoValidationError

    User = get_user_model()

    username = request.data.get('username', '').strip()
    email = request.data.get('email', '').strip()
    password1 = request.data.get('password1', '')
    password2 = request.data.get('password2', '')

    errors = {}

    if not username:
        errors['username'] = ['Questo campo è obbligatorio.']
    elif User.objects.filter(username=username).exists():
        errors['username'] = ['Un utente con questo username esiste già.']

    if not email:
        errors['email'] = ['Questo campo è obbligatorio.']
    elif User.objects.filter(email=email).exists():
        errors['email'] = ['Un utente con questa email esiste già.']

    if not password1:
        errors['password1'] = ['Questo campo è obbligatorio.']
    elif password1 != password2:
        errors['non_field_errors'] = ['Le password non corrispondono.']
    else:
        try:
            validate_password(password1)
        except DjangoValidationError as e:
            errors['password1'] = list(e.messages)

    if errors:
        return Response(errors, status=status.HTTP_400_BAD_REQUEST)

    user = User.objects.create_user(username=username, email=email, password=password1)
    return Response({'detail': 'Utente creato con successo.'}, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def password_reset_request(request):
    """Invia un'email con il link per reimpostare la password."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.http import urlsafe_base64_encode
    from django.utils.encoding import force_bytes
    from django.core.mail import send_mail
    from django.conf import settings

    User = get_user_model()
    email = request.data.get('email', '').strip()

    if not email:
        return Response({'detail': 'Email obbligatoria.'}, status=status.HTTP_400_BAD_REQUEST)

    # Risponde sempre 200 per non rivelare se l'email esiste
    try:
        user = User.objects.get(email__iexact=email)
    except User.DoesNotExist:
        return Response({'detail': 'Se l\'email è registrata riceverai le istruzioni a breve.'})

    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    reset_url = f"https://cible99.pythonanywhere.com/reset-password/{uid}/{token}/"

    send_mail(
        subject='Reimposta la tua password – Apiario Manager',
        message=(
            f"Ciao {user.username},\n\n"
            f"Hai richiesto di reimpostare la password del tuo account Apiario Manager.\n\n"
            f"Clicca sul link seguente per scegliere una nuova password:\n{reset_url}\n\n"
            f"Il link è valido per 24 ore. Se non hai richiesto il reset, ignora questa email.\n\n"
            f"– Il team di Apiario Manager"
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[user.email],
        fail_silently=False,
    )

    return Response({'detail': 'Se l\'email è registrata riceverai le istruzioni a breve.'})


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def password_reset_confirm(request):
    """Conferma il reset password via API (uid + token + new_password)."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.tokens import default_token_generator
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.utils.http import urlsafe_base64_decode
    from django.utils.encoding import force_str

    User = get_user_model()
    uid = request.data.get('uid', '')
    token = request.data.get('token', '')
    new_password = request.data.get('new_password', '')

    if not uid or not token or not new_password:
        return Response(
            {'detail': 'uid, token e new_password sono obbligatori.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        user_id = force_str(urlsafe_base64_decode(uid))
        user = User.objects.get(pk=user_id)
    except (User.DoesNotExist, ValueError, TypeError):
        return Response({'detail': 'Link non valido.'}, status=status.HTTP_400_BAD_REQUEST)

    if not default_token_generator.check_token(user, token):
        return Response({'detail': 'Link scaduto o non valido.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        validate_password(new_password, user)
    except DjangoValidationError as e:
        return Response({'new_password': list(e.messages)}, status=status.HTTP_400_BAD_REQUEST)

    user.set_password(new_password)
    user.save()
    return Response({'detail': 'Password reimpostata con successo.'})


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def google_auth(request):
    """
    Autentica l'utente tramite Google Sign-In.
    Accetta un id_token Google, lo verifica e restituisce JWT access/refresh tokens.
    Se l'utente non esiste viene creato automaticamente.
    """
    from google.oauth2 import id_token
    from google.auth.transport import requests as google_requests
    from django.contrib.auth import get_user_model
    from rest_framework_simplejwt.tokens import RefreshToken

    User = get_user_model()

    # Web Client ID del progetto Firebase/Google Cloud
    GOOGLE_CLIENT_ID = '349177568966-it8t7p7d79geijhup4l3n51gkh16bc6k.apps.googleusercontent.com'

    token = request.data.get('id_token')
    if not token:
        return Response({'detail': 'id_token obbligatorio.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        # Verifica il token con i server Google
        idinfo = id_token.verify_oauth2_token(
            token,
            google_requests.Request(),
            GOOGLE_CLIENT_ID,
        )
    except ValueError as e:
        return Response({'detail': f'Token Google non valido: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

    email = idinfo.get('email')
    if not email:
        return Response({'detail': 'Email non presente nel token Google.'}, status=status.HTTP_400_BAD_REQUEST)

    if not idinfo.get('email_verified', False):
        return Response({'detail': 'Email Google non verificata.'}, status=status.HTTP_400_BAD_REQUEST)

    # Trova o crea l'utente
    user, created = User.objects.get_or_create(
        email=email,
        defaults={
            'username': email.split('@')[0],
            'first_name': idinfo.get('given_name', ''),
            'last_name': idinfo.get('family_name', ''),
            'is_active': True,
        }
    )

    # Se lo username esiste già per un altro utente, aggiunge un suffisso univoco
    if created and User.objects.filter(username=user.username).exclude(pk=user.pk).exists():
        user.username = f"{user.username}_{user.pk}"
        user.save(update_fields=['username'])

    # Genera i JWT token
    refresh = RefreshToken.for_user(user)
    return Response({
        'access': str(refresh.access_token),
        'refresh': str(refresh),
    }, status=status.HTTP_200_OK)


# ── Varroa monitoring ────────────────────────────────────────────────────────

class VarroaCheckpointViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """
    CRUD per i checkpoint di monitoraggio Varroa + endpoint traiettoria.
    """
    serializer_class = VarroaCheckpointSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'colonia': SCRITTURA}
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['data_campionamento', 'percentuale_calcolata']
    ordering = ['-data_campionamento']

    def get_queryset(self):
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        qs = VarroaCheckpoint.objects.filter(
            colonia__apiario__in=apiari_accessibili
        ).select_related('colonia', 'colonia__arnia', 'utente')
        colonia_id = self.request.query_params.get('colonia')
        if colonia_id:
            qs = qs.filter(colonia_id=colonia_id)
        return qs

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        serializer.save(utente=self.request.user)

    @action(detail=False, methods=['get'], url_path='traiettoria')
    def traiettoria(self, request):
        """
        Compute the Varroa trajectory for a colony.
        Query params:
          colonia_id (required)
          days_ahead  (optional, default 60)
        """
        colonia_id = request.query_params.get('colonia_id')
        if not colonia_id:
            return Response({'detail': 'colonia_id è obbligatorio.'}, status=400)
        days_ahead = min(int(request.query_params.get('days_ahead', 60)), 180)

        apiari_accessibili = get_apiari_accessibili(request.user)
        try:
            colonia = Colonia.objects.get(pk=colonia_id, apiario__in=apiari_accessibili)
        except Colonia.DoesNotExist:
            return Response({'detail': 'Colonia non trovata.'}, status=404)

        checkpoints = VarroaCheckpoint.objects.filter(
            colonia=colonia
        ).select_related('utente').order_by('data_campionamento')

        ispezioni = list(
            ControlloArnia.objects.filter(colonia=colonia)
            .values('data', 'telaini_covata')
            .order_by('data')
        )

        # Recupera tutti i trattamenti non annullati che si sovrappongono alla finestra del grafico.
        # Il filtro usa le date direttamente: stato_effettivo è derivato a runtime.
        first_cp_date = checkpoints.first().data_campionamento if checkpoints.exists() else date.today()
        trattamenti = list(
            TrattamentoSanitario.objects.filter(
                colonie=colonia,
                data_inizio__lte=date.today() + timedelta(days=days_ahead),
            ).exclude(stato='annullato').filter(
                Q(data_fine__isnull=True) | Q(data_fine__gte=first_cp_date)
            ).select_related('tipo_trattamento').order_by('data_inizio')
        )

        from .varroa_engine import VarroaEngine
        engine = VarroaEngine(
            checkpoints=list(checkpoints),
            ispezioni=ispezioni,
            trattamenti=trattamenti,
            days_ahead=days_ahead,
        )
        result = engine.compute_trajectory()
        result['checkpoints'] = VarroaCheckpointSerializer(
            checkpoints, many=True, context={'request': request}
        ).data
        return Response(result)


# ── ViewSet ML: pesate / alimentazione / nomadismo ──────────────────────────

class PesataMelarioViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """CRUD pesate melari per dataset ML produzione miele per-colonia."""
    serializer_class = PesataMelarioSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {
        'melario': SCRITTURA, 'colonia': SCRITTURA, 'smielatura': SCRITTURA,
    }
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['data', 'peso_lordo_kg', 'peso_netto_kg']
    ordering = ['-data', '-id']

    def get_queryset(self):
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        # Una pesata è accessibile se il melario è su un apiario accessibile
        # (ricostruito dalla colonia attuale del melario o dalla colonia snapshot)
        qs = PesataMelario.objects.filter(
            Q(colonia__apiario__in=apiari_accessibili) |
            Q(melario__colonia__apiario__in=apiari_accessibili)
        ).select_related('melario', 'colonia', 'fioritura', 'smielatura', 'utente').distinct()
        melario_id = self.request.query_params.get('melario')
        colonia_id = self.request.query_params.get('colonia')
        fioritura_id = self.request.query_params.get('fioritura')
        smielatura_id = self.request.query_params.get('smielatura')
        if melario_id:
            qs = qs.filter(melario_id=melario_id)
        if colonia_id:
            qs = qs.filter(colonia_id=colonia_id)
        if fioritura_id:
            qs = qs.filter(fioritura_id=fioritura_id)
        if smielatura_id:
            qs = qs.filter(smielatura_id=smielatura_id)
        return qs

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        serializer.save(utente=self.request.user)


class AlimentazioneViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """CRUD somministrazioni alimentari per-colonia."""
    serializer_class = AlimentazioneSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {'colonia': SCRITTURA}
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['data', 'quantita_kg']
    ordering = ['-data', '-id']

    def get_queryset(self):
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        qs = Alimentazione.objects.filter(
            colonia__apiario__in=apiari_accessibili
        ).select_related(
            'colonia', 'colonia__arnia', 'colonia__nucleo',
            'colonia__apiario', 'utente',
        )
        colonia_id = self.request.query_params.get('colonia')
        apiario_id = self.request.query_params.get('apiario')
        if colonia_id:
            qs = qs.filter(colonia_id=colonia_id)
        if apiario_id:
            qs = qs.filter(colonia__apiario_id=apiario_id)
        return qs

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        serializer.save(utente=self.request.user)


class NomadismoEventViewSet(VerificaRiferimentiMixin, viewsets.ModelViewSet):
    """CRUD spostamenti di nomadismo per colonia."""
    serializer_class = NomadismoEventSerializer
    permission_classes = [permissions.IsAuthenticated, IsOwnerOrGroupRole]
    riferimenti = {
        'colonia': SCRITTURA,
        'apiario_origine': SCRITTURA, 'apiario_destinazione': SCRITTURA,
    }
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['data_spostamento']
    ordering = ['-data_spostamento', '-id']

    def get_queryset(self):
        apiari_accessibili = get_apiari_accessibili(self.request.user)
        qs = NomadismoEvent.objects.filter(
            Q(apiario_origine__in=apiari_accessibili) |
            Q(apiario_destinazione__in=apiari_accessibili)
        ).select_related(
            'colonia', 'apiario_origine', 'apiario_destinazione', 'utente',
        ).distinct()
        colonia_id = self.request.query_params.get('colonia')
        if colonia_id:
            qs = qs.filter(colonia_id=colonia_id)
        return qs

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        serializer.save(utente=self.request.user)


# ── Endpoint ML export: dataset per-colonia ─────────────────────────────────

@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def ml_dataset_colonia(request, colonia_id):
    """Esporta la serie storica aggregata di una colonia per training ML.

    Restituisce un dizionario con liste parallele indicizzate per data:
    - controlli (telaini covata/scorte, regina, sciamatura, problemi)
    - pesate melari (kg lordo/netto, tipo, fioritura)
    - smielature (kg attribuiti ai melari della colonia)
    - alimentazioni (tipo, kg)
    - varroa checkpoints (%, metodo, confidenza)
    - trattamenti (tipo, date, blocco covata)
    - meteo giornaliero dell'apiario corrente (last 365d)
    - storico spostamenti nomadismo

    L'unità di osservazione consigliata è settimana-colonia: il consumatore
    aggrega le serie su finestre di 7 giorni.
    """
    apiari_accessibili = get_apiari_accessibili(request.user)
    try:
        colonia = Colonia.objects.select_related('apiario', 'arnia', 'nucleo').get(
            pk=colonia_id, apiario__in=apiari_accessibili,
        )
    except Colonia.DoesNotExist:
        return Response({'detail': 'Colonia non trovata.'}, status=404)

    # Raccolta dati centralizzata: stessa funzione usata dalla pipeline di training
    # (vedi core/ml/dataset.py). Estendere lì, non qui.
    from core.ml.dataset import build_colonia_dataset
    return Response(build_colonia_dataset(colonia))


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def ml_predict_colonia(request, colonia_id):
    """Predizioni predittive per-colonia (pilota: rischio sciamatura).

    Restituisce, per ogni target disponibile, livello/score + confidenza +
    flag dati-scarsi + i fattori che hanno determinato la stima. Vedi
    core/ml/predict.py per l'orchestrazione e core/ml/models/ per i modelli.
    """
    apiari_accessibili = get_apiari_accessibili(request.user)
    try:
        colonia = Colonia.objects.select_related('apiario', 'arnia', 'nucleo').get(
            pk=colonia_id, apiario__in=apiari_accessibili,
        )
    except Colonia.DoesNotExist:
        return Response({'detail': 'Colonia non trovata.'}, status=404)

    from core.ml.predict import predict_colonia
    return Response(predict_colonia(colonia))


# ── Notifiche utente (centro notifiche app) ─────────────────────────────────

class NotificaViewSet(viewsets.ReadOnlyModelViewSet):
    """Centro notifiche dell'utente autenticato.

    GET  /api/v1/notifiche/                 → lista (paginata)
    GET  /api/v1/notifiche/<id>/            → dettaglio (con messaggio_html)
    GET  /api/v1/notifiche/unread_count/    → numero non lette
    POST /api/v1/notifiche/<id>/mark_read/  → marca come letta
    POST /api/v1/notifiche/mark_all_read/   → marca tutte come lette
    """
    serializer_class = NotificaSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Notifica.objects.filter(utente=self.request.user)

    @action(detail=False, methods=['get'], url_path='unread_count')
    def unread_count(self, request):
        count = self.get_queryset().filter(letta=False).count()
        return Response({'unread_count': count})

    @action(detail=True, methods=['post'], url_path='mark_read')
    def mark_read(self, request, pk=None):
        notifica = self.get_object()
        if not notifica.letta:
            notifica.letta = True
            notifica.save(update_fields=['letta'])
        return Response({'status': 'ok'})

    @action(detail=False, methods=['post'], url_path='mark_all_read')
    def mark_all_read(self, request):
        updated = self.get_queryset().filter(letta=False).update(letta=True)
        return Response({'status': 'ok', 'updated': updated})


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def export_dati_excel(request):
    """Esporta i dati dell'utente in un file Excel multi-foglio.

    Query param (tutti opzionali):
    - ``apiario``: id di un apiario accessibile (default: tutti)
    - ``anno``: limita gli eventi datati a quell'anno (default: tutti)
    - ``sezioni``: chiavi separate da virgola (default: tutte),
      vedi ``core.export_excel.SEZIONI_KEYS``
    - ``lang``: ``it`` | ``en`` per intestazioni e nomi dei fogli
    """
    from django.http import HttpResponse
    from core.export_excel import SEZIONI_KEYS, genera_export_excel

    params = request.query_params
    apiario_id = None
    if params.get('apiario'):
        try:
            apiario_id = int(params['apiario'])
        except ValueError:
            return Response({'detail': 'Parametro apiario non valido.'}, status=400)
        if not get_apiari_accessibili(request.user).filter(pk=apiario_id).exists():
            return Response({'detail': 'Apiario non trovato.'}, status=404)

    anno = None
    if params.get('anno'):
        try:
            anno = int(params['anno'])
        except ValueError:
            return Response({'detail': 'Parametro anno non valido.'}, status=400)

    sezioni = None
    if params.get('sezioni'):
        sezioni = [s.strip() for s in params['sezioni'].split(',') if s.strip()]
        sconosciute = [s for s in sezioni if s not in SEZIONI_KEYS]
        if sconosciute or not sezioni:
            return Response(
                {'detail': f"Sezioni non valide: {', '.join(sconosciute)}",
                 'sezioni_valide': SEZIONI_KEYS},
                status=400,
            )

    contenuto = genera_export_excel(
        request.user,
        apiario_id=apiario_id,
        anno=anno,
        sezioni=sezioni,
        lang=params.get('lang', 'it'),
    )
    filename = f"apiary_export_{timezone.localdate():%Y%m%d}.xlsx"
    response = HttpResponse(
        contenuto,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response
