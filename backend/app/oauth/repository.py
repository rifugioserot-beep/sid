"""Dati del server OAuth di sid: client registrati (DCR, RFC 7591), richieste di autorizzazione in corso, codici
monouso, token di accesso e di rinnovo dati a Claude, e i «collegamenti» (una catena di token per ogni consenso).

Di token, codici e richieste nel database c'è solo l'impronta SHA-256 (`hash_token`): una copia del database non
permette di entrare. Le scadenze si controllano qui con l'orologio; gli indici TTL servono solo a fare pulizia.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from bson import ObjectId
from pymongo import IndexModel, ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from app.database import collezione_invii
from app.sicurezza.cifratura import hash_token

ACCESSO, RINNOVO = "accesso", "rinnovo"

INDICI = {
    "oauth_client": [IndexModel("client_id", unique=True)],
    "oauth_richieste": [IndexModel("hash", unique=True), IndexModel("scade_il", expireAfterSeconds=0)],
    "oauth_codici": [IndexModel("hash", unique=True), IndexModel("scade_il", expireAfterSeconds=0)],
    "oauth_token": [IndexModel("hash", unique=True), IndexModel("catena"),
                    IndexModel("scade_il", expireAfterSeconds=0)],
    "oauth_collegamenti": [IndexModel([("utente_id", 1), ("creato_il", -1)])],
}


class RepositoryOAuth:
    def __init__(self, db: AsyncDatabase):
        # Scritture fuori transazione con `SCRITTURA_INVII` (w:1, j:true), come i token monouso dell'accesso
        self._client = collezione_invii(db, "oauth_client")
        self._richieste = collezione_invii(db, "oauth_richieste")
        self._codici = collezione_invii(db, "oauth_codici")
        self._token = collezione_invii(db, "oauth_token")
        self._collegamenti = collezione_invii(db, "oauth_collegamenti")

    # ── client registrati ──

    async def salva_client(self, documento: dict) -> None:
        await self._client.insert_one(documento)

    async def client(self, client_id: str) -> dict | None:
        return await self._client.find_one({"client_id": client_id})

    # ── richieste di autorizzazione (dal GET /oauth/authorize al consenso) ──

    async def salva_richiesta(self, token: str, dati: dict, *, ora: datetime, scade_il: datetime) -> None:
        await self._richieste.insert_one({"hash": hash_token(token), **dati, "creato_il": ora, "scade_il": scade_il})

    async def lega_richiesta(self, token: str, utente_id: ObjectId, segreto: str, *, ora: datetime) -> dict | None:
        """La richiesta valida, legata a `utente_id` (la prima volta) con un segreto nuovo per il modulo del consenso.
        None se non c'è, è scaduta o è già legata a un altro utente."""
        return await self._richieste.find_one_and_update(
            {"hash": hash_token(token), "scade_il": {"$gt": ora}, "utente_id": {"$in": [None, utente_id]}},
            {"$set": {"utente_id": utente_id, "segreto": hash_token(segreto)}},
            return_document=ReturnDocument.AFTER)

    async def consuma_richiesta(self, token: str, utente_id: ObjectId, segreto: str, *, ora: datetime) -> dict | None:
        """La richiesta, una volta sola, se è di `utente_id`, il segreto del modulo coincide e non è scaduta."""
        return await self._richieste.find_one_and_delete({
            "hash": hash_token(token), "utente_id": utente_id, "segreto": hash_token(segreto),
            "scade_il": {"$gt": ora}})

    # ── codici di autorizzazione ──

    async def salva_codice(self, codice: str, dati: dict, *, ora: datetime, scade_il: datetime) -> None:
        await self._codici.insert_one({"hash": hash_token(codice), **dati, "creato_il": ora, "scade_il": scade_il})

    async def consuma_codice(self, codice: str, *, ora: datetime) -> dict | None:
        """Il codice, una volta sola (anche se poi lo scambio fallisce: un codice provato non vale più)."""
        doc = await self._codici.find_one_and_delete({"hash": hash_token(codice)})
        return doc if doc and doc["scade_il"] > ora else None

    # ── collegamenti e token ──

    async def nuovo_collegamento(self, documento: dict) -> None:
        await self._collegamenti.insert_one(documento)

    async def salva_token(self, token: str, dati: dict) -> None:
        await self._token.insert_one({"hash": hash_token(token), **dati})

    async def token_valido(self, token: str, tipo: str, *, ora: datetime) -> dict | None:
        return await self._token.find_one({"hash": hash_token(token), "tipo": tipo, "scade_il": {"$gt": ora}})

    async def usa_rinnovo(self, token: str, *, ora: datetime) -> dict | None:
        """Segna come usato il token di rinnovo (rotazione): il documento se era valido e mai usato, altrimenti None."""
        return await self._token.find_one_and_update(
            {"hash": hash_token(token), "tipo": RINNOVO, "usato_il": None, "scade_il": {"$gt": ora}},
            {"$set": {"usato_il": ora}})

    async def rinnovo_gia_usato(self, token: str) -> dict | None:
        return await self._token.find_one({"hash": hash_token(token), "tipo": RINNOVO, "usato_il": {"$ne": None}})

    async def segna_uso(self, catena: ObjectId, *, ora: datetime, ogni: timedelta) -> None:
        """L'ultimo uso del collegamento, al massimo una scrittura ogni `ogni` (non a ogni chiamata di Claude)."""
        await self._collegamenti.update_one(
            {"_id": catena, "$or": [{"ultimo_uso_il": None}, {"ultimo_uso_il": {"$lt": ora - ogni}}]},
            {"$set": {"ultimo_uso_il": ora}})

    async def collegamenti_di(self, utente_id: ObjectId) -> list[dict]:
        return await self._collegamenti.find({"utente_id": utente_id}).sort("creato_il", -1).to_list()

    async def revoca_catena(self, catena: ObjectId, *, utente_id: ObjectId | None = None) -> bool:
        """Toglie il collegamento e tutti i suoi token. Con `utente_id`, solo se il collegamento è suo."""
        filtro: dict = {"_id": catena} if utente_id is None else {"_id": catena, "utente_id": utente_id}
        tolto = await self._collegamenti.find_one_and_delete(filtro)
        if tolto is None and utente_id is not None:
            return False
        await self._token.delete_many({"catena": catena})
        return True
