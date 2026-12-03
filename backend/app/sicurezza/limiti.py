"""Limiti: frequenza delle richieste (contatori su MongoDB) e dimensione del corpo delle richieste.

Frequenza a finestra fissa: un documento per (chiave, inizio della finestra), con l'indice TTL che lo cancella
dopo la fine. I contatori sopravvivono ai riavvii e valgono anche con più processi.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime

from pymongo import IndexModel, ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.database import collezione_invii
from app.errori import ErroreApp, risposta_errore, risposta_errore_http
from app.orologio import Orologio, adesso

INDICI = {"limiti": [IndexModel("scade_il", expireAfterSeconds=0)]}


class Limitatore:
    def __init__(self, db: AsyncDatabase, *, orologio: Orologio = adesso):
        # Fuori transazione con `SCRITTURA_INVII` (w:1, j:true esplicito): non dipende da un `majority` globale
        # che con un nodo dati fermo la lascerebbe appesa (ruling del controller al T6b-1)
        self._c = collezione_invii(db, "limiti")
        self._ora = orologio

    async def consenti(self, chiave: str, massimo: int, finestra_s: int) -> bool:
        """Conta una richiesta per `chiave` ("<operazione>:<HMAC dell'IP>" o "<operazione>:u:<utente>", dalle
        dipendenze di `app/dipendenze.py`): False quando nella finestra corrente di
        `finestra_s` secondi le richieste superano `massimo`. Chi chiama decide la risposta (di solito un 429)."""
        inizio = int(self._ora().timestamp()) // finestra_s * finestra_s
        doc = await self._c.find_one_and_update(
            {"_id": f"{chiave}:{inizio}"},
            {"$inc": {"n": 1}, "$setOnInsert": {"scade_il": datetime.fromtimestamp(inizio + finestra_s, UTC)}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return doc["n"] <= massimo


class MiddlewareLimiteCorpo:
    """413 nel formato unico se il corpo supera `massimo` byte: subito dal Content-Length, oppure contando i byte
    che arrivano a pezzi. Il LimitRequestBody di Apache non vale per le richieste inoltrate al proxy.

    Rilascio 3B (D3B-11): `eccezioni` = tuple `(percorso, metodo, massimo, codice, messaggio)`: le richieste col
    `metodo` e il percorso che corrisponde per intero all'espressione `percorso` (i caricamenti dei documenti, a corpo
    grezzo) hanno il loro `massimo` e un 413 col loro `codice` e `messaggio` («file_troppo_grande»); tutte le altre,
    anche con un altro metodo sullo stesso percorso, restano a `massimo`.

    Va aggiunto per PRIMO (il più interno dei nostri middleware): un'eccezione sollevata leggendo il corpo dentro
    un BaseHTTPMiddleware arriva a FastAPI avvolta in un ExceptionGroup e diventerebbe un 400. Per lo stesso motivo
    non si usa il RequestBodyLimitMiddleware di Starlette, che inoltre risponde in testo semplice.
    """

    def __init__(self, app: ASGIApp, *, massimo: int,
                 eccezioni: Sequence[tuple[re.Pattern[str], str, int, str, str]] = ()):
        self.app = app
        self._massimo = massimo
        self._eccezioni = tuple(eccezioni)

    def _limite(self, scope: Scope) -> tuple[int, tuple[str, str] | None]:
        """Il massimo per questa richiesta e, per un'eccezione, il suo codice e messaggio."""
        for percorso, metodo, massimo, codice, messaggio in self._eccezioni:
            if scope.get("method") == metodo and percorso.fullmatch(scope.get("path", "")):
                return massimo, (codice, messaggio)
        return self._massimo, None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        massimo, proprio = self._limite(scope)
        lunghezza = Headers(scope=scope).get("content-length", "")
        if lunghezza.isdigit() and int(lunghezza) > massimo:
            risposta = (risposta_errore(Request(scope), 413, *proprio) if proprio is not None
                        else risposta_errore_http(Request(scope), 413))
            await risposta(scope, receive, send)
            return
        ricevuti = 0

        async def ricevi_col_limite() -> Message:
            nonlocal ricevuti
            messaggio = await receive()
            if messaggio["type"] == "http.request":
                ricevuti += len(messaggio.get("body", b""))
                if ricevuti > massimo:
                    if proprio is not None:   # → gestore degli ErroreApp (chi legge il corpo è la rotta)
                        raise ErroreApp(proprio[0], proprio[1], 413)
                    raise HTTPException(status_code=413)  # → gestore degli errori HTTP, formato unico
            return messaggio

        await self.app(scope, ricevi_col_limite, send)
