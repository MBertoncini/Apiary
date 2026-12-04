"""Dati ambientali di una postazione ricavati dalle coordinate.

Altitudine, pendenza ed esposizione del versante si ottengono dal modello
digitale del terreno esposto dall'API Elevation di Open-Meteo (stesso
fornitore del meteo, nessuna chiave). Si interrogano cinque punti: il centro
e quattro vicini a nord, est, sud, ovest; dalla differenza di quota si ricava
il gradiente.
"""

import logging
import math
import time

import requests

logger = logging.getLogger(__name__)

ELEVATION_URL = 'https://api.open-meteo.com/v1/elevation'

# Risposte temporanee per cui ha senso riprovare: limite di richieste
# (Open-Meteo lo applica per IP, e su PythonAnywhere l'uscita è condivisa)
# e guasti momentanei del servizio.
STATUS_RITENTABILI = {429, 500, 502, 503, 504}
TENTATIVI = 3
# Attesa prima del secondo tentativo; raddoppia a ogni giro (5 s, 10 s).
# Il calcolo gira in un thread o in un comando, non blocca richieste web.
ATTESA_S = 5.0
ATTESA_MAX_S = 30.0

# Distanza dei punti vicini dal centro. Il modello del terreno ha una
# risoluzione di circa 90 m: un passo più corto leggerebbe lo stesso pixel.
PASSO_M = 100.0

# Sotto questa pendenza il versante non ha un'esposizione significativa.
PENDENZA_PIANO_GRADI = 2.0

_SETTORI = ['N', 'NE', 'E', 'SE', 'S', 'SO', 'O', 'NO']


def esposizione_da_gradiente(dz_est, dz_nord):
    """Pendenza (gradi) ed esposizione dal gradiente di quota (m/m).

    L'esposizione è la direzione verso cui il terreno scende, cioè quella a
    cui il versante è rivolto.
    """
    pendenza = math.degrees(math.atan(math.hypot(dz_est, dz_nord)))
    if pendenza < PENDENZA_PIANO_GRADI:
        return pendenza, 'piano'
    azimut = math.degrees(math.atan2(-dz_est, -dz_nord)) % 360
    return pendenza, _SETTORI[int((azimut + 22.5) // 45) % 8]


def _attesa_prima_di_riprovare(risposta, tentativo, attesa_s):
    """Secondi da aspettare: Retry-After se il server lo indica, altrimenti
    attesa crescente. Sempre entro ATTESA_MAX_S."""
    attesa = attesa_s * (2 ** (tentativo - 1))
    if risposta is not None:
        try:
            attesa = float(risposta.headers.get('Retry-After'))
        except (TypeError, ValueError):
            pass
    return max(0.0, min(attesa, ATTESA_MAX_S))


def _leggi_quote(params, timeout, tentativi, attesa_s):
    """Lista delle quote restituite dall'API, o None se non disponibili.

    Riprova fino a `tentativi` volte su 429, 5xx, timeout ed errori di rete.
    Il 429 è atteso (limite condiviso dell'API pubblica): si registra a
    livello info per non generare falsi allarmi nei log.
    """
    tentativi = max(1, int(tentativi))
    for tentativo in range(1, tentativi + 1):
        risposta = None
        try:
            risposta = requests.get(ELEVATION_URL, params=params, timeout=timeout)
        except requests.RequestException as e:
            motivo = f"errore di rete ({e.__class__.__name__})"
            livello = logging.WARNING
        else:
            if risposta.status_code == 200:
                try:
                    dati = risposta.json()
                except ValueError:
                    logger.warning("Elevation API: risposta non JSON")
                    return None
                return (dati.get('elevation') if isinstance(dati, dict) else None) or []
            if risposta.status_code not in STATUS_RITENTABILI:
                logger.warning("Elevation API: HTTP %s", risposta.status_code)
                return None
            motivo = f"HTTP {risposta.status_code}"
            livello = logging.INFO if risposta.status_code == 429 else logging.WARNING

        if tentativo == tentativi:
            logger.log(livello, "Elevation API non disponibile dopo %s tentativi: %s",
                       tentativi, motivo)
            return None
        attesa = _attesa_prima_di_riprovare(risposta, tentativo, attesa_s)
        logger.info("Elevation API: %s, nuovo tentativo tra %.0f s (%s/%s)",
                    motivo, attesa, tentativo + 1, tentativi)
        time.sleep(attesa)
    return None


def calcola_dati_terreno(latitudine, longitudine, timeout=10,
                         tentativi=TENTATIVI, attesa_s=ATTESA_S):
    """Restituisce {'altitudine_m', 'pendenza_gradi', 'esposizione'} o None.

    Su limite di richieste (429) o guasto temporaneo del servizio riprova
    con una breve attesa; se anche l'ultimo tentativo fallisce restituisce
    None e i dati restano da calcolare (comando aggiorna_dati_terreno).
    """
    lat, lon = float(latitudine), float(longitudine)
    dlat = PASSO_M / 111320.0
    dlon = PASSO_M / (111320.0 * max(0.01, math.cos(math.radians(lat))))
    # Ordine: centro, nord, est, sud, ovest.
    lats = [lat, lat + dlat, lat, lat - dlat, lat]
    lons = [lon, lon, lon + dlon, lon, lon - dlon]
    params = {
        'latitude': ','.join(f'{v:.6f}' for v in lats),
        'longitude': ','.join(f'{v:.6f}' for v in lons),
    }
    quote = _leggi_quote(params, timeout, tentativi, attesa_s)
    if not isinstance(quote, list) or len(quote) != 5 or any(q is None for q in quote):
        return None
    try:
        centro, nord, est, sud, ovest = (float(q) for q in quote)
    except (TypeError, ValueError):
        logger.warning("Elevation API: quote non numeriche")
        return None
    dz_est = (est - ovest) / (2 * PASSO_M)
    dz_nord = (nord - sud) / (2 * PASSO_M)
    pendenza, esposizione = esposizione_da_gradiente(dz_est, dz_nord)
    return {
        'altitudine_m': round(centro, 1),
        'pendenza_gradi': round(pendenza, 1),
        'esposizione': esposizione,
    }


def aggiorna_dati_terreno(apiario, forza=False):
    """Calcola e salva i dati del terreno di un apiario. True se aggiornato.

    Senza `forza` non sovrascrive valori già presenti (anche inseriti a mano).
    """
    from .models import Apiario

    if not apiario.has_coordinates():
        return False
    if not forza and apiario.altitudine_m is not None and apiario.esposizione:
        return False
    dati = calcola_dati_terreno(apiario.latitudine, apiario.longitudine)
    if not dati:
        return False
    # .update() evita di ritriggerare i signal post_save dell'apiario.
    Apiario.objects.filter(pk=apiario.pk).update(**dati)
    for campo, valore in dati.items():
        setattr(apiario, campo, valore)
    return True
