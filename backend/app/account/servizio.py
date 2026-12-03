"""Accesso con Google, utente della sessione, uscita: la logica dietro le rotte /api/auth.

Copiato da rsTask, che l'aveva da Corda Rossa (`account/accesso.py`) e ridotto al solo Google: niente password,
2FA o registrazione a passi (il primo accesso crea l'account). A differenza di Corda Rossa, state, nonce e
verificatore PKCE non stanno in un cookie cifrato ma in Mongo (`token_monouso`, 10 minuti, monouso), legati al
browser da un cookie: così uno state si usa una volta sola, anche se qualcuno ricopia l'indirizzo di ritorno.

Ritorno ripetuto (correzione di rsTask del 22/10/2026): con il sito installato come app su Android, il ritorno da
Google
si apre in Chrome e riesce, poi Android passa lo stesso indirizzo all'app installata, che lo richiede di nuovo senza
più il cookie dello state, col cookie di sessione appena emesso (condiviso tra Chrome e l'app) oppure senza, se arriva
nello stesso secondo e il cookie non c'è ancora. Per questo un ritorno con l'identità verificata si ricorda per 2
minuti (solo l'impronta dello state, l'utente e la pagina chiesta), e un ritorno `accesso_non_valido` con lo state
ricordato torna a quella pagina senza errore e senza aprire sessioni, tranne se porta la sessione valida di un ALTRO
utente (un ritorno altrui aperto nel proprio browser resta rifiutato).

Email e nome si salvano cifrati (AES-GCM); l'utente si ritrova con l'indice cieco del `sub` Google, che non cambia
quando l'utente cambia email. Gli admin di piattaforma si riconoscono dall'indice dell'email, senza decifrarla.
"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from datetime import timedelta

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.account.google import ClienteGoogleOidc, ErroreGoogle, IdentitaGoogle, codice_oauth, coppia_pkce
from app.account.modelli import UtenteSessione
from app.account.repository import STATO_ATTIVO, RepositoryTokenMonouso, RepositoryUtenti
from app.orologio import Orologio, adesso
from app.registro.servizio import RegistroSicurezza
from app.sicurezza.cifratura import Cifratura
from app.sicurezza.sessioni import GestoreSessioni, Sessione

log = logging.getLogger(__name__)

DURATA_ACCESSO_GOOGLE = timedelta(minutes=10)  # tempo per scegliere l'account su Google e tornare
TIPO_ACCESSO_GOOGLE = "accesso_google"
# Ricordo di un ritorno da Google riuscito: la stessa richiesta ripetuta entro 2 minuti dall'app installata (Android)
# non è un errore
DURATA_RITORNO_RIUSCITO = timedelta(minutes=2)
TIPO_RITORNO_RIUSCITO = "ritorno_google_riuscito"
PAGINA_DOPO_ACCESSO = "/"
_LUNGHEZZA_MASSIMA_DOPO = 300

CONTESTO_EMAIL = "utenti.email"
CONTESTO_NOME = "utenti.nome"
CONTESTO_GOOGLE_SUB = "utenti.google_sub"
CONTESTO_VERIFICATORE = "token_monouso.verificatore"

# Codici dei rifiuti dell'accesso con Google: vanno in /accesso?errore=<codice> e la pagina mostra il messaggio
ACCESSO_NON_VALIDO = "accesso_non_valido"  # state mancante, scaduto, già usato o partito da un altro browser
ACCESSO_ANNULLATO = "accesso_annullato"  # l'utente ha annullato sulla pagina di Google (error=access_denied)
GOOGLE_NON_RIUSCITO = "google_non_riuscito"  # Google irraggiungibile o tornato con un altro errore, token non valido
EMAIL_NON_VERIFICATA = "email_non_verificata"
EMAIL_GIA_COLLEGATA = "email_gia_collegata"  # l'email è di un altro utente, entrato con un altro account Google
ACCOUNT_DISATTIVATO = "account_disattivato"
GOOGLE_NON_ATTIVO = "google_non_attivo"  # GOOGLE_CLIENT_ID o GOOGLE_CLIENT_SECRET mancanti
TROPPI_TENTATIVI = "troppi_tentativi"  # oltre il limite di avvii o ritorni per IP (lo controllano le rotte)

_ANNULLATO_SU_GOOGLE = "access_denied"  # l'`error` con cui Google torna quando l'utente annulla (RFC 6749, 4.1.2.1)


def normalizza_email(email: str) -> str:
    """Forma canonica per indici e confronti: senza spazi e in minuscolo."""
    return email.strip().lower()


def percorso_interno(dopo: str | None) -> str:
    """`dopo` se è una pagina di questo sito ("/qualcosa"), altrimenti la pagina predefinita: niente ritorni verso
    altri siti ("https://…", "//altro.sito", "/\\altro.sito") né spazi o caratteri di controllo, e niente API
    ("/api/…": non sono pagine, e "/api/auth/google/inizio" rimanderebbe a Google)."""
    if (not dopo or len(dopo) > _LUNGHEZZA_MASSIMA_DOPO or not dopo.startswith("/") or dopo.startswith("//")
            or dopo.startswith("/api/") or "\\" in dopo or not all("!" <= carattere <= "~" for carattere in dopo)):
        return PAGINA_DOPO_ACCESSO
    return dopo


class ErroreAccesso(Exception):
    """Accesso con Google rifiutato (all'inizio o al ritorno). `codice` va nell'indirizzo della pagina di accesso;
    `motivo` (facoltativo) spiega nei log cosa è successo, senza valori ricevuti; `dopo` è la pagina chiesta, se già
    nota."""

    def __init__(self, codice: str, motivo: str = "", *, dopo: str | None = None, utente_id: ObjectId | None = None):
        super().__init__(codice)
        self.codice = codice
        self.motivo = motivo
        self.dopo = dopo
        self.utente_id = utente_id


@dataclass(frozen=True)
class InizioGoogle:
    url: str  # la pagina di Google dove mandare il browser
    legame: str  # valore del cookie che lega lo state a questo browser


@dataclass(frozen=True)
class EsitoAccesso:
    # None: ritorno ripetuto entro 2 minuti da uno riuscito (nessuna sessione nuova, il cookie dello state non si tocca)
    token_sessione: str | None
    dopo: str  # percorso del sito dove tornare
    # Fase 2 (Task T4): chi è entrato e la sua email di Google (normalizzata, solo in memoria), per l'email
    # dell'account tra i recapiti; solo per un accesso riuscito: il ritorno ripetuto non ha identità né email
    utente_id: ObjectId | None = None
    email: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class UtenteCorrente:
    """Chi ha fatto l'accesso: il documento dell'utente, la sessione e se è admin di piattaforma."""
    doc: dict
    sessione: Sessione
    admin: bool

    @property
    def id(self) -> ObjectId:
        return self.doc["_id"]


class ServizioAccesso:
    def __init__(self, *, google: ClienteGoogleOidc | None, utenti: RepositoryUtenti, token: RepositoryTokenMonouso,
                 sessioni: GestoreSessioni, cifratura: Cifratura, registro: RegistroSicurezza, origine: str,
                 admin_emails: frozenset[str], orologio: Orologio = adesso):
        self._google = google  # None se Google non è configurato
        self._utenti = utenti
        self._token = token
        self._sessioni = sessioni
        self._cifratura = cifratura
        self._registro = registro
        self._redirect_uri = f"{origine}/api/auth/google/callback"
        self._admin_indici = frozenset(self._indice_email(e) for e in admin_emails)
        self._ora = orologio

    def _indice_email(self, email: str) -> str:
        return self._cifratura.indice(normalizza_email(email), contesto=CONTESTO_EMAIL)

    # ── accesso con Google ──────────────────────────────────────────────────

    async def google_inizio(self, dopo: str | None) -> InizioGoogle:
        """Prepara l'accesso: state, nonce e verificatore PKCE salvati per 10 minuti, legati a questo browser.
        ErroreAccesso (`google_non_attivo`) se Google non è configurato."""
        dopo = percorso_interno(dopo)
        if self._google is None:
            raise ErroreAccesso(GOOGLE_NON_ATTIVO, dopo=dopo)
        legame, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        verificatore, sfida = coppia_pkce()
        state = await self._token.crea(TIPO_ACCESSO_GOOGLE, legame=legame, durata=DURATA_ACCESSO_GOOGLE, dati={
            "nonce": nonce,
            "verificatore": self._cifratura.cifra(verificatore, contesto=CONTESTO_VERIFICATORE),
            "dopo": dopo,
        })
        url = self._google.url_autorizzazione(state=state, nonce=nonce, sfida_pkce=sfida,
                                              redirect_uri=self._redirect_uri)
        return InizioGoogle(url=url, legame=legame)

    async def google_ritorno(self, *, state: str, codice: str, errore: str, legame: str, ip: str,
                             token_precedente: str = "") -> EsitoAccesso:
        """Completa l'accesso al ritorno da Google e apre la sessione. ErroreAccesso se rifiutato (registrato).
        `token_precedente`: il cookie di sessione che il browser aveva già; a accesso riuscito quella sessione si
        chiude nel database DOPO aver aperto la nuova (a accesso rifiutato, o se Mongo si guasta prima, resta
        com'era: l'utente non si ritrova fuori). Il ritorno con l'identità verificata si ricorda per 2 minuti, prima
        di aprire la sessione; la sua ripetizione (`_ritorno_ripetuto`) dà un EsitoAccesso senza token: né sessione
        nuova, né registro, né errore."""
        try:
            utente_id, nuovo, dopo, email = await self._identifica(state=state, codice=codice, errore=errore,
                                                                   legame=legame)
        except ErroreAccesso as e:
            pagina = await self._ritorno_ripetuto(state, token_precedente) if e.codice == ACCESSO_NON_VALIDO else None
            if pagina is not None:
                return EsitoAccesso(token_sessione=None, dopo=pagina)
            log.warning("Accesso con Google rifiutato: %s%s", e.codice, f" ({e.motivo})" if e.motivo else "")
            await self._registro.scrivi("accesso_rifiutato", utente_id=e.utente_id, ip=ip, motivo=e.codice)
            raise
        # Il ricordo subito, a identità verificata e prima della sessione: un ritorno ripetuto che arriva mentre questo
        # finisce torna già alla pagina, e un ricordo senza sessione (se poi qualcosa si guasta) porta solo a `dopo`
        await self._token.ricorda(TIPO_RITORNO_RIUSCITO, state, durata=DURATA_RITORNO_RIUSCITO,
                                  dati={"utente_id": utente_id, "dopo": dopo})
        token, _ = await self._sessioni.crea(utente_id)
        if nuovo:
            await self._registro.scrivi("registrazione", utente_id=utente_id, ip=ip)
        await self._registro.scrivi("accesso", utente_id=utente_id, ip=ip)
        if token_precedente:
            await self._sessioni.chiudi(token_precedente)
        return EsitoAccesso(token_sessione=token, dopo=dopo, utente_id=utente_id, email=email)

    async def _ritorno_ripetuto(self, state: str, token_sessione: str) -> str | None:
        """La pagina chiesta se questo ritorno ripete uno riuscito negli ultimi 2 minuti (Android che passa il ritorno
        all'app installata), altrimenti None e il rifiuto resta quello di sempre.

        - Sessione VALIDA dello stesso utente: la pagina.
        - Nessuna sessione valida (nessun cookie, sessione chiusa o scaduta, account non più attivo): la pagina lo
          stesso. Il cookie appena emesso dal primo ritorno può non essere ancora arrivato all'app (giro 2); è solo un
          302 senza sessione verso un percorso del sito già passato da `percorso_interno`, e la pagina rilegge la
          sessione. Un account disattivato nel frattempo si ritrova da ospite, e un nuovo accesso gli dice
          `account_disattivato`.
        - Sessione valida di un ALTRO utente (un ritorno altrui aperto nel proprio browser): None."""
        if not state:
            return None
        ricordo = await self._token.ricordo(TIPO_RITORNO_RIUSCITO, state)
        if ricordo is None:
            return None
        utente = await self.utente_della_sessione(token_sessione) if token_sessione else None
        if utente is not None and utente.id != ricordo["utente_id"]:
            return None
        log.info("Ritorno da Google ripetuto entro 2 minuti da un accesso riuscito, %s: si torna alla pagina chiesta",
                 "senza una sessione valida" if utente is None else "con la sessione dello stesso utente")
        return ricordo["dopo"]

    async def _identifica(self, *, state: str, codice: str, errore: str,
                          legame: str) -> tuple[ObjectId, bool, str, str]:
        """(utente, creato adesso, pagina dove tornare, email normalizzata) dopo i controlli del ritorno da Google."""
        if self._google is None:
            raise ErroreAccesso(GOOGLE_NON_ATTIVO, "GOOGLE_CLIENT_ID o GOOGLE_CLIENT_SECRET mancanti")
        # Prima lo state (monouso, del browser giusto, non scaduto): senza, il codice non si scambia nemmeno
        dati = await self._token.consuma(TIPO_ACCESSO_GOOGLE, state, legame=legame) if state and legame else None
        if dati is None:
            raise ErroreAccesso(ACCESSO_NON_VALIDO, "state mancante, scaduto, già usato o di un altro browser")
        dopo = dati["dopo"]
        if errore:
            # Solo access_denied è «l'utente ha annullato»: ogni altro errore OAuth (server_error, invalid_scope…) è un
            # accesso non riuscito. Nel log il codice va solo se ne ha la forma (è un valore arrivato nell'indirizzo)
            if errore == _ANNULLATO_SU_GOOGLE:
                raise ErroreAccesso(ACCESSO_ANNULLATO, "annullato sulla pagina di Google", dopo=dopo)
            codice_google = codice_oauth(errore)
            raise ErroreAccesso(GOOGLE_NON_RIUSCITO, f"Google è tornato con l'errore {codice_google}" if codice_google
                                else "Google è tornato con un errore non riconoscibile", dopo=dopo)
        if not codice:
            raise ErroreAccesso(GOOGLE_NON_RIUSCITO, "codice di autorizzazione assente", dopo=dopo)
        verificatore = self._cifratura.decifra(dati["verificatore"], contesto=CONTESTO_VERIFICATORE)
        try:
            identita = await self._google.identita(codice=codice, verificatore=verificatore,
                                                   redirect_uri=self._redirect_uri, nonce=dati["nonce"])
        except ErroreGoogle as e:
            raise ErroreAccesso(GOOGLE_NON_RIUSCITO, str(e), dopo=dopo) from e
        if not identita.email_verificata:
            raise ErroreAccesso(EMAIL_NON_VERIFICATA, dopo=dopo)
        utente_id, nuovo = await self._salva_utente(identita, dopo)
        return utente_id, nuovo, dopo, normalizza_email(identita.email)

    async def _salva_utente(self, identita: IdentitaGoogle, dopo: str) -> tuple[ObjectId, bool]:
        """Crea l'utente al primo accesso, altrimenti aggiorna email, nome e ultimo accesso."""
        sub_indice = self._cifratura.indice(identita.sub, contesto=CONTESTO_GOOGLE_SUB)
        esistente = await self._utenti.per_google_sub(sub_indice)
        if esistente is not None and esistente["stato"] != STATO_ATTIVO:
            raise ErroreAccesso(ACCOUNT_DISATTIVATO, dopo=dopo, utente_id=esistente["_id"])
        email = normalizza_email(identita.email)
        ora = self._ora()
        campi = {
            "email": self._cifratura.cifra(email, contesto=CONTESTO_EMAIL),
            "email_indice": self._indice_email(email),
            "nome": self._cifratura.cifra(identita.nome or email.partition("@")[0], contesto=CONTESTO_NOME),
            "ultimo_accesso_il": ora,
        }
        try:
            return await self._utenti.salva_accesso_google(sub_indice, campi, ora)
        except DuplicateKeyError as e:
            raise ErroreAccesso(EMAIL_GIA_COLLEGATA, "email già di un altro utente", dopo=dopo,
                                utente_id=esistente["_id"] if esistente else None) from e

    # ── sessione corrente e uscita ──────────────────────────────────────────

    async def utente_della_sessione(self, token: str) -> UtenteCorrente | None:
        """Chi ha fatto l'accesso con questo token di sessione, oppure None. La sessione di un account eliminato
        o non più attivo viene chiusa."""
        sessione = await self._sessioni.valida(token) if token else None
        if sessione is None:
            return None
        doc = await self._utenti.per_id(sessione.utente_id)
        if doc is None or doc["stato"] != STATO_ATTIVO:
            await self._sessioni.chiudi(token)
            return None
        return UtenteCorrente(doc=doc, sessione=sessione, admin=doc["email_indice"] in self._admin_indici)

    def profilo(self, utente: UtenteCorrente) -> UtenteSessione:
        return self._profilo(utente.doc, admin=utente.admin)

    async def profilo_per_id(self, utente_id: ObjectId) -> UtenteSessione | None:
        """Il profilo di un utente attivo dal suo id (il server MCP conosce solo l'id del token), oppure None."""
        doc = await self._utenti.per_id(utente_id)
        if doc is None or doc["stato"] != STATO_ATTIVO:
            return None
        return self._profilo(doc, admin=doc["email_indice"] in self._admin_indici)

    def _profilo(self, doc: dict, *, admin: bool) -> UtenteSessione:
        return UtenteSessione(
            id=str(doc["_id"]),
            nome=self._cifratura.decifra(doc["nome"], contesto=CONTESTO_NOME),
            email=self._cifratura.decifra(doc["email"], contesto=CONTESTO_EMAIL),
            admin=admin,
        )

    async def esci(self, token: str, *, ip: str) -> None:
        """Chiude la sessione del token, se è ancora aperta (uscire due volte non è un errore)."""
        sessione = await self._sessioni.valida(token) if token else None
        if sessione is None:
            return
        await self._sessioni.chiudi(token)
        await self._registro.scrivi("uscita", utente_id=sessione.utente_id, ip=ip)
