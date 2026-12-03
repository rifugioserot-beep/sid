"""Impostazioni del backend di sid, lette dalle variabili d'ambiente (copiate da rsTask e ridotte).

In produzione le passa systemd dal file `.env` (EnvironmentFile): l'app non legge file da sola. Fail fast: se una
variabile obbligatoria manca o ha un formato sbagliato il processo non parte e il messaggio dice quale. I valori
non compaiono mai nei messaggi d'errore né nella repr: un avvio fallito finisce nel journal di systemd.
"""
from __future__ import annotations

import base64
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, PositiveInt, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_CHIAVI = ("chiave_cifratura", "chiave_indici", "chiave_firme")
_COME_GENERARLA = "generala con «openssl rand -base64 32»"


class Impostazioni(BaseSettings):
    # forbid: un parametro con il nome sbagliato (nel codice o nei test) è un errore, non viene ignorato
    model_config = SettingsConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    ambiente: Literal["produzione", "sviluppo", "test"] = "produzione"
    nome_sito: str = "sid"
    # Origine pubblica del sito: solo schema e dominio, senza "/" finale (il browser la manda così nell'Origin). Da
    # qui derivano anche l'emittente OAuth e l'indirizzo del server MCP che Claude usa come «risorsa»
    origine: str = "https://sid.restservice.it"

    mongo_url: str = Field(repr=False)  # contiene la password dell'utente Mongo
    mongo_db: str = "sid"

    # Chiavi da 32 byte in base64, tutte diverse (generate con: openssl rand -base64 32). INSOSTITUIBILI: persa la
    # chiave, i dati cifrati (es. le password delle caselle) sono illeggibili.
    chiave_cifratura: str = Field(repr=False)  # AES-256-GCM dei campi sensibili (email, password delle caselle…)
    chiave_indici: str = Field(repr=False)     # HMAC degli indici ciechi (ricerca per email senza salvarla)
    chiave_firme: str = Field(repr=False)      # HMAC di firme e segreti derivati (es. link firmati degli allegati)

    # Amministratori di piattaforma (CSV)
    admin_emails: str = ""

    google_client_id: str = ""
    google_client_secret: str = Field(default="", repr=False)

    # Attività periodiche (dalla F4: la posta in arrivo e le regole); spente nei test
    compiti_attivi: bool = True

    durata_sessione_giorni: PositiveInt = 90
    inattivita_sessione_giorni: PositiveInt = 30

    @field_validator("origine")
    @classmethod
    def _origine_valida(cls, valore: str) -> str:
        # Deve essere scritta esattamente come il browser manda l'Origin (il CSRF la confronta carattere per
        # carattere): niente «/» finale, tutto minuscolo, nessuna porta predefinita. Meglio fermare l'avvio che
        # correggerla in silenzio: il vhost e l'URI registrato su Google si scrivono a partire da qui
        valore = valore.strip()
        if valore.endswith("/"):
            raise ValueError("ORIGINE non deve finire con «/» (es. https://sid.restservice.it)")
        if valore != valore.lower():
            raise ValueError("ORIGINE deve essere tutta in minuscolo, come la manda il browser "
                             "(es. https://sid.restservice.it)")
        parti = urlsplit(valore)
        try:
            porta = parti.port
        except ValueError as e:
            raise ValueError("ORIGINE ha una porta non valida (es. https://sid.restservice.it, senza porta)") from e
        locale = parti.scheme == "http" and parti.hostname in {"localhost", "127.0.0.1"}
        if not parti.hostname or (parti.scheme != "https" and not locale):
            raise ValueError("ORIGINE deve iniziare con https:// (http:// solo per localhost in sviluppo)")
        if parti.path or parti.query or parti.fragment:
            raise ValueError("ORIGINE deve contenere solo schema e dominio, senza percorso né parametri "
                             "(es. https://sid.restservice.it): il browser la confronta così con l'Origin")
        predefinita = {"https": 443, "http": 80}[parti.scheme]
        if porta == predefinita:
            raise ValueError(f"ORIGINE non deve indicare la porta predefinita :{predefinita}: il browser non la manda "
                             "nell'Origin (es. https://sid.restservice.it)")
        return valore

    @field_validator(*_CHIAVI)
    @classmethod
    def _chiave_da_32_byte(cls, valore: str, info: ValidationInfo) -> str:
        nome = str(info.field_name).upper()
        try:
            grezza = base64.b64decode(valore, validate=True)
        except ValueError as e:  # binascii.Error, o ValueError per i caratteri non ASCII (es. virgolette incollate)
            raise ValueError(f"{nome} non è base64 valido: {_COME_GENERARLA}") from e
        if len(grezza) != 32:
            raise ValueError(f"{nome} deve essere di 32 byte, è di {len(grezza)}: {_COME_GENERARLA}")
        return valore

    @model_validator(mode="after")
    def _chiavi_diverse(self) -> Impostazioni:
        # Una chiave per ogni uso: se una trapela o va ruotata, le altre restano valide
        viste: dict[bytes, str] = {}
        for campo in _CHIAVI:
            grezza, nome = base64.b64decode(getattr(self, campo)), campo.upper()
            if grezza in viste:
                raise ValueError(f"{nome} è uguale a {viste[grezza]}: CHIAVE_CIFRATURA, CHIAVE_INDICI e "
                                 f"CHIAVE_FIRME devono essere tre chiavi diverse")
            viste[grezza] = nome
        return self

    @property
    def byte_cifratura(self) -> bytes:
        return base64.b64decode(self.chiave_cifratura)

    @property
    def byte_indici(self) -> bytes:
        return base64.b64decode(self.chiave_indici)

    @property
    def byte_firme(self) -> bytes:
        return base64.b64decode(self.chiave_firme)

    @property
    def lista_admin(self) -> frozenset[str]:
        """Email degli amministratori di piattaforma (ADMIN_EMAILS, separate da virgole), in minuscolo e senza
        spazi: si confrontano con l'email Google dell'utente, anch'essa in minuscolo."""
        return frozenset(e.strip().lower() for e in self.admin_emails.split(",") if e.strip())

    @property
    def google_configurato(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def in_produzione(self) -> bool:
        return self.ambiente == "produzione"

    @property
    def url_mcp(self) -> str:
        """L'indirizzo del server MCP: la «risorsa» (RFC 8707) a cui sono legati i token che sid dà a Claude."""
        return f"{self.origine}/mcp"
