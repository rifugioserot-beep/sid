"""Gli strumenti MCP delle regole sulla posta e delle azioni sui messaggi.

L'utente detta la regola a parole («cancella sempre le email che arrivano da WuBook»): Claude la traduce in condizioni
e azione, la prova con `regola_prova` e la salva con `regola_aggiungi` insieme alla frase originale. sid la applica
da solo alla posta nuova ogni 2 minuti. `regola_aggiungi` è marcata distruttiva perché una regola può cestinare.
"""
from __future__ import annotations

from collections.abc import Callable

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from app.connettore.server import LETTURA, utente_del_token
from app.dipendenze import Servizi
from app.posta.servizio import CARTELLA_PREDEFINITA, ErrorePosta
from app.regole.servizio import ErroreRegole

SCRITTURA = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DISTRUTTIVA = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


def registra_strumenti_regole(mcp: MCPServer, servizi: Callable[[], Servizi]) -> None:

    @mcp.tool(name="regole_elenco", title="Regole sulla posta", annotations=LETTURA)
    async def regole_elenco() -> dict:
        """Le regole sulla posta dell'utente (frase, condizioni, azione, attiva, quante volte applicata)."""
        return {"regole": await servizi().regole.elenco(utente_del_token())}

    @mcp.tool(name="regola_prova", title="Prova una regola", annotations=LETTURA)
    async def regola_prova(mittente: str = "", dominio: str = "", oggetto: str = "", testo: str = "",
                           casella: str = "") -> dict:
        """Quali mail degli ultimi 30 giorni avrebbe preso la regola con queste condizioni (tutte devono valere:
        mittente contiene, dominio del mittente, oggetto contiene, testo contiene). Non tocca nessuna mail: serve a
        mostrare all'utente l'effetto prima di aggiungerla."""
        try:
            return await servizi().regole.prova(utente_del_token(), condizioni={
                "mittente": mittente, "dominio": dominio, "oggetto": oggetto, "testo": testo}, casella_id=casella)
        except ErroreRegole as e:
            raise ToolError(str(e)) from e

    @mcp.tool(name="regola_aggiungi", title="Aggiungi una regola", annotations=DISTRUTTIVA)
    async def regola_aggiungi(frase: str, azione: str, mittente: str = "", dominio: str = "", oggetto: str = "",
                              testo: str = "", cartella: str = "", casella: str = "") -> dict:
        """Salva una regola sulla posta, con la frase dell'utente così come l'ha detta. `azione`: cestino, sposta
        (serve `cartella`), etichetta (copia nella cartella/etichetta, la mail resta in arrivo), letto, importante.
        Condizioni (almeno una, tutte devono valere): mittente, dominio, oggetto, testo. `casella` vuota = tutte.
        Vale solo per la posta che arriva da ora in poi. Prima mostra all'utente il risultato di regola_prova."""
        try:
            return await servizi().regole.aggiungi(utente_del_token(), frase=frase, azione=azione.strip().lower(),
                                                   cartella=cartella, casella_id=casella, condizioni={
                                                       "mittente": mittente, "dominio": dominio, "oggetto": oggetto,
                                                       "testo": testo})
        except ErroreRegole as e:
            raise ToolError(str(e)) from e

    @mcp.tool(name="regola_sospendi", title="Sospendi o riattiva una regola", annotations=SCRITTURA)
    async def regola_sospendi(id: str, attiva: bool = False) -> dict:
        """Sospende (attiva=false) o riattiva (attiva=true) una regola, con l'id di regole_elenco."""
        if not await servizi().regole.imposta_attiva(utente_del_token(), id, attiva):
            raise ToolError("Regola non trovata: usa l'id di regole_elenco.")
        return {"id": id, "attiva": attiva}

    @mcp.tool(name="regola_elimina", title="Elimina una regola", annotations=DISTRUTTIVA)
    async def regola_elimina(id: str) -> dict:
        """Toglie una regola (le mail già trattate restano come sono)."""
        if not await servizi().regole.elimina(utente_del_token(), id):
            raise ToolError("Regola non trovata: usa l'id di regole_elenco.")
        return {"id": id, "eliminata": True}

    @mcp.tool(name="registro_azioni", title="Cosa hanno fatto le regole", annotations=LETTURA)
    async def registro_azioni(limite: int = 30) -> dict:
        """Le ultime azioni fatte dalle regole (quando, quale regola, mittente, oggetto, azione, esito): per
        rispondere a «perché è sparita questa mail?»."""
        return {"azioni": await servizi().regole.registro(utente_del_token(), limite)}

    @mcp.tool(name="posta_cestina", title="Sposta nel cestino", annotations=DISTRUTTIVA)
    async def posta_cestina(casella: str, uid: str, cartella: str = CARTELLA_PREDEFINITA) -> dict:
        """Sposta un messaggio nel cestino della casella (si recupera dal cestino)."""
        try:
            return await servizi().posta.azione(utente_del_token(), casella, uid, "cestino", cartella=cartella)
        except ErrorePosta as e:
            raise ToolError(str(e)) from e

    @mcp.tool(name="posta_sposta", title="Sposta o etichetta un messaggio", annotations=SCRITTURA)
    async def posta_sposta(casella: str, uid: str, destinazione: str, etichetta: bool = False,
                           cartella: str = CARTELLA_PREDEFINITA) -> dict:
        """Sposta il messaggio nella cartella `destinazione` (la crea se manca); con etichetta=true lo copia (in Gmail
        = aggiunge l'etichetta e resta in arrivo)."""
        try:
            return await servizi().posta.azione(utente_del_token(), casella, uid,
                                                "etichetta" if etichetta else "sposta", destinazione=destinazione,
                                                cartella=cartella)
        except ErrorePosta as e:
            raise ToolError(str(e)) from e
