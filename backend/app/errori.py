"""Errori applicativi e formato unico delle risposte d'errore.

Ogni errore arriva al browser come {codice, messaggio, dettagli?, id_richiesta}:
- `codice` è stabile e dice al frontend cosa fare;
- `messaggio` finisce così com'è nell'avviso all'utente, quindi dice COSA non va e PERCHÉ, in italiano;
- `id_richiesta` è lo stesso dell'intestazione X-Id-Richiesta e dei log: lega una segnalazione alla riga di log.
Le eccezioni impreviste diventano un 500 senza dettagli interni (`MiddlewareErroriImprevisti`), e nel log vanno con
l'id della richiesta, il tipo e la traccia, mai con il messaggio (ruling F1-R11).

I dati non validi sono sempre un 422 `dati_non_validi` con `dettagli = {"campi": [...], "messaggi": {...}}`:
- `campi`: i percorsi dei campi sbagliati («persone.0.nome»; «richiesta» per un controllo sul corpo intero);
- `messaggi`: `{campo: messaggio}` solo per i rifiuti dei NOSTRI validatori (`ValoreNonValido`: frasi in italiano
  scritte da noi, che non contengono mai il valore inviato), da mostrare accanto al campo; gli errori di Pydantic
  (in inglese) e gli altri ValueError non hanno messaggio, e il frontend usa il suo testo generico.
Mai i valori inviati, che potrebbero essere dati personali.
"""
from __future__ import annotations

import logging
from typing import Any, ClassVar

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.log_errori import registra_errore
from app.sicurezza.intestazioni import applica_intestazioni
from app.valore_non_valido import ValoreNonValido

log = logging.getLogger(__name__)


class ErroreApp(Exception):
    """Errore previsto: codice stabile per il frontend, messaggio per l'utente, stato HTTP e dettagli facoltativi."""

    def __init__(self, codice: str, messaggio: str, stato_http: int, dettagli: dict[str, Any] | None = None):
        super().__init__(messaggio)
        self.codice = codice
        self.messaggio = messaggio
        self.stato_http = stato_http
        self.dettagli = dettagli


class _ErroreTipico(ErroreApp):
    """Base delle sottoclassi: stato HTTP e codice predefinito fissi, si passa solo il messaggio (e, se serve, un
    codice più preciso): `Vietato("Solo il moderatore può invitare.", codice="non_moderatore")`."""

    STATO_HTTP: ClassVar[int]
    CODICE: ClassVar[str]

    def __init__(self, messaggio: str, *, codice: str | None = None, dettagli: dict[str, Any] | None = None):
        super().__init__(codice or self.CODICE, messaggio, self.STATO_HTTP, dettagli)


class RichiestaNonValida(_ErroreTipico):
    STATO_HTTP = 400
    CODICE = "richiesta_non_valida"


class NonAutenticato(_ErroreTipico):
    STATO_HTTP = 401
    CODICE = "non_autenticato"


class Vietato(_ErroreTipico):
    STATO_HTTP = 403
    CODICE = "vietato"


class NonTrovato(_ErroreTipico):
    STATO_HTTP = 404
    CODICE = "non_trovato"


class DatiNonValidi(_ErroreTipico):
    """Un 422 deciso dal servizio, quando il controllo richiede dati salvati (es. la targa di un bene che non è un
    veicolo). Si crea con `sul_campo`: stessi `dettagli` dei 422 di Pydantic (`campi` e `messaggi`), senza i valori."""
    STATO_HTTP = 422
    CODICE = "dati_non_validi"

    @classmethod
    def sul_campo(cls, campo: str, messaggio: str) -> DatiNonValidi:
        """Il campo `campo` non è valido: `messaggio` (italiano, senza il valore) è anche il suo `dettagli.messaggi`."""
        return cls(messaggio, dettagli={"campi": [campo], "messaggi": {campo: messaggio}})


class Conflitto(_ErroreTipico):
    STATO_HTTP = 409
    CODICE = "conflitto"


class TroppeRichieste(_ErroreTipico):
    STATO_HTTP = 429
    CODICE = "troppe_richieste"


class ServizioNonDisponibile(_ErroreTipico):
    STATO_HTTP = 503
    CODICE = "servizio_non_disponibile"


MESSAGGIO_IMPREVISTO = "Si è verificato un errore imprevisto: riprova tra poco."

_MESSAGGI_HTTP = {
    404: "Indirizzo non trovato.",
    405: "Operazione non consentita su questo indirizzo.",
    413: "Dati inviati troppo grandi: accorcia il testo e riprova.",
}


def risposta_errore(request: Request, stato: int, codice: str, messaggio: str,
                    dettagli: dict[str, Any] | None = None) -> JSONResponse:
    """La risposta d'errore nel formato unico (anche per i rifiuti dei middleware)."""
    corpo: dict[str, Any] = {
        "codice": codice,
        "messaggio": messaggio,
        "id_richiesta": getattr(request.state, "id_richiesta", None),
    }
    if dettagli:
        corpo["dettagli"] = dettagli
    return JSONResponse(corpo, status_code=stato)


def risposta_errore_http(request: Request, stato: int) -> JSONResponse:
    """Errore HTTP generico (404, 405, 413…) nel formato unico, con il messaggio in italiano."""
    return risposta_errore(request, stato, f"http_{stato}", _MESSAGGI_HTTP.get(stato, "Richiesta non valida."))


def _campo(loc: tuple[Any, ...]) -> str:
    # ("body", "persone", 0, "nome") → "persone.0.nome"
    parti = [str(p) for p in loc if p not in ("body", "query", "path")]
    return ".".join(parti) or "richiesta"


def _messaggio_nostro(errore: dict[str, Any]) -> str | None:
    """Il messaggio di un `ValoreNonValido` sollevato da un nostro validatore, altrimenti None (errori di Pydantic in
    inglese, ValueError di altri che potrebbero ripetere il valore)."""
    if errore.get("type") != "value_error":
        return None
    eccezione = (errore.get("ctx") or {}).get("error")
    return str(eccezione) if isinstance(eccezione, ValoreNonValido) else None


def dettagli_validazione(errori: list[dict[str, Any]]) -> dict[str, Any]:
    """`{"campi": [...], "messaggi": {campo: messaggio}}` dagli errori di Pydantic, senza i valori inviati; con più
    errori sullo stesso campo vale il primo messaggio."""
    campi: set[str] = set()
    messaggi: dict[str, str] = {}
    for errore in errori:
        campo = _campo(tuple(errore.get("loc", ())))
        campi.add(campo)
        if (messaggio := _messaggio_nostro(errore)) is not None:
            messaggi.setdefault(campo, messaggio)
    return {"campi": sorted(campi), "messaggi": messaggi}


def registra_gestori(app: FastAPI) -> None:
    @app.exception_handler(ErroreApp)
    async def _errore_app(request: Request, exc: ErroreApp) -> JSONResponse:
        return risposta_errore(request, exc.stato_http, exc.codice, exc.messaggio, exc.dettagli)

    @app.exception_handler(RequestValidationError)
    async def _validazione(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Mai rimandare indietro i valori inviati: potrebbero essere dati personali
        dettagli = dettagli_validazione(list(exc.errors()))
        return risposta_errore(request, 422, "dati_non_validi",
                               f"Alcuni campi non sono validi: {', '.join(dettagli['campi'])}.", dettagli)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        risposta = risposta_errore_http(request, exc.status_code)
        if exc.headers:  # es. Allow nei 405
            risposta.headers.update(exc.headers)
        return risposta


class MiddlewareErroriImprevisti:
    """Il più esterno dei nostri middleware (`main.py` lo aggiunge per ultimo): un'eccezione imprevista (gli
    `ErroreApp` e gli errori HTTP hanno già la loro risposta) diventa il 500 `errore_interno` nel formato unico, con
    le intestazioni di sicurezza e l'id della richiesta, e una riga di log con l'id, il tipo e la traccia, mai con il
    messaggio (`registra_errore`, ruling F1-R11: potrebbe ripetere un valore ricevuto o letto dal database).

    L'eccezione si ferma qui. Con un gestore `exception_handler(Exception)` la gestirebbe il ServerErrorMiddleware di
    Starlette, che dopo la risposta la RILANCIA al server: uvicorn la scriverebbe nel journal con il messaggio
    («Exception in ASGI application»). Se la risposta era già partita non se ne può mandare un'altra: resta solo il
    log."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        partita = False

        async def invia(messaggio: Message) -> None:
            nonlocal partita
            partita = partita or messaggio["type"] == "http.response.start"
            await send(messaggio)

        try:
            await self.app(scope, receive, invia)
        except Exception as e:
            request = Request(scope)
            id_richiesta = getattr(request.state, "id_richiesta", None)
            registra_errore(log, logging.ERROR, "Errore imprevisto nella richiesta %s", id_richiesta or "?", errore=e)
            if partita:
                return
            risposta = risposta_errore(request, 500, "errore_interno", MESSAGGIO_IMPREVISTO)
            # Il 500 nasce fuori da MiddlewareIntestazioni: le intestazioni (e l'id) vanno messe qui
            applica_intestazioni(risposta, id_richiesta)
            await risposta(scope, receive, send)
