"""Le aziende di Fatture in Cloud collegate dagli utenti (una collezione sola, `utente_id` in ogni documento: ogni
lettura e scrittura filtra per utente). Il token arriva già cifrato dal servizio, legato a utente e documento."""
from __future__ import annotations

from bson import ObjectId
from pymongo import IndexModel
from pymongo.asynchronous.database import AsyncDatabase

from app.database import collezione_invii

INDICI = {"aziende_fic": [IndexModel([("utente_id", 1), ("azienda_id", 1)], unique=True)]}


class RepositoryAziendeFic:
    def __init__(self, db: AsyncDatabase):
        self._c = collezione_invii(db, "aziende_fic")

    async def salva(self, utente_id: ObjectId, azienda_id: int, campi: dict, *, nuovo_id: ObjectId) -> ObjectId:
        """Crea il collegamento all'azienda o, se c'è già, ne aggiorna i campi (token nuovo): l'id del documento."""
        doc = await self._c.find_one_and_update(
            {"utente_id": utente_id, "azienda_id": azienda_id},
            {"$set": campi, "$setOnInsert": {"_id": nuovo_id}}, upsert=True, projection={"_id": 1},
            return_document=True)
        return doc["_id"]

    async def di(self, utente_id: ObjectId) -> list[dict]:
        return await self._c.find({"utente_id": utente_id}).sort("creato_il", 1).to_list()

    async def una(self, utente_id: ObjectId, doc_id: ObjectId) -> dict | None:
        return await self._c.find_one({"_id": doc_id, "utente_id": utente_id})

    async def togli(self, utente_id: ObjectId, doc_id: ObjectId) -> bool:
        return (await self._c.delete_one({"_id": doc_id, "utente_id": utente_id})).deleted_count == 1
