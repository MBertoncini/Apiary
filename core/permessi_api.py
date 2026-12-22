"""Controllo dei permessi in scrittura sui riferimenti inviati alle API.

`IsOwnerOrGroupRole` valuta l'oggetto gia' salvato (in modifica) e non viene
chiamato in creazione: gli id di arnie, colonie, apiari ecc. che arrivano nel
body vanno quindi verificati a parte, prima del salvataggio.

Regole per campo:
  scrittura     l'apiario dell'oggetto e' dell'utente o di un suo gruppo in cui
                ha ruolo admin/editor (Apiario.scrivibili_da)
  lettura       l'apiario e' dell'utente o condiviso con un suo gruppo
                (riferimenti che non scrivono nulla sull'oggetto, es. regina madre)
  gruppo        l'utente e' membro del gruppo
  gruppo_admin  l'utente e' admin del gruppo
  proprio       l'oggetto ha `utente` uguale all'utente (cantina)
  attrezzatura  attrezzatura propria o condivisa con un gruppo dell'utente
  cliente       cliente proprio o di un gruppo dell'utente

In modifica si controllano solo i riferimenti che cambiano: quelli gia'
presenti sull'oggetto sono coperti dal permesso sull'oggetto stesso.
"""

from django.db import models
from django.db.models import Q
from rest_framework.exceptions import PermissionDenied

from .models import Apiario, MembroGruppo, Melario, Regina

SCRITTURA = 'scrittura'
LETTURA = 'lettura'
GRUPPO = 'gruppo'
GRUPPO_ADMIN = 'gruppo_admin'
PROPRIO = 'proprio'
ATTREZZATURA = 'attrezzatura'
CLIENTE = 'cliente'

_MANCANTE = object()


def apiario_id_di(obj):
    """Id dell'apiario a cui appartiene l'oggetto, None se non ricavabile."""
    if isinstance(obj, Apiario):
        return obj.pk
    if isinstance(obj, (Melario, Regina)):
        return obj.colonia.apiario_id if obj.colonia_id else None
    return getattr(obj, 'apiario_id', None)


class _Permessi:
    """Insiemi di id calcolati una volta per richiesta."""

    def __init__(self, user):
        self.user = user
        self._scrivibili = None
        self._leggibili = None
        self._gruppi = None
        self._gruppi_admin = None

    @property
    def scrivibili(self):
        if self._scrivibili is None:
            self._scrivibili = set(
                Apiario.scrivibili_da(self.user).values_list('pk', flat=True))
        return self._scrivibili

    @property
    def leggibili(self):
        if self._leggibili is None:
            self._leggibili = set(Apiario.objects.filter(
                Q(proprietario=self.user)
                | Q(condiviso_con_gruppo=True, gruppo__membri=self.user)
            ).values_list('pk', flat=True))
        return self._leggibili

    @property
    def gruppi(self):
        if self._gruppi is None:
            self._gruppi = set(MembroGruppo.objects.filter(
                utente=self.user).values_list('gruppo_id', flat=True))
        return self._gruppi

    @property
    def gruppi_admin(self):
        if self._gruppi_admin is None:
            self._gruppi_admin = set(MembroGruppo.objects.filter(
                utente=self.user, ruolo='admin').values_list('gruppo_id', flat=True))
        return self._gruppi_admin

    def ammesso(self, regola, obj):
        if regola == SCRITTURA:
            return apiario_id_di(obj) in self.scrivibili
        if regola == LETTURA:
            return apiario_id_di(obj) in self.leggibili
        if regola == GRUPPO:
            return obj.pk in self.gruppi
        if regola == GRUPPO_ADMIN:
            return obj.pk in self.gruppi_admin
        if regola == PROPRIO:
            return obj.utente_id == self.user.id
        if regola == ATTREZZATURA:
            return obj.proprietario_id == self.user.id or (
                obj.condiviso_con_gruppo and obj.gruppo_id in self.gruppi)
        if regola == CLIENTE:
            return obj.utente_id == self.user.id or (
                obj.gruppo_id is not None and obj.gruppo_id in self.gruppi)
        raise ValueError(f'Regola sconosciuta: {regola}')


def verifica_riferimenti(user, dati, regole, instance=None):
    """Solleva PermissionDenied (403) se un riferimento in `dati` non e'
    ammesso per `user` secondo `regole` ({campo: regola})."""
    permessi = _Permessi(user)
    for campo, regola in regole.items():
        valore = dati.get(campo)
        if valore is None:
            continue
        if isinstance(valore, models.Model):
            if instance is not None and getattr(
                    instance, f'{campo}_id', _MANCANTE) == valore.pk:
                continue
            oggetti = [valore]
        else:
            # Molti-a-molti: solo gli elementi aggiunti
            oggetti = list(valore)
            if instance is not None and instance.pk and hasattr(instance, campo):
                presenti = set(getattr(instance, campo).values_list('pk', flat=True))
                oggetti = [o for o in oggetti if o.pk not in presenti]
        for obj in oggetti:
            if not permessi.ammesso(regola, obj):
                raise PermissionDenied(
                    f"Non hai i permessi di scrittura per il campo '{campo}'.")


class VerificaRiferimentiMixin:
    """Mixin per i ModelViewSet: verifica i riferimenti di `riferimenti`
    in creazione e in modifica (PUT e PATCH).

    I viewset che ridefiniscono perform_create devono chiamare
    `self.verifica_riferimenti(serializer)` prima di salvare.
    """

    riferimenti = {}

    def verifica_riferimenti(self, serializer):
        verifica_riferimenti(
            self.request.user, serializer.validated_data,
            self.riferimenti, serializer.instance)

    def perform_create(self, serializer):
        self.verifica_riferimenti(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self.verifica_riferimenti(serializer)
        super().perform_update(serializer)
