"""Apiario pubblico visto da chi non e' proprietario ne' membro del gruppo.

Pagina web: niente note dell'ultimo controllo nella piantina, niente note
dell'apiario, sola lettura. API: il dettaglio dell'apiario e l'elenco delle
arnie arrivano senza note (e senza gruppo); la posizione resta invariata.
Proprietario e membri del gruppo continuano a vedere tutto.

Eseguire con:  python manage.py test core.test_apiario_pubblico_visitatore
"""

import json
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Apiario, Arnia, Colonia, ControlloArnia, Gruppo, MembroGruppo


NOTA_APIARIO = 'NOTA-APIARIO-RISERVATA'
NOTA_ARNIA = 'NOTA-ARNIA-RISERVATA'
NOTA_CONTROLLO = 'NOTA-CONTROLLO-RISERVATA'


class ApiarioPubblicoVisitatoreTests(TestCase):

    def setUp(self):
        self.proprietario = User.objects.create_user(
            username='prop_prova', password='x-test-pw-123')
        self.collaboratore = User.objects.create_user(
            username='collab_prova', password='x-test-pw-123')
        self.estraneo = User.objects.create_user(
            username='estraneo_prova', password='x-test-pw-123')

        self.gruppo = Gruppo.objects.create(nome='Gruppo prova', creatore=self.proprietario)
        MembroGruppo.objects.create(
            utente=self.collaboratore, gruppo=self.gruppo, ruolo='viewer')

        # Pubblico sulla mappa e condiviso col gruppo
        self.apiario = Apiario.objects.create(
            nome='Apiario pubblico', proprietario=self.proprietario,
            posizione='Localita prova', note=NOTA_APIARIO,
            gruppo=self.gruppo, condiviso_con_gruppo=True,
            visibilita_mappa='pubblico')
        # Coordinate con update(): i segnali di save() lancerebbero in un
        # thread le chiamate meteo e terreno verso servizi esterni
        Apiario.objects.filter(pk=self.apiario.pk).update(
            latitudine='45.123456', longitudine='11.654321')
        self.apiario.refresh_from_db()
        self.arnia = Arnia.objects.create(
            apiario=self.apiario, numero=1, data_installazione=date(2026, 3, 1),
            note=NOTA_ARNIA)
        colonia = Colonia.objects.create(
            apiario=self.apiario, arnia=self.arnia, utente=self.proprietario,
            data_inizio=date(2026, 3, 1))
        ControlloArnia.objects.create(
            colonia=colonia, arnia=self.arnia, utente=self.proprietario,
            data=timezone.now().date() - timedelta(days=2),
            telaini_scorte=3, telaini_covata=4, note=NOTA_CONTROLLO)

    def _aggiorna(self, **campi):
        # update() e non save(): vedi il commento in setUp
        Apiario.objects.filter(pk=self.apiario.pk).update(**campi)

    # --- Pagina web ---

    def _pagina(self, utente):
        self.client.force_login(utente)
        resp = self.client.get(reverse('visualizza_apiario', args=[self.apiario.pk]))
        self.assertEqual(resp.status_code, 200)
        return resp

    def _nota_piantina(self, resp):
        dati = json.loads(resp.context['arnie_map_data'])
        return dati[str(self.arnia.pk)]['note']

    def test_web_estraneo_non_vede_le_note(self):
        resp = self._pagina(self.estraneo)
        self.assertEqual(self._nota_piantina(resp), '')
        self.assertNotContains(resp, NOTA_CONTROLLO)
        self.assertNotContains(resp, NOTA_APIARIO)
        self.assertFalse(resp.context['mostra_note'])

    def test_web_estraneo_resta_in_sola_lettura(self):
        resp = self._pagina(self.estraneo)
        self.assertFalse(resp.context['can_edit'])
        self.assertFalse(resp.context['is_proprietario'])

    def test_web_estraneo_su_apiario_pubblico_senza_gruppo(self):
        self._aggiorna(gruppo=None, condiviso_con_gruppo=False)
        resp = self._pagina(self.estraneo)
        self.assertEqual(self._nota_piantina(resp), '')
        self.assertNotContains(resp, NOTA_APIARIO)
        self.assertFalse(resp.context['can_edit'])

    def test_web_proprietario_vede_le_note(self):
        resp = self._pagina(self.proprietario)
        self.assertEqual(self._nota_piantina(resp), NOTA_CONTROLLO)
        self.assertContains(resp, NOTA_APIARIO)
        self.assertTrue(resp.context['can_edit'])

    def test_web_membro_del_gruppo_vede_le_note(self):
        resp = self._pagina(self.collaboratore)
        self.assertEqual(self._nota_piantina(resp), NOTA_CONTROLLO)
        self.assertContains(resp, NOTA_APIARIO)

    def test_web_membro_su_apiario_visibile_al_gruppo_non_condiviso(self):
        self._aggiorna(condiviso_con_gruppo=False, visibilita_mappa='gruppo')
        resp = self._pagina(self.collaboratore)
        self.assertEqual(self._nota_piantina(resp), NOTA_CONTROLLO)

    # --- API ---

    def _api(self, utente, suffisso=''):
        client = APIClient()
        client.force_authenticate(utente)
        resp = client.get(f'/api/v1/apiari/{self.apiario.pk}/{suffisso}')
        self.assertEqual(resp.status_code, 200)
        return resp.data

    def test_api_estraneo_dettaglio_ridotto(self):
        dati = self._api(self.estraneo)
        self.assertNotIn('note', dati)
        self.assertNotIn('gruppo', dati)
        # Posizione invariata (usata dall'app per il meteo dell'apiario)
        self.assertEqual(dati['posizione'], 'Localita prova')
        self.assertIsNotNone(dati['latitudine'])
        self.assertIsNotNone(dati['longitudine'])
        self.assertEqual(dati['nome'], 'Apiario pubblico')
        self.assertEqual(dati['proprietario_username'], 'prop_prova')
        self.assertNotIn(NOTA_APIARIO, json.dumps(dati, default=str))

    def test_api_proprietario_e_membro_dettaglio_completo(self):
        for utente in (self.proprietario, self.collaboratore):
            dati = self._api(utente)
            self.assertEqual(dati['note'], NOTA_APIARIO)
            self.assertEqual(dati['gruppo'], self.gruppo.pk)

    def test_api_arnie_senza_note_per_estraneo(self):
        dati = self._api(self.estraneo, 'arnie/')
        self.assertEqual(len(dati), 1)
        self.assertNotIn('note', dati[0])
        self.assertEqual(dati[0]['numero'], 1)

    def test_api_arnie_con_note_per_proprietario_e_membro(self):
        for utente in (self.proprietario, self.collaboratore):
            dati = self._api(utente, 'arnie/')
            self.assertEqual(dati[0]['note'], NOTA_ARNIA)

    def test_api_estraneo_su_apiario_privato_non_lo_trova(self):
        self._aggiorna(visibilita_mappa='privato')
        client = APIClient()
        client.force_authenticate(self.estraneo)
        resp = client.get(f'/api/v1/apiari/{self.apiario.pk}/')
        self.assertEqual(resp.status_code, 404)
