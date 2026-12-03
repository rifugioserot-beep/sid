"""Rotte di Fatture in Cloud nel gestionale: `GET /api/fic` (le aziende collegate), `POST /api/fic` (il token da
Impostazioni → Applicazioni collegate: si leggono le aziende che vede e si collegano tutte; 20 all'ora per utente),
`DELETE /api/fic/{id}`."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field

from app.dipendenze import ServiziDep, UtenteDep, limite_utente
from app.errori import DatiNonValidi, NonTrovato
from app.fic.client import ErroreFic

router = APIRouter(prefix="/api/fic", tags=["fic"])


class TokenIn(BaseModel):
    token: str = Field(min_length=20, max_length=2000, repr=False)


class Azienda(BaseModel):
    id: str
    nome: str
    azienda_id: int
    creato_il: datetime


@router.get("")
async def elenco_aziende(u: UtenteDep, s: ServiziDep) -> list[Azienda]:
    return [Azienda(**a) for a in await s.fic.elenco(u.id)]


@router.post("", status_code=201, dependencies=[limite_utente("fic-prova", 20, 3600)])
async def collega_fic(corpo: TokenIn, u: UtenteDep, s: ServiziDep) -> list[Azienda]:
    try:
        return [Azienda(**a) for a in await s.fic.collega(u.id, corpo.token)]
    except ErroreFic as e:
        raise DatiNonValidi(str(e), codice="fic_non_valido") from e


@router.delete("/{azienda_id}", status_code=204)
async def togli_azienda(azienda_id: str, u: UtenteDep, s: ServiziDep) -> Response:
    if not await s.fic.togli(u.id, azienda_id):
        raise NonTrovato("Azienda non trovata: forse l'hai già tolta.", codice="fic_non_trovata")
    return Response(status_code=204)
