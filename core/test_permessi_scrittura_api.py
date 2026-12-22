"""Controllo dei permessi in scrittura sui riferimenti inviati alle API.

Per ogni endpoint che riceve arnie, colonie, apiari, melari, smielature ecc.
nel body: chi non ha permesso di scrittura su quell'apiario (estraneo o
membro del gruppo con ruolo viewer) viene rifiutato e nulla viene salvato;
proprietario e membro con ruolo editor continuano a poter scrivere.
In modifica (PUT e PATCH) non si puo' spostare un oggetto su un riferimento
non scrivibile, e il PUT con gli stessi riferimenti (sincronizzazione dei
controlli fatti offline dall'app) continua a funzionare.

Eseguire con:  python manage.py test core.test_permessi_scrittura_api
"""

from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from .models import (
    Alimentazione, AnalisiTelaino, Apiario, Arnia, Attrezzatura, Cliente,
    Colonia, ContenitoreStoccaggio, ControlloArnia, ControlloNucleo, Fioritura,
    Gruppo, Invasettamento, Maturatore, ManutenzioneAttrezzatura, Melario,
    MembroGruppo, NomadismoEvent, Nucleo, Pagamento, PesataMelario, QuotaUtente,
    Regina, Smielatura, SpesaAttrezzatura, StoriaRegine, VarroaCheckpoint,
    Vendita,
)

OGGI = date(2026, 6, 1).isoformat()
RIFIUTATO = (400, 403)
PW = 'x-test-pw-123'


class _Base(TestCase):

    def setUp(self):
        self.proprietario = User.objects.create_user('perm_prop', password=PW)
        self.editor = User.objects.create_user('perm_editor', password=PW)
        self.viewer = User.objects.create_user('perm_viewer', password=PW)
        self.estraneo = User.objects.create_user('perm_estraneo', password=PW)

        self.gruppo = Gruppo.objects.create(nome='Gruppo perm', creatore=self.proprietario)
        MembroGruppo.objects.create(utente=self.proprietario, gruppo=self.gruppo, ruolo='admin')
        MembroGruppo.objects.create(utente=self.editor, gruppo=self.gruppo, ruolo='editor')
        MembroGruppo.objects.create(utente=self.viewer, gruppo=self.gruppo, ruolo='viewer')

        # Apiario del proprietario condiviso col gruppo (niente coordinate:
        # i segnali lancerebbero le chiamate meteo verso servizi esterni)
        self.apiario = Apiario.objects.create(
            nome='Apiario perm', posizione='Prova', proprietario=self.proprietario,
            gruppo=self.gruppo, condiviso_con_gruppo=True)
        self.arnia = Arnia.objects.create(
            apiario=self.apiario, numero=1, data_installazione=date(2026, 3, 1))
        self.colonia = self._colonia(self.apiario, self.proprietario, self.arnia)
        self.melario = Melario.objects.create(
            colonia=self.colonia, posizione=1, data_posizionamento=date(2026, 5, 1))
        self.smielatura = Smielatura.objects.create(
            apiario=self.apiario, data=date(2026, 5, 20), quantita_miele=Decimal('100'),
            tipo_miele='Acacia', utente=self.proprietario)

        # Apiari propri di estraneo e viewer (per le modifiche e i riferimenti misti)
        self.apiario_x = Apiario.objects.create(
            nome='Apiario estraneo', posizione='Altrove', proprietario=self.estraneo)
        self.arnia_x = Arnia.objects.create(
            apiario=self.apiario_x, numero=1, data_installazione=date(2026, 3, 1))
        self.colonia_x = self._colonia(self.apiario_x, self.estraneo, self.arnia_x)
        self.apiario_v = Apiario.objects.create(
            nome='Apiario viewer', posizione='Altrove', proprietario=self.viewer)

        self.api = APIClient()
        self._n = 100

    def _colonia(self, apiario, utente, arnia=None):
        return Colonia.objects.create(
            apiario=apiario, arnia=arnia, utente=utente, data_inizio=date(2026, 3, 1))

    def _arnia_libera(self, apiario):
        self._n += 1
        return Arnia.objects.create(
            apiario=apiario, numero=self._n, data_installazione=date(2026, 3, 1))

    def come(self, utente):
        self.api.force_authenticate(user=utente)
        return self.api

    def post(self, utente, url, dati):
        return self.come(utente).post(url, dati, format='json')

    def patch(self, utente, url, dati):
        return self.come(utente).patch(url, dati, format='json')

    def put(self, utente, url, dati):
        return self.come(utente).put(url, dati, format='json')


class CreazioneRiferimentiApiarioTests(_Base):
    """POST su ogni endpoint con riferimenti all'apiario del proprietario."""

    def _endpoint(self):
        ap = self.apiario
        return [
            ('/api/v1/controlli/', ControlloArnia, lambda: {
                'colonia': self.colonia.pk, 'arnia': self.arnia.pk, 'data': OGGI,
                'telaini_scorte': 3, 'telaini_covata': 4}),
            ('/api/v1/controlli/', ControlloArnia, lambda: {
                'arnia': self.arnia.pk, 'data': OGGI,
                'telaini_scorte': 3, 'telaini_covata': 4}),
            ('/api/v1/controlli/', ControlloArnia, lambda: {
                'colonia': self.colonia.pk, 'data': OGGI,
                'telaini_scorte': 3, 'telaini_covata': 4}),
            ('/api/v1/nuclei/', Nucleo, lambda: {
                'apiario': ap.pk, 'numero': 7, 'data_installazione': OGGI}),
            ('/api/v1/colonie/', Colonia, lambda: {
                'arnia': self._arnia_libera(ap).pk, 'data_inizio': OGGI}),
            ('/api/v1/regine/', Regina, lambda: {
                'colonia': self._colonia(ap, self.proprietario).pk,
                'data_introduzione': OGGI}),
            ('/api/v1/regine/', Regina, lambda: {
                'arnia': self._arnia_libera(ap).pk, 'data_introduzione': OGGI}),
            ('/api/v1/storia-regine/', StoriaRegine, lambda: {
                'colonia': self.colonia.pk, 'regina': Regina.objects.create(
                    colonia=self._colonia(ap, self.proprietario),
                    data_introduzione=date(2026, 3, 1)).pk,
                'data_inizio': OGGI}),
            ('/api/v1/melari/', Melario, lambda: {
                'colonia': self.colonia.pk, 'posizione': 2, 'data_posizionamento': OGGI}),
            ('/api/v1/smielature/', Smielatura, lambda: {
                'apiario': ap.pk, 'data': OGGI, 'quantita_miele': '10',
                'tipo_miele': 'Millefiori'}),
            ('/api/v1/fioriture/', Fioritura, lambda: {
                'apiario': ap.pk, 'pianta': 'Acacia', 'data_inizio': OGGI,
                'latitudine': '45.10000000', 'longitudine': '11.10000000'}),
            ('/api/v1/varroa-checkpoints/', VarroaCheckpoint, lambda: {
                'colonia': self.colonia.pk, 'data_campionamento': OGGI,
                'metodo': 'lavaggio_alcolico', 'api_campionate': 300, 'acari_contati': 6}),
            ('/api/v1/pesate-melari/', PesataMelario, lambda: {
                'melario': self.melario.pk, 'data': OGGI, 'tipo': 'rimozione',
                'peso_lordo_kg': '20.00', 'tara_kg': '8.00'}),
            ('/api/v1/alimentazioni/', Alimentazione, lambda: {
                'colonia': self.colonia.pk, 'data': OGGI, 'quantita_kg': '1.50'}),
            ('/api/v1/nomadismi/', NomadismoEvent, lambda: {
                'colonia': self.colonia.pk, 'apiario_origine': ap.pk,
                'apiario_destinazione': ap.pk, 'data_spostamento': OGGI}),
            ('/api/v1/analisi-telaini/', AnalisiTelaino, lambda: {
                'arnia': self.arnia.pk, 'numero_telaino': 1, 'facciata': 'A'}),
            ('/api/v1/maturatori/', Maturatore, lambda: {
                'nome': 'Mat', 'capacita_kg': '50', 'kg_attuali': '5',
                'tipo_miele': 'Acacia', 'smielatura': self.smielatura.pk,
                'data_inizio': OGGI}),
            ('/api/v1/invasettamenti/', Invasettamento, lambda: {
                'data': OGGI, 'smielatura': self.smielatura.pk, 'tipo_miele': 'Acacia',
                'formato_vasetto': 500, 'numero_vasetti': 2}),
        ]

    def test_estraneo_e_viewer_rifiutati(self):
        for url, modello, dati in self._endpoint():
            for utente in (self.estraneo, self.viewer):
                with self.subTest(url=url, utente=utente.username):
                    payload = dati()
                    prima = modello.objects.count()
                    resp = self.post(utente, url, payload)
                    self.assertIn(resp.status_code, RIFIUTATO, resp.content)
                    self.assertEqual(modello.objects.count(), prima)

    def test_proprietario_ed_editor_ammessi(self):
        for url, modello, dati in self._endpoint():
            for utente in (self.proprietario, self.editor):
                with self.subTest(url=url, utente=utente.username):
                    prima = modello.objects.count()
                    resp = self.post(utente, url, dati())
                    self.assertEqual(resp.status_code, 201, resp.content)
                    self.assertEqual(modello.objects.count(), prima + 1)

    def test_rifiuto_e_403_per_il_viewer(self):
        resp = self.post(self.viewer, '/api/v1/controlli/', {
            'colonia': self.colonia.pk, 'data': OGGI,
            'telaini_scorte': 3, 'telaini_covata': 4})
        self.assertEqual(resp.status_code, 403)

    def test_regina_non_crea_colonia_nell_arnia_altrui(self):
        arnia = self._arnia_libera(self.apiario)
        resp = self.post(self.estraneo, '/api/v1/regine/', {
            'arnia': arnia.pk, 'data_introduzione': OGGI})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(Colonia.objects.filter(arnia=arnia).exists())

    def test_regina_madre_altrui_rifiutata(self):
        madre = Regina.objects.create(colonia=self.colonia, data_introduzione=date(2026, 3, 1))
        resp = self.post(self.estraneo, '/api/v1/regine/', {
            'colonia': self._colonia(self.apiario_x, self.estraneo).pk,
            'data_introduzione': OGGI, 'regina_madre': madre.pk})
        self.assertEqual(resp.status_code, 403)
        # Il viewer del gruppo puo' indicarla: e' solo un riferimento in lettura
        resp = self.post(self.viewer, '/api/v1/regine/', {
            'colonia': self._colonia(self.apiario_v, self.viewer).pk,
            'data_introduzione': OGGI, 'regina_madre': madre.pk})
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_controllo_misto_colonia_propria_arnia_altrui(self):
        prima = ControlloArnia.objects.count()
        resp = self.post(self.estraneo, '/api/v1/controlli/', {
            'colonia': self.colonia_x.pk, 'arnia': self.arnia.pk, 'data': OGGI,
            'telaini_scorte': 3, 'telaini_covata': 4})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(ControlloArnia.objects.count(), prima)

    def test_smielatura_propria_con_melario_in_sola_lettura(self):
        resp = self.post(self.viewer, '/api/v1/smielature/', {
            'apiario': self.apiario_v.pk, 'data': OGGI, 'quantita_miele': '10',
            'tipo_miele': 'Millefiori', 'melari': [self.melario.pk]})
        self.assertEqual(resp.status_code, 403)
        self.melario.refresh_from_db()
        self.assertEqual(self.melario.stato, 'posizionato')

    def test_nomadismo_verso_apiario_altrui(self):
        resp = self.post(self.estraneo, '/api/v1/nomadismi/', {
            'colonia': self.colonia_x.pk, 'apiario_origine': self.apiario_x.pk,
            'apiario_destinazione': self.apiario.pk, 'data_spostamento': OGGI})
        self.assertEqual(resp.status_code, 403)

    def test_controllo_nucleo_su_colonia_altrui(self):
        nucleo = Nucleo.objects.create(
            apiario=self.apiario_x, numero=1, data_installazione=date(2026, 3, 1))
        resp = self.post(self.estraneo, f'/api/v1/nuclei/{nucleo.pk}/controlli/', {
            'data': OGGI, 'colonia': self.colonia.pk})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(ControlloNucleo.objects.exists())
        resp = self.post(self.estraneo, f'/api/v1/nuclei/{nucleo.pk}/controlli/', {
            'data': OGGI})
        self.assertEqual(resp.status_code, 201, resp.content)


class ModificaControlliTests(_Base):
    """PUT e PATCH sui controlli, compresa la sincronizzazione dell'app."""

    def setUp(self):
        super().setUp()
        self.controllo = ControlloArnia.objects.create(
            colonia=self.colonia, arnia=self.arnia, utente=self.proprietario,
            data=date(2026, 5, 10), telaini_scorte=3, telaini_covata=4)
        self.controllo_x = ControlloArnia.objects.create(
            colonia=self.colonia_x, arnia=self.arnia_x, utente=self.estraneo,
            data=date(2026, 5, 10), telaini_scorte=2, telaini_covata=2)

    def _completo(self, colonia, arnia):
        return {'colonia': colonia.pk, 'arnia': arnia.pk, 'data': '2026-05-10',
                'telaini_scorte': 5, 'telaini_covata': 6, 'note': 'sync'}

    def test_estraneo_non_sposta_il_proprio_controllo_sull_altrui(self):
        url = f'/api/v1/controlli/{self.controllo_x.pk}/'
        for metodo, dati in (
                (self.patch, {'colonia': self.colonia.pk}),
                (self.patch, {'arnia': self.arnia.pk}),
                (self.put, self._completo(self.colonia, self.arnia))):
            with self.subTest(dati=dati):
                resp = metodo(self.estraneo, url, dati)
                self.assertEqual(resp.status_code, 403, resp.content)
                self.controllo_x.refresh_from_db()
                self.assertEqual(self.controllo_x.colonia_id, self.colonia_x.pk)
                self.assertEqual(self.controllo_x.arnia_id, self.arnia_x.pk)
                self.assertEqual(self.controllo_x.telaini_scorte, 2)

    def test_estraneo_non_modifica_il_controllo_altrui(self):
        resp = self.patch(self.estraneo, f'/api/v1/controlli/{self.controllo.pk}/',
                          {'note': 'x'})
        self.assertEqual(resp.status_code, 404)

    def test_put_di_sincronizzazione_proprietario(self):
        resp = self.put(self.proprietario, f'/api/v1/controlli/{self.controllo.pk}/',
                        self._completo(self.colonia, self.arnia))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.controllo.refresh_from_db()
        self.assertEqual(self.controllo.telaini_scorte, 5)

    def test_put_e_patch_editor(self):
        url = f'/api/v1/controlli/{self.controllo.pk}/'
        resp = self.put(self.editor, url, self._completo(self.colonia, self.arnia))
        self.assertEqual(resp.status_code, 200, resp.content)
        resp = self.patch(self.editor, url, {'note': 'editor'})
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_editor_sposta_su_altra_colonia_scrivibile(self):
        colonia2 = self._colonia(self.apiario, self.proprietario, self._arnia_libera(self.apiario))
        resp = self.patch(self.editor, f'/api/v1/controlli/{self.controllo.pk}/',
                          {'colonia': colonia2.pk})
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_viewer_non_modifica(self):
        resp = self.patch(self.viewer, f'/api/v1/controlli/{self.controllo.pk}/',
                          {'note': 'viewer'})
        self.assertEqual(resp.status_code, 403)

    def test_controllo_legacy_con_riferimento_non_scrivibile_resta_modificabile(self):
        # Riferimento gia' presente sull'oggetto (es. colonia poi spostata):
        # rimandarlo uguale nel PUT non va rifiutato.
        controllo = ControlloArnia.objects.create(
            colonia=self.colonia_x, arnia=self.arnia, utente=self.estraneo,
            data=date(2026, 5, 11), telaini_scorte=1, telaini_covata=1)
        resp = self.put(self.estraneo, f'/api/v1/controlli/{controllo.pk}/',
                        self._completo(self.colonia_x, self.arnia))
        self.assertEqual(resp.status_code, 200, resp.content)


class ModificaAltriEndpointTests(_Base):

    def test_patch_su_riferimento_altrui_rifiutato(self):
        nucleo_x = Nucleo.objects.create(
            apiario=self.apiario_x, numero=1, data_installazione=date(2026, 3, 1))
        melario_x = Melario.objects.create(
            colonia=self.colonia_x, posizione=1, data_posizionamento=date(2026, 5, 1))
        alim_x = Alimentazione.objects.create(
            colonia=self.colonia_x, data=date(2026, 5, 1), quantita_kg=Decimal('1'),
            utente=self.estraneo)
        casi = [
            (f'/api/v1/arnie/{self.arnia_x.pk}/', {'apiario': self.apiario.pk},
             lambda: Arnia.objects.get(pk=self.arnia_x.pk).apiario_id, self.apiario_x.pk),
            (f'/api/v1/nuclei/{nucleo_x.pk}/', {'apiario': self.apiario.pk},
             lambda: Nucleo.objects.get(pk=nucleo_x.pk).apiario_id, self.apiario_x.pk),
            (f'/api/v1/melari/{melario_x.pk}/', {'colonia': self.colonia.pk},
             lambda: Melario.objects.get(pk=melario_x.pk).colonia_id, self.colonia_x.pk),
            (f'/api/v1/alimentazioni/{alim_x.pk}/', {'colonia': self.colonia.pk},
             lambda: Alimentazione.objects.get(pk=alim_x.pk).colonia_id, self.colonia_x.pk),
        ]
        for url, dati, leggi, atteso in casi:
            with self.subTest(url=url):
                resp = self.patch(self.estraneo, url, dati)
                self.assertIn(resp.status_code, RIFIUTATO, resp.content)
                self.assertEqual(leggi(), atteso)

    def test_sposta_colonia_in_arnia_altrui(self):
        arnia = self._arnia_libera(self.apiario)
        url = f'/api/v1/colonie/{self.colonia_x.pk}/sposta_contenitore/'
        resp = self.post(self.estraneo, url, {'arnia': arnia.pk})
        self.assertEqual(resp.status_code, 403)
        self.colonia_x.refresh_from_db()
        self.assertEqual(self.colonia_x.apiario_id, self.apiario_x.pk)
        # Nella propria arnia libera si puo'
        resp = self.post(self.estraneo, url, {'arnia': self._arnia_libera(self.apiario_x).pk})
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_editor_sposta_colonia_del_gruppo(self):
        url = f'/api/v1/colonie/{self.colonia.pk}/sposta_contenitore/'
        resp = self.post(self.editor, url, {'arnia': self._arnia_libera(self.apiario).pk})
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_viewer_non_modifica_ne_cancella_alimentazioni_del_gruppo(self):
        alim = Alimentazione.objects.create(
            colonia=self.colonia, data=date(2026, 5, 1), quantita_kg=Decimal('1'),
            utente=self.proprietario)
        url = f'/api/v1/alimentazioni/{alim.pk}/'
        self.assertEqual(self.patch(self.viewer, url, {'note': 'v'}).status_code, 403)
        self.assertEqual(self.come(self.viewer).delete(url).status_code, 403)
        self.assertEqual(self.patch(self.editor, url, {'note': 'e'}).status_code, 200)

    def test_viewer_non_modifica_nuclei_del_gruppo(self):
        nucleo = Nucleo.objects.create(
            apiario=self.apiario, numero=3, data_installazione=date(2026, 3, 1))
        url = f'/api/v1/nuclei/{nucleo.pk}/'
        self.assertEqual(self.patch(self.viewer, url, {'note': 'v'}).status_code, 403)
        self.assertEqual(self.patch(self.editor, url, {'note': 'e'}).status_code, 200)


class RiferimentiGruppoECantinaTests(_Base):
    """Gruppi, attrezzature, clienti e cantina."""

    def setUp(self):
        super().setUp()
        self.gruppo_x = Gruppo.objects.create(nome='Gruppo altrui', creatore=self.estraneo)
        MembroGruppo.objects.create(utente=self.estraneo, gruppo=self.gruppo_x, ruolo='admin')

    def test_gruppo_non_proprio_rifiutato(self):
        casi = [
            ('/api/v1/pagamenti/', Pagamento, lambda u: {
                'utente': u.pk, 'importo': '10.00', 'data': OGGI,
                'descrizione': 'Quota', 'gruppo': self.gruppo.pk}),
            ('/api/v1/clienti/', Cliente, lambda u: {
                'nome': 'Cliente', 'gruppo': self.gruppo.pk}),
            ('/api/v1/vendite/', Vendita, lambda u: {
                'data': OGGI, 'gruppo': self.gruppo.pk}),
            ('/api/v1/attrezzature/', Attrezzatura, lambda u: {
                'nome': 'Smielatore', 'gruppo': self.gruppo.pk,
                'condiviso_con_gruppo': True}),
            ('/api/v1/attrezzature/', Attrezzatura, lambda u: {
                'nome': 'Smielatore', 'apiario': self.apiario.pk}),
        ]
        for url, modello, dati in casi:
            with self.subTest(url=url, dati=dati(self.estraneo)):
                prima = modello.objects.count()
                resp = self.post(self.estraneo, url, dati(self.estraneo))
                self.assertEqual(resp.status_code, 403, resp.content)
                self.assertEqual(modello.objects.count(), prima)
                # Il membro del gruppo con ruolo editor puo'
                resp = self.post(self.editor, url, dati(self.editor))
                self.assertEqual(resp.status_code, 201, resp.content)

    def test_apiario_assegnato_a_gruppo_altrui(self):
        resp = self.post(self.estraneo, '/api/v1/apiari/', {
            'nome': 'Nuovo', 'posizione': 'X', 'gruppo': self.gruppo.pk,
            'condiviso_con_gruppo': True, 'monitoraggio_meteo': False})
        self.assertEqual(resp.status_code, 403, resp.content)
        resp = self.patch(self.estraneo, f'/api/v1/apiari/{self.apiario_x.pk}/', {
            'gruppo': self.gruppo.pk, 'condiviso_con_gruppo': True})
        self.assertEqual(resp.status_code, 403, resp.content)
        self.apiario_x.refresh_from_db()
        self.assertIsNone(self.apiario_x.gruppo_id)
        resp = self.patch(self.estraneo, f'/api/v1/apiari/{self.apiario_x.pk}/', {
            'gruppo': self.gruppo_x.pk, 'condiviso_con_gruppo': True})
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_attrezzatura_altrui_rifiutata(self):
        attr = Attrezzatura.objects.create(nome='Leva', proprietario=self.proprietario)
        casi = [
            ('/api/v1/spese-attrezzatura/', SpesaAttrezzatura, {
                'attrezzatura': attr.pk, 'tipo': 'riparazione', 'descrizione': 'x',
                'importo': '5.00', 'data': OGGI}),
            ('/api/v1/manutenzioni/', ManutenzioneAttrezzatura, {
                'attrezzatura': attr.pk, 'data_programmata': OGGI, 'descrizione': 'x'}),
        ]
        for url, modello, dati in casi:
            with self.subTest(url=url):
                prima = modello.objects.count()
                resp = self.post(self.estraneo, url, dati)
                self.assertEqual(resp.status_code, 403, resp.content)
                self.assertEqual(modello.objects.count(), prima)
                resp = self.post(self.proprietario, url, dati)
                self.assertEqual(resp.status_code, 201, resp.content)
        resp = self.patch(self.estraneo, f'/api/v1/arnie/{self.arnia_x.pk}/',
                          {'attrezzatura': attr.pk})
        self.assertEqual(resp.status_code, 403, resp.content)

    def test_vendita_con_cliente_altrui(self):
        cliente = Cliente.objects.create(nome='Privato', utente=self.proprietario)
        resp = self.post(self.estraneo, '/api/v1/vendite/', {
            'data': OGGI, 'cliente': cliente.pk})
        self.assertEqual(resp.status_code, 403, resp.content)
        resp = self.post(self.proprietario, '/api/v1/vendite/', {
            'data': OGGI, 'cliente': cliente.pk})
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_contenitore_e_maturatore_altrui(self):
        mat = Maturatore.objects.create(
            nome='M', capacita_kg=Decimal('50'), kg_attuali=Decimal('10'),
            tipo_miele='Acacia', data_inizio=date(2026, 5, 21), utente=self.proprietario)
        cont = ContenitoreStoccaggio.objects.create(
            nome='C', capacita_kg=Decimal('20'), kg_attuali=Decimal('20'),
            tipo_miele='Acacia', data_riempimento=date(2026, 5, 22),
            utente=self.proprietario)
        resp = self.post(self.estraneo, '/api/v1/contenitori-stoccaggio/', {
            'nome': 'X', 'capacita_kg': '10', 'tipo_miele': 'Acacia',
            'data_riempimento': OGGI, 'maturatore': mat.pk})
        self.assertEqual(resp.status_code, 403, resp.content)
        resp = self.post(self.estraneo, '/api/v1/invasettamenti/', {
            'data': OGGI, 'contenitore': cont.pk, 'tipo_miele': 'Acacia',
            'formato_vasetto': 500, 'numero_vasetti': 2})
        self.assertEqual(resp.status_code, 403, resp.content)
        cont.refresh_from_db()
        self.assertEqual(cont.kg_attuali, Decimal('20'))
        resp = self.post(self.proprietario, '/api/v1/invasettamenti/', {
            'data': OGGI, 'contenitore': cont.pk, 'tipo_miele': 'Acacia',
            'formato_vasetto': 500, 'numero_vasetti': 2})
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_quota_spostata_su_gruppo_non_amministrato(self):
        quota = QuotaUtente.objects.create(
            utente=self.estraneo, gruppo=self.gruppo_x, percentuale=Decimal('50'))
        resp = self.patch(self.estraneo, f'/api/v1/quote/{quota.pk}/',
                          {'gruppo': self.gruppo.pk})
        self.assertEqual(resp.status_code, 403, resp.content)
        quota.refresh_from_db()
        self.assertEqual(quota.gruppo_id, self.gruppo_x.pk)
