"""Server IMAP finto in memoria, con lo stesso contratto di `ClienteImap` (app/posta/imap.py): account per
(host, utente) con la loro password, cartelle, messaggi grezzi. La ricerca rifà in Python quello che farebbe il
server con UID SEARCH (testo in oggetto e corpo, mittente, date, non lette)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as POLITICA
from email.utils import format_datetime, parsedate_to_datetime

from app.posta.imap import Connessione, Criteri, ErroreImap, Intestazione, PostaNuova, ProvaImap, PuntoImap


@dataclass
class _Messaggio:
    grezzo: bytes
    letto: bool = False
    importante: bool = False


@dataclass
class _Account:
    password: str
    bozze: str | None
    cartelle: dict[str, dict[int, _Messaggio]] = field(default_factory=dict)
    prossimo_uid: int = 1
    uidvalidity: int = 1


def messaggio(*, da: str, a: str, oggetto: str, testo: str = "", html: str = "", data: datetime,
              allegati: tuple[tuple[str, str, bytes], ...] = (), message_id: str = "") -> bytes:
    """Un messaggio di prova: testo semplice e/o HTML, allegati (nome, tipo MIME, contenuto)."""
    m = EmailMessage(policy=POLITICA)
    m["From"], m["To"], m["Subject"], m["Date"] = da, a, oggetto, format_datetime(data)
    if message_id:
        m["Message-ID"] = message_id
    if testo:
        m.set_content(testo)
        if html:
            m.add_alternative(html, subtype="html")
    elif html:
        m.set_content(html, subtype="html")
    for nome, tipo, contenuto in allegati:
        principale, _, secondario = tipo.partition("/")
        m.add_attachment(contenuto, maintype=principale, subtype=secondario, filename=nome)
    return m.as_bytes()


class ImapFinto:
    def __init__(self) -> None:
        self._account: dict[tuple[str, str], _Account] = {}
        self.operazioni: list[str] = []

    def aggiungi_account(self, host: str, utente: str, password: str, *, bozze: str | None = "[Gmail]/Bozze") -> None:
        cartelle = {"INBOX": {}}
        if bozze:
            cartelle[bozze] = {}
        self._account[(host, utente)] = _Account(password=password, bozze=bozze, cartelle=cartelle)

    def consegna(self, host: str, utente: str, grezzo: bytes, *, cartella: str = "INBOX", letto: bool = False) -> str:
        account = self._account[(host, utente)]
        uid = account.prossimo_uid
        account.prossimo_uid += 1
        account.cartelle.setdefault(cartella, {})[uid] = _Messaggio(grezzo, letto)
        return str(uid)

    def cambia_password(self, host: str, utente: str, password: str) -> None:
        self._account[(host, utente)].password = password

    def messaggi(self, host: str, utente: str, cartella: str) -> list[bytes]:
        return [m.grezzo for m in self._account[(host, utente)].cartelle.get(cartella, {}).values()]

    def _entra(self, c: Connessione) -> _Account:
        account = self._account.get((c.host, c.utente))
        if account is None or account.password != c.password:
            raise ErroreImap("Il server ha rifiutato nome utente o password.")
        return account

    def _cartella(self, account: _Account, nome: str) -> dict[int, _Messaggio]:
        if nome not in account.cartelle:
            raise ErroreImap(f"La cartella «{nome}» non esiste in questa casella.")
        return account.cartelle[nome]

    async def prova(self, c: Connessione) -> ProvaImap:
        self.operazioni.append("prova")
        account = self._entra(c)
        return ProvaImap(cartelle=list(account.cartelle), bozze=account.bozze)

    async def cerca(self, c: Connessione, *, cartella: str, criteri: Criteri, limite: int) -> list[Intestazione]:
        self.operazioni.append("cerca")
        trovati = []
        for uid, m in sorted(self._cartella(self._entra(c), cartella).items()):
            msg = message_from_bytes(m.grezzo, policy=POLITICA)
            data = parsedate_to_datetime(str(msg["Date"]))
            corpo = msg.get_body(preferencelist=("plain", "html"))
            testo = f"{msg['Subject']} {corpo.get_content() if corpo else ''}".lower()
            if criteri.testo and criteri.testo.lower() not in testo:
                continue
            if criteri.mittente and criteri.mittente.lower() not in str(msg["From"]).lower():
                continue
            if (criteri.dal and data.date() < criteri.dal) or (criteri.al and data.date() > criteri.al):
                continue
            if criteri.solo_non_lette and m.letto:
                continue
            trovati.append(Intestazione(uid=str(uid), data=data, da=str(msg["From"]), oggetto=str(msg["Subject"])))
        return trovati[-limite:]

    async def scarica(self, c: Connessione, *, cartella: str, uid: str) -> bytes | None:
        self.operazioni.append("scarica")
        m = self._cartella(self._entra(c), cartella).get(int(uid)) if uid.isdigit() else None
        return m.grezzo if m else None

    def messaggio_in(self, host: str, utente: str, cartella: str, uid: str) -> _Messaggio | None:
        return self._account[(host, utente)].cartelle.get(cartella, {}).get(int(uid))

    def rinumera(self, host: str, utente: str) -> None:
        """Il server rinumera i messaggi (come dopo una migrazione): UID nuovi da 1 e UIDVALIDITY diverso."""
        account = self._account[(host, utente)]
        account.uidvalidity += 1
        for nome, messaggi in account.cartelle.items():
            account.cartelle[nome] = {i: m for i, m in enumerate(messaggi.values(), start=1)}
        account.prossimo_uid = max((len(m) for m in account.cartelle.values()), default=0) + 1

    async def nuove(self, c: Connessione, *, cartella: str, dopo_uid: int, limite: int) -> PostaNuova:
        self.operazioni.append("nuove")
        account = self._entra(c)
        messaggi = self._cartella(account, cartella)
        risultato = []
        for uid in sorted(u for u in messaggi if u > dopo_uid)[:limite]:
            msg = message_from_bytes(messaggi[uid].grezzo, policy=POLITICA)
            risultato.append(Intestazione(uid=str(uid), data=parsedate_to_datetime(str(msg["Date"])),
                                          da=str(msg["From"]), oggetto=str(msg["Subject"])))
        return PostaNuova(account.uidvalidity, risultato)

    async def punto(self, c: Connessione, *, cartella: str) -> PuntoImap:
        account = self._entra(c)
        return PuntoImap(account.uidvalidity, max(self._cartella(account, cartella), default=0))

    async def azione(self, c: Connessione, *, cartella: str, uid: str, tipo: str, destinazione: str = "") -> str:
        self.operazioni.append(f"azione:{tipo}")
        account = self._entra(c)
        messaggi = self._cartella(account, cartella)
        m = messaggi.get(int(uid)) if uid.isdigit() else None
        if m is None:
            raise ErroreImap("Messaggio non trovato.")
        if tipo == "letto":
            m.letto = True
            return ""
        if tipo == "importante":
            m.importante = True
            return ""
        if tipo == "cestino":
            destinazione = "[Gmail]/Cestino"
        nuovo = account.prossimo_uid
        account.prossimo_uid += 1
        account.cartelle.setdefault(destinazione, {})[nuovo] = _Messaggio(m.grezzo, m.letto)
        if tipo in {"cestino", "sposta"}:
            del messaggi[int(uid)]
        return destinazione

    async def salva_bozza(self, c: Connessione, *, cartella: str, messaggio: bytes) -> None:
        self.operazioni.append("bozza")
        account = self._entra(c)
        self._cartella(account, cartella)
        self.consegna(c.host, c.utente, messaggio, cartella=cartella, letto=True)
