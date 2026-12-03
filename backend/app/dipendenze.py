"""Contenitore dei servizi e dipendenze FastAPI comuni (utente corrente, admin di piattaforma, accesso ai dati
condivisi, limiti per IP e per utente).

I servizi si costruiscono una volta all'avvio (`main.py`) e si leggono da `request.app.state.servizi`: le rotte
ricevono il contenitore, i test possono sostituirne le parti. Tutti i servizi leggono l'ora dallo stesso
`orologio` (finto nei test).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.params import Depends as DipendenzaFastApi
from pymongo.asynchronous.database import AsyncDatabase

from app.account.servizio import ServizioAccesso, UtenteCorrente
from app.errori import NonAutenticato, TroppeRichieste, Vietato
from app.fic.servizio import ServizioFic
from app.impostazioni import Impostazioni
from app.oauth.servizio import ServizioOAuth
from app.orologio import Orologio
from app.posta.servizio import ServizioPosta
from app.registro.servizio import RegistroSicurezza
from app.regole.servizio import ServizioRegole
from app.sicurezza.cifratura import Cifratura
from app.sicurezza.limiti import Limitatore
from app.sicurezza.sessioni import COOKIE_SESSIONE, GestoreSessioni
from app.wubook.servizio import ServizioWuBook


@dataclass(frozen=True)
class Servizi:
    impostazioni: Impostazioni
    db: AsyncDatabase
    orologio: Orologio
    cifratura: Cifratura
    sessioni: GestoreSessioni
    limitatore: Limitatore
    accesso: ServizioAccesso  # accesso con Google e sessione del gestionale
    registro: RegistroSicurezza
    oauth: ServizioOAuth  # server OAuth per Claude (registrazione, consenso, token, collegamenti)
    # L'emittente OAuth scritto esattamente come lo dichiarano i metadati del server MCP (RFC 9728 e 8414 vogliono
    # che coincidano carattere per carattere)
    emittente_oauth: str
    posta: ServizioPosta  # caselle collegate e operazioni sulla posta (gestionale e strumenti MCP)
    wubook: ServizioWuBook  # strutture WuBook dell'utente, camere libere e prezzi, prenotazioni
    fic: ServizioFic  # aziende di Fatture in Cloud dell'utente, fatture ricevute ed emesse
    regole: ServizioRegole  # regole sulla posta dettate a Claude e registro delle azioni


def servizi(request: Request) -> Servizi:
    return request.app.state.servizi


ServiziDep = Annotated[Servizi, Depends(servizi)]


def ip_client(request: Request) -> str:
    """IP di chi fa la richiesta. Dietro Apache è quello vero: uvicorn lo prende da X-Forwarded-For
    (--proxy-headers, solo dal proxy locale)."""
    return request.client.host if request.client else ""


CONTESTO_IP_LIMITI = "limiti.ip"


def chiave_ip(s: Servizi, ip: str) -> str:
    """L'IP come compare nelle chiavi dei limiti: il suo indice cieco (HMAC con la chiave degli indici), mai in
    chiaro. Uno SHA-256 semplice non basterebbe: gli IPv4 sono 4 miliardi e si provano tutti in pochi minuti."""
    return s.cifratura.indice(ip or "sconosciuto", contesto=CONTESTO_IP_LIMITI)


async def entro_il_limite(request: Request, s: Servizi, operazione: str, massimo: int, finestra_s: int) -> bool:
    """Conta questa richiesta: True se l'IP non ha superato `massimo` richieste di `operazione` ogni `finestra_s`
    secondi. Le navigazioni a pagina intera (accesso con Google) la usano direttamente per rimandare a una pagina."""
    return await s.limitatore.consenti(f"{operazione}:{chiave_ip(s, ip_client(request))}", massimo, finestra_s)


def limite(operazione: str, massimo: int, finestra_s: int) -> DipendenzaFastApi:
    """Dipendenza per le API: al massimo `massimo` richieste per IP ogni `finestra_s` secondi, poi 429."""
    async def dipendenza(request: Request, s: ServiziDep) -> None:
        if not await entro_il_limite(request, s, operazione, massimo, finestra_s):
            raise TroppeRichieste("Troppe richieste in pochi minuti da questa connessione: aspetta qualche minuto "
                                  "e riprova.")
    return Depends(dipendenza)


async def utente_facoltativo(request: Request, s: ServiziDep) -> UtenteCorrente | None:
    """Chi ha fatto l'accesso, dal SOLO cookie di sessione `__Host-sid`, oppure None. Il cookie di RS
    `restservice_jwt` (Domain=.restservice.it) arriva anche qui ma non si legge mai."""
    return await s.accesso.utente_della_sessione(request.cookies.get(COOKIE_SESSIONE, ""))


async def utente_corrente(utente: Annotated[UtenteCorrente | None, Depends(utente_facoltativo)]) -> UtenteCorrente:
    """Come `utente_facoltativo`, per le rotte riservate: chi non è entrato riceve 401 `non_autenticato`."""
    if utente is None:
        raise NonAutenticato("Non hai fatto l'accesso o la sessione è scaduta: entra con Google per continuare.")
    return utente


UtenteFacoltativoDep = Annotated[UtenteCorrente | None, Depends(utente_facoltativo)]
UtenteDep = Annotated[UtenteCorrente, Depends(utente_corrente)]

SOLO_ADMIN = "Questa pagina è solo per l'amministratore."


async def utente_admin(u: UtenteDep) -> UtenteCorrente:
    """Per le rotte `/api/admin/*`: l'admin di piattaforma (email in `ADMIN_EMAILS`); 401 senza sessione, 403
    `solo_admin` a tutti gli altri."""
    if not u.admin:
        raise Vietato(SOLO_ADMIN, codice="solo_admin")
    return u


AdminDep = Annotated[UtenteCorrente, Depends(utente_admin)]


def limite_utente(operazione: str, massimo: int, finestra_s: int) -> DipendenzaFastApi:
    """Dipendenza per le API riservate: al massimo `massimo` richieste di `operazione` per UTENTE (da qualunque IP)
    ogni `finestra_s` secondi, poi 429. Senza sessione 401 `non_autenticato`, e la richiesta non si conta."""
    async def dipendenza(u: UtenteDep, s: ServiziDep) -> None:
        if not await s.limitatore.consenti(f"{operazione}:u:{u.id}", massimo, finestra_s):
            raise TroppeRichieste("Troppe richieste in pochi minuti: aspetta e riprova.")
    return Depends(dipendenza)
