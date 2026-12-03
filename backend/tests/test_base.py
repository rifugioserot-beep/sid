"""F1 T1-T2: salute, configurazione pubblica e accesso con Google al gestionale."""
from __future__ import annotations

from tests.conftest import MARIO, Ambiente, accedi


async def test_salute_risponde_col_database(ambiente: Ambiente) -> None:
    r = await ambiente.client.get("/api/salute")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "database": "ok"}


async def test_la_configurazione_dice_dove_collegare_claude(ambiente: Ambiente) -> None:
    r = await ambiente.client.get("/api/configurazione")
    assert r.json() == {"nome_sito": "sid", "google_attivo": True, "url_mcp": "https://sid.restservice.it/mcp"}


async def test_senza_accesso_la_sessione_e_vuota(ambiente: Ambiente) -> None:
    assert (await ambiente.client.get("/api/auth/sessione")).json() == {"utente": None}


async def test_accesso_con_google_e_uscita(ambiente: Ambiente) -> None:
    mario = await accedi(ambiente, MARIO)
    utente = (await mario.client.get("/api/auth/sessione")).json()["utente"]
    assert (utente["email"], utente["nome"], utente["admin"]) == (MARIO.email, MARIO.nome, False)
    assert (await mario.client.post("/api/auth/esci")).status_code == 204
    assert (await mario.client.get("/api/auth/sessione")).json() == {"utente": None}


async def test_l_inizio_manda_a_google_col_callback_registrato(ambiente: Ambiente) -> None:
    r = await ambiente.client.get("/api/auth/google/inizio")
    assert r.status_code == 302
    assert "redirect_uri=https%3A%2F%2Fsid.restservice.it%2Fapi%2Fauth%2Fgoogle%2Fcallback" in r.headers["location"]
