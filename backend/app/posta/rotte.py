"""Rotte della posta nel gestionale.

- `GET /api/caselle` → le caselle collegate dell'utente.
- `POST /api/caselle` → prova la casella (connessione, accesso, cartella delle bozze) e solo se va la salva.
- `POST /api/caselle/{id}/prova` → riprova una casella salvata. Prove e aggiunte: 20 all'ora per utente.
- `DELETE /api/caselle/{id}` → toglie la casella (nessun dato resta su sid).
- `GET /api/allegati/{token}` → scarica l'allegato del link firmato dato a Claude (10 minuti, senza sessione: il
  token è l'autorizzazione).
"""
from __future__ import annotations

from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field

from app.dipendenze import ServiziDep, UtenteDep, limite_utente
from app.errori import DatiNonValidi, NonTrovato
from app.posta.servizio import ErrorePosta, NuovaCasella

router = APIRouter(prefix="/api/caselle", tags=["posta"])
router_allegati = APIRouter(prefix="/api/allegati", tags=["posta"])
PROVE_PER_UTENTE, FINESTRA_PROVE_S = 20, 3600


class NuovaCasellaIn(BaseModel):
    nome: str = Field(min_length=1, max_length=60)  # es. «Gmail personale», «PEC»
    indirizzo: str = Field(min_length=3, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    imap_host: str = Field(min_length=3, max_length=253, pattern=r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")
    imap_porta: int = Field(default=993, ge=1, le=65535)
    utente: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=200, repr=False)


class Casella(BaseModel):
    id: str
    nome: str
    indirizzo: str
    imap_host: str
    imap_porta: int
    cartella_bozze: str | None
    creato_il: datetime
    provata_il: datetime | None


@router.get("")
async def elenco_caselle(u: UtenteDep, s: ServiziDep) -> list[Casella]:
    return [Casella(**c) for c in await s.posta.elenco(u.id)]


@router.post("", status_code=201, dependencies=[limite_utente("caselle-prova", PROVE_PER_UTENTE, FINESTRA_PROVE_S)])
async def aggiungi_casella(corpo: NuovaCasellaIn, u: UtenteDep, s: ServiziDep) -> Casella:
    try:
        return Casella(**await s.posta.aggiungi(u.id, NuovaCasella(**corpo.model_dump())))
    except ErrorePosta as e:
        raise DatiNonValidi(str(e), codice="casella_non_valida") from e


@router.post("/{casella_id}/prova",
             dependencies=[limite_utente("caselle-prova", PROVE_PER_UTENTE, FINESTRA_PROVE_S)])
async def riprova_casella(casella_id: str, u: UtenteDep, s: ServiziDep) -> Casella:
    try:
        return Casella(**await s.posta.riprova(u.id, casella_id))
    except ErrorePosta as e:
        raise DatiNonValidi(str(e), codice="casella_non_valida") from e


@router.delete("/{casella_id}", status_code=204)
async def togli_casella(casella_id: str, u: UtenteDep, s: ServiziDep) -> Response:
    if not await s.posta.togli(u.id, casella_id):
        raise NonTrovato("Casella non trovata: forse l'hai già tolta.", codice="casella_non_trovata")
    return Response(status_code=204)


@router_allegati.get("/{token}")
async def scarica_allegato(token: str, s: ServiziDep) -> Response:
    trovato = await s.posta.scarica_allegato(token)
    if trovato is None:
        raise NonTrovato("Il link all'allegato è scaduto o non è valido: chiedilo di nuovo a Claude.",
                         codice="allegato_non_trovato")
    nome, tipo, contenuto = trovato
    return Response(contenuto, media_type=tipo or "application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(nome)}", "Cache-Control": "no-store"})
