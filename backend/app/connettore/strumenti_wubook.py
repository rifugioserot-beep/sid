"""Gli strumenti MCP di WuBook: camere libere con i prezzi, prenotazioni per data d'arrivo. Solo lettura."""
from __future__ import annotations

from collections.abc import Callable
from datetime import date

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.connettore.server import LETTURA, utente_del_token
from app.dipendenze import Servizi
from app.wubook.kapi import ErroreWuBook


def _data(valore: str, nome: str) -> date:
    try:
        return date.fromisoformat(valore)
    except (TypeError, ValueError) as e:
        raise ToolError(f"«{nome}» deve essere una data AAAA-MM-GG (es. 2026-12-31).") from e


def registra_strumenti_wubook(mcp: MCPServer, servizi: Callable[[], Servizi]) -> None:

    @mcp.tool(name="camere_disponibili", title="Camere libere e prezzi", annotations=LETTURA)
    async def camere_disponibili(arrivo: str, partenza: str, adulti: int = 2, bambini: int = 0, ragazzi: int = 0,
                                 neonati: int = 0, struttura: str = "") -> dict:
        """Camere libere e prezzi su WuBook per le date e gli ospiti (date AAAA-MM-GG; la partenza è il giorno in cui
        si lascia la camera: per «la notte del 31» arrivo 31, partenza 1). Per ogni struttura dell'utente (o solo
        `struttura` = id): le opzioni prenotabili con tipologia, listino, trattamento, prezzo per notte, totale e camere
        libere, dal prezzo più basso. Lista vuota = nessuna camera per quell'occupazione in quelle date."""
        ospiti = {"adults": adulti, "children": bambini, "teens": ragazzi, "babies": neonati}
        try:
            risultati = await servizi().wubook.disponibilita(utente_del_token(), _data(arrivo, "arrivo"),
                                                              _data(partenza, "partenza"), ospiti,
                                                              struttura_id=struttura)
        except ErroreWuBook as e:
            raise ToolError(str(e)) from e
        return {"strutture": risultati}

    @mcp.tool(name="prenotazioni_camere", title="Prenotazioni delle camere", annotations=LETTURA)
    async def prenotazioni_camere(arrivi_dal: str, arrivi_al: str, struttura: str = "") -> dict:
        """Le prenotazioni WuBook con arrivo tra `arrivi_dal` e `arrivi_al` (AAAA-MM-GG, al massimo 62 giorni):
        codice, stato, cliente, arrivo, partenza, camere, ospiti, totale, pagato, canale."""
        try:
            risultati = await servizi().wubook.prenotazioni(utente_del_token(), _data(arrivi_dal, "arrivi_dal"),
                                                             _data(arrivi_al, "arrivi_al"), struttura_id=struttura)
        except ErroreWuBook as e:
            raise ToolError(str(e)) from e
        return {"strutture": risultati}
