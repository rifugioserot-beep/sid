"""Gli strumenti MCP di Fatture in Cloud: fatture ricevute, fatture emesse, documento con il link. Solo lettura."""
from __future__ import annotations

from collections.abc import Callable
from datetime import date

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.connettore.server import LETTURA, utente_del_token
from app.dipendenze import Servizi
from app.fic.client import ErroreFic


def _data(valore: str, nome: str) -> date | None:
    if not valore:
        return None
    try:
        return date.fromisoformat(valore)
    except ValueError as e:
        raise ToolError(f"«{nome}» deve essere una data AAAA-MM-GG.") from e


def registra_strumenti_fic(mcp: MCPServer, servizi: Callable[[], Servizi]) -> None:

    @mcp.tool(name="fic_fatture_ricevute", title="Fatture ricevute (Fatture in Cloud)", annotations=LETTURA)
    async def fic_fatture_ricevute(fornitore: str = "", testo: str = "", dal: str = "", al: str = "",
                                   limite: int = 20, azienda: str = "") -> dict:
        """Le fatture dei fornitori su Fatture in Cloud, dalla più recente: `fornitore` (parte del nome), `testo`
        (nella descrizione), `dal`/`al` (AAAA-MM-GG). Per il PDF di una fattura usa fic_documento con il suo id."""
        try:
            return {"aziende": await servizi().fic.ricevute(utente_del_token(), fornitore=fornitore.strip(),
                                                            testo=testo.strip(), dal=_data(dal, "dal"),
                                                            al=_data(al, "al"), limite=limite, azienda=azienda)}
        except ErroreFic as e:
            raise ToolError(str(e)) from e

    @mcp.tool(name="fic_fatture_emesse", title="Fatture emesse (Fatture in Cloud)", annotations=LETTURA)
    async def fic_fatture_emesse(cliente: str = "", dal: str = "", al: str = "", limite: int = 20,
                                 azienda: str = "") -> dict:
        """Le fatture emesse ai clienti su Fatture in Cloud, dalla più recente, con il link al PDF."""
        try:
            return {"aziende": await servizi().fic.emesse(utente_del_token(), cliente=cliente.strip(),
                                                          dal=_data(dal, "dal"), al=_data(al, "al"), limite=limite,
                                                          azienda=azienda)}
        except ErroreFic as e:
            raise ToolError(str(e)) from e

    @mcp.tool(name="fic_documento", title="Documento di Fatture in Cloud", annotations=LETTURA)
    async def fic_documento(azienda: str, tipo: str, id: int) -> dict:
        """Il dettaglio di una fattura (`tipo` «ricevuta» o «emessa», `id` e `azienda` dai risultati delle ricerche)
        con il link per scaricare il documento, valido 7 giorni: dallo all'utente."""
        try:
            return await servizi().fic.documento(utente_del_token(), azienda, tipo, id)
        except ErroreFic as e:
            raise ToolError(str(e)) from e
