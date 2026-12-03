"""Gli errori nel log senza il loro messaggio (ruling F1-R11, correzioni del giro 1 del Task 3c).

Il messaggio di un'eccezione può contenere dati: Pydantic ripete il valore che rifiuta (`input_value='2026-02-30'` di
una regola illeggibile), PyMongo cita indirizzi e configurazione del server, un errore imprevisto può ripetere quello
che una rotta ha ricevuto o letto dal database. Nel log (il journal del server) vanno quindi solo l'id di quello che si
stava facendo (scritto da chi chiama), il tipo dell'errore e, se serve, le righe della sua traccia (file, riga,
funzione e codice: dicono dove, non cosa); mai il messaggio, nemmeno quello degli errori da cui è nato.

Ogni punto di `app/` che scrive un errore nel log passa da `registra_errore`: mai `log.exception` né `exc_info`, che
scriverebbero anche il messaggio (`tests/test_log_errori.py` lo controlla su tutti i sorgenti di `app/`).
"""
from __future__ import annotations

import logging
import traceback

_MASSIMO_CATENA = 10  # errori della catena mostrati al massimo


def _involucro_di(possibile: BaseException | None, errore: BaseException) -> bool:
    """Vero se `possibile` è solo un gruppo che contiene `errore` stesso: BaseHTTPMiddleware di Starlette rilancia
    l'errore di una rotta con `raise errore from <il gruppo di anyio che lo conteneva>`, e quel gruppo non è una causa
    («RuntimeError, nato da ExceptionGroup» sarebbe fuorviante)."""
    return isinstance(possibile, BaseExceptionGroup) and any(e is errore for e in possibile.exceptions)


def _catena(errore: BaseException) -> list[BaseException]:
    """L'errore e quelli da cui è nato (`raise … from`, o sollevato mentre se ne gestiva un altro), dal più recente,
    come li mostrerebbe Python, senza i gruppi che fanno solo da involucro all'errore che li precede."""
    catena: list[BaseException] = []
    visti: set[int] = set()
    attuale: BaseException | None = errore
    while attuale is not None and id(attuale) not in visti and len(catena) < _MASSIMO_CATENA:
        catena.append(attuale)
        visti.add(id(attuale))
        prossimo = attuale.__cause__ or (None if attuale.__suppress_context__ else attuale.__context__)
        attuale = None if _involucro_di(prossimo, attuale) else prossimo
    return catena


def registra_errore(log: logging.Logger, livello: int, messaggio: str, *argomenti: object, errore: BaseException,
                    traccia: bool = True) -> None:
    """Scrive nel log `messaggio % argomenti` (chi chiama ci mette solo id e conteggi, mai dati) seguito, tra
    parentesi, dal tipo dell'errore e di quelli da cui è nato («RuntimeError, nato da KeyError») e, con `traccia`,
    dalle righe della traccia di ognuno, senza nessun messaggio."""
    catena = _catena(errore)
    tipi = ", nato da ".join(type(e).__name__ for e in catena)
    righe = "".join(f"\nTraccia di {type(e).__name__} (senza il messaggio):\n"
                    + "".join(traceback.format_tb(e.__traceback__)).rstrip("\n") for e in catena) if traccia else ""
    log.log(livello, messaggio + " (%s)%s", *argomenti, tipi, righe)
