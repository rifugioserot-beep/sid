"""Dati della posta: le caselle collegate (una collezione sola, con `utente_id` in ogni documento: ogni lettura e
scrittura passa da qui e filtra per utente) e i link firmati degli allegati (solo l'impronta del token, 10 minuti).

Nome utente e password della casella arrivano già cifrati dal servizio, legati all'utente e alla casella."""
from __future__ import annotations

from datetime import datetime

from bson import ObjectId
from pymongo import IndexModel
from pymongo.asynchronous.database import AsyncDatabase

from app.database import collezione_invii
from app.sicurezza.cifratura import hash_token

INDICI = {
    "caselle": [IndexModel([("utente_id", 1), ("creato_il", 1)])],
    "download": [IndexModel("hash", unique=True), IndexModel("scade_il", expireAfterSeconds=0)],
}


class RepositoryCaselle:
    def __init__(self, db: AsyncDatabase):
        self._c = collezione_invii(db, "caselle")

    async def aggiungi(self, documento: dict) -> None:
        await self._c.insert_one(documento)

    async def di(self, utente_id: ObjectId) -> list[dict]:
        return await self._c.find({"utente_id": utente_id}).sort("creato_il", 1).to_list()

    async def una(self, utente_id: ObjectId, casella_id: ObjectId) -> dict | None:
        return await self._c.find_one({"_id": casella_id, "utente_id": utente_id})

    async def aggiorna(self, utente_id: ObjectId, casella_id: ObjectId, campi: dict) -> None:
        await self._c.update_one({"_id": casella_id, "utente_id": utente_id}, {"$set": campi})

    async def togli(self, utente_id: ObjectId, casella_id: ObjectId) -> bool:
        return (await self._c.delete_one({"_id": casella_id, "utente_id": utente_id})).deleted_count == 1


class RepositoryDownload:
    def __init__(self, db: AsyncDatabase):
        self._c = collezione_invii(db, "download")

    async def crea(self, token: str, dati: dict, *, ora: datetime, scade_il: datetime) -> None:
        await self._c.insert_one({"hash": hash_token(token), **dati, "creato_il": ora, "scade_il": scade_il})

    async def valido(self, token: str, *, ora: datetime) -> dict | None:
        return await self._c.find_one({"hash": hash_token(token), "scade_il": {"$gt": ora}})
