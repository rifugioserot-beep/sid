"""Rotte del server OAuth di sid e dei collegamenti nel gestionale.

- `GET /.well-known/oauth-authorization-server` → metadati (RFC 8414).
- `POST /oauth/register` → registrazione dinamica del client (RFC 7591), 20 all'ora per IP.
- `GET /oauth/authorize` → controlla e salva la richiesta, poi 302 alla pagina di consenso.
- `GET /oauth/consenso?r=…` → senza sessione 302 all'accesso con Google (che torna qui), altrimenti la pagina.
- `POST /oauth/decisione` → modulo della pagina di consenso (CSRF: solo Origin + segreto monouso), 303 a Claude.
- `POST /oauth/token` → scambio del codice e rinnovo (form-urlencoded, JSON in risposta, mai in cache).
- `GET /api/collegamenti`, `DELETE /api/collegamenti/{id}` → i collegamenti a Claude dell'utente e la revoca.
"""
from __future__ import annotations

from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from app.dipendenze import ServiziDep, UtenteDep, UtenteFacoltativoDep, entro_il_limite
from app.errori import NonTrovato
from app.oauth.pagine import pagina_consenso, pagina_errore
from app.oauth.servizio import ErroreOAuth, RichiestaDaNonRimandare, RimandoConErrore

_SENZA_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
REGISTRAZIONI_PER_IP, FINESTRA_REGISTRAZIONI_S = 20, 3600
TOKEN_PER_IP, FINESTRA_TOKEN_S = 120, 600

router_metadati = APIRouter(tags=["oauth"])
router = APIRouter(prefix="/oauth", tags=["oauth"])
router_collegamenti = APIRouter(prefix="/api/collegamenti", tags=["collegamenti"])


@router_metadati.get("/.well-known/oauth-authorization-server")
async def metadati(s: ServiziDep) -> JSONResponse:
    return JSONResponse(s.oauth.metadati(emittente=s.emittente_oauth),
                        headers={"Cache-Control": "public, max-age=3600"})


@router.post("/register")
async def registra(request: Request, s: ServiziDep) -> JSONResponse:
    if not await entro_il_limite(request, s, "oauth-register", REGISTRAZIONI_PER_IP, FINESTRA_REGISTRAZIONI_S):
        return JSONResponse({"error": "temporarily_unavailable",
                             "error_description": "Troppe registrazioni da questa connessione: riprova più tardi."},
                            status_code=429)
    try:
        dati = await request.json()
    except ValueError:
        dati = None
    try:
        corpo = await s.oauth.registra_client(dati)
    except ErroreOAuth as e:
        return JSONResponse(e.corpo(), status_code=e.stato, headers=_SENZA_CACHE)
    return JSONResponse(corpo, status_code=201, headers=_SENZA_CACHE)


@router.get("/authorize", response_model=None)
async def autorizza(request: Request, s: ServiziDep) -> Response:
    try:
        token = await s.oauth.nuova_richiesta(request.query_params)
    except RichiestaDaNonRimandare as e:
        return pagina_errore(str(e))
    except RimandoConErrore as e:
        return RedirectResponse(e.url, status_code=302)
    return RedirectResponse(f"{s.impostazioni.origine}/oauth/consenso?{urlencode({'r': token})}", status_code=302)


@router.get("/consenso", response_model=None)
async def consenso(s: ServiziDep, u: UtenteFacoltativoDep, r: str = "") -> Response:
    if u is None:
        dopo = f"/oauth/consenso?{urlencode({'r': r})}"
        return RedirectResponse(f"{s.impostazioni.origine}/api/auth/google/inizio?{urlencode({'dopo': dopo})}",
                                status_code=302)
    c = await s.oauth.apri_consenso(r, u.id)
    if c is None:
        return pagina_errore("La richiesta di collegamento è scaduta o non è più valida: ricomincia da Claude.")
    return pagina_consenso(c, email=s.accesso.profilo(u).email)


@router.post("/decisione", response_model=None)
async def decisione(request: Request, s: ServiziDep, u: UtenteFacoltativoDep) -> Response:
    if u is None:
        return pagina_errore("La sessione è scaduta: ricomincia il collegamento da Claude.", stato=401)
    modulo = await request.form()
    scelta = str(modulo.get("scelta", ""))
    if scelta not in {"consenti", "nega"}:
        return pagina_errore("Scelta non valida: ricomincia il collegamento da Claude.")
    url = await s.oauth.decidi(str(modulo.get("r", "")), str(modulo.get("segreto", "")), u.id,
                               consenti=scelta == "consenti")
    if url is None:
        return pagina_errore("La richiesta di collegamento è scaduta o è già stata usata: ricomincia da Claude.")
    return RedirectResponse(url, status_code=303)


@router.post("/token")
async def token(request: Request, s: ServiziDep) -> JSONResponse:
    if not await entro_il_limite(request, s, "oauth-token", TOKEN_PER_IP, FINESTRA_TOKEN_S):
        return JSONResponse({"error": "temporarily_unavailable", "error_description": "Troppe richieste."},
                            status_code=429, headers=_SENZA_CACHE)
    if not request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        errore = ErroreOAuth("invalid_request", "Il corpo deve essere application/x-www-form-urlencoded.")
        return JSONResponse(errore.corpo(), status_code=400, headers=_SENZA_CACHE)
    modulo = await request.form()
    try:
        corpo = await s.oauth.token({k: str(v) for k, v in modulo.items()})
    except ErroreOAuth as e:
        return JSONResponse(e.corpo(), status_code=e.stato, headers=_SENZA_CACHE)
    return JSONResponse(corpo, headers=_SENZA_CACHE)


class Collegamento(BaseModel):
    id: str
    nome_client: str
    creato_il: datetime
    ultimo_uso_il: datetime | None


@router_collegamenti.get("")
async def elenco_collegamenti(u: UtenteDep, s: ServiziDep) -> list[Collegamento]:
    return [Collegamento(**c) for c in await s.oauth.collegamenti(u.id)]


@router_collegamenti.delete("/{collegamento_id}", status_code=204)
async def revoca_collegamento(collegamento_id: str, u: UtenteDep, s: ServiziDep) -> Response:
    if not await s.oauth.revoca(u.id, collegamento_id):
        raise NonTrovato("Collegamento non trovato: forse l'hai già tolto.", codice="collegamento_non_trovato")
    return Response(status_code=204)
