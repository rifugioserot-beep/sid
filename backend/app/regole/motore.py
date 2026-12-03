"""Il motore delle regole sulla posta, funzioni pure: una regola vale per una mail se TUTTE le sue condizioni valgono
(mittente contiene, dominio del mittente, oggetto contiene, testo contiene; senza accenti né maiuscole)."""
from __future__ import annotations

import unicodedata
from email.utils import parseaddr

from app.posta.imap import AZIONI

CONDIZIONI = ("mittente", "dominio", "oggetto", "testo")
AZIONI_CON_CARTELLA = frozenset({"sposta", "etichetta"})
AZIONI_CHE_TOLGONO = frozenset({"cestino", "sposta"})  # dopo queste la mail non è più in arrivo


def piano(testo: str) -> str:
    return unicodedata.normalize("NFKD", testo or "").encode("ascii", "ignore").decode().casefold().strip()


def dominio_di(mittente: str) -> str:
    return parseaddr(mittente or "")[1].rpartition("@")[2].casefold()


def corrisponde(condizioni: dict, *, da: str, oggetto: str, testo: str | None = None) -> bool:
    attive = {k: piano(str(condizioni.get(k) or "")) for k in CONDIZIONI if condizioni.get(k)}
    if not attive:
        return False
    if "mittente" in attive and attive["mittente"] not in piano(da):
        return False
    if "dominio" in attive:
        voluto, vero = attive["dominio"].lstrip("@"), dominio_di(da)
        if not (vero == voluto or vero.endswith("." + voluto)):
            return False
    if "oggetto" in attive and attive["oggetto"] not in piano(oggetto):
        return False
    return not ("testo" in attive and (testo is None or attive["testo"] not in piano(testo)))


def serve_testo(condizioni: dict) -> bool:
    return bool(condizioni.get("testo"))


def errore_regola(condizioni: dict, azione: str, cartella: str) -> str | None:
    """None se la regola è valida, altrimenti cosa manca (per l'utente)."""
    if not any(str(condizioni.get(k) or "").strip() for k in CONDIZIONI):
        return "Serve almeno una condizione: mittente, dominio, oggetto o testo."
    if azione not in AZIONI:
        return f"Azione non valida: le azioni sono {', '.join(sorted(AZIONI))}."
    if azione in AZIONI_CON_CARTELLA and not cartella.strip():
        return "Per spostare o etichettare serve il nome della cartella o etichetta."
    return None
