"""Il giro periodico delle regole sulla posta: ogni 2 minuti, solo con COMPITI_ATTIVI=true. Un guasto finisce nel
log (tipo e traccia, mai il messaggio, che può contenere dati della posta) e il giro dopo riprova."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from app.log_errori import registra_errore
from app.regole.servizio import ServizioRegole

log = logging.getLogger(__name__)
OGNI_S = 120


async def ciclo_regole(regole: Callable[[], ServizioRegole], *, ogni_s: float = OGNI_S) -> None:
    while True:
        try:
            fatte = await regole().ciclo_una_volta()
            if fatte:
                log.info("Regole sulla posta: %d azioni in questo giro", fatte)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # il ciclo non deve fermarsi: riprova al giro dopo
            registra_errore(log, logging.ERROR, "Giro delle regole sulla posta non riuscito", errore=e)
        await asyncio.sleep(ogni_s)
