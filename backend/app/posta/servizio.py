"""La posta di sid: caselle collegate (aggiunta con prova, elenco, rimozione) e le operazioni che gli strumenti MCP
usano (cerca, leggi, link a un allegato, bozza). Sempre per un utente: l'id arriva dalla sessione o dal token, mai
da un parametro.

Sicurezza:
- Nome utente e password cifrati (AES-GCM) col contesto legato a utente e casella: spostati sotto un altro utente
  non si decifrano.
- Solo server con indirizzi pubblici e solo la porta 993 (IMAP su TLS): nessuno può usare sid per provare
  connessioni verso la rete interna del server.
- I link agli allegati sono token casuali di 10 minuti (nel database solo l'impronta).
"""
from __future__ import annotations

import asyncio
import ipaddress
import secrets
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta

from bson import ObjectId
from bson.errors import InvalidId

from app.orologio import Orologio, adesso
from app.posta.imap import ClienteImap, Connessione, Criteri, ErroreImap
from app.posta.messaggi import allegato, componi_bozza, leggi_messaggio
from app.posta.repository import RepositoryCaselle, RepositoryDownload
from app.sicurezza.cifratura import Cifratura

PORTE_IMAP = frozenset({993})
DURATA_LINK = timedelta(minutes=10)
MASSIMO_RISULTATI = 50
CARTELLA_PREDEFINITA = "INBOX"

ControlloHost = Callable[[str, int], Awaitable[bool]]


class ErrorePosta(Exception):
    """Operazione sulla posta non possibile: il messaggio è per l'utente (cosa non va e cosa fare)."""


@dataclass(frozen=True)
class NuovaCasella:
    nome: str
    indirizzo: str
    imap_host: str
    imap_porta: int
    utente: str
    password: str = field(repr=False)


async def host_pubblico(host: str, porta: int) -> bool:
    """Vero se tutti gli indirizzi del nome sono pubblici (niente loopback, reti private, link-local…)."""
    try:
        risolti = await asyncio.get_running_loop().getaddrinfo(host, porta, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    indirizzi = {r[4][0] for r in risolti}
    return bool(indirizzi) and all(ipaddress.ip_address(i.split("%")[0]).is_global for i in indirizzi)


def _oid(valore: str) -> ObjectId:
    try:
        return ObjectId(valore)
    except (InvalidId, TypeError) as e:
        raise ErrorePosta("Casella non trovata: chiedi l'elenco delle caselle e usa il suo id.") from e


class ServizioPosta:
    def __init__(self, caselle: RepositoryCaselle, download: RepositoryDownload, imap: ClienteImap,
                 cifratura: Cifratura, *, origine: str, orologio: Orologio = adesso,
                 controllo_host: ControlloHost = host_pubblico):
        self._caselle = caselle
        self._download = download
        self._imap = imap
        self._cifratura = cifratura
        self._origine = origine
        self._ora = orologio
        self._controllo_host = controllo_host

    # ── cifratura legata a utente e casella ──

    @staticmethod
    def _contesto(campo: str, utente_id: ObjectId, casella_id: ObjectId) -> str:
        return f"caselle.{campo}:{utente_id}:{casella_id}"

    def _connessione(self, doc: dict) -> Connessione:
        u, c = doc["utente_id"], doc["_id"]
        return Connessione(host=doc["imap_host"], porta=doc["imap_porta"],
                           utente=self._cifratura.decifra(doc["utente"], contesto=self._contesto("utente", u, c)),
                           password=self._cifratura.decifra(doc["password"],
                                                            contesto=self._contesto("password", u, c)))

    def _vista(self, doc: dict) -> dict:
        indirizzo = self._cifratura.decifra(doc["indirizzo"],
                                            contesto=self._contesto("indirizzo", doc["utente_id"], doc["_id"]))
        return {"id": str(doc["_id"]), "nome": doc["nome"], "indirizzo": indirizzo, "imap_host": doc["imap_host"],
                "imap_porta": doc["imap_porta"], "cartella_bozze": doc.get("cartella_bozze"),
                "creato_il": doc["creato_il"], "provata_il": doc.get("provata_il")}

    async def _casella(self, utente_id: ObjectId, casella_id: str) -> dict:
        doc = await self._caselle.una(utente_id, _oid(casella_id))
        if doc is None:
            raise ErrorePosta("Casella non trovata: chiedi l'elenco delle caselle e usa il suo id.")
        return doc

    # ── per il servizio delle regole ──

    async def casella_di(self, utente_id: ObjectId, casella_id: str) -> dict:
        return await self._casella(utente_id, casella_id)

    async def caselle_doc(self, utente_id: ObjectId) -> list[dict]:
        return await self._caselle.di(utente_id)

    def connessione(self, doc: dict) -> Connessione:
        return self._connessione(doc)

    async def imposta_partenza(self, doc: dict, uid: int | None, uidvalidity: int | None) -> None:
        """Fin dove il giro delle regole ha già guardato la posta in arrivo (None = da fissare al prossimo giro)."""
        await self._caselle.aggiorna(doc["utente_id"], doc["_id"], {"ultimo_uid": uid, "uidvalidity": uidvalidity})

    async def azione(self, utente_id: ObjectId, casella_id: str, uid: str, tipo: str, *, destinazione: str = "",
                     cartella: str = CARTELLA_PREDEFINITA) -> dict:
        """Cestino, sposta, etichetta, letto, importante su un messaggio (strumenti MCP)."""
        doc = await self._casella(utente_id, casella_id)
        try:
            dove = await self._imap.azione(self._connessione(doc), cartella=cartella, uid=uid, tipo=tipo,
                                           destinazione=destinazione)
        except ErroreImap as e:
            raise ErrorePosta(str(e)) from e
        return {"fatto": True, "casella": doc["nome"], "uid": uid, "azione": tipo, "destinazione": dove}

    # ── caselle (gestionale) ──

    async def aggiungi(self, utente_id: ObjectId, nuova: NuovaCasella) -> dict:
        host = nuova.imap_host.strip().lower()
        if nuova.imap_porta not in PORTE_IMAP:
            raise ErrorePosta("sid usa IMAP su connessione sicura, porta 993.")
        if not await self._controllo_host(host, nuova.imap_porta):
            raise ErrorePosta(f"Il server «{host}» non si trova o non è un indirizzo pubblico: controlla il nome.")
        prova = await self._prova(Connessione(host=host, porta=nuova.imap_porta, utente=nuova.utente,
                                              password=nuova.password))
        casella_id, ora = ObjectId(), self._ora()
        contesto = lambda campo: self._contesto(campo, utente_id, casella_id)  # noqa: E731
        doc = {
            "_id": casella_id, "utente_id": utente_id, "nome": nuova.nome.strip(), "imap_host": host,
            "imap_porta": nuova.imap_porta, "cartella_bozze": prova.bozze, "creato_il": ora, "provata_il": ora,
            "indirizzo": self._cifratura.cifra(nuova.indirizzo.strip(), contesto=contesto("indirizzo")),
            "utente": self._cifratura.cifra(nuova.utente, contesto=contesto("utente")),
            "password": self._cifratura.cifra(nuova.password, contesto=contesto("password")),
        }
        await self._caselle.aggiungi(doc)
        return self._vista(doc)

    async def _prova(self, c: Connessione):
        try:
            return await self._imap.prova(c)
        except ErroreImap as e:
            raise ErrorePosta(str(e)) from e

    async def elenco(self, utente_id: ObjectId) -> list[dict]:
        return [self._vista(d) for d in await self._caselle.di(utente_id)]

    async def togli(self, utente_id: ObjectId, casella_id: str) -> bool:
        try:
            return await self._caselle.togli(utente_id, ObjectId(casella_id))
        except (InvalidId, TypeError):
            return False

    async def riprova(self, utente_id: ObjectId, casella_id: str) -> dict:
        doc = await self._casella(utente_id, casella_id)
        prova = await self._prova(self._connessione(doc))
        campi = {"cartella_bozze": prova.bozze, "provata_il": self._ora()}
        await self._caselle.aggiorna(utente_id, doc["_id"], campi)
        return self._vista({**doc, **campi})

    # ── posta (strumenti MCP) ──

    async def cerca(self, utente_id: ObjectId, criteri: Criteri, *, casella_id: str = "",
                    cartella: str = CARTELLA_PREDEFINITA, limite: int = 20) -> list[dict]:
        """I messaggi più recenti che rispondono ai criteri, in una casella o in tutte (in parallelo)."""
        limite = max(1, min(limite, MASSIMO_RISULTATI))
        caselle = ([await self._casella(utente_id, casella_id)] if casella_id
                   else await self._caselle.di(utente_id))
        if not caselle:
            raise ErrorePosta("Non hai ancora collegato caselle di posta: aggiungile nel gestionale di sid.")

        async def in_una(doc: dict) -> list[dict]:
            try:
                trovati = await self._imap.cerca(self._connessione(doc), cartella=cartella, criteri=criteri,
                                                 limite=limite)
            except ErroreImap as e:
                return [{"casella_id": str(doc["_id"]), "casella": doc["nome"], "errore": str(e)}]
            return [{"casella_id": str(doc["_id"]), "casella": doc["nome"], "cartella": cartella, "uid": t.uid,
                     "data": t.data.isoformat() if t.data else None, "da": t.da, "oggetto": t.oggetto}
                    for t in trovati]

        risultati = [r for gruppo in await asyncio.gather(*(in_una(d) for d in caselle)) for r in gruppo]
        errori = [r for r in risultati if "errore" in r]
        messaggi = sorted((r for r in risultati if "errore" not in r), key=lambda r: r["data"] or "", reverse=True)
        return messaggi[:limite] + errori

    async def _scarica(self, doc: dict, cartella: str, uid: str) -> bytes:
        try:
            grezzo = await self._imap.scarica(self._connessione(doc), cartella=cartella, uid=uid)
        except ErroreImap as e:
            raise ErrorePosta(str(e)) from e
        if grezzo is None:
            raise ErrorePosta("Messaggio non trovato: forse è stato spostato o cancellato. Rifai la ricerca.")
        return grezzo

    async def leggi(self, utente_id: ObjectId, casella_id: str, uid: str,
                    cartella: str = CARTELLA_PREDEFINITA) -> dict:
        doc = await self._casella(utente_id, casella_id)
        m = leggi_messaggio(await self._scarica(doc, cartella, uid))
        return {"casella": doc["nome"], "uid": uid, "cartella": cartella, "da": m.da, "a": m.a, "cc": m.cc,
                "data": m.data.isoformat() if m.data else None, "oggetto": m.oggetto, "testo": m.testo,
                "testo_troncato": m.troncato,
                "allegati": [{"indice": a.indice, "nome": a.nome, "tipo": a.tipo, "dimensione": a.dimensione}
                             for a in m.allegati]}

    async def link_allegato(self, utente_id: ObjectId, casella_id: str, uid: str, indice: int,
                            cartella: str = CARTELLA_PREDEFINITA) -> dict:
        doc = await self._casella(utente_id, casella_id)
        trovato = allegato(await self._scarica(doc, cartella, uid), indice)
        if trovato is None:
            raise ErrorePosta("Allegato non trovato: leggi il messaggio per vedere gli allegati e il loro indice.")
        nome, tipo, contenuto = trovato
        token, ora = secrets.token_urlsafe(32), self._ora()
        await self._download.crea(token, {"utente_id": utente_id, "casella_id": doc["_id"], "cartella": cartella,
                                          "uid": uid, "indice": indice}, ora=ora, scade_il=ora + DURATA_LINK)
        link = f"{self._origine}/api/allegati/{token}"
        return {"nome": nome, "tipo": tipo, "dimensione": len(contenuto), "link": link,
                "valido_minuti": int(DURATA_LINK.total_seconds() // 60)}

    async def scarica_allegato(self, token: str) -> tuple[str, str, bytes] | None:
        """(nome, tipo, contenuto) per il link firmato, finché vale. None se scaduto, sconosciuto o sparito."""
        dati = await self._download.valido(token, ora=self._ora()) if token else None
        if dati is None:
            return None
        doc = await self._caselle.una(dati["utente_id"], dati["casella_id"])
        if doc is None:
            return None
        try:
            return allegato(await self._scarica(doc, dati["cartella"], dati["uid"]), dati["indice"])
        except ErrorePosta:
            return None

    async def bozza(self, utente_id: ObjectId, casella_id: str, *, a: list[str], cc: list[str], oggetto: str,
                    testo: str, rispondi_a_uid: str = "", cartella: str = CARTELLA_PREDEFINITA) -> dict:
        doc = await self._casella(utente_id, casella_id)
        bozze = doc.get("cartella_bozze")
        if not bozze:
            raise ErrorePosta("Non trovo la cartella delle bozze di questa casella: riprova la casella dal "
                              "gestionale di sid.")
        risposta_a = leggi_messaggio(await self._scarica(doc, cartella, rispondi_a_uid)) if rispondi_a_uid else None
        if not a and risposta_a is not None:
            a = [risposta_a.da]
        mittente = self._vista(doc)["indirizzo"]
        grezzo = componi_bozza(mittente=mittente, a=a, cc=cc, oggetto=oggetto, testo=testo, ora=self._ora(),
                               risposta_a=risposta_a)
        try:
            await self._imap.salva_bozza(self._connessione(doc), cartella=bozze, messaggio=grezzo)
        except ErroreImap as e:
            raise ErrorePosta(str(e)) from e
        return {"salvata": True, "casella": doc["nome"], "cartella": bozze, "a": a, "cc": cc,
                "oggetto": oggetto or (f"Re: {risposta_a.oggetto}" if risposta_a else "")}
