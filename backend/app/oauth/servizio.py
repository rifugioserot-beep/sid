"""Server OAuth 2.1 di sid per Claude: registrazione dinamica del client (RFC 7591), autorizzazione con PKCE S256 e
consenso dell'utente, scambio del codice, rinnovo a rotazione, verifica dei token per il server MCP.

Scelte (piano di sid, F1 T3):
- Solo DCR, niente CIMD: col CIMD il server scaricherebbe documenti da indirizzi scelti da chi chiama (rischio SSRF);
  Claude usa la registrazione dinamica quando il server non dichiara il CIMD.
- Indirizzi di ritorno ammessi: solo quelli di Claude (claude.ai, claude.com) e di Claude Code sul computer
  dell'utente (http su localhost o 127.0.0.1, RFC 8252). Nessun sito estraneo può farsi dare un consenso.
- Client pubblici (`token_endpoint_auth_method: none`): li difendono PKCE, il codice monouso legato a client e
  indirizzo di ritorno, e la rotazione dei token di rinnovo (il riuso di uno già usato revoca tutta la catena).
- Token opachi e casuali, legati alla risorsa `ORIGINE/mcp` (RFC 8707).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bson import ObjectId
from bson.errors import InvalidId

from app.oauth.repository import ACCESSO, RINNOVO, RepositoryOAuth
from app.orologio import Orologio, adesso

SCOPE = "sid"
DURATA_RICHIESTA = timedelta(minutes=10)  # dal GET /oauth/authorize alla decisione sul consenso
DURATA_CODICE = timedelta(minutes=5)
DURATA_ACCESSO = timedelta(hours=1)
DURATA_RINNOVO = timedelta(days=60)
SEGNA_USO_OGNI = timedelta(minutes=10)
URI_DI_CLAUDE = frozenset({"https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"})
_MASSIMO_URI = 10
_LUNGHEZZA_MASSIMA = 2000  # di `state` e degli altri testi liberi
_SFIDA = re.compile(r"[A-Za-z0-9._~-]{43,128}")  # RFC 7636: verificatore e sfida S256
_GRANT = frozenset({"authorization_code", "refresh_token"})


def uri_di_ritorno_ammesso(uri: str) -> bool:
    """Gli indirizzi di Claude, o http su localhost / 127.0.0.1 (Claude Code sul computer, porta qualsiasi)."""
    if uri in URI_DI_CLAUDE:
        return True
    try:
        parti = urlsplit(uri)
        _ = parti.port  # una porta non numerica solleva ValueError
    except ValueError:
        return False
    return (parti.scheme == "http" and parti.hostname in {"localhost", "127.0.0.1"} and not parti.username
            and not parti.password and not parti.fragment and len(uri) <= 300)


def s256(verificatore: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verificatore.encode()).digest()).rstrip(b"=").decode()


def _con_parametri(uri: str, parametri: Mapping[str, str]) -> str:
    """`uri` con i `parametri` aggiunti alla query (quelli vuoti si saltano), senza perdere quelli che aveva già."""
    parti = urlsplit(uri)
    query = parse_qsl(parti.query, keep_blank_values=True) + [(k, v) for k, v in parametri.items() if v]
    return urlunsplit((parti.scheme, parti.netloc, parti.path, urlencode(query), ""))


class ErroreOAuth(Exception):
    """Errore OAuth (RFC 6749, 5.2; RFC 7591, 3.2.2) col codice standard e una descrizione in italiano."""

    def __init__(self, errore: str, descrizione: str, *, stato: int = 400):
        super().__init__(errore)
        self.errore = errore
        self.descrizione = descrizione
        self.stato = stato

    def corpo(self) -> dict[str, str]:
        return {"error": self.errore, "error_description": self.descrizione}


class RichiestaDaNonRimandare(Exception):
    """Richiesta di autorizzazione con client sconosciuto o indirizzo di ritorno non suo: non si rimanda nulla a
    quell'indirizzo, la pagina d'errore lo spiega all'utente (RFC 6749, 4.1.2.1)."""


class RimandoConErrore(Exception):
    """Errore da rimandare al client sul suo indirizzo di ritorno, con `error` e `state` (RFC 6749, 4.1.2.1)."""

    def __init__(self, url: str):
        super().__init__("rimando con errore")
        self.url = url


@dataclass(frozen=True)
class Consenso:
    """Quello che la pagina di consenso mostra e il segreto del suo modulo."""
    token: str
    segreto: str
    nome_client: str
    host_ritorno: str
    origine_ritorno: str


@dataclass(frozen=True)
class AccessoClaude:
    """Un token di accesso valido: di chi è e di quale collegamento (catena)."""
    utente_id: ObjectId
    client_id: str
    catena: ObjectId
    scade_il: datetime
    scope: str
    risorsa: str


def _lista_di_testi(valore: object) -> list[str] | None:
    """Il valore se è un elenco di testi (come vuole la RFC 7591 per grant_types e response_types), altrimenti None."""
    return valore if isinstance(valore, list) and all(isinstance(v, str) for v in valore) else None


class ServizioOAuth:
    def __init__(self, repo: RepositoryOAuth, *, emittente: str, risorsa: str, orologio: Orologio = adesso):
        self._repo = repo
        self._emittente = emittente.rstrip("/")
        self._risorsa = risorsa
        self._ora = orologio

    @property
    def risorsa(self) -> str:
        return self._risorsa

    def metadati(self, *, emittente: str | None = None) -> dict:
        """I metadati del server di autorizzazione (RFC 8414). `emittente`: la forma esatta che il server MCP dichiara
        nei metadati della risorsa (deve coincidere carattere per carattere)."""
        e = self._emittente
        return {
            "issuer": emittente or e,
            "authorization_endpoint": f"{e}/oauth/authorize",
            "token_endpoint": f"{e}/oauth/token",
            "registration_endpoint": f"{e}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": sorted(_GRANT),
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": [SCOPE],
        }

    # ── registrazione dinamica (RFC 7591) ──

    async def registra_client(self, dati: object) -> dict:
        if not isinstance(dati, dict):
            raise ErroreOAuth("invalid_client_metadata", "Il corpo della registrazione deve essere un oggetto JSON.")
        uri = dati.get("redirect_uris")
        if (not isinstance(uri, list) or not uri or len(uri) > _MASSIMO_URI
                or not all(isinstance(u, str) for u in uri)):
            raise ErroreOAuth("invalid_redirect_uri", "Serve almeno un indirizzo di ritorno (redirect_uris).")
        if not all(uri_di_ritorno_ammesso(u) for u in uri):
            raise ErroreOAuth("invalid_redirect_uri", "sid accetta solo gli indirizzi di ritorno di Claude (claude.ai, "
                                                      "claude.com) e di Claude Code sul computer (localhost).")
        if dati.get("token_endpoint_auth_method", "none") != "none":
            raise ErroreOAuth("invalid_client_metadata", "sid registra solo client pubblici "
                                                         "(token_endpoint_auth_method: none).")
        grant = _lista_di_testi(dati.get("grant_types") or ["authorization_code"])
        if grant is None or not set(grant) <= _GRANT:
            raise ErroreOAuth("invalid_client_metadata", "Tipi di concessione ammessi: authorization_code e "
                                                         "refresh_token.")
        risposte = _lista_di_testi(dati.get("response_types") or ["code"])
        if risposte is None or not set(risposte) <= {"code"}:
            raise ErroreOAuth("invalid_client_metadata", "Tipo di risposta ammesso: code.")
        nome = str(dati.get("client_name") or "Programma senza nome").strip()[:100] or "Programma senza nome"
        client_id = "sid-" + secrets.token_urlsafe(24)
        ora = self._ora()
        await self._repo.salva_client({"client_id": client_id, "nome": nome, "redirect_uris": uri, "creato_il": ora})
        return {"client_id": client_id, "client_id_issued_at": int(ora.timestamp()), "client_name": nome,
                "redirect_uris": uri, "token_endpoint_auth_method": "none", "grant_types": sorted(_GRANT),
                "response_types": ["code"]}

    # ── autorizzazione e consenso ──

    async def nuova_richiesta(self, p: Mapping[str, str]) -> str:
        """Controlla la richiesta di `GET /oauth/authorize` e la salva per 10 minuti: il token della richiesta, che va
        alla pagina di consenso. `RichiestaDaNonRimandare` o `RimandoConErrore` se non va."""
        client_id, redirect_uri = p.get("client_id", ""), p.get("redirect_uri", "")
        client = await self._repo.client(client_id) if 0 < len(client_id) <= 200 else None
        if client is None:
            raise RichiestaDaNonRimandare("Il programma che chiede di collegarsi non è registrato su sid.")
        if redirect_uri not in client["redirect_uris"]:
            raise RichiestaDaNonRimandare("L'indirizzo di ritorno non è uno di quelli registrati dal programma.")
        state = p.get("state", "")

        def rimando(errore: str, descrizione: str) -> RimandoConErrore:
            return RimandoConErrore(_con_parametri(redirect_uri, {"error": errore, "error_description": descrizione,
                                                                  "state": state[:_LUNGHEZZA_MASSIMA]}))

        if p.get("response_type") != "code":
            raise rimando("unsupported_response_type", "sid supporta solo response_type=code.")
        if p.get("code_challenge_method") != "S256" or not _SFIDA.fullmatch(p.get("code_challenge", "")):
            raise rimando("invalid_request", "Serve PKCE con code_challenge_method=S256.")
        if p.get("resource") and p["resource"] != self._risorsa:
            raise rimando("invalid_target", f"L'autorizzazione vale solo per {self._risorsa}.")
        if p.get("scope") and SCOPE not in p["scope"].split():
            raise rimando("invalid_scope", f"L'unico ambito di sid è «{SCOPE}».")
        if len(state) > _LUNGHEZZA_MASSIMA:
            raise rimando("invalid_request", "Il parametro state è troppo lungo.")
        token = secrets.token_urlsafe(32)
        ora = self._ora()
        await self._repo.salva_richiesta(token, {
            "client_id": client_id, "nome_client": client["nome"], "redirect_uri": redirect_uri,
            "sfida": p["code_challenge"], "state": state, "utente_id": None, "segreto": None,
        }, ora=ora, scade_il=ora + DURATA_RICHIESTA)
        return token

    async def apri_consenso(self, token: str, utente_id: ObjectId) -> Consenso | None:
        """Lega la richiesta a chi ha fatto l'accesso e prepara la pagina di consenso (con un segreto nuovo per il
        modulo: ricaricare la pagina invalida il modulo vecchio). None se la richiesta non vale più."""
        segreto = secrets.token_urlsafe(32)
        doc = await self._repo.lega_richiesta(token, utente_id, segreto, ora=self._ora()) if token else None
        if doc is None:
            return None
        parti = urlsplit(doc["redirect_uri"])
        return Consenso(token=token, segreto=segreto, nome_client=doc["nome_client"],
                        host_ritorno=parti.hostname or "", origine_ritorno=f"{parti.scheme}://{parti.netloc}")

    async def decidi(self, token: str, segreto: str, utente_id: ObjectId, *, consenti: bool) -> str | None:
        """La decisione sul consenso: l'indirizzo di ritorno con `code` (o con `error=access_denied`) e `state`.
        None se la richiesta non vale più (scaduta, già decisa, di un altro utente, segreto sbagliato)."""
        if not token or not segreto:
            return None
        ora = self._ora()
        doc = await self._repo.consuma_richiesta(token, utente_id, segreto, ora=ora)
        if doc is None:
            return None
        if not consenti:
            return _con_parametri(doc["redirect_uri"], {
                "error": "access_denied", "error_description": "L'utente non ha dato il consenso.",
                "state": doc["state"]})
        codice = secrets.token_urlsafe(32)
        await self._repo.salva_codice(codice, {
            "client_id": doc["client_id"], "nome_client": doc["nome_client"], "redirect_uri": doc["redirect_uri"],
            "sfida": doc["sfida"], "utente_id": utente_id,
        }, ora=ora, scade_il=ora + DURATA_CODICE)
        return _con_parametri(doc["redirect_uri"], {"code": codice, "state": doc["state"]})

    # ── endpoint token ──

    async def token(self, f: Mapping[str, str]) -> dict:
        tipo = f.get("grant_type")
        if tipo == "authorization_code":
            return await self._scambia_codice(f)
        if tipo == "refresh_token":
            return await self._rinnova(f)
        raise ErroreOAuth("unsupported_grant_type", "Tipo di richiesta non supportato.")

    def _controlla_risorsa(self, f: Mapping[str, str]) -> None:
        if f.get("resource") and f["resource"] != self._risorsa:
            raise ErroreOAuth("invalid_target", f"I token di sid valgono solo per {self._risorsa}.")

    async def _scambia_codice(self, f: Mapping[str, str]) -> dict:
        codice, verificatore = f.get("code", ""), f.get("code_verifier", "")
        if not codice or not verificatore:
            raise ErroreOAuth("invalid_request", "Mancano il codice o il verificatore PKCE.")
        ora = self._ora()
        doc = await self._repo.consuma_codice(codice, ora=ora)
        if doc is None:
            raise ErroreOAuth("invalid_grant", "Codice non valido, scaduto o già usato.")
        if f.get("client_id") != doc["client_id"] or f.get("redirect_uri") != doc["redirect_uri"]:
            raise ErroreOAuth("invalid_grant", "Il codice è stato dato a un altro programma o indirizzo di ritorno.")
        if not _SFIDA.fullmatch(verificatore) or not hmac.compare_digest(s256(verificatore), doc["sfida"]):
            raise ErroreOAuth("invalid_grant", "Il verificatore PKCE non corrisponde.")
        self._controlla_risorsa(f)
        catena = ObjectId()
        await self._repo.nuovo_collegamento({
            "_id": catena, "utente_id": doc["utente_id"], "client_id": doc["client_id"],
            "nome_client": doc["nome_client"], "creato_il": ora, "ultimo_uso_il": None})
        return await self._emetti(catena, doc["utente_id"], doc["client_id"], ora)

    async def _rinnova(self, f: Mapping[str, str]) -> dict:
        token = f.get("refresh_token", "")
        if not token:
            raise ErroreOAuth("invalid_request", "Manca il token di rinnovo.")
        ora = self._ora()
        doc = await self._repo.usa_rinnovo(token, ora=ora)
        if doc is None:
            usato = await self._repo.rinnovo_gia_usato(token)
            if usato is not None:
                # Un token di rinnovo già usato che torna: qualcuno l'ha copiato. Via tutta la catena (OAuth 2.1, 4.3.1)
                await self._repo.revoca_catena(usato["catena"])
            raise ErroreOAuth("invalid_grant", "Token di rinnovo non valido, scaduto o già usato: ricollega sid "
                                               "da Claude.")
        if f.get("client_id") and f["client_id"] != doc["client_id"]:
            raise ErroreOAuth("invalid_grant", "Il token di rinnovo è di un altro programma.")
        self._controlla_risorsa(f)
        return await self._emetti(doc["catena"], doc["utente_id"], doc["client_id"], ora)

    async def _emetti(self, catena: ObjectId, utente_id: ObjectId, client_id: str, ora: datetime) -> dict:
        accesso, rinnovo = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        comune = {"catena": catena, "utente_id": utente_id, "client_id": client_id, "scope": SCOPE,
                  "risorsa": self._risorsa, "creato_il": ora}
        await self._repo.salva_token(accesso, {**comune, "tipo": ACCESSO, "scade_il": ora + DURATA_ACCESSO})
        await self._repo.salva_token(rinnovo, {**comune, "tipo": RINNOVO, "scade_il": ora + DURATA_RINNOVO,
                                               "usato_il": None})
        return {"access_token": accesso, "token_type": "Bearer", "expires_in": int(DURATA_ACCESSO.total_seconds()),
                "refresh_token": rinnovo, "scope": SCOPE}

    # ── verifica (server MCP) e collegamenti (gestionale) ──

    async def verifica_accesso(self, token: str) -> AccessoClaude | None:
        if not token or len(token) > 200:
            return None
        ora = self._ora()
        doc = await self._repo.token_valido(token, ACCESSO, ora=ora)
        if doc is None:
            return None
        await self._repo.segna_uso(doc["catena"], ora=ora, ogni=SEGNA_USO_OGNI)
        return AccessoClaude(utente_id=doc["utente_id"], client_id=doc["client_id"], catena=doc["catena"],
                             scade_il=doc["scade_il"], scope=doc["scope"], risorsa=doc["risorsa"])

    async def collegamenti(self, utente_id: ObjectId) -> list[dict]:
        return [{"id": str(d["_id"]), "nome_client": d["nome_client"], "creato_il": d["creato_il"],
                 "ultimo_uso_il": d.get("ultimo_uso_il")} for d in await self._repo.collegamenti_di(utente_id)]

    async def revoca(self, utente_id: ObjectId, collegamento_id: str) -> bool:
        try:
            catena = ObjectId(collegamento_id)
        except (InvalidId, TypeError):
            return False
        return await self._repo.revoca_catena(catena, utente_id=utente_id)
