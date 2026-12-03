"""GET /api/salute (il servizio e il database rispondono) e GET /api/configurazione (dati pubblici che il frontend
non deve ripetere nel codice: il nome del sito, se l'accesso con Google è attivo, l'indirizzo del server MCP da
incollare in Claude). Copiato da rsTask e ridotto."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.database import database_raggiungibile
from app.dipendenze import ServiziDep
from app.errori import ServizioNonDisponibile

router = APIRouter(prefix="/api", tags=["sito"])


class Salute(BaseModel):
    ok: bool
    database: Literal["ok"]


class Configurazione(BaseModel):
    nome_sito: str
    google_attivo: bool
    url_mcp: str  # l'indirizzo del connettore da aggiungere in Claude


@router.get("/salute")
async def salute(s: ServiziDep) -> Salute:
    if not await database_raggiungibile(s.db):
        raise ServizioNonDisponibile("Il database non risponde: il servizio è momentaneamente non disponibile, "
                                     "riprova tra poco.", codice="database_non_disponibile")
    return Salute(ok=True, database="ok")


@router.get("/configurazione")
async def configurazione(s: ServiziDep) -> Configurazione:
    imp = s.impostazioni
    return Configurazione(nome_sito=imp.nome_sito, google_attivo=imp.google_configurato, url_mcp=imp.url_mcp)
