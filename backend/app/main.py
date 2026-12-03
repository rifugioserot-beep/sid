"""Punto d'ingresso del backend di sid: l'app FastAPI (gestionale, accesso con Google, server OAuth per Claude) e,
davanti, lo smistamento verso il server MCP.

Avvio in produzione (systemd): `uvicorn --factory app.main:crea_app` (legge le impostazioni dall'ambiente).
I test chiamano `crea_app(impostazioni, orologio=OrologioFinto(...), trasporto_esterno=Smistatore(...))` e aprono il
ciclo di vita con `app.fastapi.router.lifespan_context(app.fastapi)`.

Struttura copiata da rsTask (`app/main.py`), con i soli servizi di sid. Il server MCP (`/mcp` e i suoi metadati RFC
9728 sotto `/.well-known/oauth-protected-resource`) non passa dai middleware dell'app (CSRF, limite del corpo): lo
smista `AppSid` prima, ed è difeso dal solo token Bearer che sid stesso ha dato a Claude.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.monitoring import CommandListener
from starlette.datastructures import State
from starlette.types import ASGIApp, Receive, Scope, Send

from app.account import repository as repo_account
from app.account.google import ClienteGoogleOidc
from app.account.repository import RepositoryTokenMonouso, RepositoryUtenti
from app.account.rotte import router as rotte_account
from app.account.servizio import ServizioAccesso
from app.cache import CacheMemoria
from app.connettore.server import crea_server_mcp, impostazioni_auth
from app.database import crea_client, crea_indici
from app.dipendenze import Servizi
from app.errori import MiddlewareErroriImprevisti, registra_gestori
from app.fic import repository as repo_fic
from app.fic.repository import RepositoryAziendeFic
from app.fic.rotte import router as rotte_fic
from app.fic.servizio import ServizioFic
from app.impostazioni import Impostazioni
from app.oauth import repository as repo_oauth
from app.oauth.repository import RepositoryOAuth
from app.oauth.rotte import router as rotte_oauth
from app.oauth.rotte import router_collegamenti as rotte_collegamenti
from app.oauth.rotte import router_metadati as rotte_metadati_oauth
from app.oauth.servizio import ServizioOAuth
from app.orologio import Orologio, adesso
from app.posta import repository as repo_posta
from app.posta.imap import ClienteImap, ImapReale
from app.posta.repository import RepositoryCaselle, RepositoryDownload
from app.posta.rotte import router as rotte_caselle
from app.posta.rotte import router_allegati as rotte_allegati
from app.posta.servizio import ControlloHost, ServizioPosta, host_pubblico
from app.registro import servizio as registro
from app.registro.servizio import RegistroSicurezza
from app.regole import repository as repo_regole
from app.regole.compiti import ciclo_regole
from app.regole.repository import RepositoryRegole
from app.regole.rotte import router as rotte_regole
from app.regole.servizio import ServizioRegole
from app.sicurezza import limiti, sessioni
from app.sicurezza.cifratura import Cifratura
from app.sicurezza.csrf import ESENTI_CSRF, SOLO_ORIGINE_CSRF, MiddlewareCsrf
from app.sicurezza.intestazioni import MiddlewareIntestazioni
from app.sicurezza.limiti import Limitatore, MiddlewareLimiteCorpo
from app.sicurezza.sessioni import GestoreSessioni
from app.sito.rotte import router as rotte_sito
from app.wubook import repository as repo_wubook
from app.wubook.repository import RepositoryStruttureWuBook
from app.wubook.rotte import router as rotte_wubook
from app.wubook.servizio import ServizioWuBook

log = logging.getLogger("sid")

# Le API ricevono solo JSON piccoli: oltre 1 MiB, 413 senza leggere il resto del corpo (come rsTask)
LIMITE_CORPO_RICHIESTA = 1024 * 1024

# Gli indici di tutti i moduli, creati (o ritrovati identici) a ogni avvio
TUTTI_GLI_INDICI = [sessioni.INDICI, limiti.INDICI, repo_account.INDICI, registro.INDICI, repo_oauth.INDICI,
                    repo_posta.INDICI, repo_wubook.INDICI, repo_fic.INDICI, repo_regole.INDICI]


def costruisci_servizi(db: AsyncDatabase, imp: Impostazioni, orologio: Orologio, http: httpx.AsyncClient, *,
                       emittente_oauth: str, imap: ClienteImap, controllo_host: ControlloHost,
                       attesa_wubook_s: float = 2.0) -> Servizi:
    cifratura = Cifratura(imp.byte_cifratura, imp.byte_indici, imp.byte_firme)
    gestore_sessioni = GestoreSessioni(db, durata=timedelta(days=imp.durata_sessione_giorni),
                                       inattivita=timedelta(days=imp.inattivita_sessione_giorni), orologio=orologio)
    google = (ClienteGoogleOidc(http, client_id=imp.google_client_id, client_secret=imp.google_client_secret,
                                orologio=orologio) if imp.google_configurato else None)
    registro_sicurezza = RegistroSicurezza(db, cifratura, orologio=orologio)
    accesso = ServizioAccesso(
        google=google, utenti=RepositoryUtenti(db), token=RepositoryTokenMonouso(db, orologio=orologio),
        sessioni=gestore_sessioni, cifratura=cifratura, registro=registro_sicurezza,
        origine=imp.origine, admin_emails=imp.lista_admin, orologio=orologio)
    oauth = ServizioOAuth(RepositoryOAuth(db), emittente=imp.origine, risorsa=imp.url_mcp, orologio=orologio)
    posta = ServizioPosta(RepositoryCaselle(db), RepositoryDownload(db), imap, cifratura, origine=imp.origine,
                          orologio=orologio, controllo_host=controllo_host)
    return Servizi(impostazioni=imp, db=db, orologio=orologio, cifratura=cifratura, sessioni=gestore_sessioni,
                   limitatore=Limitatore(db, orologio=orologio), accesso=accesso, registro=registro_sicurezza,
                   oauth=oauth, emittente_oauth=emittente_oauth,
                   posta=posta, regole=ServizioRegole(RepositoryRegole(db), posta, imap, cifratura, orologio=orologio),
                   wubook=ServizioWuBook(RepositoryStruttureWuBook(db), cifratura, http,
                                         CacheMemoria(orologio=orologio), orologio=orologio,
                                         attesa_riprova_s=attesa_wubook_s),
                   fic=ServizioFic(RepositoryAziendeFic(db), cifratura, http, orologio=orologio))


def _del_server_mcp(percorso: str) -> bool:
    return percorso == "/mcp" or percorso.startswith("/.well-known/oauth-protected-resource")


class AppSid:
    """L'app ASGI completa: `/mcp` e i metadati della risorsa al server MCP (quando c'è), tutto il resto, compreso il
    ciclo di vita, all'app FastAPI."""

    def __init__(self, fastapi_app: FastAPI, mcp_app: ASGIApp | None = None):
        self.fastapi = fastapi_app
        self._mcp = mcp_app

    @property
    def state(self) -> State:
        """Lo stato dell'app FastAPI: i servizi stanno lì (`state.servizi`)."""
        return self.fastapi.state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._mcp is not None and scope["type"] == "http" and _del_server_mcp(scope["path"]):
            await self._mcp(scope, receive, send)
        else:
            await self.fastapi(scope, receive, send)


def crea_app(impostazioni: Impostazioni | None = None, *, orologio: Orologio = adesso,
             trasporto_esterno: httpx.AsyncBaseTransport | None = None,
             ascoltatori_mongo: Sequence[CommandListener] = (), imap: ClienteImap | None = None,
             controllo_host: ControlloHost = host_pubblico, attesa_wubook_s: float = 2.0) -> AppSid:
    """`trasporto_esterno`: trasporto delle chiamate ai servizi esterni (Google). None = la rete vera; i test passano
    lo `Smistatore` dei finti. `ascoltatori_mongo`: CommandListener di PyMongo (solo i test). `imap` e
    `controllo_host`: il client IMAP e il controllo degli indirizzi dei server (i test passano il finto e un
    controllo che accetta i nomi di prova)."""
    imap = imap if imap is not None else ImapReale()
    imp = impostazioni if impostazioni is not None else Impostazioni()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # Mai dati o token nei log, anche alzando il livello: httpx scrive ogni richiesta con l'URL completo, PyMongo in
    # DEBUG scrive i comandi con i documenti interi
    for rumoroso in ("httpx", "httpcore", "pymongo"):
        logging.getLogger(rumoroso).setLevel(logging.WARNING)

    # L'emittente OAuth nella forma esatta in cui l'SDK lo scrive nei metadati della risorsa (RFC 9728): i metadati
    # del server di autorizzazione (RFC 8414) devono dichiarare lo stesso, carattere per carattere
    emittente_oauth = str(impostazioni_auth(imp).issuer_url)

    @asynccontextmanager
    async def ciclo_di_vita(app: FastAPI) -> AsyncIterator[None]:
        client = crea_client(imp.mongo_url, ascoltatori=ascoltatori_mongo)
        try:
            db = client[imp.mongo_db]
            await crea_indici(db, TUTTI_GLI_INDICI)
            async with httpx.AsyncClient(transport=trasporto_esterno, timeout=10,
                                         headers={"User-Agent": "sid-backend"}) as http:
                app.state.servizi = costruisci_servizi(db, imp, orologio, http, emittente_oauth=emittente_oauth,
                                                       imap=imap, controllo_host=controllo_host,
                                                       attesa_wubook_s=attesa_wubook_s)
                # Il gestore delle sessioni MCP: un'app montata non riceve il ciclo di vita, lo apre l'app ospite
                async with server_mcp.session_manager.run():
                    # Il giro delle regole sulla posta (ogni 2 minuti), spento nei test
                    compiti = ([asyncio.create_task(ciclo_regole(lambda: app.state.servizi.regole))]
                               if imp.compiti_attivi else [])
                    log.info("Backend avviato (%s, database %s, compiti %s)", imp.ambiente, imp.mongo_db,
                             "attivi" if compiti else "spenti")
                    try:
                        yield
                    finally:
                        for compito in compiti:
                            compito.cancel()
                        await asyncio.gather(*compiti, return_exceptions=True)
        finally:
            await client.close()

    app = FastAPI(
        title=imp.nome_sito,
        lifespan=ciclo_di_vita,
        # Niente Swagger UI né ReDoc (CDN bloccati dalla CSP delle API); lo schema JSON solo fuori produzione
        docs_url=None,
        redoc_url=None,
        openapi_url=None if imp.in_produzione else "/api/openapi.json",
    )
    registra_gestori(app)
    # L'ultimo middleware aggiunto è il più esterno. Ordine dall'esterno: errori imprevisti, intestazioni, CSRF,
    # limite al corpo
    app.add_middleware(MiddlewareLimiteCorpo, massimo=LIMITE_CORPO_RICHIESTA)
    app.add_middleware(MiddlewareCsrf, origine=imp.origine, esenti=ESENTI_CSRF, solo_origine=SOLO_ORIGINE_CSRF)
    app.add_middleware(MiddlewareIntestazioni)
    app.add_middleware(MiddlewareErroriImprevisti)
    app.include_router(rotte_sito)
    app.include_router(rotte_account)
    app.include_router(rotte_metadati_oauth)
    app.include_router(rotte_oauth)
    app.include_router(rotte_collegamenti)
    app.include_router(rotte_caselle)
    app.include_router(rotte_allegati)
    app.include_router(rotte_wubook)
    app.include_router(rotte_fic)
    app.include_router(rotte_regole)

    # Il server MCP: legge i servizi costruiti nel ciclo di vita; accetta solo il nome del sito come Host e come
    # Origin (protezione dal DNS rebinding dell'SDK)
    server_mcp = crea_server_mcp(imp, lambda: app.state.servizi)
    app_mcp = server_mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(allowed_hosts=[urlsplit(imp.origine).netloc],
                                                     allowed_origins=[imp.origine]))
    return AppSid(app, app_mcp)
