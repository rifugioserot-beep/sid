"""Intestazioni di sicurezza e identificativo di richiesta per le risposte del backend.

Regola (come in RS e Corda Rossa): il backend le imposta per /api, Apache solo per i file statici del frontend.
Nessun duplicato. HSTS senza `preload`: vale per task.restservice.it e i suoi sottodomini, la lista dei browser
riguarda solo il dominio restservice.it (decisione di RS).
"""
from __future__ import annotations

import secrets

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

INTESTAZIONI = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}


def applica_intestazioni(risposta: Response, id_richiesta: str | None) -> None:
    """Aggiunge le intestazioni di sicurezza (una rotta può impostarne una sua, es. Cache-Control) e l'id."""
    for nome, valore in INTESTAZIONI.items():
        risposta.headers.setdefault(nome, valore)
    if id_richiesta:
        risposta.headers["X-Id-Richiesta"] = id_richiesta


class MiddlewareIntestazioni(BaseHTTPMiddleware):
    """Il più esterno dopo MiddlewareErroriImprevisti: assegna l'id della richiesta prima di tutti gli altri e copre
    anche i loro rifiuti."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.id_richiesta = secrets.token_hex(6)
        risposta = await call_next(request)
        applica_intestazioni(risposta, request.state.id_richiesta)
        return risposta
