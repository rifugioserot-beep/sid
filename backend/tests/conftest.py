"""Infrastruttura dei test di sid (copiata da rsTask e ridotta): MongoDB usa-e-getta, orologio finto, app completa e
client HTTP.

- Un `mongod` temporaneo (porta libera, dati in RAM) per tutta la sessione: i test non toccano mai il Mongo vero.
  Un solo database per sessione, svuotato dopo ogni test.
- `ambiente`: l'app con il ciclo di vita completo, Google finto dietro lo `Smistatore` e un client che fa come il
  frontend (Origin e token CSRF sulle richieste che scrivono).
- `accedi(ambiente, account)`: un browser nuovo che entra con Google facendo il giro completo.
"""
from __future__ import annotations

import asyncio
import base64
import gc
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
import pytest
from bson import ObjectId

from app.dipendenze import Servizi
from app.impostazioni import Impostazioni
from app.main import AppSid, crea_app
from app.sicurezza.csrf import COOKIE_CSRF, HEADER_CSRF
from tests.fic_finto import FicFinto
from tests.finti import AccountGoogle, GoogleFinto, OrologioFinto, Smistatore
from tests.imap_finto import ImapFinto
from tests.kapi_finto import KapiFinto
from tests.mongo_temporaneo import mongod_temporaneo

ORIGINE = "https://sid.restservice.it"
IP_CLIENT = "203.0.113.7"  # indirizzo di documentazione (RFC 5737)
# Ora tonda: le finestre dei limiti (multipli di minuti dall'epoca) iniziano esattamente qui
ORA_INIZIALE = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)

# Account Google di prova, con `sub` di 21 cifre come quelli veri
MARIO = AccountGoogle(sub="113482910564738291046", email="mario.rossi@gmail.com", nome="Mario Rossi")
ANNA = AccountGoogle(sub="108273645192837465019", email="anna.rossi@gmail.com", nome="Anna Rossi")


def chiave_casuale() -> str:
    """Chiave da 32 byte in base64, come quelle di `openssl rand -base64 32`."""
    return base64.b64encode(os.urandom(32)).decode()


@pytest.fixture(autouse=True)
def _variabili_d_ambiente_pulite(monkeypatch: pytest.MonkeyPatch) -> None:
    for campo in Impostazioni.model_fields:
        monkeypatch.delenv(campo.upper(), raising=False)


@pytest.fixture(autouse=True, scope="module")
def _spazzatura_del_modulo() -> Iterator[None]:
    """Come in rsTask: una raccolta alla fine di ogni modulo, così l'avviso di una risorsa non chiusa (che con
    `filterwarnings = error` è un errore) cade sul modulo che l'ha lasciata."""
    yield
    gc.collect()


@pytest.fixture(scope="session")
def mongo_url() -> Iterator[str]:
    with mongod_temporaneo() as url:
        yield url


@pytest.fixture(scope="session")
def nome_db() -> str:
    return f"sid_test_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def impostazioni(mongo_url: str, nome_db: str) -> Impostazioni:
    return Impostazioni(ambiente="test", mongo_url=mongo_url, mongo_db=nome_db, chiave_cifratura=chiave_casuale(),
                        chiave_indici=chiave_casuale(), chiave_firme=chiave_casuale(), compiti_attivi=False,
                        google_client_id=GoogleFinto.CLIENT_ID, google_client_secret=GoogleFinto.CLIENT_SECRET)


@pytest.fixture
def orologio() -> OrologioFinto:
    return OrologioFinto(ORA_INIZIALE)


@pytest.fixture
def google(orologio: OrologioFinto) -> GoogleFinto:
    return GoogleFinto(orologio)


class ClientTest:
    """Client che si comporta come il frontend: sulle richieste che scrivono manda Origin e token CSRF."""

    def __init__(self, http: httpx.AsyncClient):
        self.http = http

    async def get(self, url: str, **opzioni) -> httpx.Response:
        return await self.http.get(url, **opzioni)

    async def post(self, url: str, **opzioni) -> httpx.Response:
        return await self._scrivi("POST", url, **opzioni)

    async def put(self, url: str, **opzioni) -> httpx.Response:
        return await self._scrivi("PUT", url, **opzioni)

    async def delete(self, url: str, **opzioni) -> httpx.Response:
        return await self._scrivi("DELETE", url, **opzioni)

    async def _scrivi(self, metodo: str, url: str, **opzioni) -> httpx.Response:
        if COOKIE_CSRF not in self.http.cookies:
            await self.http.get("/api/configurazione")  # come il browser: prima pagina, poi il cookie CSRF
        intestazioni = {"Origin": ORIGINE, HEADER_CSRF: self.http.cookies[COOKIE_CSRF], **opzioni.pop("headers", {})}
        return await self.http.request(metodo, url, headers=intestazioni, **opzioni)


@dataclass
class Ambiente:
    client: ClientTest
    app: AppSid
    impostazioni: Impostazioni
    orologio: OrologioFinto
    google: GoogleFinto
    # Quello che il test apre e va chiuso a fine test (i browser di `accedi`): si chiude prima di svuotare il database
    chiusure: AsyncExitStack
    imap: ImapFinto  # il server IMAP finto dietro il servizio della posta
    kapi: KapiFinto  # WuBook KAPI finto (host kapi.wubook.net dietro lo Smistatore)
    fic: FicFinto  # Fatture in Cloud finto (host api-v2.fattureincloud.it)

    @property
    def servizi(self) -> Servizi:
        return self.app.state.servizi


@dataclass(frozen=True)
class Persona:
    """Un utente entrato con Google: il suo browser (cookie di sessione e CSRF) e il suo id."""
    client: ClientTest
    utente_id: ObjectId


def client_http(app: AppSid, *, ip: str = IP_CLIENT, **opzioni_trasporto) -> httpx.AsyncClient:
    """Un browser che parla con l'app senza rete (trasporto ASGI), dall'indirizzo `ip`."""
    trasporto = httpx.ASGITransport(app=app, client=(ip, 50000), **opzioni_trasporto)
    return httpx.AsyncClient(transport=trasporto, base_url=ORIGINE, follow_redirects=False)


async def host_di_prova(host: str, porta: int) -> bool:
    """Il controllo degli indirizzi dei server nei test: solo i nomi di prova (`.prova.invalid`, mai risolti)."""
    return host.endswith(".prova.invalid")


@asynccontextmanager
async def ciclo_di_vita(app: AppSid) -> AsyncIterator[None]:
    """Il ciclo di vita dell'app tenuto aperto da un task suo, come fa uvicorn. Il gestore delle sessioni MCP è un
    task group di anyio, che va chiuso nello stesso task in cui si è aperto, mentre pytest-asyncio può chiudere una
    fixture in un altro task."""
    pronto, fine = asyncio.Event(), asyncio.Event()

    async def tieni_aperto() -> None:
        async with app.fastapi.router.lifespan_context(app.fastapi):
            pronto.set()
            await fine.wait()

    compito = asyncio.create_task(tieni_aperto())
    attesa = asyncio.create_task(pronto.wait())
    await asyncio.wait({compito, attesa}, return_when=asyncio.FIRST_COMPLETED)
    if compito.done():  # l'avvio è fallito: l'errore vero, non un'attesa infinita
        attesa.cancel()
        compito.result()
    try:
        yield
    finally:
        fine.set()
        await compito


@asynccontextmanager
async def app_avviata(impostazioni: Impostazioni, orologio: OrologioFinto, *, google: GoogleFinto | None = None,
                      **opzioni_trasporto) -> AsyncIterator[Ambiente]:
    """App con ciclo di vita completo, Google finto e un client; alla fine svuota il database. Le chiamate esterne
    passano dallo `Smistatore`: nessuna va in rete."""
    google = google if google is not None else GoogleFinto(orologio)
    imap, kapi, fic = ImapFinto(), KapiFinto(), FicFinto()
    esterni = Smistatore(**google.per_host(), **kapi.per_host(), **fic.per_host())
    app = crea_app(impostazioni, orologio=orologio, trasporto_esterno=esterni, imap=imap, controllo_host=host_di_prova,
                   attesa_wubook_s=0)
    async with ciclo_di_vita(app):
        db = app.state.servizi.db
        try:
            # Le `chiusure` escono per prime (prima del client e prima di svuotare il database)
            async with client_http(app, **opzioni_trasporto) as http, AsyncExitStack() as chiusure:
                yield Ambiente(ClientTest(http), app, impostazioni, orologio, google, chiusure, imap, kapi, fic)
        finally:
            for nome in await db.list_collection_names():
                await db[nome].delete_many({})


@pytest.fixture
async def ambiente(impostazioni: Impostazioni, orologio: OrologioFinto,
                   google: GoogleFinto) -> AsyncIterator[Ambiente]:
    async with app_avviata(impostazioni, orologio, google=google) as amb:
        yield amb


async def accedi(amb: Ambiente, account: AccountGoogle, *, ip: str = IP_CLIENT, **opzioni_trasporto) -> Persona:
    """Un browser nuovo (dall'indirizzo `ip`, chiuso a fine test) che entra con `account` facendo il giro Google
    completo: `google/inizio` → scelta dell'account sulla pagina di Google → `google/callback`."""
    http = await amb.chiusure.enter_async_context(client_http(amb.app, ip=ip, **opzioni_trasporto))
    client = ClientTest(http)
    inizio = await client.get("/api/auth/google/inizio")
    assert inizio.status_code == 302, inizio.text
    ritorno = await client.get(amb.google.autorizza(inizio.headers["location"], account))
    assert ritorno.headers.get("location") == f"{ORIGINE}/", f"accesso non riuscito: {ritorno.headers}"
    utente = (await client.get("/api/auth/sessione")).json()["utente"]
    return Persona(client, ObjectId(utente["id"]))
