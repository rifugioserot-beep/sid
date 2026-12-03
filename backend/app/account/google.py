"""Accesso con Google: OpenID Connect, flusso "authorization code" con PKCE (S256).

Copiato da Corda Rossa (`/srv/annunci/backend/app/account/google.py`) e ridotto al solo client. In più qui l'ID
token si verifica anche con la firma: RS256 con la chiave pubblica di Google indicata dal `kid`, presa dal JWKS
a ogni accesso (gli accessi sono rari: le sessioni durano settimane, e così una chiave ruotata da Google vale
subito). Poi emittente, destinatario, scadenza e nonce. Ambiti: `openid email profile` (il nome serve alla barra
in alto; la foto non si legge).

Gli indirizzi sono quelli del documento di discovery di Google. I messaggi di `ErroreGoogle` finiscono nei log:
mai codici, token, email o altri valori ricevuti.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.orologio import Orologio, adesso


@dataclass(frozen=True)
class IdentitaGoogle:
    sub: str  # identificativo stabile dell'account Google (l'email può cambiare)
    email: str
    email_verificata: bool
    nome: str  # "" se Google non lo manda


class ErroreGoogle(Exception):
    """Risposta di Google assente, rifiutata o con dati incoerenti: l'accesso non è riuscito."""


def sfida_pkce(verificatore: str) -> str:
    """Sfida S256 di un verificatore PKCE (RFC 7636, 4.2): base64url senza «=» dello SHA-256."""
    return base64.urlsafe_b64encode(hashlib.sha256(verificatore.encode()).digest()).rstrip(b"=").decode()


def coppia_pkce() -> tuple[str, str]:
    """(verificatore, sfida S256): 86 caratteri casuali dell'alfabeto base64url, dentro i 43-128 della RFC."""
    verificatore = secrets.token_urlsafe(64)
    return verificatore, sfida_pkce(verificatore)


def _da_b64url(testo: str) -> bytes:
    """Base64url dei JWT e delle chiavi JWK, senza «=» (li aggiunge qui; quelli già presenti vanno bene). Accetta anche
    «+» e «/» dell'alfabeto standard (`altchars` traduce «-» e «_» prima di validare); ogni altro carattere, spazi e
    a capo compresi, e dati dopo gli «=» sono un errore. La tolleranza è innocua: la firma RS256 si verifica sul testo
    base64 così come è arrivato, quindi un token ricodificato non passa, e il contenuto si legge solo dopo."""
    return base64.b64decode(testo + "=" * (-len(testo) % 4), altchars=b"-_", validate=True)


def _chiave_rsa(jwk: dict) -> rsa.RSAPublicKey:
    """La chiave pubblica RSA di una JWK di Google (esponente `e` e modulo `n` in base64url)."""
    e, n = (int.from_bytes(_da_b64url(jwk[campo]), "big") for campo in ("e", "n"))
    return rsa.RSAPublicNumbers(e, n).public_key()


def codice_oauth(valore: object) -> str | None:
    """`valore` se ha la forma di un codice d'errore OAuth («access_denied», «invalid_grant»…: solo minuscole e «_»,
    al massimo 50 caratteri), altrimenti None. Solo così un codice ricevuto da fuori può finire nei log: niente a
    capo, testi lunghi, caratteri non ASCII o dati personali."""
    return valore if isinstance(valore, str) and re.fullmatch(r"[a-z_]{1,50}", valore) else None


def _errore_oauth(risposta: httpx.Response) -> str:
    """Il codice d'errore OAuth della risposta di Google (es. «invalid_grant»), utile nei log per capire una
    configurazione sbagliata. Solo se ha la forma di un codice: nient'altro della risposta finisce nel log."""
    try:
        codice = codice_oauth(risposta.json().get("error"))
    except (ValueError, AttributeError):
        return ""
    return f", {codice}" if codice else ""


class ClienteGoogleOidc:
    AUTORIZZAZIONE = "https://accounts.google.com/o/oauth2/v2/auth"
    TOKEN = "https://oauth2.googleapis.com/token"  # noqa: S105 (è un indirizzo, non un segreto)
    CHIAVI = "https://www.googleapis.com/oauth2/v3/certs"
    EMITTENTI = frozenset({"https://accounts.google.com", "accounts.google.com"})

    def __init__(self, http: httpx.AsyncClient, *, client_id: str, client_secret: str, orologio: Orologio = adesso):
        self._http = http
        self._id = client_id
        self._segreto = client_secret
        self._ora = orologio

    def url_autorizzazione(self, *, state: str, nonce: str, sfida_pkce: str, redirect_uri: str) -> str:
        return self.AUTORIZZAZIONE + "?" + urlencode({
            "client_id": self._id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": sfida_pkce,
            "code_challenge_method": "S256",
            "prompt": "select_account",  # in famiglia capita di avere più account Google sullo stesso telefono
        })

    async def identita(self, *, codice: str, verificatore: str, redirect_uri: str, nonce: str) -> IdentitaGoogle:
        """Scambia il codice con l'ID token e lo verifica: l'identità dell'account Google che ha fatto l'accesso."""
        try:
            risposta = await self._http.post(self.TOKEN, data={
                "code": codice,
                "client_id": self._id,
                "client_secret": self._segreto,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": verificatore,
            })
        except httpx.HTTPError as e:
            raise ErroreGoogle(f"Google non raggiungibile: {type(e).__name__}") from e
        if risposta.status_code != 200:
            raise ErroreGoogle(
                f"Scambio del codice rifiutato da Google (HTTP {risposta.status_code}{_errore_oauth(risposta)})")
        try:
            id_token = risposta.json().get("id_token")
        except (ValueError, AttributeError) as e:  # non è JSON, o è un JSON che non è un oggetto
            raise ErroreGoogle("Risposta di Google illeggibile") from e
        if not isinstance(id_token, str) or not id_token:
            raise ErroreGoogle("Google non ha restituito l'ID token")
        return self._identita_verificata(await self._contenuto_firmato(id_token), nonce)

    async def _contenuto_firmato(self, id_token: str) -> dict:
        """Il contenuto dell'ID token, solo se la firma RS256 è di una chiave pubblicata da Google."""
        try:
            intestazione_b64, contenuto_b64, firma_b64 = id_token.split(".")
            intestazione = json.loads(_da_b64url(intestazione_b64))
            firma = _da_b64url(firma_b64)
            firmati = f"{intestazione_b64}.{contenuto_b64}".encode()
        except (ValueError, binascii.Error) as e:  # anche JSON non valido e UTF-8 non valido sono ValueError
            raise ErroreGoogle("ID token illeggibile") from e
        if not isinstance(intestazione, dict) or intestazione.get("alg") != "RS256":
            raise ErroreGoogle("ID token senza firma RS256")  # niente «none» né algoritmi scelti da chi lo manda
        chiave = await self._chiave_pubblica(intestazione.get("kid"))
        try:
            chiave.verify(firma, firmati, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature as e:
            raise ErroreGoogle("Firma dell'ID token non valida") from e
        try:
            contenuto = json.loads(_da_b64url(contenuto_b64))
        except (ValueError, binascii.Error) as e:
            raise ErroreGoogle("ID token illeggibile") from e
        if not isinstance(contenuto, dict):
            raise ErroreGoogle("ID token illeggibile")
        return contenuto

    async def _chiave_pubblica(self, kid: object) -> rsa.RSAPublicKey:
        if not isinstance(kid, str) or not kid:
            raise ErroreGoogle("ID token senza l'indicazione della chiave di firma")
        try:
            risposta = await self._http.get(self.CHIAVI)
        except httpx.HTTPError as e:
            raise ErroreGoogle(f"Chiavi di Google non raggiungibili: {type(e).__name__}") from e
        if risposta.status_code != 200:
            raise ErroreGoogle(f"Chiavi di Google non disponibili (HTTP {risposta.status_code})")
        try:
            chiavi = risposta.json()["keys"]
            jwk = next((k for k in chiavi if isinstance(k, dict) and k.get("kid") == kid), None)
            if jwk is None:
                raise ErroreGoogle("ID token firmato con una chiave che Google non pubblica")
            if jwk.get("kty") != "RSA":
                raise ErroreGoogle("Chiave di firma di Google di tipo inatteso")
            return _chiave_rsa(jwk)
        except (ValueError, KeyError, TypeError, binascii.Error) as e:
            raise ErroreGoogle("Chiavi di Google illeggibili") from e

    def _identita_verificata(self, dati: dict, nonce: str) -> IdentitaGoogle:
        destinatari = dati.get("aud") if isinstance(dati.get("aud"), list) else [dati.get("aud")]
        if dati.get("iss") not in self.EMITTENTI:
            raise ErroreGoogle("Emittente dell'ID token inatteso")
        if self._id not in destinatari:
            raise ErroreGoogle("ID token destinato a un altro client")
        if "azp" in dati and dati["azp"] != self._id:
            raise ErroreGoogle("ID token autorizzato per un altro client")
        scadenza = dati.get("exp")
        if isinstance(scadenza, bool) or not isinstance(scadenza, int | float):
            raise ErroreGoogle("ID token senza scadenza")
        if scadenza <= self._ora().timestamp():
            raise ErroreGoogle("ID token scaduto")
        # In byte: compare_digest su stringhe non ASCII solleverebbe TypeError
        ricevuto = dati.get("nonce")
        if not isinstance(ricevuto, str) or not secrets.compare_digest(ricevuto.encode(), nonce.encode()):
            raise ErroreGoogle("Nonce dell'ID token non corrispondente")
        sub, email, nome = dati.get("sub"), dati.get("email"), dati.get("name")
        if not isinstance(sub, str) or not sub:
            raise ErroreGoogle("ID token senza identificativo dell'account")
        if not isinstance(email, str) or not email.strip():
            raise ErroreGoogle("ID token senza email")
        return IdentitaGoogle(sub=sub, email=email, email_verificata=dati.get("email_verified") is True,
                              nome=nome.strip() if isinstance(nome, str) else "")
