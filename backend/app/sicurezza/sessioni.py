"""Sessioni con token opachi nel cookie HttpOnly `__Host-sid`.

Il browser tiene un token casuale; il database ne tiene solo l'impronta SHA-256, così una copia del database
non permette di entrare. Una sessione si chiude cancellando il documento. Il prefisso `__Host-` (Secure, Path=/,
nessun Domain) impedisce ai siti fratelli `*.restservice.it` di sovrascrivere il cookie; il cookie di RS
`restservice_jwt` (Domain=.restservice.it) è un'altra cosa e qui non si legge mai.

Scadenze: assoluta (`durata`, 90 giorni) e per inattività (`inattivita`, 30 giorni), controllate qui a ogni uso
con l'orologio: l'indice TTL di Mongo serve solo a fare pulizia (passa ogni 60 secondi, con l'ora vera).
`ultimo_uso_il` si aggiorna al massimo ogni 10 minuti per non scrivere sul database a ogni richiesta.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from bson import ObjectId
from pymongo import IndexModel
from pymongo.asynchronous.database import AsyncDatabase
from starlette.responses import Response

from app.database import collezione_invii
from app.orologio import Orologio, adesso
from app.sicurezza.cifratura import hash_token

COOKIE_SESSIONE = "__Host-sid"
_AGGIORNA_USO_OGNI = timedelta(minutes=10)

INDICI = {
    "sessioni": [
        IndexModel("token_hash", unique=True),
        IndexModel("scade_il", expireAfterSeconds=0),
    ],
}


@dataclass(frozen=True)
class Sessione:
    id: ObjectId
    utente_id: ObjectId
    creata_il: datetime


class GestoreSessioni:
    def __init__(self, db: AsyncDatabase, *, durata: timedelta, inattivita: timedelta, orologio: Orologio = adesso):
        # Fuori transazione con `SCRITTURA_INVII` (w:1, j:true esplicito): non dipende da un `majority` globale
        # che con un nodo dati fermo la lascerebbe appesa (ruling del controller al T6b-1)
        self._c = collezione_invii(db, "sessioni")
        self._durata = durata
        self._inattivita = inattivita
        self._ora = orologio

    @property
    def durata(self) -> timedelta:
        """Durata massima di una sessione: anche la vita del cookie."""
        return self._durata

    async def crea(self, utente_id: ObjectId) -> tuple[str, Sessione]:
        """Apre una sessione: il token va SOLO nel cookie, nel database resta l'impronta."""
        token = secrets.token_urlsafe(32)
        ora = self._ora()
        esito = await self._c.insert_one({
            "token_hash": hash_token(token),
            "utente_id": utente_id,
            "creata_il": ora,
            "ultimo_uso_il": ora,
            "scade_il": ora + self._durata,
        })
        return token, Sessione(id=esito.inserted_id, utente_id=utente_id, creata_il=ora)

    async def valida(self, token: str) -> Sessione | None:
        """La sessione del token se è ancora valida, altrimenti None (una sessione scaduta viene cancellata)."""
        doc = await self._c.find_one({"token_hash": hash_token(token)})
        if doc is None:
            return None
        ora = self._ora()
        if doc["scade_il"] <= ora or doc["ultimo_uso_il"] + self._inattivita <= ora:
            await self._c.delete_one({"_id": doc["_id"]})
            return None
        if ora - doc["ultimo_uso_il"] >= _AGGIORNA_USO_OGNI:
            await self._c.update_one({"_id": doc["_id"]}, {"$set": {"ultimo_uso_il": ora}})
        return Sessione(id=doc["_id"], utente_id=doc["utente_id"], creata_il=doc["creata_il"])

    async def chiudi(self, token: str) -> None:
        await self._c.delete_one({"token_hash": hash_token(token)})


def imposta_cookie_sessione(risposta: Response, token: str, *, durata: timedelta) -> None:
    # Lax: il cookie deve arrivare anche al rientro da Google (navigazione GET che parte da un altro sito)
    risposta.set_cookie(COOKIE_SESSIONE, token, max_age=int(durata.total_seconds()), path="/", secure=True,
                        httponly=True, samesite="lax")


def cancella_cookie_sessione(risposta: Response) -> None:
    # Gli stessi attributi dell'impostazione: senza Secure e Path=/ il browser ignorerebbe la cancellazione
    risposta.delete_cookie(COOKIE_SESSIONE, path="/", secure=True, httponly=True, samesite="lax")
