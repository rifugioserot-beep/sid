"""MongoDB usa-e-getta per i test: porta libera, dati in RAM se possibile, monitor TTL spento, replica set a un nodo.

Il monitor TTL è spento apposta: in produzione cancella i documenti scaduti ogni 60 secondi con l'ora VERA,
mentre i test usano un orologio finto. Così nessun test può dipendere dalla pulizia di Mongo: ogni scadenza
(sessioni, limiti…) si controlla nel codice confrontandola con l'orologio, e l'indice TTL serve solo a pulire.

Replica set a un nodo (`rstask-test`) come la produzione (che gira sul replica set di RS): le transazioni di
`in_transazione` esistono solo su un replica set. L'URL ha `directConnection=true`: il client parla con quel nodo
senza scoprire gli altri membri (non ce ne sono) né il nome con cui il nodo è scritto nella configurazione.

Dal T6a-2 (F2-R8) anche un **PSA usa-e-getta** (`psa_temporaneo()`), per la prova degli invii con un nodo dati fermo
(`strumenti/prova_psa_invii.py`, mai in pytest salvo il test di questo modulo). Il PSA di PRODUZIONE gira su questo
server sulle porte 27017–27019 (`PORTE_DI_PRODUZIONE`): un'asserzione le rifiuta, i nodi di prova si fermano solo col
loro `Popen` (mai un `shutdown` mandato a una porta, mai `pkill`) e all'uscita, anche se la prova fallisce, i tre
processi si fermano e le cartelle si tolgono.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import quote

from pymongo import MongoClient
from pymongo.errors import PyMongoError

REPLICA_SET = "rstask-test"
REPLICA_SET_PSA = "rstask-psa-prova"
PORTE_DI_PRODUZIONE = frozenset({27017, 27018, 27019})   # il PSA di RS su questo server: MAI toccarle
OPLOG_MB = 128  # tetto dell'oplog: i dati stanno in /dev/shm (RAM), e ai test bastano pochi MB

# Un MongoDB che non c'è, per i test con «Mongo giù»: un socket Unix sotto /dev/null (che non è una cartella), quindi
# ogni connessione fallisce subito, dentro la stessa chiamata. NON una porta TCP libera: lì la connessione resta «in
# corso» per un giro del ciclo di eventi (EINPROGRESS) e, se in quel momento il client si chiude, pymongo 4.19 non
# chiude il socket (`_async_create_connection` lo chiude solo su OSError e TimeoutError, non sulla cancellazione). Il
# ResourceWarning di quel socket, liberato più tardi dal garbage collector, faceva fallire un test a caso dopo
# test_salute_503 e i «Mongo giù» di test_account (ruling F1-R12, correzioni del giro 1 del Task 3c).
URL_SENZA_MONGOD = "mongodb://" + quote(os.devnull + "/rstask-spento.sock", safe="")


class MongodNonDisponibile(RuntimeError):
    """mongod non installato o non partito: senza database i test non hanno senso."""


def porta_libera() -> int:
    """Una porta TCP su cui al momento non ascolta nessuno."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _termina(processo: subprocess.Popen, *, attesa_s: float) -> None:
    """SIGTERM al processo (solo col suo Popen), e se dopo `attesa_s` secondi è ancora vivo SIGKILL."""
    processo.terminate()
    try:
        processo.wait(timeout=attesa_s)
    except subprocess.TimeoutExpired:
        processo.kill()
        processo.wait()


def ferma(processo: subprocess.Popen, cartella: str, *, attesa_s: float = 20) -> None:
    """Ferma il mongod di test e cancella i suoi dati: SIGTERM, e se dopo `attesa_s` secondi è ancora vivo SIGKILL.
    La cartella si toglie in ogni caso: dopo i test non resta né un mongod acceso né un database in /dev/shm."""
    try:
        _termina(processo, attesa_s=attesa_s)
    finally:
        shutil.rmtree(cartella, ignore_errors=True)


def _eseguibile() -> str:
    eseguibile = shutil.which("mongod")
    if eseguibile is None:
        raise MongodNonDisponibile("mongod non installato: i test del backend richiedono un mongod locale")
    return eseguibile


def _porta_di_prova() -> int:
    """Una porta libera che NON è del PSA di produzione (`porta_libera` dà una porta effimera, mai sotto 32768 su
    Linux: l'asserzione è la cintura di sicurezza)."""
    porta = porta_libera()
    assert porta not in PORTE_DI_PRODUZIONE, f"porta {porta} del PSA di produzione: mai usarla nei test"
    return porta


def _cartella_di_prova() -> str:
    radice = "/dev/shm" if os.path.isdir("/dev/shm") else None  # noqa: S108 (cartella privata creata da mkdtemp)
    return tempfile.mkdtemp(prefix="rstask-test-mongo-", dir=radice)


def _avvia_mongod(eseguibile: str, porta: int, cartella: str, replica_set: str,
                  *altri: str) -> subprocess.Popen:
    """Un mongod di test: solo 127.0.0.1, niente socket Unix, cache piccola, oplog piccolo, monitor TTL spento."""
    return subprocess.Popen(  # noqa: S603 (comando fisso, nessun dato esterno)
        [eseguibile, "--port", str(porta), "--bind_ip", "127.0.0.1", "--dbpath", cartella,
         "--quiet", "--nounixsocket", "--wiredTigerCacheSizeGB", "0.25",
         "--replSet", replica_set, "--oplogSize", str(OPLOG_MB),
         "--setParameter", "ttlMonitorEnabled=false", *altri],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# Un nodo di un replica set con più membri, al SIGTERM, aspetta 15 s di «quiesce» (le connessioni che finiscono) prima
# di spegnersi: per il PSA di prova niente attesa (fermare un nodo e spegnere il PSA costerebbe 15 s per nodo)
_SENZA_QUIESCE = ("--setParameter", "shutdownTimeoutMillisForSignaledShutdown=0")


@contextmanager
def mongod_temporaneo() -> Iterator[str]:
    eseguibile = _eseguibile()
    porta = _porta_di_prova()
    cartella = _cartella_di_prova()
    processo = _avvia_mongod(eseguibile, porta, cartella, REPLICA_SET)
    url = f"mongodb://127.0.0.1:{porta}/?directConnection=true"
    try:
        with MongoClient(url, serverSelectionTimeoutMS=500) as client:
            _attendi(processo, lambda: client.admin.command("ping"), "non risponde")
            client.admin.command("replSetInitiate", {
                "_id": REPLICA_SET, "members": [{"_id": 0, "host": f"127.0.0.1:{porta}"}]})
            # Con un solo nodo l'elezione è immediata, ma il nodo diventa primario solo dopo qualche istante
            _attendi(processo, lambda: client.admin.command("hello")["isWritablePrimary"] or None,
                     "non è diventato primario")
        yield url
    finally:
        ferma(processo, cartella)


# ── Il PSA usa-e-getta (fase 2, Task T6a-2, F2-R8) ─────────────────────────────

@dataclass
class _Nodo:
    porta: int
    cartella: str
    processo: subprocess.Popen


@dataclass
class PsaDiProva:
    """Un replica set PSA di prova (primario, secondario, arbitro) acceso da `psa_temporaneo()`. I nodi si fermano e
    si riavviano SOLO col loro `Popen`: mai un comando `shutdown` a una porta, mai `pkill`."""
    url: str                       # i tre host con replicaSet=…, senza directConnection
    _eseguibile: str = field(repr=False)
    _nodi: list[_Nodo] = field(repr=False)

    @property
    def porte(self) -> tuple[int, ...]:
        return tuple(n.porta for n in self._nodi)

    @property
    def cartelle(self) -> tuple[str, ...]:
        return tuple(n.cartella for n in self._nodi)

    def processo(self, i: int) -> subprocess.Popen:
        return self._nodi[i].processo

    def url_nodo(self, i: int) -> str:
        """Il nodo `i` da solo (directConnection: anche un secondario)."""
        return f"mongodb://127.0.0.1:{self._nodi[i].porta}/?directConnection=true"

    def ferma_nodo(self, i: int) -> None:
        """Ferma il nodo `i` col suo Popen (SIGTERM, poi SIGKILL dopo 20 s); i dati restano per il riavvio."""
        _termina(self._nodi[i].processo, attesa_s=20)

    def riavvia_nodo(self, i: int) -> None:
        """Riaccende il nodo `i` fermato, con la stessa porta e la stessa cartella, e aspetta che risponda."""
        nodo = self._nodi[i]
        assert nodo.processo.poll() is not None, "il nodo è ancora acceso: prima ferma_nodo"
        assert nodo.porta not in PORTE_DI_PRODUZIONE
        nodo.processo = _avvia_mongod(self._eseguibile, nodo.porta, nodo.cartella, REPLICA_SET_PSA,
                                      *_SENZA_QUIESCE)
        with MongoClient(self.url_nodo(i), serverSelectionTimeoutMS=500) as client:
            _attendi(nodo.processo, lambda: client.admin.command("ping"), "non risponde dopo il riavvio")

    def attendi_secondario(self, i: int) -> None:
        """Aspetta che il nodo `i` sia SECONDARY e allineato al primario (stesso optime applicato)."""
        def allineato() -> bool:
            with MongoClient(self.url_nodo(0 if i != 0 else 1), serverSelectionTimeoutMS=500) as client:
                membri = client.admin.command("replSetGetStatus")["members"]
            per_porta = {int(m["name"].rsplit(":", 1)[1]): m for m in membri}
            nodo, primario = per_porta[self._nodi[i].porta], next(
                (m for m in membri if m["stateStr"] == "PRIMARY"), None)
            return (primario is not None and nodo["stateStr"] == "SECONDARY"
                    and nodo["optime"]["ts"] == primario["optime"]["ts"])
        _attendi(self._nodi[i].processo, allineato, "non è tornato secondario allineato")


@contextmanager
def psa_temporaneo() -> Iterator[PsaDiProva]:
    """Un PSA usa-e-getta: tre porte libere (mai quelle del PSA di produzione), tre cartelle in /dev/shm, tre mongod
    (priority 2 e 1, poi l'arbitro), il primario atteso e il write concern predefinito del cluster a `majority` (il
    caso peggiore: quello della produzione non è verificabile). All'uscita, anche se il blocco fallisce, i tre si
    fermano col loro Popen e le cartelle si tolgono."""
    eseguibile = _eseguibile()
    porte: list[int] = []
    while len(porte) < 3:
        porta = _porta_di_prova()
        if porta not in porte:
            porte.append(porta)
    nodi: list[_Nodo] = []
    try:
        for porta in porte:
            cartella = _cartella_di_prova()
            nodi.append(_Nodo(porta, cartella, _avvia_mongod(eseguibile, porta, cartella, REPLICA_SET_PSA,
                                                             *_SENZA_QUIESCE)))
        host = ",".join(f"127.0.0.1:{p}" for p in porte)
        psa = PsaDiProva(f"mongodb://{host}/?replicaSet={REPLICA_SET_PSA}", eseguibile, nodi)
        for i, nodo in enumerate(nodi):
            with MongoClient(psa.url_nodo(i), serverSelectionTimeoutMS=500) as client:
                _attendi(nodo.processo, lambda c=client: c.admin.command("ping"), "non risponde")
        with MongoClient(psa.url_nodo(0), serverSelectionTimeoutMS=500) as client:
            client.admin.command("replSetInitiate", {"_id": REPLICA_SET_PSA, "members": [
                {"_id": 0, "host": f"127.0.0.1:{porte[0]}", "priority": 2},
                {"_id": 1, "host": f"127.0.0.1:{porte[1]}", "priority": 1},
                {"_id": 2, "host": f"127.0.0.1:{porte[2]}", "arbiterOnly": True}]})
            # Senza primario l'elezione partirebbe solo dopo electionTimeoutMillis (10 s, il predefinito che resta):
            # il nodo 0, appena è secondario, la chiede subito (replSetStepUp, comando mandato al SUO mongod di prova)
            _attendi(nodi[0].processo, lambda: client.admin.command("hello").get("secondary") or None,
                     "non è diventato secondario")
            _attendi(nodi[0].processo, lambda: _primario_o_elezione(client), "non è diventato primario")
            client.admin.command("setDefaultRWConcern", defaultWriteConcern={"w": "majority"})
        psa.attendi_secondario(1)
        yield psa
    finally:
        for nodo in nodi:
            ferma(nodo.processo, nodo.cartella)


def _primario_o_elezione(client: MongoClient) -> bool:
    """Vero se il nodo è primario; se no gli chiede di candidarsi (un rifiuto, a elezione già in corso, è «non
    ancora»)."""
    if client.admin.command("hello")["isWritablePrimary"]:
        return True
    client.admin.command("replSetStepUp")
    return False


def _attendi(processo: subprocess.Popen, prova: Callable[[], object], problema: str) -> None:
    """Ripete `prova()` ogni 0,25 s finché non restituisce un valore vero (un PyMongoError conta come «non ancora»),
    per al massimo 15 secondi; MongodNonDisponibile se il mongod termina o il tempo finisce."""
    for _ in range(60):
        if processo.poll() is not None:
            raise MongodNonDisponibile(f"mongod temporaneo terminato all'avvio (codice {processo.returncode})")
        try:
            if prova():
                return
        except PyMongoError:
            pass
        time.sleep(0.25)
    raise MongodNonDisponibile(f"mongod temporaneo {problema} dopo 15 secondi")
