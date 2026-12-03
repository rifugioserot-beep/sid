"""Modelli Pydantic delle risposte dell'account."""
from __future__ import annotations

from pydantic import BaseModel


class UtenteSessione(BaseModel):
    id: str
    nome: str
    email: str
    admin: bool  # amministratore di piattaforma (email in ADMIN_EMAILS)


class RispostaSessione(BaseModel):
    utente: UtenteSessione | None  # None per chi non ha fatto l'accesso (risposta normale, non un errore)
