"""Il client IMAP vero (`ImapReale`) contro una connessione finta che risponde come `imaplib`: quali comandi manda
per le azioni delle regole (MOVE solo se annunciato DOPO l'accesso, niente EXPUNGE di tutta la cartella), la posta
nuova con l'UIDVALIDITY e i nomi delle cartelle in UTF-7 modificato (RFC 3501)."""
from __future__ import annotations

import pytest

from app.posta.imap import Connessione, ImapReale, PostaNuova, _da_mutf7, _mutf7, cartella_imap, leggi_list

CONNESSIONE = Connessione(host="imap.prova.invalid", porta=993, utente="u", password="p")
LIST = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Cestino"',
        b'(\\HasNoChildren) "/" "Societ&AOA-"']


class ConnFinta:
    """Come `imaplib.IMAP4_SSL` dopo l'accesso: `capabilities` è quella di PRIMA dell'accesso (come fa imaplib)."""

    def __init__(self, *, capacita_dopo: bytes, risposte_uid: dict[str, tuple] | None = None):
        self.capabilities = ("IMAP4REV1", "AUTH=PLAIN")
        self._capacita_dopo = capacita_dopo
        self._risposte = risposte_uid or {}
        self.comandi: list[tuple] = []

    def capability(self) -> tuple:
        return "OK", [self._capacita_dopo]

    def select(self, cartella: str, readonly: bool = False) -> tuple:
        self.comandi.append(("EXAMINE" if readonly else "SELECT", cartella))
        return "OK", [b"3"]

    def response(self, codice: str) -> tuple:
        return codice, [b"777"] if codice == "UIDVALIDITY" else [None]

    def list(self) -> tuple:
        return "OK", LIST

    def create(self, cartella: str) -> tuple:
        self.comandi.append(("CREATE", cartella))
        return "OK", [b"CREATE completed"]

    def uid(self, comando: str, *argomenti: str) -> tuple:
        self.comandi.append((f"UID {comando}", *argomenti))
        return self._risposte.get(comando, ("OK", [None]))

    def expunge(self) -> tuple:
        self.comandi.append(("EXPUNGE",))
        return "OK", [None]

    def logout(self) -> tuple:
        return "BYE", [b""]


@pytest.fixture
def imap(monkeypatch: pytest.MonkeyPatch) -> tuple[ImapReale, dict]:
    reale, stato = ImapReale(), {}
    monkeypatch.setattr(reale, "_apri", lambda c: stato["conn"])
    return reale, stato


def test_move_annunciato_solo_dopo_l_accesso(imap: tuple[ImapReale, dict]) -> None:
    reale, stato = imap
    conn = stato["conn"] = ConnFinta(capacita_dopo=b"IMAP4rev1 MOVE UIDPLUS")
    assert reale._azione(CONNESSIONE, "INBOX", "6", "sposta", "Fornitori") == "Fornitori"
    assert conn.comandi == [("SELECT", '"INBOX"'), ("CREATE", '"Fornitori"'), ("UID MOVE", "6", '"Fornitori"')]


def test_cartella_con_accenti_esistente_e_cestino_dall_attributo(imap: tuple[ImapReale, dict]) -> None:
    reale, stato = imap
    conn = stato["conn"] = ConnFinta(capacita_dopo=b"IMAP4rev1 MOVE")
    assert reale._azione(CONNESSIONE, "INBOX", "6", "sposta", "Società") == "Società"
    assert reale._azione(CONNESSIONE, "INBOX", "7", "cestino", "") == "[Gmail]/Cestino"
    assert ("UID MOVE", "6", '"Societ&AOA-"') in conn.comandi  # nessuna CREATE: c'era già
    assert ("UID MOVE", "7", '"[Gmail]/Cestino"') in conn.comandi
    assert not [c for c in conn.comandi if c[0] == "CREATE"]


def test_senza_move_copia_e_toglie_solo_quel_messaggio(imap: tuple[ImapReale, dict]) -> None:
    reale, stato = imap
    conn = stato["conn"] = ConnFinta(capacita_dopo=b"IMAP4rev1 UIDPLUS")
    reale._azione(CONNESSIONE, "INBOX", "6", "cestino", "")
    assert conn.comandi[1:] == [("UID COPY", "6", '"[Gmail]/Cestino"'), ("UID STORE", "6", "+FLAGS", "(\\Deleted)"),
                                ("UID EXPUNGE", "6")]


def test_senza_uidplus_nessun_expunge_di_tutta_la_cartella(imap: tuple[ImapReale, dict]) -> None:
    reale, stato = imap
    conn = stato["conn"] = ConnFinta(capacita_dopo=b"IMAP4rev1")
    reale._azione(CONNESSIONE, "INBOX", "6", "cestino", "")
    assert conn.comandi[-1] == ("UID STORE", "6", "+FLAGS", "(\\Deleted)")
    assert not [c for c in conn.comandi if "EXPUNGE" in c[0]]


def test_etichetta_copia_e_flag(imap: tuple[ImapReale, dict]) -> None:
    reale, stato = imap
    conn = stato["conn"] = ConnFinta(capacita_dopo=b"IMAP4rev1 MOVE UIDPLUS")
    assert reale._azione(CONNESSIONE, "INBOX", "6", "etichetta", "Società") == "Società"
    assert reale._azione(CONNESSIONE, "INBOX", "6", "letto", "") == ""
    assert ("UID COPY", "6", '"Societ&AOA-"') in conn.comandi
    assert conn.comandi[-1] == ("UID STORE", "6", "+FLAGS", "(\\Seen)")


def test_nuove_legge_uidvalidity_e_scarta_l_ultimo_vecchio(imap: tuple[ImapReale, dict]) -> None:
    reale, stato = imap
    # «UID 6:*» con l'ultimo messaggio a UID 3: il server risponde 3, che non è nuovo
    stato["conn"] = ConnFinta(capacita_dopo=b"", risposte_uid={"SEARCH": ("OK", [b"3"])})
    assert reale._nuove(CONNESSIONE, "INBOX", 5, 10) == PostaNuova(777, [])
    intestazioni = (b"From: WuBook <noreply@wubook.net>\r\nSubject: Prenotazione\r\n"
                    b"Date: Thu, 03 Dec 2026 10:00:00 +0000\r\n\r\n")
    conn = stato["conn"] = ConnFinta(capacita_dopo=b"", risposte_uid={
        "SEARCH": ("OK", [b"7 6"]),
        "FETCH": ("OK", [(b"1 (UID 6 BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {90}", intestazioni), b")"])})
    nuove = reale._nuove(CONNESSIONE, "INBOX", 5, 10)
    assert nuove.uidvalidity == 777 and [(m.uid, m.oggetto) for m in nuove.messaggi] == [("6", "Prenotazione")]
    assert ("UID FETCH", "6,7", "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])") in conn.comandi
    assert conn.comandi[0] == ("EXAMINE", '"INBOX"')  # in sola lettura


def test_nomi_delle_cartelle_in_utf7_modificato() -> None:
    # L'esempio della RFC 3501 (5.1.3)
    assert _mutf7("~peter/mail/台北/日本語") == "~peter/mail/&U,BTFw-/&ZeVnLIqe-"
    assert _da_mutf7("~peter/mail/&U,BTFw-/&ZeVnLIqe-") == "~peter/mail/台北/日本語"
    assert cartella_imap("Società & soci") == '"Societ&AOA- &- soci"'
    for nome in ("Ünïcödé 📁", "A&B", "[Gmail]/Posta inviata", 'virgolette "e" \\'):
        assert _da_mutf7(_mutf7(nome)) == nome
    assert [nome for _, nome in leggi_list(LIST)] == ["INBOX", "[Gmail]/Cestino", "Società"]
