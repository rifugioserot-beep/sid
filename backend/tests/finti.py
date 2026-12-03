"""Sostituti dei servizi esterni nei test di sid (copiati da rsTask e ridotti): l'orologio, Google e lo `Smistatore`
dei trasporti HTTP finti."""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

if TYPE_CHECKING:
    from tests.drive_finto import DriveFinto


class OrologioFinto:
    """Orologio fermo: segna sempre la stessa ora finché il test non lo sposta con `avanza`.

    Si passa a `crea_app(..., orologio=...)`: sessioni e limiti leggono l'ora da qui.
    """

    def __init__(self, inizio: datetime):
        self.ora = inizio

    def __call__(self) -> datetime:
        return self.ora

    def avanza(self, **durata: float) -> None:
        """Sposta l'ora in avanti, con gli argomenti di timedelta: `avanza(days=30)`, `avanza(seconds=1)`."""
        self.ora += timedelta(**durata)

    def imposta(self, istante: datetime) -> None:
        """Porta l'ora a `istante` (fase 2: vicino a un promemoria lontano mesi dall'ora iniziale dei test). Una
        sessione aperta prima di un salto lungo può essere scaduta: si rientra con Google."""
        self.ora = istante


# ── Google ─────────────────────────────────────────────────────────────────────

# Gli indirizzi veri di Google (documento di discovery), scritti qui a mano: un indirizzo sbagliato nel client del
# backend finisce in «Chiamata inattesa» invece di passare inosservato
AUTORIZZAZIONE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
CHIAVI = "https://www.googleapis.com/oauth2/v3/certs"
# Il solo URI di reindirizzamento registrato dall'owner nel progetto Google Cloud
URI_REGISTRATI = frozenset({"https://sid.restservice.it/api/auth/google/callback"})
AMBITO_DRIVE = "https://www.googleapis.com/auth/drive.file"
KID_ATTIVO = "c8ab71530972bba20b49f78a09c9852c43ff9118"  # la chiave con cui Google firma oggi
KID_SECONDO = "fb9f9371d5755f3e383a40ab3a172cd8baca517f"  # l'altra chiave pubblicata (rotazione)


@dataclass(frozen=True)
class AccountGoogle:
    """Un account Google di prova: i dati che Google mette nell'ID token."""
    sub: str
    email: str
    nome: str = "Mario Rossi"
    email_verificata: bool = True


# Gli account dei test della fase 1 (la famiglia Rossi, un'amica e un estraneo), con `sub` di 21 cifre come quelli di
# Google. `test_account.py` ha i suoi.
MARIO = AccountGoogle(sub="113482910564738291046", email="mario.rossi@gmail.com", nome="Mario Rossi")
ANNA = AccountGoogle(sub="108273645192837465019", email="anna.rossi@gmail.com", nome="Anna Rossi")
NONNO = AccountGoogle(sub="102938475610293847561", email="giuseppe.rossi@gmail.com", nome="Giuseppe Rossi")
GIULIA = AccountGoogle(sub="115647382910564738290", email="giulia.bianchi@gmail.com", nome="Giulia Bianchi")
ESTRANEO = AccountGoogle(sub="109876543210987654321", email="paolo.neri@esempio.it", nome="Paolo Neri")


def b64url(dati: bytes) -> str:
    """Base64url senza «=» finali, come nei JWT e nelle chiavi JWK."""
    return base64.urlsafe_b64encode(dati).rstrip(b"=").decode()


def sfida_s256(verificatore: str) -> str:
    """La sfida PKCE S256 come la calcola Google (RFC 7636, 4.2): indipendente dal codice del backend."""
    return b64url(hashlib.sha256(verificatore.encode()).digest())


@functools.cache
def _chiavi_private() -> dict[str, rsa.RSAPrivateKey]:
    """Due chiavi RSA da 2048 bit come quelle che Google pubblica: generate una volta per tutta la sessione."""
    return {kid: rsa.generate_private_key(public_exponent=65537, key_size=2048) for kid in (KID_ATTIVO, KID_SECONDO)}


def _intero_in_byte(n: int) -> bytes:
    return n.to_bytes((n.bit_length() + 7) // 8, "big")


def _jwk(kid: str, chiave: rsa.RSAPrivateKey) -> dict:
    numeri = chiave.public_key().public_numbers()
    return {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid, "n": b64url(_intero_in_byte(numeri.n)),
            "e": b64url(_intero_in_byte(numeri.e))}


class GoogleFinto:
    """Google finto per i test: pagina di autorizzazione, endpoint token e chiavi pubbliche (JWKS).

    Il backend usa il suo client vero attraverso `trasporto()` (un `httpx.MockTransport`): nessuna chiamata va in
    rete. Il test fa la parte dell'utente sulla pagina di Google con `autorizza(url, account)` (o `rifiuta(url)`),
    che controlla la richiesta come Google e restituisce l'indirizzo di ritorno su cui Google manda il browser.
    L'endpoint token controlla, come Google, codice monouso, client, redirect_uri e PKCE, e risponde con un ID token
    firmato RS256 con una delle due chiavi pubblicate nel JWKS.

    Per i test dei rifiuti: `altera_contenuto` / `altera_intestazione` cambiano i claim o l'intestazione del
    prossimo ID token, `chiave_firma` lo firma con l'altra chiave, `altera_id_token` manomette il token già
    firmato, `risposte_forzate` ("token" o "chiavi") sostituisce la risposta con un'altra o con un errore di rete.
    """

    CLIENT_ID = "100000000001-provasid.apps.googleusercontent.com"  # numero inventato, non quello del progetto vero
    CLIENT_SECRET = "GOCSPX-segreto-di-prova"
    # Gli URI di reindirizzamento registrati: una sottoclasse ne aggiunge altri (l'e2e, che gira su localhost)
    uri_registrati: frozenset[str] = URI_REGISTRATI

    def __init__(self, orologio: Callable[[], datetime], *, drive: DriveFinto | None = None):
        self._ora = orologio
        self.drive = drive
        self._autorizzazioni: dict[str, dict] = {}
        self.richieste: list[httpx.Request] = []
        self.emessi: list[str] = []  # codici, access token e ID token prodotti: non devono mai finire nei log
        self.altera_contenuto: Callable[[dict], object] | None = None
        self.altera_intestazione: Callable[[dict], object] | None = None
        self.chiave_firma: str | None = None
        self.altera_id_token: Callable[[str], str] | None = None
        self.risposte_forzate: dict[str, httpx.Response | Exception] = {}

    def trasporto(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._smista)

    async def _smista(self, richiesta: httpx.Request) -> httpx.Response:
        if self.drive is not None and self.drive.gestisce(richiesta):
            return await self.drive.gestisci(richiesta)
        return self._gestisci(richiesta)

    def per_host(self) -> dict[str, httpx.AsyncBaseTransport]:
        """Il trasporto per gli host dei server di Google chiamati dal backend (per lo `Smistatore`)."""
        trasporto = self.trasporto()
        return {urlsplit(u).hostname: trasporto for u in (TOKEN, CHIAVI)}

    @property
    def scambi(self) -> int:
        """Quante volte il backend ha chiesto all'endpoint token di scambiare un codice."""
        return sum(1 for r in self.richieste if r.method == "POST" and str(r.url) == TOKEN)

    # ── la pagina di Google, nel browser ──

    def autorizza(self, url: str, account: AccountGoogle, *, concedi_drive: bool = True) -> str:
        """L'utente sceglie `account` sulla pagina di Google: l'indirizzo di ritorno con `code` e `state`.

        Rilascio 3B (D3B-T2): se la richiesta chiede l'ambito di Drive (`drive.file`), come Google la pagina mostra la
        casella del permesso ai file: `concedi_drive=False` è la spunta tolta (gli ambiti concessi non hanno Drive).
        Con `access_type=offline` lo scambio del codice dà anche un refresh token, emesso dal `DriveFinto` (account =
        il `sub` dell'account Google)."""
        p = self._richiesta_di_autorizzazione(url)
        codice = "4/0Ab32j9" + secrets.token_urlsafe(32)
        self.emessi.append(codice)
        chiede_drive = AMBITO_DRIVE in p.get("scope", "").split()
        self._autorizzazioni[codice] = {"account": account, "nonce": p.get("nonce"), "sfida": p["code_challenge"],
                                        "redirect_uri": p["redirect_uri"], "drive": chiede_drive and concedi_drive,
                                        "offline": chiede_drive and p.get("access_type") == "offline"}
        ambiti = ("email profile openid https://www.googleapis.com/auth/userinfo.email "
                  "https://www.googleapis.com/auth/userinfo.profile")
        if chiede_drive:
            ambiti = "email openid https://www.googleapis.com/auth/userinfo.email" + (
                f" {AMBITO_DRIVE}" if concedi_drive else "")
        return p["redirect_uri"] + "?" + urlencode({
            "state": p["state"], "code": codice, "scope": ambiti, "authuser": "0", "prompt": "consent"})

    def rifiuta(self, url: str, errore: str = "access_denied") -> str:
        """Si torna da Google con `error` (e lo `state`): `access_denied` se l'utente annulla, altri codici OAuth
        (`server_error`, `invalid_scope`…) se Google non riesce o rifiuta la richiesta."""
        p = self._richiesta_di_autorizzazione(url)
        return p["redirect_uri"] + "?" + urlencode({"error": errore, "state": p["state"]})

    def _richiesta_di_autorizzazione(self, url: str) -> dict[str, str]:
        parti = urlsplit(url)
        assert f"{parti.scheme}://{parti.netloc}{parti.path}" == AUTORIZZAZIONE, url
        p = dict(parse_qsl(parti.query))
        # Quello che Google verifica prima di mostrare la scelta dell'account (altrimenti una pagina d'errore)
        assert p["client_id"] == self.CLIENT_ID
        assert p["redirect_uri"] in self.uri_registrati, "errore 400 di Google: redirect_uri_mismatch"
        assert p["response_type"] == "code"
        assert p["code_challenge_method"] == "S256"
        assert p["code_challenge"]
        assert p["state"]
        return p

    # ── i server di Google, chiamati dal backend ──

    def _gestisci(self, richiesta: httpx.Request) -> httpx.Response:
        self.richieste.append(richiesta)
        url = f"{richiesta.url.scheme}://{richiesta.url.host}{richiesta.url.path}"
        if (richiesta.method, url) == ("POST", TOKEN):
            nome = "token"
        elif (richiesta.method, url) == ("GET", CHIAVI):
            nome = "chiavi"
        else:
            raise AssertionError(f"Chiamata inattesa a Google: {richiesta.method} {url}")
        forzata = self.risposte_forzate.get(nome)
        if isinstance(forzata, Exception):
            raise forzata
        if forzata is not None:
            return forzata
        return self._token(richiesta) if nome == "token" else self._jwks()

    @staticmethod
    def _jwks() -> httpx.Response:
        chiavi = [_jwk(kid, chiave) for kid, chiave in _chiavi_private().items()]
        return httpx.Response(200, json={"keys": chiavi},
                              headers={"Cache-Control": "public, max-age=21156, must-revalidate, no-transform"})

    def _token(self, richiesta: httpx.Request) -> httpx.Response:
        assert richiesta.headers["content-type"] == "application/x-www-form-urlencoded"
        dati = dict(parse_qsl(richiesta.content.decode()))
        if dati.get("client_id") != self.CLIENT_ID or dati.get("client_secret") != self.CLIENT_SECRET:
            return httpx.Response(401, json={"error": "invalid_client", "error_description": "Unauthorized"})
        autorizzazione = self._autorizzazioni.pop(dati.get("code", ""), None)  # il codice vale una volta sola
        if dati.get("grant_type") != "authorization_code" or autorizzazione is None:
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad Request"})
        if dati.get("redirect_uri") != autorizzazione["redirect_uri"]:
            return httpx.Response(400, json={"error": "redirect_uri_mismatch", "error_description": "Bad Request"})
        if sfida_s256(dati.get("code_verifier", "")) != autorizzazione["sfida"]:
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Invalid code verifier."})
        access_token = "ya29.a0Ad52N3" + secrets.token_urlsafe(32)
        id_token = self._id_token(autorizzazione["account"], autorizzazione["nonce"])
        self.emessi += [access_token, id_token]
        if autorizzazione["offline"]:   # consenso di Drive (D3B-T2): refresh token e ambiti concessi
            assert self.drive is not None, "consenso di Drive senza DriveFinto"
            ambiti = "openid https://www.googleapis.com/auth/userinfo.email" + (
                f" {AMBITO_DRIVE}" if autorizzazione["drive"] else "")
            return httpx.Response(200, json={
                "access_token": access_token, "expires_in": 3599, "token_type": "Bearer", "id_token": id_token,
                "refresh_token": self.drive.emetti_refresh(autorizzazione["account"].sub), "scope": ambiti})
        return httpx.Response(200, json={
            "access_token": access_token, "expires_in": 3599, "token_type": "Bearer", "id_token": id_token,
            "scope": "openid https://www.googleapis.com/auth/userinfo.email "
                     "https://www.googleapis.com/auth/userinfo.profile"})

    def _id_token(self, account: AccountGoogle, nonce: str | None) -> str:
        ora = int(self._ora().timestamp())
        nome, _, cognome = account.nome.partition(" ")
        contenuto = {
            "iss": "https://accounts.google.com", "azp": self.CLIENT_ID, "aud": self.CLIENT_ID, "sub": account.sub,
            "email": account.email, "email_verified": account.email_verificata, "at_hash": "Vh8gTqHeqAaJvYAm5vZ0FQ",
            "name": account.nome, "picture": "https://lh3.googleusercontent.com/a/ACg8ocJ-finta=s96-c",
            "given_name": nome, "family_name": cognome, "iat": ora, "exp": ora + 3600,
        }
        if nonce is not None:  # Google lo rimanda solo se era nella richiesta di autorizzazione
            contenuto["nonce"] = nonce
        intestazione = {"alg": "RS256", "kid": KID_ATTIVO, "typ": "JWT"}
        if self.altera_contenuto:
            self.altera_contenuto(contenuto)
        if self.altera_intestazione:
            self.altera_intestazione(intestazione)
        token = self.firma(intestazione, contenuto, chiave=self.chiave_firma or KID_ATTIVO)
        return self.altera_id_token(token) if self.altera_id_token else token

    @staticmethod
    def firma(intestazione: dict, contenuto: dict, *, chiave: str = KID_ATTIVO) -> str:
        """Un JWT firmato RS256 con la chiave privata `chiave` (uno dei due kid pubblicati)."""
        dati = f"{b64url(json.dumps(intestazione).encode())}.{b64url(json.dumps(contenuto).encode())}"
        firma = _chiavi_private()[chiave].sign(dati.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{dati}.{b64url(firma)}"


class Smistatore(httpx.AsyncBaseTransport):
    """Un trasporto HTTP finto che smista ogni richiesta per host verso il trasporto finto di quel servizio (Google,
    Telegram, servizi push): `Smistatore(**{"oauth2.googleapis.com": google.trasporto(), …})`. Un host sconosciuto è
    un errore del test (nessuna chiamata va in rete)."""

    def __init__(self, **per_host: httpx.AsyncBaseTransport):
        self._per_host = per_host

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        trasporto = self._per_host.get(request.url.host)
        if trasporto is None:
            raise AssertionError(f"Chiamata a un host sconosciuto: {request.url.host}")
        return await trasporto.handle_async_request(request)
