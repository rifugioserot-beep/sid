"""Le regole sulla posta e il registro delle azioni fatte (una collezione ciascuno, `utente_id` in ogni documento;
il registro si cancella da solo dopo 90 giorni)."""
from __future__ import annotations

from datetime import datetime

from bson import ObjectId
from pymongo import IndexModel
from pymongo.asynchronous.database import AsyncDatabase

from app.database import collezione_invii

INDICI = {
    "regole": [IndexModel([("utente_id", 1), ("creato_il", 1)]), IndexModel("attiva")],
    "registro_regole": [IndexModel([("utente_id", 1), ("il", -1)]),
                        IndexModel("il", expireAfterSeconds=90 * 24 * 3600)],
}


class RepositoryRegole:
    def __init__(self, db: AsyncDatabase):
        self._c = collezione_invii(db, "regole")
        self._registro = collezione_invii(db, "registro_regole")

    async def aggiungi(self, documento: dict) -> None:
        await self._c.insert_one(documento)

    async def di(self, utente_id: ObjectId) -> list[dict]:
        return await self._c.find({"utente_id": utente_id}).sort("creato_il", 1).to_list()

    async def attive(self) -> list[dict]:
        return await self._c.find({"attiva": True}).sort("creato_il", 1).to_list()

    async def imposta_attiva(self, utente_id: ObjectId, regola_id: ObjectId, attiva: bool) -> bool:
        r = await self._c.update_one({"_id": regola_id, "utente_id": utente_id}, {"$set": {"attiva": attiva}})
        return r.matched_count == 1

    async def togli(self, utente_id: ObjectId, regola_id: ObjectId) -> bool:
        return (await self._c.delete_one({"_id": regola_id, "utente_id": utente_id})).deleted_count == 1

    async def conta_applicazione(self, regola_id: ObjectId, ora: datetime) -> None:
        await self._c.update_one({"_id": regola_id}, {"$inc": {"applicazioni": 1}, "$set": {"ultima_il": ora}})

    async def registra(self, voce: dict) -> None:
        await self._registro.insert_one(voce)

    async def registro_di(self, utente_id: ObjectId, limite: int) -> list[dict]:
        return await self._registro.find({"utente_id": utente_id}).sort("il", -1).limit(limite).to_list()
