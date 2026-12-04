"""Rinnovo del token JWT (/api/v1/token/refresh/), issue #8.

Con ROTATE_REFRESH_TOKENS e BLACKLIST_AFTER_ROTATION ogni rinnovo mette in
blacklist il token usato e ne emette uno nuovo. I casi in cui il token non
si puo' rinnovare (gia' usato, scaduto, malformato, utente eliminato, refresh
concorrente con lo stesso token) devono dare 401, cosi' l'app manda al login.
Solo gli errori davvero imprevisti restano 500, con il traceback nel log.

Eseguire con:  python manage.py test core.test_token_refresh
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.db import IntegrityError, OperationalError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken, OutstandingToken,
)
from rest_framework_simplejwt.tokens import RefreshToken


URL = '/api/v1/token/refresh/'


class TokenRefreshTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username='refresh_prova', password='x-test-pw-123')
        self.client = APIClient()

    def _refresh(self, token):
        return self.client.post(URL, {'refresh': str(token)}, format='json')

    def assert_401(self, response, frammento=None):
        self.assertEqual(response.status_code, 401, response.content)
        data = response.json()
        self.assertEqual(data.get('code'), 'token_not_valid')
        self.assertIn('login', data['detail'])
        if frammento:
            self.assertIn(frammento, data['detail'])

    # --- casi normali ---

    def test_rinnovo_valido_ruota_il_token(self):
        vecchio = RefreshToken.for_user(self.user)
        response = self._refresh(vecchio)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertIn('access', data)
        self.assertIn('refresh', data)
        self.assertNotEqual(data['refresh'], str(vecchio))
        self.assertTrue(
            BlacklistedToken.objects.filter(token__jti=vecchio['jti']).exists())

        # Il token nuovo funziona a sua volta
        self.assertEqual(self._refresh(data['refresh']).status_code, 200)

    def test_campo_refresh_mancante_400(self):
        response = self.client.post(URL, {}, format='json')
        self.assertEqual(response.status_code, 400)

    # --- token non rinnovabile: 401 ---

    def test_token_gia_ruotato_401(self):
        vecchio = RefreshToken.for_user(self.user)
        self.assertEqual(self._refresh(vecchio).status_code, 200)
        # Seconda richiesta con lo stesso token, dopo la rotazione
        self.assert_401(self._refresh(vecchio))

    def test_token_in_blacklist_401(self):
        token = RefreshToken.for_user(self.user)
        token.blacklist()
        self.assert_401(self._refresh(token))

    def test_token_malformato_401(self):
        self.assert_401(self._refresh('non-e-un-token'))
        self.assert_401(self._refresh('aaa.bbb.ccc'))

    def test_token_con_firma_alterata_401(self):
        token = str(RefreshToken.for_user(self.user))
        header, payload, firma = token.split('.')
        firma = ('A' if firma[0] != 'A' else 'B') + firma[1:]
        self.assert_401(self._refresh(f'{header}.{payload}.{firma}'))

    def test_access_token_al_posto_del_refresh_401(self):
        access = RefreshToken.for_user(self.user).access_token
        self.assert_401(self._refresh(access))

    def test_token_scaduto_401(self):
        token = RefreshToken.for_user(self.user)
        token.set_exp(from_time=timezone.now() - timedelta(days=4000))
        self.assert_401(self._refresh(token))

    def test_utente_eliminato_401(self):
        token = RefreshToken.for_user(self.user)
        self.user.delete()
        self.assert_401(self._refresh(token), 'Utente del token non trovato')

    def test_utente_disattivato_401(self):
        token = RefreshToken.for_user(self.user)
        self.user.is_active = False
        self.user.save()
        response = self._refresh(token)
        self.assertEqual(response.status_code, 401, response.content)

    # --- due refresh concorrenti con lo stesso token ---

    def test_concorrente_integrity_error_su_blacklist_401(self):
        token = RefreshToken.for_user(self.user)
        with mock.patch.object(
                BlacklistedToken.objects, 'get_or_create',
                side_effect=IntegrityError('UNIQUE constraint failed')):
            response = self._refresh(token)
        self.assert_401(response, 'gia\' rinnovato')

    def test_concorrente_integrity_error_su_outstanding_401(self):
        token = RefreshToken.for_user(self.user)
        with mock.patch.object(
                OutstandingToken.objects, 'get_or_create',
                side_effect=IntegrityError('UNIQUE constraint failed')):
            response = self._refresh(token)
        self.assert_401(response, 'gia\' rinnovato')

    def test_concorrente_blacklist_scritta_dall_altra_richiesta(self):
        """L'altra richiesta mette in blacklist il token dopo il nostro
        controllo e prima della nostra scrittura: get_or_create trova la riga
        esistente e il rinnovo va a buon fine, senza 500."""
        token = RefreshToken.for_user(self.user)
        originale = RefreshToken.check_blacklist

        def controllo_poi_altra_richiesta(self_token):
            originale(self_token)
            outstanding = OutstandingToken.objects.get(jti=self_token['jti'])
            BlacklistedToken.objects.create(token=outstanding)

        with mock.patch.object(
                RefreshToken, 'check_blacklist', controllo_poi_altra_richiesta):
            response = self._refresh(token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            BlacklistedToken.objects.filter(token__jti=token['jti']).count(), 1)

        # Il token resta comunque bruciato per i rinnovi successivi
        self.assert_401(self._refresh(token))

    # --- errori imprevisti: 500, con traceback nel log ---

    def test_errore_database_500_con_traceback_nel_log(self):
        token = RefreshToken.for_user(self.user)
        with mock.patch.object(
                BlacklistedToken.objects, 'get_or_create',
                side_effect=OperationalError('server has gone away')):
            with self.assertLogs('core.api_views', level='ERROR') as log:
                response = self._refresh(token)

        self.assertEqual(response.status_code, 500)
        self.assertIn('login', response.json()['detail'])
        self.assertEqual(len(log.records), 1)
        record = log.records[0]
        self.assertIsNotNone(record.exc_info)
        self.assertIs(record.exc_info[0], OperationalError)
        # Il token non finisce nel log
        self.assertNotIn(str(token), '\n'.join(log.output))
