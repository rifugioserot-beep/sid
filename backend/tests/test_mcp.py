"""F1 T4: il server MCP di sid dietro OAuth (metadati della risorsa, 401 senza token, strumenti per l'utente del
token, revoca). «Claude» è un client MCP minimo (JSON-RPC su HTTP, risposta in JSON o SSE) senza cookie né Origin."""
from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from tests.conftest import ANNA, MARIO, Ambiente, accedi, client_http
from tests.finti import OrologioFinto
from tests.test_oauth import IP_ANTHROPIC, RISORSA, collega


@pytest.fixture
def orologio() -> OrologioFinto:
    """L'ora vera, al secondo: il middleware dell'SDK controlla la scadenza del token con l'orologio di sistema."""
    return OrologioFinto(datetime.now(UTC).replace(microsecond=0))

VERSIONE = "2025-11-25"  # una delle versioni del protocollo che Claude segue
INIZIO = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
          "params": {"protocolVersion": VERSIONE, "capabilities": {}, "clientInfo": {"name": "prova", "version": "1"}}}
ACCETTA = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _risposta(r: httpx.Response) -> dict:
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        for riga in r.text.splitlines():
            if riga.startswith("data:"):
                dati = json.loads(riga[5:].strip())
                if "id" in dati:
                    return dati
        raise AssertionError(f"nessuna risposta nello stream: {r.text!r}")
    return r.json()


class ClaudeMcp:
    """Un client MCP minimo, come Claude dal suo server: Bearer, sessione MCP, JSON-RPC."""

    def __init__(self, http: httpx.AsyncClient, token: str):
        self._http = http
        self._token = token
        self._sessione: str | None = None
        self._versione = VERSIONE
        self._id = 1

    def _intestazioni(self) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self._token}", **ACCETTA}
        if self._sessione:
            h |= {"Mcp-Session-Id": self._sessione, "MCP-Protocol-Version": self._versione}
        return h

    async def richiesta(self, metodo: str, params: dict | None = None) -> dict:
        self._id += 1
        r = await self._http.post("/mcp", headers=self._intestazioni(),
                                  json={"jsonrpc": "2.0", "id": self._id, "method": metodo, "params": params or {}})
        assert r.status_code == 200, (r.status_code, r.text)
        return _risposta(r)

    async def inizia(self) -> None:
        r = await self._http.post("/mcp", headers=self._intestazioni(), json=INIZIO)
        assert r.status_code == 200, (r.status_code, r.text)
        self._sessione = r.headers.get("mcp-session-id")
        self._versione = _risposta(r)["result"]["protocolVersion"]
        notifica = await self._http.post("/mcp", headers=self._intestazioni(),
                                         json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert notifica.status_code == 202, notifica.text

    async def chiama(self, nome: str, argomenti: dict | None = None) -> dict:
        esito = (await self.richiesta("tools/call", {"name": nome, "arguments": argomenti or {}}))["result"]
        assert not esito.get("isError"), esito
        return json.loads(esito["content"][0]["text"])


async def test_senza_token_401_con_l_indirizzo_dei_metadati(ambiente: Ambiente) -> None:
    async with client_http(ambiente.app, ip=IP_ANTHROPIC) as http:
        r = await http.post("/mcp", headers=ACCETTA, json=INIZIO)
    assert r.status_code == 401
    assert ('resource_metadata="https://sid.restservice.it/.well-known/oauth-protected-resource/mcp"'
            in r.headers["www-authenticate"])


async def test_i_metadati_della_risorsa_e_del_server_di_autorizzazione_coincidono(ambiente: Ambiente) -> None:
    async with client_http(ambiente.app, ip=IP_ANTHROPIC) as http:
        risorsa = (await http.get("/.well-known/oauth-protected-resource/mcp")).json()
        autorizzazione = (await http.get("/.well-known/oauth-authorization-server")).json()
    assert risorsa["resource"] == RISORSA
    assert risorsa["authorization_servers"] == [autorizzazione["issuer"]]


async def test_gli_strumenti_lavorano_per_l_utente_del_token(ambiente: Ambiente) -> None:
    mario, anna = await accedi(ambiente, MARIO), await accedi(ambiente, ANNA, ip="198.51.100.9")
    (_, token_mario), (_, token_anna) = await collega(ambiente, mario), await collega(ambiente, anna)
    async with client_http(ambiente.app, ip=IP_ANTHROPIC) as http:
        claude = ClaudeMcp(http, token_mario["access_token"])
        await claude.inizia()
        strumenti = {s["name"]: s for s in (await claude.richiesta("tools/list"))["result"]["tools"]}
        assert strumenti["profilo"]["annotations"]["readOnlyHint"] is True
        assert await claude.chiama("profilo") == {"nome": MARIO.nome, "email": MARIO.email}

        altro = ClaudeMcp(http, token_anna["access_token"])
        await altro.inizia()
        assert await altro.chiama("profilo") == {"nome": ANNA.nome, "email": ANNA.email}


async def test_un_collegamento_revocato_non_entra_piu(ambiente: Ambiente) -> None:
    mario = await accedi(ambiente, MARIO)
    _, token = await collega(ambiente, mario)
    collegamento = (await mario.client.get("/api/collegamenti")).json()[0]["id"]
    assert (await mario.client.delete(f"/api/collegamenti/{collegamento}")).status_code == 204
    async with client_http(ambiente.app, ip=IP_ANTHROPIC) as http:
        r = await http.post("/mcp", headers={"Authorization": f"Bearer {token['access_token']}", **ACCETTA},
                            json=INIZIO)
    assert r.status_code == 401
