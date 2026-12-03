"""Rotte delle regole nel gestionale: `GET /api/regole`, `POST /api/regole/{id}/attiva` ({"attiva": bool}),
`DELETE /api/regole/{id}`, `GET /api/regole/registro`. Le regole nuove si dettano a Claude (strumento
regola_aggiungi): qui si vedono, si sospendono e si tolgono."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Response
from pydantic import BaseModel

from app.dipendenze import ServiziDep, UtenteDep
from app.errori import NonTrovato

router = APIRouter(prefix="/api/regole", tags=["regole"])


class Regola(BaseModel):
    id: str
    frase: str
    condizioni: dict[str, str]
    azione: str
    cartella: str
    casella_id: str | None
    attiva: bool
    creato_il: datetime
    applicazioni: int
    ultima_il: datetime | None


class AttivaIn(BaseModel):
    attiva: bool


class VoceRegistro(BaseModel):
    il: datetime
    regola: str
    uid: str
    da: str
    oggetto: str
    azione: str
    destinazione: str
    esito: str
    errore: str | None


@router.get("")
async def elenco_regole(u: UtenteDep, s: ServiziDep) -> list[Regola]:
    return [Regola(**r) for r in await s.regole.elenco(u.id)]


@router.get("/registro")
async def registro_regole(u: UtenteDep, s: ServiziDep) -> list[VoceRegistro]:
    return [VoceRegistro(**v) for v in await s.regole.registro(u.id, 30)]


@router.post("/{regola_id}/attiva", status_code=204)
async def attiva_regola(regola_id: str, corpo: AttivaIn, u: UtenteDep, s: ServiziDep) -> Response:
    if not await s.regole.imposta_attiva(u.id, regola_id, corpo.attiva):
        raise NonTrovato("Regola non trovata.", codice="regola_non_trovata")
    return Response(status_code=204)


@router.delete("/{regola_id}", status_code=204)
async def togli_regola(regola_id: str, u: UtenteDep, s: ServiziDep) -> Response:
    if not await s.regole.elimina(u.id, regola_id):
        raise NonTrovato("Regola non trovata: forse l'hai già tolta.", codice="regola_non_trovata")
    return Response(status_code=204)
