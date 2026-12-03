"""Rotte /api/auth (copiate da rsTask): accesso con Google al gestionale, sessione corrente, uscita.

Le rotte leggono la richiesta, chiamano il servizio e impostano i cookie: la logica sta in `servizio.py`.

- `GET google/inizio?dopo=/percorso` → 302 a Google; il cookie `__Host-sid-stato` lega lo state a questo browser.
- `GET google/callback` (navigazione del browser da Google, senza CSRF: lo protegge lo state legato al browser) →
  302 a `ORIGINE + dopo` col cookie di sessione, oppure a `/accesso?errore=<codice>[&dopo=…]`: la pagina di
  accesso mostra il messaggio del codice (i codici sono in `servizio.py`). Lo stesso ritorno ripetuto entro 2 minuti
  da uno riuscito, senza sessione valida o con quella dello stesso utente, è un 302 a `ORIGINE + dopo` senza cookie
  nuovi e senza toccare quello dello state. È l'URI registrato sul client OAuth di Google del progetto «sid».
  Inizio e ritorno sono navigazioni a pagina intera: OGNI esito è un 302, mai un JSON. Anche Google non attivo,
  troppi tentativi (30 ogni 10 minuti per IP su ciascuno dei due) e i guasti imprevisti (Mongo giù, dato illeggibile:
  nel log con l'id della richiesta, il tipo e la traccia, mai il messaggio né la query: `registra_errore`) rimandano
  a `/accesso?errore=…`.
- `GET sessione` → `{"utente": {…}}`, oppure `{"utente": null}` per chi non è entrato (200: è la prima chiamata di ogni
  pagina, e un 401 comparirebbe come errore nella console del browser di ogni visitatore).
- `POST esci` → 204 (CSRF obbligatorio, dal middleware).
"""
from __future__ import annotations

import logging
from urllib.parse import urlencode

from fastapi import APIRouter, Request, Response
from fastapi.responses import RedirectResponse

from app.account.modelli import RispostaSessione
from app.account.servizio import (
    ACCESSO_NON_VALIDO,
    DURATA_ACCESSO_GOOGLE,
    GOOGLE_NON_RIUSCITO,
    TROPPI_TENTATIVI,
    ErroreAccesso,
    percorso_interno,
)
from app.dipendenze import ServiziDep, UtenteFacoltativoDep, entro_il_limite, ip_client
from app.log_errori import registra_errore
from app.sicurezza.sessioni import COOKIE_SESSIONE, cancella_cookie_sessione, imposta_cookie_sessione

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["account"])

COOKIE_STATO = "__Host-sid-stato"
ACCESSI_PER_IP, FINESTRA_ACCESSI_S = 30, 600


def _alla_pagina_di_accesso(origine: str, codice: str, dopo: str | None = None) -> RedirectResponse:
    """302 alla pagina di accesso, che mostra il messaggio del codice; `dopo` (se noto) è la pagina chiesta."""
    parametri = {"errore": codice} if dopo is None else {"errore": codice, "dopo": dopo}
    return RedirectResponse(f"{origine}/accesso?{urlencode(parametri)}", status_code=302)


def _id_richiesta(request: Request) -> str:
    return getattr(request.state, "id_richiesta", None) or "?"


@router.get("/google/inizio")
async def google_inizio(request: Request, s: ServiziDep, dopo: str | None = None) -> RedirectResponse:
    origine = s.impostazioni.origine
    try:  # anche il limite: è il primo a usare Mongo
        if not await entro_il_limite(request, s, "google-inizio", ACCESSI_PER_IP, FINESTRA_ACCESSI_S):
            return _alla_pagina_di_accesso(origine, TROPPI_TENTATIVI, percorso_interno(dopo))
        inizio = await s.accesso.google_inizio(dopo)
    except ErroreAccesso as e:
        return _alla_pagina_di_accesso(origine, e.codice, e.dopo)
    except Exception as e:
        # Nel log solo id, tipo e traccia: la query (dopo) può contenere dati dell'utente, il messaggio un indirizzo
        registra_errore(log, logging.ERROR, "Errore imprevisto all'avvio dell'accesso con Google, richiesta %s",
                        _id_richiesta(request), errore=e)
        return _alla_pagina_di_accesso(origine, GOOGLE_NON_RIUSCITO, percorso_interno(dopo))
    risposta = RedirectResponse(inizio.url, status_code=302)
    # Lax: il cookie deve tornare con la navigazione da Google (GET che parte da un altro sito)
    risposta.set_cookie(COOKIE_STATO, inizio.legame, max_age=int(DURATA_ACCESSO_GOOGLE.total_seconds()), path="/",
                        secure=True, httponly=True, samesite="lax")
    return risposta


@router.get("/google/callback")
async def google_callback(request: Request, s: ServiziDep, state: str = "", code: str = "",
                          error: str = "") -> RedirectResponse:
    origine = s.impostazioni.origine
    codice_rifiuto: str | None = None
    try:  # anche il limite: è il primo a usare Mongo
        if await entro_il_limite(request, s, "google-ritorno", ACCESSI_PER_IP, FINESTRA_ACCESSI_S):
            esito = await s.accesso.google_ritorno(
                state=state, codice=code, errore=error, legame=request.cookies.get(COOKIE_STATO, ""),
                ip=ip_client(request), token_precedente=request.cookies.get(COOKIE_SESSIONE, ""))
            risposta = RedirectResponse(origine + esito.dopo, status_code=302)
            if esito.token_sessione is None:
                # Ritorno ripetuto entro 2 minuti da uno riuscito: la sessione l'ha aperta quello (il suo cookie, se
                # non c'è ancora, sta arrivando), e il cookie dello state (se c'è) è di un altro accesso partito
                # intanto, che deve ancora tornare
                return risposta
            imposta_cookie_sessione(risposta, esito.token_sessione, durata=s.sessioni.durata)
        else:
            risposta = _alla_pagina_di_accesso(origine, TROPPI_TENTATIVI)
    except ErroreAccesso as e:
        codice_rifiuto = e.codice
        risposta = _alla_pagina_di_accesso(origine, e.codice, e.dopo)
    except Exception as e:
        # Nel log solo id, tipo e traccia, mai la query (codice OAuth e state) né il messaggio
        registra_errore(log, logging.ERROR, "Errore imprevisto al ritorno da Google, richiesta %s",
                        _id_richiesta(request), errore=e)
        risposta = _alla_pagina_di_accesso(origine, GOOGLE_NON_RIUSCITO)
    # Lo state è stato usato (o era da buttare): il cookie che lo legava al browser non serve più. Tranne con
    # `accesso_non_valido`: lo state ricevuto non è quello del cookie (o manca, o è scaduto), e con due schede il
    # cookie è quello dell'accesso partito per ultimo, che deve ancora tornare da Google (scade da solo in 10 minuti)
    if codice_rifiuto != ACCESSO_NON_VALIDO:
        risposta.delete_cookie(COOKIE_STATO, path="/", secure=True, httponly=True, samesite="lax")
    return risposta


@router.get("/sessione")
async def sessione(u: UtenteFacoltativoDep, s: ServiziDep) -> RispostaSessione:
    # Un cookie non valido (scaduto, sconosciuto) non si cancella qui: una GET partita prima di un nuovo accesso in
    # un'altra scheda cancellerebbe il cookie appena emesso; quello vecchio il browser lo butta da sé alla scadenza
    return RispostaSessione(utente=s.accesso.profilo(u) if u else None)


@router.post("/esci", status_code=204)
async def esci(request: Request, s: ServiziDep) -> Response:
    await s.accesso.esci(request.cookies.get(COOKIE_SESSIONE, ""), ip=ip_client(request))
    risposta = Response(status_code=204)
    cancella_cookie_sessione(risposta)
    return risposta
