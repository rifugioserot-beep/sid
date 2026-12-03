"""Le strutture WuBook collegate dagli utenti (una collezione sola, `utente_id` in ogni documento: ogni lettura e
scrittura filtra per utente). La chiave KAPI arriva già cifrata dal servizio, legata a utente e struttura."""
from __future__ import annotations

from bson import ObjectId
from pymongo import IndexModel
from pymongo.asynchronous.database import AsyncDatabase

from app.database import collezione_invii

INDICI = {"strutture_wubook": [IndexModel([("utente_id", 1), ("creato_il", 1)])]}


class RepositoryStruttureWuBook:
    def __init__(self, db: AsyncDatabase):
        self._c = collezione_invii(db, "strutture_wubook")

    async def aggiungi(self, documento: dict) -> None:
        await self._c.insert_one(documento)

    async def di(self, utente_id: ObjectId) -> list[dict]:
        return await self._c.find({"utente_id": utente_id}).sort("creato_il", 1).to_list()

    async def una(self, utente_id: ObjectId, struttura_id: ObjectId) -> dict | None:
        return await self._c.find_one({"_id": struttura_id, "utente_id": utente_id})

    async def togli(self, utente_id: ObjectId, struttura_id: ObjectId) -> bool:
        return (await self._c.delete_one({"_id": struttura_id, "utente_id": utente_id})).deleted_count == 1
