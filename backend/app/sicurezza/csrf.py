"""Protezione CSRF per le richieste che modificano dati (metodi non sicuri), come in Corda Rossa.

Due controlli indipendenti, entrambi obbligatori:
1. `Origin` uguale all'origine del sito. I siti fratelli `*.restservice.it` sono "same-site" per i cookie
   SameSite ma hanno un'origine diversa: vengono respinti. Senza Origin si accetta solo `Sec-Fetch-Site:
   same-origin`, che il browser imposta da sé e nessuno script può falsificare.
2. Double submit: l'intestazione `X-CSRF-Token` deve coincidere col cookie `__Host-sid-csrf` (leggibile da
   JavaScript, non sovrascrivibile dai sottodomini grazie al prefisso `__Host-`).
Il cookie viene emesso alla prima risposta che lo trova assente. Una richiesta respinta non arriva alla rotta.

Il cookie è `SameSite=Lax`, non Strict (ruling F0-R7): su WebKit (Safari, ogni browser su iPhone) `document.cookie`
non restituisce i cookie Strict in una pagina aperta da una navigazione partita da un altro sito (il ritorno da
Google, un link da Telegram o da un'email), e la prima scrittura partirebbe senza `X-CSRF-Token`. SameSite non è la
protezione: lo sono l'Origin e il segreto del doppio invio, che un altro sito non può leggere né scrivere.

Fase 2 (§3.12.1 del piano), solo per le POST e con confronto ESATTO sul percorso (mai per prefisso):
- `esenti` (`ESENTI_CSRF`): nessun controllo. Le POST del provider di posta (disiscrizione in un clic, RFC 8058) e
  di Telegram (webhook) non hanno né Origin né cookie; le rotte si proteggono da sé (token nella query, segreto del
  webhook) e non leggono mai la sessione. Dal rilascio CR anche le POST di RS (`ESENTI_RS`): le chiama il backend
  di RS da server a server con la chiave Bearer, senza cookie né Origin, e la dipendenza `collegamento_rs` le rifiuta a
  chi non è la macchina stessa.
- `solo_origine` (`SOLO_ORIGINE_CSRF`): solo il controllo 1, niente doppio invio. Sono le rotte a token delle pagine
  `/azione` e `/non-ricevere` e del service worker: il service worker non legge i cookie, e la prima pagina aperta da
  un'email può non avere ancora il cookie.
Un altro metodo sugli stessi percorsi ha i due controlli di sempre: le rotte sono tutte POST, e un PUT o un DELETE
inatteso si ferma qui (403) invece di dipendere dal routing.
"""
from __future__ import annotations

import hmac
import secrets

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.errori import risposta_errore

COOKIE_CSRF = "__Host-sid-csrf"
HEADER_CSRF = "X-CSRF-Token"
_METODI_SICURI = frozenset({"GET", "HEAD", "OPTIONS"})
_METODO_ALLEGGERITO = "POST"  # l'unico metodo a cui valgono esenti e solo_origine
# sid: le POST che Claude manda da server a server al server OAuth (nessun cookie né Origin: le difendono il codice
# monouso con PKCE e il refresh a rotazione) e la registrazione dinamica del client (RFC 7591). Il server MCP (`/mcp`)
# non passa da qui: `main.py` lo smista prima dei middleware dell'app, e vuole solo il token Bearer
ESENTI_CSRF = frozenset({"/oauth/token", "/oauth/register"})
# La decisione sulla pagina di consenso: un modulo HTML (niente intestazione X-CSRF-Token), protetto dall'Origin e dal
# segreto monouso della richiesta di autorizzazione, legata alla sessione di chi l'ha aperta
SOLO_ORIGINE_CSRF = frozenset({"/oauth/decisione"})


class MiddlewareCsrf(BaseHTTPMiddleware):
    def __init__(self, app, *, origine: str, esenti: frozenset[str] = frozenset(),
                 solo_origine: frozenset[str] = frozenset()):
        super().__init__(app)
        self._origine = origine
        self._esenti = esenti
        self._solo_origine = solo_origine

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        token_cookie = request.cookies.get(COOKIE_CSRF, "")
        alleggerita = request.method == _METODO_ALLEGGERITO
        # Il percorso del routing, già decodificato. Non request.url.path: lo ricava rileggendo l'URL ricomposto, e con
        # un «%3F» o un «%23» nel percorso si ferma prima (…/webhook%3Fx darebbe …/webhook, che il routing non vede)
        percorso = request.scope["path"]
        if request.method not in _METODI_SICURI and not (alleggerita and percorso in self._esenti):
            motivo = self._motivo_rifiuto(request, token_cookie,
                                          doppio_invio=not (alleggerita and percorso in self._solo_origine))
            if motivo:
                return risposta_errore(request, 403, "csrf", f"Richiesta rifiutata per sicurezza: {motivo}")
        risposta = await call_next(request)
        if not token_cookie:
            risposta.set_cookie(COOKIE_CSRF, secrets.token_urlsafe(32), path="/", secure=True, httponly=False,
                                samesite="lax")
        return risposta

    def _motivo_rifiuto(self, request: Request, token_cookie: str, *, doppio_invio: bool) -> str | None:
        origine = request.headers.get("origin")
        # «null» vale come assente: è l'Origin di un modulo HTML inviato da una pagina con Referrer-Policy
        # no-referrer (specifica Fetch, «append a request Origin header»). Decide Sec-Fetch-Site, che il browser
        # imposta da sé e nessuno script può falsificare (sid, 03/12/2026: la pagina di consenso OAuth)
        if origine is None or origine == "null":
            if request.headers.get("sec-fetch-site") != "same-origin":
                return "il browser non ha indicato da quale pagina arriva. Ricarica la pagina e riprova."
        elif origine != self._origine:
            return "arriva da un altro sito."
        if not doppio_invio:
            return None
        token_header = request.headers.get(HEADER_CSRF, "")
        # In byte: compare_digest su stringhe non ASCII solleverebbe TypeError (un 500 al posto del 403)
        if not token_cookie or not token_header or not hmac.compare_digest(token_cookie.encode(),
                                                                           token_header.encode()):
            return "il token di protezione manca o è scaduto. Ricarica la pagina e riprova."
        return None
