"""Chiamate a Open-Meteo con risposte di errore (issue #5).

Nessuna chiamata di rete: `requests.get` è sempre simulato. Le attese tra
un tentativo e l'altro sono simulate anch'esse (time.sleep patchato).
"""
import logging
from decimal import Decimal
from io import StringIO
from unittest import mock

import requests
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from . import ambiente
from .models import Apiario, DatiMeteo
from .signals import _terreno_async

QUOTE_OK = [500.0, 510.0, 500.0, 490.0, 500.0]  # centro, nord, est, sud, ovest


def _risposta(status_code=200, dati=None, headers=None, json_non_valido=False):
    r = mock.Mock()
    r.status_code = status_code
    r.headers = headers or {}
    r.text = '' if dati is None else str(dati)
    if json_non_valido:
        r.json.side_effect = ValueError('non JSON')
    else:
        r.json.return_value = dati
    return r


def _elevazione(quote=QUOTE_OK):
    return _risposta(200, {'elevation': list(quote)})


def _apiario_con_coordinate(utente, nome='Collina', **campi):
    # Coordinate impostate con update(): i signal post_save non partono e
    # non avviano thread con chiamate HTTP vere.
    apiario = Apiario.objects.create(nome=nome, proprietario=utente)
    Apiario.objects.filter(pk=apiario.pk).update(
        latitudine=Decimal('45.5'), longitudine=Decimal('11.2'), **campi)
    apiario.refresh_from_db()
    return apiario


@mock.patch('core.ambiente.time.sleep')
@mock.patch('core.ambiente.requests.get')
class CalcolaDatiTerrenoTest(TestCase):

    def test_429_poi_successo(self, get, sleep):
        get.side_effect = [_risposta(429), _elevazione()]
        with self.assertLogs('core.ambiente', level='INFO') as log:
            dati = ambiente.calcola_dati_terreno(45.5, 11.2)
        self.assertEqual(dati['altitudine_m'], 500.0)
        self.assertEqual(dati['esposizione'], 'S')
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(ambiente.ATTESA_S)
        self.assertTrue(all(r.levelno == logging.INFO for r in log.records))

    def test_429_persistente_tre_tentativi_e_log_info(self, get, sleep):
        get.return_value = _risposta(429)
        with self.assertLogs('core.ambiente', level='INFO') as log:
            self.assertIsNone(ambiente.calcola_dati_terreno(45.5, 11.2))
        self.assertEqual(get.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5.0, 10.0])
        # Nessun warning: il 429 non deve sembrare un guasto nei log.
        self.assertTrue(all(r.levelno == logging.INFO for r in log.records))
        self.assertIn('dopo 3 tentativi', log.records[-1].getMessage())

    def test_5xx_ritentato_e_segnalato_come_warning(self, get, sleep):
        get.return_value = _risposta(503)
        with self.assertLogs('core.ambiente', level='INFO') as log:
            self.assertIsNone(ambiente.calcola_dati_terreno(45.5, 11.2))
        self.assertEqual(get.call_count, 3)
        self.assertEqual(log.records[-1].levelno, logging.WARNING)

    def test_502_poi_successo(self, get, sleep):
        get.side_effect = [_risposta(502), _risposta(500), _elevazione()]
        self.assertIsNotNone(ambiente.calcola_dati_terreno(45.5, 11.2))
        self.assertEqual(get.call_count, 3)

    def test_timeout_poi_successo(self, get, sleep):
        get.side_effect = [requests.Timeout('lento'), _elevazione()]
        self.assertIsNotNone(ambiente.calcola_dati_terreno(45.5, 11.2))
        self.assertEqual(get.call_count, 2)

    def test_errore_client_non_ritentato(self, get, sleep):
        get.return_value = _risposta(400, {'error': True})
        with self.assertLogs('core.ambiente', level='WARNING'):
            self.assertIsNone(ambiente.calcola_dati_terreno(45.5, 11.2))
        get.assert_called_once()
        sleep.assert_not_called()

    def test_retry_after_rispettato_entro_il_massimo(self, get, sleep):
        get.side_effect = [_risposta(429, headers={'Retry-After': '2'}),
                           _risposta(429, headers={'Retry-After': '3600'}),
                           _elevazione()]
        self.assertIsNotNone(ambiente.calcola_dati_terreno(45.5, 11.2))
        self.assertEqual([c.args[0] for c in sleep.call_args_list],
                         [2.0, ambiente.ATTESA_MAX_S])

    def test_risposte_malformate(self, get, sleep):
        casi = [
            _risposta(200, json_non_valido=True),
            _risposta(200, ['non', 'un', 'dizionario']),
            _risposta(200, {'elevation': [1, 2, 3]}),
            _risposta(200, {'elevation': [1, None, 3, 4, 5]}),
            _risposta(200, {'elevation': 7}),
            _risposta(200, {'elevation': ['a', 'b', 'c', 'd', 'e']}),
        ]
        for risposta in casi:
            get.reset_mock()
            get.side_effect = None
            get.return_value = risposta
            self.assertIsNone(ambiente.calcola_dati_terreno(45.5, 11.2))
            get.assert_called_once()
        sleep.assert_not_called()


@mock.patch('core.ambiente.time.sleep')
@mock.patch('core.ambiente.requests.get')
class AggiornaDatiTerrenoTest(TestCase):

    def setUp(self):
        self.utente = User.objects.create_user('terreno', password='x')

    def test_thread_del_salvataggio_supera_un_429(self, get, sleep):
        apiario = _apiario_con_coordinate(self.utente)
        get.side_effect = [_risposta(429), _elevazione()]
        _terreno_async(apiario.pk, False)
        apiario.refresh_from_db()
        self.assertEqual(apiario.altitudine_m, 500.0)
        self.assertEqual(apiario.esposizione, 'S')

    def test_429_persistente_lascia_i_campi_vuoti(self, get, sleep):
        apiario = _apiario_con_coordinate(self.utente)
        get.return_value = _risposta(429)
        self.assertFalse(ambiente.aggiorna_dati_terreno(apiario))
        apiario.refresh_from_db()
        self.assertIsNone(apiario.altitudine_m)
        self.assertEqual(apiario.esposizione, '')

    def test_comando_completa_solo_gli_apiari_senza_dati(self, get, sleep):
        vuoto = _apiario_con_coordinate(self.utente, 'Vuoto')
        completo = _apiario_con_coordinate(
            self.utente, 'Completo', altitudine_m=123.0, pendenza_gradi=1.0, esposizione='piano')
        Apiario.objects.create(nome='Senza coordinate', proprietario=self.utente)
        get.return_value = _elevazione()

        out = StringIO()
        call_command('aggiorna_dati_terreno', stdout=out)

        get.assert_called_once()  # solo per l'apiario vuoto
        vuoto.refresh_from_db()
        completo.refresh_from_db()
        self.assertEqual(vuoto.altitudine_m, 500.0)
        self.assertEqual(completo.altitudine_m, 123.0)
        self.assertIn('Apiari aggiornati: 1. Già completi: 1. ', out.getvalue())
        self.assertIn('Non calcolati (API non disponibile, da riprovare): 0.', out.getvalue())

    def test_comando_conta_gli_apiari_non_calcolati(self, get, sleep):
        vuoto = _apiario_con_coordinate(self.utente, 'Vuoto')
        get.return_value = _risposta(429)
        out = StringIO()
        call_command('aggiorna_dati_terreno', stdout=out)
        vuoto.refresh_from_db()
        self.assertIsNone(vuoto.altitudine_m)
        self.assertIn('Non calcolati (API non disponibile, da riprovare): 1.', out.getvalue())

        # Al giro successivo, con l'API di nuovo disponibile, lo completa.
        get.return_value = _elevazione()
        call_command('aggiorna_dati_terreno', stdout=StringIO())
        vuoto.refresh_from_db()
        self.assertEqual(vuoto.altitudine_m, 500.0)


class MeteoByLocationTest(TestCase):
    URL = '/api/v1/meteo/'

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(User.objects.create_user('meteo', password='x'))

    def _get(self):
        return self.client.get(self.URL, {'lat': '45.5', 'lon': '11.2'})

    @mock.patch('requests.get')
    def test_errori_del_servizio_diventano_502(self, get):
        casi = [
            requests.Timeout('lento'),
            requests.ConnectionError('giu'),
            _risposta(429),
            _risposta(500),
            _risposta(200, json_non_valido=True),
        ]
        for caso in casi:
            if isinstance(caso, Exception):
                get.side_effect, get.return_value = caso, None
            else:
                get.side_effect, get.return_value = None, caso
            resp = self._get()
            self.assertEqual(resp.status_code, 502, caso)
            self.assertEqual(resp.json(), {'detail': 'Servizio meteo non disponibile.'})

    @mock.patch('requests.get')
    def test_429_registrato_come_info(self, get):
        get.return_value = _risposta(429)
        with self.assertLogs('core.api_views', level='INFO') as log:
            self._get()
        self.assertTrue(all(r.levelno == logging.INFO for r in log.records))

    @mock.patch('requests.get')
    def test_risposta_valida(self, get):
        get.return_value = _risposta(200, {'current': {
            'temperature_2m': 12.5, 'relative_humidity_2m': 70,
            'weather_code': 0, 'is_day': 1}})
        resp = self._get()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['temperature'], 12.5)
        self.assertEqual(resp.json()['description'], 'Cielo sereno')


class MeteoUtilsErroriTest(TestCase):

    def setUp(self):
        cache.clear()
        self.utente = User.objects.create_user('meteoutils', password='x')

    @mock.patch('core.meteo_utils.requests.get')
    def test_429_niente_dati_e_log_info(self, get):
        from .meteo_utils import aggiorna_dati_meteo, aggiorna_previsioni_meteo
        apiario = _apiario_con_coordinate(self.utente)
        get.return_value = _risposta(429)
        with self.assertLogs('core.meteo_utils', level='INFO') as log:
            self.assertIsNone(aggiorna_dati_meteo(apiario))
            self.assertEqual(aggiorna_previsioni_meteo(apiario), [])
        self.assertTrue(all(r.levelno == logging.INFO for r in log.records))
        self.assertFalse(DatiMeteo.objects.exists())

    @mock.patch('core.meteo_utils.requests.get')
    def test_timeout_e_json_non_dizionario(self, get):
        from .meteo_utils import aggiorna_dati_meteo
        apiario = _apiario_con_coordinate(self.utente)
        for caso in (requests.Timeout('lento'), _risposta(200, ['lista'])):
            cache.clear()
            if isinstance(caso, Exception):
                get.side_effect, get.return_value = caso, None
            else:
                get.side_effect, get.return_value = None, caso
            self.assertIsNone(aggiorna_dati_meteo(apiario))

    @mock.patch('core.meteo_archive_utils.requests.get')
    def test_archivio_429_nessuna_riga_e_log_info(self, get):
        from datetime import date, timedelta
        from .meteo_archive_utils import aggiorna_meteo_apiario
        apiario = _apiario_con_coordinate(self.utente)
        get.return_value = _risposta(429)
        oggi = date.today()
        with self.assertLogs('core.meteo_archive_utils', level='INFO') as log:
            esito = aggiorna_meteo_apiario(apiario, oggi - timedelta(days=10), oggi - timedelta(days=1))
        self.assertEqual((esito['archive'], esito['forecast']), (0, 0))
        self.assertTrue(all(r.levelno == logging.INFO for r in log.records))


class ComandoAggiornaMeteoTest(TestCase):

    def setUp(self):
        cache.clear()

    @mock.patch('core.management.commands.aggiorna_meteo.time.sleep')
    @mock.patch('core.meteo_utils._fetch_open_meteo')
    def test_pausa_dopo_dieci_apiari_senza_errori(self, fetch, sleep):
        # Prima della correzione mancava `import time`: NameError al decimo apiario.
        utente = User.objects.create_user('cron', password='x')
        for i in range(12):
            _apiario_con_coordinate(utente, f'A{i}')
        fetch.return_value = {'current': {'temperature_2m': 10, 'weather_code': 1, 'is_day': 1},
                              'hourly': {'time': []}}
        out = StringIO()
        call_command('aggiorna_meteo', stdout=out)
        self.assertIn('Aggiornati dati meteo per 12 apiari.', out.getvalue())
        sleep.assert_called_once_with(2)
