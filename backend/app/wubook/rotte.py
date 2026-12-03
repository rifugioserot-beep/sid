"""Rotte di WuBook nel gestionale: `GET /api/wubook` (le strutture collegate), `POST /api/wubook` (nome e chiave API
di WuBook/Zak: si prova la chiave e solo se va si salva; 20 all'ora per utente), `DELETE /api/wubook/{id}`."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field

from app.dipendenze import ServiziDep, UtenteDep, limite_utente
from app.errori import DatiNonValidi, NonTrovato
from app.wubook.kapi import ErroreWuBook

router = APIRouter(prefix="/api/wubook", tags=["wubook"])


class NuovaStrutturaIn(BaseModel):
    nome: str = Field(min_length=1, max_length=60)  # es. «Rifugio Serot»
    chiave: str = Field(min_length=10, max_length=200, repr=False)  # chiave API di Zak (Impostazioni → API)


class Struttura(BaseModel):
    id: str
    nome: str
    creato_il: datetime


@router.get("")
async def elenco_strutture(u: UtenteDep, s: ServiziDep) -> list[Struttura]:
    return [Struttura(**x) for x in await s.wubook.elenco(u.id)]


@router.post("", status_code=201, dependencies=[limite_utente("wubook-prova", 20, 3600)])
async def aggiungi_struttura(corpo: NuovaStrutturaIn, u: UtenteDep, s: ServiziDep) -> Struttura:
    try:
        return Struttura(**await s.wubook.aggiungi(u.id, corpo.nome, corpo.chiave))
    except ErroreWuBook as e:
        raise DatiNonValidi(str(e), codice="wubook_non_valida") from e


@router.delete("/{struttura_id}", status_code=204)
async def togli_struttura(struttura_id: str, u: UtenteDep, s: ServiziDep) -> Response:
    if not await s.wubook.togli(u.id, struttura_id):
        raise NonTrovato("Struttura non trovata: forse l'hai già tolta.", codice="wubook_non_trovata")
    return Response(status_code=204)
