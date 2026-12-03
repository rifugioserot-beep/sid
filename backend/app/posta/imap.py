"""Client IMAP di sid: la libreria standard (`imaplib`) in un thread, una connessione per operazione.

Per la F1 bastano operazioni brevi (provare la casella, cercare, scaricare un messaggio, salvare una bozza): ogni
chiamata apre la connessione TLS, entra, fa il suo lavoro e chiude. La posta in arrivo in tempo reale (IDLE) arriva
nella F4, partendo dal client di RS (`email_ai/imap_client.py`). Le cartelle si aprono in sola lettura (EXAMINE) e il
corpo si legge con BODY.PEEK: sid non segna mai una mail come letta.

`ClienteImap` è l'interfaccia che il servizio usa: i test le danno un finto in memoria (`tests/imap_finto.py`).
"""
from __future__ import annotations

import asyncio
import contextlib
import imaplib
import re
import ssl
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.parser import BytesHeaderParser
from email.policy import default as POLITICA
from email.utils import parsedate_to_datetime
from typing import Protocol

TIMEOUT_S = 20
_MESI = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_RIGA_LIST = re.compile(rb'\((?P<attributi>[^)]*)\) (?P<separatore>"[^"]*"|NIL) (?P<nome>.+)')
_UID = re.compile(rb"UID (\d+)")
_SOLO_CIFRE = re.compile(r"\d{1,20}")
# Nomi tipici delle cartelle speciali quando il server non dichiara SPECIAL-USE (RFC 6154)
_BOZZE = ("drafts", "bozze", "[gmail]/bozze", "[gmail]/drafts", "inbox.drafts", "inbox.bozze")


class ErroreImap(Exception):
    """La casella non risponde o rifiuta l'operazione: il messaggio dice cosa fare, senza dati della casella."""


@dataclass(frozen=True)
class Connessione:
    host: str
    porta: int
    utente: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class ProvaImap:
    cartelle: list[str]
    bozze: str | None


@dataclass(frozen=True)
class Criteri:
    testo: str = ""
    mittente: str = ""
    dal: date | None = None
    al: date | None = None  # compreso
    solo_non_lette: bool = False


@dataclass(frozen=True)
class Intestazione:
    uid: str
    data: datetime | None
    da: str
    oggetto: str


class ClienteImap(Protocol):
    async def prova(self, c: Connessione) -> ProvaImap: ...

    async def cerca(self, c: Connessione, *, cartella: str, criteri: Criteri, limite: int) -> list[Intestazione]: ...

    async def scarica(self, c: Connessione, *, cartella: str, uid: str) -> bytes | None: ...

    async def salva_bozza(self, c: Connessione, *, cartella: str, messaggio: bytes) -> None: ...

    async def nuove(self, c: Connessione, *, cartella: str, dopo_uid: int, limite: int) -> list[Intestazione]: ...

    async def uid_massimo(self, c: Connessione, *, cartella: str) -> int: ...

    async def azione(self, c: Connessione, *, cartella: str, uid: str, tipo: str, destinazione: str = "") -> str: ...


# Le azioni sui messaggi (regole e strumenti): «cestino» e «sposta» tolgono il messaggio dalla cartella, «etichetta»
# lo copia (in Gmail = aggiunge l'etichetta, resta in arrivo), «letto» e «importante» mettono un flag
AZIONI = frozenset({"cestino", "sposta", "etichetta", "letto", "importante"})
_CESTINO = ("trash", "cestino", "[gmail]/cestino", "[gmail]/trash", "inbox.trash", "inbox.cestino",
            "deleted items", "posta eliminata")


def cartella_cestino(cartelle: list[tuple[frozenset[str], str]]) -> str | None:
    """Il cestino: la cartella con l'attributo \\Trash (RFC 6154), altrimenti un nome tipico."""
    for attributi, nome in cartelle:
        if "\\trash" in attributi:
            return nome
    for _, nome in cartelle:
        if nome.lower() in _CESTINO:
            return nome
    return None


def data_imap(giorno: date) -> str:
    """La data nel formato di IMAP (RFC 3501): 03-Dec-2026, con il mese in inglese."""
    return f"{giorno.day:02d}-{_MESI[giorno.month - 1]}-{giorno.year}"


def cartella_imap(nome: str) -> str:
    """Il nome della cartella come argomento IMAP: tra virgolette, con «\\» e «"» protetti (Gmail ha spazi e
    parentesi quadre, es. «[Gmail]/Posta inviata»)."""
    return '"' + nome.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _senza_virgolette(nome: bytes) -> str:
    testo = nome.decode("utf-8", "replace").strip()
    if len(testo) >= 2 and testo[0] == testo[-1] == '"':
        testo = testo[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return testo


def leggi_list(righe: list) -> list[tuple[frozenset[str], str]]:
    """Le cartelle di una risposta LIST: (attributi in minuscolo, nome). Le righe che non tornano si saltano."""
    cartelle = []
    for riga in righe:
        if isinstance(riga, tuple) and len(riga) >= 2:  # nome come letterale: (intestazione {n}, nome)
            trovata = _RIGA_LIST.match(re.sub(rb"\{\d+\}$", b"x", riga[0].rstrip()))
            if trovata:
                attributi = frozenset(trovata["attributi"].decode("ascii", "replace").lower().split())
                cartelle.append((attributi, _senza_virgolette(riga[1])))
        elif isinstance(riga, bytes):
            trovata = _RIGA_LIST.match(riga)
            if trovata:
                attributi = frozenset(trovata["attributi"].decode("ascii", "replace").lower().split())
                cartelle.append((attributi, _senza_virgolette(trovata["nome"])))
    return cartelle


def cartella_bozze(cartelle: list[tuple[frozenset[str], str]]) -> str | None:
    """La cartella delle bozze: quella con l'attributo \\Drafts (RFC 6154), altrimenti un nome tipico."""
    for attributi, nome in cartelle:
        if "\\drafts" in attributi:
            return nome
    for _, nome in cartelle:
        if nome.lower() in _BOZZE:
            return nome
    return None


def _ascii(testo: str) -> str:
    return unicodedata.normalize("NFKD", testo).encode("ascii", "ignore").decode()


def _quotata(testo: str) -> str:
    return '"' + testo.replace("\\", "\\\\").replace('"', '\\"') + '"'


def criteri_imap(criteri: Criteri) -> tuple[list[str], bytes | None]:
    """Gli argomenti di UID SEARCH e, se il testo non è ASCII, il letterale UTF-8 da mandare per ultimo (imaplib ne
    manda uno solo per comando). Un mittente con accenti si cerca senza (raro: di solito è un indirizzo)."""
    argomenti: list[str] = []
    if criteri.dal:
        argomenti += ["SINCE", data_imap(criteri.dal)]
    if criteri.al:
        argomenti += ["BEFORE", data_imap(criteri.al + timedelta(days=1))]
    if criteri.solo_non_lette:
        argomenti.append("UNSEEN")
    if criteri.mittente:
        argomenti += ["FROM", _quotata(_ascii(criteri.mittente))]
    letterale = None
    if criteri.testo:
        if criteri.testo.isascii():
            argomenti += ["TEXT", _quotata(criteri.testo)]
        else:
            argomenti = ["CHARSET", "UTF-8", *argomenti, "TEXT"]
            letterale = criteri.testo.encode()
    return (argomenti or ["ALL"]), letterale


def leggi_intestazioni(dati: list) -> list[Intestazione]:
    """Le intestazioni di una risposta UID FETCH (UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])."""
    risultato = []
    for parte in dati:
        if not isinstance(parte, tuple) or len(parte) < 2:
            continue
        uid = _UID.search(parte[0])
        if uid is None:
            continue
        intestazioni = BytesHeaderParser(policy=POLITICA).parsebytes(parte[1])
        try:
            data = parsedate_to_datetime(str(intestazioni["Date"])) if intestazioni["Date"] else None
        except (TypeError, ValueError):
            data = None
        risultato.append(Intestazione(uid=uid.group(1).decode(), data=data, da=str(intestazioni["From"] or ""),
                                      oggetto=str(intestazioni["Subject"] or "")))
    return risultato


class ImapReale:
    """Il client vero: ogni metodo gira in un thread con il suo `imaplib.IMAP4_SSL`."""

    async def prova(self, c: Connessione) -> ProvaImap:
        return await asyncio.to_thread(self._prova, c)

    async def cerca(self, c: Connessione, *, cartella: str, criteri: Criteri, limite: int) -> list[Intestazione]:
        return await asyncio.to_thread(self._cerca, c, cartella, criteri, limite)

    async def scarica(self, c: Connessione, *, cartella: str, uid: str) -> bytes | None:
        return await asyncio.to_thread(self._scarica, c, cartella, uid)

    async def salva_bozza(self, c: Connessione, *, cartella: str, messaggio: bytes) -> None:
        await asyncio.to_thread(self._salva_bozza, c, cartella, messaggio)

    async def nuove(self, c: Connessione, *, cartella: str, dopo_uid: int, limite: int) -> list[Intestazione]:
        return await asyncio.to_thread(self._nuove, c, cartella, dopo_uid, limite)

    async def uid_massimo(self, c: Connessione, *, cartella: str) -> int:
        return await asyncio.to_thread(self._uid_massimo, c, cartella)

    async def azione(self, c: Connessione, *, cartella: str, uid: str, tipo: str, destinazione: str = "") -> str:
        return await asyncio.to_thread(self._azione, c, cartella, uid, tipo, destinazione)

    # ── nel thread ──

    @staticmethod
    def _apri(c: Connessione) -> imaplib.IMAP4_SSL:
        try:
            conn = imaplib.IMAP4_SSL(c.host, c.porta, ssl_context=ssl.create_default_context(), timeout=TIMEOUT_S)
        except (OSError, imaplib.IMAP4.error) as e:
            raise ErroreImap(f"Il server {c.host}:{c.porta} non risponde o non accetta una connessione sicura: "
                             "controlla l'indirizzo e la porta (di solito 993).") from e
        try:
            conn.login(c.utente, c.password)
        except (OSError, imaplib.IMAP4.error, UnicodeEncodeError) as e:
            ImapReale._chiudi(conn)
            raise ErroreImap("Il server ha rifiutato nome utente o password. Con Gmail serve una «password per le "
                             "app» (con la verifica in due passaggi attiva), non la password normale.") from e
        return conn

    @staticmethod
    def _chiudi(conn: imaplib.IMAP4_SSL) -> None:
        # Chiudere una connessione già caduta non è un errore da riportare: il lavoro è finito o è già fallito
        with contextlib.suppress(OSError, imaplib.IMAP4.error):
            conn.logout()

    @staticmethod
    def _esamina(conn: imaplib.IMAP4_SSL, cartella: str) -> None:
        stato, _ = conn.select(cartella_imap(cartella), readonly=True)
        if stato != "OK":
            raise ErroreImap(f"La cartella «{cartella}» non esiste in questa casella.")

    def _prova(self, c: Connessione) -> ProvaImap:
        conn = self._apri(c)
        try:
            stato, righe = conn.list()
            cartelle = leggi_list(righe) if stato == "OK" else []
            return ProvaImap(cartelle=[nome for _, nome in cartelle], bozze=cartella_bozze(cartelle))
        except (OSError, imaplib.IMAP4.error) as e:
            raise ErroreImap("La casella non ha risposto all'elenco delle cartelle: riprova tra poco.") from e
        finally:
            self._chiudi(conn)

    def _cerca(self, c: Connessione, cartella: str, criteri: Criteri, limite: int) -> list[Intestazione]:
        conn = self._apri(c)
        try:
            self._esamina(conn, cartella)
            argomenti, letterale = criteri_imap(criteri)
            if letterale is not None:
                conn.literal = letterale
            stato, dati = conn.uid("SEARCH", *argomenti)
            if stato != "OK":
                raise ErroreImap("La casella non ha accettato la ricerca: prova con parole più semplici.")
            uids = (dati[0] or b"").split()[-limite:]
            if not uids:
                return []
            stato, dati = conn.uid("FETCH", b",".join(uids).decode(),
                                   "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            if stato != "OK":
                raise ErroreImap("La casella non ha restituito le intestazioni dei messaggi: riprova tra poco.")
            return leggi_intestazioni(dati)
        except (OSError, imaplib.IMAP4.error) as e:
            raise ErroreImap("La ricerca nella casella non è riuscita: riprova tra poco.") from e
        finally:
            self._chiudi(conn)

    def _scarica(self, c: Connessione, cartella: str, uid: str) -> bytes | None:
        if not _SOLO_CIFRE.fullmatch(uid):
            return None
        conn = self._apri(c)
        try:
            self._esamina(conn, cartella)
            stato, dati = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if stato != "OK":
                return None
            for parte in dati:
                if isinstance(parte, tuple) and len(parte) >= 2:
                    return bytes(parte[1])
            return None
        except (OSError, imaplib.IMAP4.error) as e:
            raise ErroreImap("Il messaggio non si è potuto scaricare: riprova tra poco.") from e
        finally:
            self._chiudi(conn)

    def _nuove(self, c: Connessione, cartella: str, dopo_uid: int, limite: int) -> list[Intestazione]:
        conn = self._apri(c)
        try:
            self._esamina(conn, cartella)
            stato, dati = conn.uid("SEARCH", f"UID {dopo_uid + 1}:*")
            if stato != "OK":
                raise ErroreImap("La casella non ha accettato la ricerca della posta nuova.")
            # «n:*» restituisce sempre l'ultimo messaggio anche se ha UID più basso: si filtra qui
            uids = [u for u in (dati[0] or b"").split() if int(u) > dopo_uid][:limite]
            if not uids:
                return []
            stato, dati = conn.uid("FETCH", b",".join(uids).decode(),
                                   "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            return leggi_intestazioni(dati) if stato == "OK" else []
        except (OSError, imaplib.IMAP4.error) as e:
            raise ErroreImap("La lettura della posta nuova non è riuscita: riprova tra poco.") from e
        finally:
            self._chiudi(conn)

    def _uid_massimo(self, c: Connessione, cartella: str) -> int:
        conn = self._apri(c)
        try:
            self._esamina(conn, cartella)
            stato, dati = conn.uid("SEARCH", "ALL")
            uids = (dati[0] or b"").split() if stato == "OK" else []
            return max((int(u) for u in uids), default=0)
        except (OSError, imaplib.IMAP4.error) as e:
            raise ErroreImap("La casella non ha risposto: riprova tra poco.") from e
        finally:
            self._chiudi(conn)

    def _azione(self, c: Connessione, cartella: str, uid: str, tipo: str, destinazione: str) -> str:
        """Esegue l'azione sul messaggio e restituisce la cartella di destinazione (o "" per i flag)."""
        if tipo not in AZIONI or not _SOLO_CIFRE.fullmatch(uid):
            raise ErroreImap("Azione non valida.")
        conn = self._apri(c)
        try:
            stato, _ = conn.select(cartella_imap(cartella))  # in scrittura: flag e spostamenti
            if stato != "OK":
                raise ErroreImap(f"La cartella «{cartella}» non esiste in questa casella.")
            if tipo in {"letto", "importante"}:
                flag = "(\\Seen)" if tipo == "letto" else "(\\Flagged)"
                if conn.uid("STORE", uid, "+FLAGS", flag)[0] != "OK":
                    raise ErroreImap("La casella non ha accettato il cambio del messaggio.")
                return ""
            stato, righe = conn.list()
            cartelle = leggi_list(righe) if stato == "OK" else []
            if tipo == "cestino":
                destinazione = cartella_cestino(cartelle) or ""
                if not destinazione:
                    raise ErroreImap("Non trovo il cestino di questa casella.")
            elif not destinazione:
                raise ErroreImap("Serve il nome della cartella di destinazione.")
            elif destinazione not in {nome for _, nome in cartelle}:
                conn.create(cartella_imap(destinazione))  # cartella o etichetta nuova
            if tipo == "etichetta":
                if conn.uid("COPY", uid, cartella_imap(destinazione))[0] != "OK":
                    raise ErroreImap(f"La casella non ha accettato la copia in «{destinazione}».")
                return destinazione
            capacita = {str(x).upper() for x in conn.capabilities}
            if "MOVE" in capacita and conn.uid("MOVE", uid, cartella_imap(destinazione))[0] == "OK":
                return destinazione
            if conn.uid("COPY", uid, cartella_imap(destinazione))[0] != "OK":
                raise ErroreImap(f"La casella non ha accettato lo spostamento in «{destinazione}».")
            conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
            # Con UIDPLUS si cancella solo questo messaggio; senza, EXPUNGE toglie i \Deleted della cartella
            if "UIDPLUS" in capacita:
                conn.uid("EXPUNGE", uid)
            else:
                conn.expunge()
            return destinazione
        except (OSError, imaplib.IMAP4.error) as e:
            raise ErroreImap("L'azione sul messaggio non è riuscita: riprova tra poco.") from e
        finally:
            self._chiudi(conn)

    def _salva_bozza(self, c: Connessione, cartella: str, messaggio: bytes) -> None:
        conn = self._apri(c)
        try:
            stato, _ = conn.append(cartella_imap(cartella), "(\\Draft)", imaplib.Time2Internaldate(time.time()),
                                   messaggio)
            if stato != "OK":
                raise ErroreImap(f"La casella non ha accettato la bozza nella cartella «{cartella}».")
        except (OSError, imaplib.IMAP4.error) as e:
            raise ErroreImap("La bozza non si è potuta salvare: riprova tra poco.") from e
        finally:
            self._chiudi(conn)
