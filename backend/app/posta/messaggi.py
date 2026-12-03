"""Lettura e composizione dei messaggi email, con la libreria standard `email` e la politica moderna.

- `leggi_messaggio`: intestazioni, testo (quello semplice se c'è, altrimenti l'HTML ridotto a testo, tagliato a
  `MASSIMO_TESTO` caratteri) ed elenco degli allegati.
- `allegato`: nome, tipo e contenuto di un allegato per indice (lo stesso ordine di `leggi_messaggio`).
- `componi_bozza`: una bozza nuova o di risposta (In-Reply-To e References, «Re:» davanti all'oggetto).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from email import message_from_bytes
from email.message import EmailMessage, Message
from email.policy import default as POLITICA
from email.utils import format_datetime, make_msgid, parsedate_to_datetime
from html import unescape

MASSIMO_TESTO = 20_000
_BLOCCHI_NASCOSTI = re.compile(r"<(script|style|head)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_FINE_RIGA = re.compile(r"<\s*(br|/p|/div|/li|/tr|/h[1-6])\b[^>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_RIGHE_VUOTE = re.compile(r"\n\s*\n\s*\n+")
_SPAZI = re.compile(r"[ \t\f\v]+")


@dataclass(frozen=True)
class Allegato:
    indice: int
    nome: str
    tipo: str
    dimensione: int


@dataclass(frozen=True)
class MessaggioLetto:
    da: str
    a: str
    cc: str
    data: datetime | None
    oggetto: str
    testo: str
    troncato: bool
    allegati: list[Allegato]
    message_id: str
    riferimenti: str


def testo_da_html(html: str) -> str:
    """L'HTML ridotto a testo leggibile: niente script e stili, a capo dove servono, entità decodificate."""
    testo = _BLOCCHI_NASCOSTI.sub("", html)
    testo = _FINE_RIGA.sub("\n", testo)
    testo = unescape(_TAG.sub("", testo))
    testo = "\n".join(_SPAZI.sub(" ", riga).strip() for riga in testo.splitlines())
    return _RIGHE_VUOTE.sub("\n\n", testo).strip()


def _allegati(messaggio: Message) -> list[Message]:
    return list(messaggio.iter_attachments()) if isinstance(messaggio, EmailMessage) else []


def leggi_messaggio(grezzo: bytes) -> MessaggioLetto:
    m = message_from_bytes(grezzo, policy=POLITICA)
    corpo = m.get_body(preferencelist=("plain", "html")) if isinstance(m, EmailMessage) else None
    testo = ""
    if corpo is not None:
        try:
            contenuto = corpo.get_content()
        except (LookupError, ValueError):  # set di caratteri sconosciuto o codifica rotta: il possibile, a pezzi
            contenuto = (corpo.get_payload(decode=True) or b"").decode("utf-8", "replace")
        testo = testo_da_html(contenuto) if corpo.get_content_subtype() == "html" else str(contenuto).strip()
    try:
        data = parsedate_to_datetime(str(m["Date"])) if m["Date"] else None
    except (TypeError, ValueError):
        data = None
    allegati = [Allegato(indice=i, nome=a.get_filename() or f"allegato-{i + 1}", tipo=a.get_content_type(),
                         dimensione=len(a.get_payload(decode=True) or b""))
                for i, a in enumerate(_allegati(m))]
    return MessaggioLetto(
        da=str(m["From"] or ""), a=str(m["To"] or ""), cc=str(m["Cc"] or ""), data=data,
        oggetto=str(m["Subject"] or ""), testo=testo[:MASSIMO_TESTO], troncato=len(testo) > MASSIMO_TESTO,
        allegati=allegati, message_id=str(m["Message-ID"] or ""), riferimenti=str(m["References"] or ""))


def allegato(grezzo: bytes, indice: int) -> tuple[str, str, bytes] | None:
    """(nome, tipo, contenuto) dell'allegato `indice`, oppure None se non c'è."""
    m = message_from_bytes(grezzo, policy=POLITICA)
    allegati = _allegati(m)
    if not 0 <= indice < len(allegati):
        return None
    a = allegati[indice]
    return a.get_filename() or f"allegato-{indice + 1}", a.get_content_type(), a.get_payload(decode=True) or b""


def componi_bozza(*, mittente: str, a: list[str], cc: list[str], oggetto: str, testo: str, ora: datetime,
                  risposta_a: MessaggioLetto | None = None) -> bytes:
    """I byte della bozza da salvare con APPEND. Con `risposta_a` è una risposta: stesso filo (In-Reply-To e
    References) e «Re:» davanti all'oggetto, se non c'è già."""
    m = EmailMessage(policy=POLITICA)
    m["From"] = mittente
    if a:
        m["To"] = ", ".join(a)
    if cc:
        m["Cc"] = ", ".join(cc)
    if risposta_a is not None:
        if not oggetto:
            oggetto = risposta_a.oggetto
        if not oggetto.lower().startswith("re:"):
            oggetto = f"Re: {oggetto}"
        if risposta_a.message_id:
            m["In-Reply-To"] = risposta_a.message_id
            m["References"] = f"{risposta_a.riferimenti} {risposta_a.message_id}".strip()
    m["Subject"] = oggetto
    m["Date"] = format_datetime(ora)
    m["Message-ID"] = make_msgid(domain="sid.restservice.it")
    m.set_content(testo)
    return m.as_bytes()
