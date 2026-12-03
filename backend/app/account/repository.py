"""Accesso ai dati dell'account: utenti e passaggi monouso (lo state dell'accesso con Google).

Copiato da rsTask (che l'aveva da Corda Rossa) e ridotto: utenti creati solo da Google (cercati per
`google_sub_indice`), token monouso legati al browser. I campi personali arrivano già cifrati dal servizio: qui ci
sono solo documenti.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from bson import ObjectId
from pymongo import IndexModel, ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from app.database import collezione_invii
from app.orologio import Orologio, adesso
from app.sicurezza.cifratura import hash_token

STATO_ATTIVO = "attivo"

INDICI = {
    "utenti": [
        IndexModel("email_indice", unique=True),
        IndexModel("google_sub_indice", unique=True),
    ],
    "token_monouso": [
        IndexModel("hash", unique=True),
        IndexModel("scade_il", expireAfterSeconds=0),  # solo pulizia: la scadenza si controlla in `consuma`
    ],
}


class RepositoryUtenti:
    def __init__(self, db: AsyncDatabase):
        self._c = db["utenti"]

    async def per_id(self, utente_id: ObjectId) -> dict | None:
        return await self._c.find_one({"_id": utente_id})

    async def per_google_sub(self, google_sub_indice: str) -> dict | None:
        return await self._c.find_one({"google_sub_indice": google_sub_indice})

    async def salva_accesso_google(self, google_sub_indice: str, campi: dict, ora: datetime) -> tuple[ObjectId, bool]:
        """Crea l'utente al primo accesso con quell'account Google, altrimenti ne aggiorna `campi`:
        (id, creato adesso). DuplicateKeyError se l'email è di un altro utente."""
        filtro = {"google_sub_indice": google_sub_indice}
        nuovo_id = ObjectId()
        try:
            prima = await self._c.find_one_and_update(
                filtro, {"$set": campi, "$setOnInsert": {"_id": nuovo_id, "creato_il": ora, "stato": STATO_ATTIVO}},
                upsert=True, projection={"_id": 1}, return_document=ReturnDocument.BEFORE)
        except DuplicateKeyError:
            # Due primi accessi contemporanei dello stesso account (due schede): se il doppione è sull'indice
            # dell'email Mongo non ripete l'upsert da sé. L'utente creato dall'altro accesso ora c'è: si aggiorna.
            # Se non c'è, l'email è davvero di un altro utente
            prima = await self._c.find_one_and_update(filtro, {"$set": campi}, projection={"_id": 1},
                                                      return_document=ReturnDocument.BEFORE)
            if prima is None:
                raise
        return (nuovo_id, True) if prima is None else (prima["_id"], False)


class RepositoryTokenMonouso:
    """Passaggi monouso legati a un browser (oggi: l'accesso con Google in corso) e il breve ricordo di un token già
    servito (`ricorda` / `ricordo`: il ritorno da Google riuscito, che Android può ripetere nell'app installata).

    Il token viaggia negli indirizzi (lo `state` dell'accesso), il legame in un cookie HttpOnly del browser che ha
    iniziato: nel database ci sono solo le loro impronte SHA-256 (quella di un ricordo è calcolata col tipo davanti,
    quindi diversa da quella del passaggio: nessun conflitto sull'indice unico `hash`). La scadenza si controlla qui
    con l'orologio; l'indice TTL serve solo a fare pulizia.
    """

    def __init__(self, db: AsyncDatabase, *, orologio: Orologio = adesso):
        # Fuori transazione con `SCRITTURA_INVII` (w:1, j:true esplicito): non dipende da un `majority` globale
        # che con un nodo dati fermo la lascerebbe appesa (ruling del controller al T6b-1)
        self._c = collezione_invii(db, "token_monouso")
        self._ora = orologio

    async def crea(self, tipo: str, *, legame: str, durata: timedelta, dati: dict) -> str:
        token = secrets.token_urlsafe(32)
        ora = self._ora()
        await self._c.insert_one({
            "hash": hash_token(token), "tipo": tipo, "legame": hash_token(legame), "dati": dati,
            "creato_il": ora, "scade_il": ora + durata,
        })
        return token

    async def consuma(self, tipo: str, token: str, *, legame: str) -> dict | None:
        """I `dati` del token, una volta sola, se non è scaduto e arriva dal browser a cui è legato; altrimenti
        None. Un tentativo da un altro browser non lo consuma: non può far fallire l'accesso di chi l'ha iniziato."""
        doc = await self._c.find_one_and_delete({
            "hash": hash_token(token), "tipo": tipo, "legame": hash_token(legame), "scade_il": {"$gt": self._ora()},
        })
        return doc["dati"] if doc else None

    async def ricorda(self, tipo: str, token: str, *, durata: timedelta, dati: dict) -> None:
        """Ricorda per `durata` che `token` (già consumato) è servito, con i suoi `dati`. Nel database solo l'impronta
        del token preceduto dal tipo, mai il token."""
        ora = self._ora()
        await self._c.insert_one({
            "hash": _impronta_ricordo(tipo, token), "tipo": tipo, "dati": dati, "creato_il": ora,
            "scade_il": ora + durata,
        })

    async def ricordo(self, tipo: str, token: str) -> dict | None:
        """I `dati` del ricordo di `token` se non è scaduto, altrimenti None. Non lo consuma: vale fino alla
        scadenza."""
        doc = await self._c.find_one({"hash": _impronta_ricordo(tipo, token), "tipo": tipo,
                                      "scade_il": {"$gt": self._ora()}})
        return doc["dati"] if doc else None


def _impronta_ricordo(tipo: str, token: str) -> str:
    return hash_token(f"{tipo}\x00{token}")
