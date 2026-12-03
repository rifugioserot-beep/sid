"""Cifratura dei campi sensibili (AES-256-GCM) e indici ciechi (HMAC-SHA256).

Perché: il database è replicato su un altro server e copiato nei backup. Email, nomi e ogni testo libero si
salvano cifrati: chi ottiene una copia del database senza la chiave non legge i dati delle famiglie.

- `cifra/decifra`: il `contesto` (es. "utenti.email") entra come dato associato di GCM, così un valore cifrato
  non può essere spostato in un altro campo.
- `indice`: HMAC deterministico per cercare un valore (l'email all'accesso) senza salvarlo in chiaro.
- `firma` (fase 2: token di disiscrizione, segreto del webhook di Telegram) e `token_derivato` (il link di un invito
  ripetuto con la stessa chiave d'idempotenza), la stessa costruzione: HMAC con la chiave delle FIRME, mai con quella
  degli indici: le impronte degli indici stanno nel database, e chi avesse database e chiave degli indici non deve
  poter ricavare un segreto da nessuno dei valori salvati.
- Prefisso di versione ("v1:") per poter ruotare la chiave in futuro.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_VERSIONE = "v1"
_LUNGHEZZA_NONCE = 12


class ErroreCifratura(Exception):
    """Valore cifrato illeggibile: chiave sbagliata, dato alterato o contesto diverso."""


class Cifratura:
    def __init__(self, chiave: bytes, chiave_indici: bytes, chiave_firme: bytes | None = None):
        if len(chiave) != 32 or len(chiave_indici) != 32 or (chiave_firme is not None and len(chiave_firme) != 32):
            raise ValueError("Le chiavi di cifratura, degli indici e delle firme devono essere di 32 byte")
        self._aes = AESGCM(chiave)
        self._chiave_indici = chiave_indici
        self._chiave_firme = chiave_firme

    def cifra(self, testo: str, *, contesto: str) -> str:
        nonce = os.urandom(_LUNGHEZZA_NONCE)
        dati = self._aes.encrypt(nonce, testo.encode(), contesto.encode())
        return f"{_VERSIONE}:" + base64.urlsafe_b64encode(nonce + dati).decode()

    def decifra(self, valore: str, *, contesto: str) -> str:
        versione, _, corpo = valore.partition(":")
        if versione != _VERSIONE or not corpo:
            # Senza ripetere il valore: se per errore fosse un dato in chiaro finirebbe nei log
            raise ErroreCifratura(f"Formato o versione del valore cifrato non riconosciuti (contesto {contesto!r})")
        try:
            grezzo = base64.urlsafe_b64decode(corpo)
            testo = self._aes.decrypt(grezzo[:_LUNGHEZZA_NONCE], grezzo[_LUNGHEZZA_NONCE:], contesto.encode())
        except (InvalidTag, ValueError) as e:
            raise ErroreCifratura(f"Valore non decifrabile nel contesto {contesto!r}") from e
        return testo.decode()

    def indice(self, valore: str, *, contesto: str) -> str:
        return hmac.new(self._chiave_indici, f"{contesto}\x00{valore}".encode(), hashlib.sha256).hexdigest()

    def firma(self, valore: str, *, contesto: str) -> str:
        """La firma di `valore`: HMAC-SHA256 con la chiave delle FIRME, primi 16 byte, base64url senza «=» (22
        caratteri, la forma di `secrets.token_urlsafe(16)`). Deterministica, legata al `contesto` (una firma fatta per
        un uso non vale per un altro) e impossibile da ricavare senza la chiave. Fase 2 (F2-D19): la parte firmata
        del token di disiscrizione e il segreto del webhook di Telegram."""
        if self._chiave_firme is None:
            raise ValueError("Per firmare o derivare un token serve CHIAVE_FIRME (Cifratura senza la chiave delle "
                             "firme)")
        impronta = hmac.new(self._chiave_firme, f"{contesto}\x00{valore}".encode(), hashlib.sha256).digest()[:16]
        return base64.urlsafe_b64encode(impronta).rstrip(b"=").decode()

    def token_derivato(self, valore: str, *, contesto: str) -> str:
        """Un token di 128 bit derivato da `valore`: la sua `firma` (F2-D19, una costruzione sola). Lo stesso valore
        dà sempre lo stesso token, e senza la chiave non si ricava: serve a ridare lo stesso link d'invito a chi
        ripete la stessa creazione (ruling F1-R22) senza salvare il token. `valore` deve contenere un segreto che il
        database non ha (la chiave d'idempotenza grezza dell'invito: lì c'è solo la sua impronta), e la chiave non è
        quella degli indici (minore 1 della ri-verifica del Task 7: prima chi aveva database e CHIAVE_INDICI
        ricostruiva i link aperti)."""
        return self.firma(valore, contesto=contesto)


def hash_token(token: str) -> str:
    """Impronta di un token casuale ad alta entropia (sessioni, link monouso): basta SHA-256 senza sale."""
    return hashlib.sha256(token.encode()).hexdigest()
