"""F1 T3: il server OAuth di sid per Claude (registrazione dinamica, consenso, codice con PKCE, token e rinnovo a
rotazione, collegamenti nel gestionale). «Claude» qui è un client HTTP senza cookie né Origin, dagli IP di Anthropic."""
from __future__ import annotations

import re
import secrets
from urllib.parse import parse_qs, urlsplit

import httpx

from app.oauth.servizio import s256
from tests.conftest import ANNA, MARIO, ORIGINE, Ambiente, Persona, accedi, client_http

URI_CLAUDE = "https://claude.ai/api/mcp/auth_callback"
RISORSA = f"{ORIGINE}/mcp"
IP_ANTHROPIC = "160.79.104.10"


def pkce() -> tuple[str, str]:
    verificatore = secrets.token_urlsafe(48)
    return verificatore, s256(verificatore)


async def da_claude(amb: Ambiente, metodo: str, url: str, **opzioni) -> httpx.Response:
    async with client_http(amb.app, ip=IP_ANTHROPIC) as claude:
        return await claude.request(metodo, url, **opzioni)


async def registra(amb: Ambiente, **campi) -> str:
    corpo = {"redirect_uris": [URI_CLAUDE], "client_name": "Claude", "token_endpoint_auth_method": "none",
             "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], **campi}
    r = await da_claude(amb, "POST", "/oauth/register", json=corpo)
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def _campo(html: str, nome: str) -> str:
    trovato = re.search(rf'name="{nome}" value="([^"]+)"', html)
    assert trovato, f"campo {nome} assente"
    return trovato.group(1)


async def apri_consenso(persona: Persona, client_id: str, sfida: str, *, state: str = "stato-1") -> httpx.Response:
    r = await persona.client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": URI_CLAUDE, "code_challenge": sfida,
        "code_challenge_method": "S256", "state": state, "scope": "sid", "resource": RISORSA})
    assert r.status_code == 302, r.text
    assert r.headers["location"].startswith(f"{ORIGINE}/oauth/consenso?r=")
    return await persona.client.get(r.headers["location"])


async def autorizza(persona: Persona, client_id: str, sfida: str, *, scelta: str = "consenti") -> dict[str, list[str]]:
    pagina = await apri_consenso(persona, client_id, sfida)
    assert pagina.status_code == 200 and "Collegare sid a Claude?" in pagina.text
    r = await persona.client.post("/oauth/decisione", data={
        "r": _campo(pagina.text, "r"), "segreto": _campo(pagina.text, "segreto"), "scelta": scelta})
    assert r.status_code == 303, r.text
    assert r.headers["location"].startswith(URI_CLAUDE + "?")
    return parse_qs(urlsplit(r.headers["location"]).query)


async def scambia(amb: Ambiente, client_id: str, codice: str, verificatore: str, **extra) -> httpx.Response:
    return await da_claude(amb, "POST", "/oauth/token", data={
        "grant_type": "authorization_code", "code": codice, "redirect_uri": URI_CLAUDE, "client_id": client_id,
        "code_verifier": verificatore, "resource": RISORSA, **extra})


async def rinnova(amb: Ambiente, client_id: str, rinnovo: str) -> httpx.Response:
    return await da_claude(amb, "POST", "/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": rinnovo, "client_id": client_id, "resource": RISORSA})


async def collega(amb: Ambiente, persona: Persona) -> tuple[str, dict]:
    """Il giro completo: registrazione, consenso, scambio del codice. (client_id, risposta del token)."""
    client_id = await registra(amb)
    verificatore, sfida = pkce()
    codice = (await autorizza(persona, client_id, sfida))["code"][0]
    r = await scambia(amb, client_id, codice, verificatore)
    assert r.status_code == 200, r.text
    return client_id, r.json()


async def test_metadati_del_server_di_autorizzazione(ambiente: Ambiente) -> None:
    m = (await ambiente.client.get("/.well-known/oauth-authorization-server")).json()
    assert m["issuer"] == ORIGINE
    assert m["authorization_endpoint"] == f"{ORIGINE}/oauth/authorize"
    assert m["token_endpoint"] == f"{ORIGINE}/oauth/token"
    assert m["registration_endpoint"] == f"{ORIGINE}/oauth/register"
    assert m["code_challenge_methods_supported"] == ["S256"]
    assert m["token_endpoint_auth_methods_supported"] == ["none"]
    assert "client_id_metadata_document_supported" not in m  # solo DCR (niente download da indirizzi altrui)


async def test_la_registrazione_rifiuta_gli_indirizzi_di_ritorno_estranei(ambiente: Ambiente) -> None:
    r = await da_claude(ambiente, "POST", "/oauth/register",
                        json={"redirect_uris": ["https://attaccante.example/callback"], "client_name": "Claude"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"


async def test_la_registrazione_con_elenchi_strani_risponde_400(ambiente: Ambiente) -> None:
    async with client_http(ambiente.app, ip=IP_ANTHROPIC) as http:
        for campi in ({"grant_types": [["authorization_code"]]}, {"grant_types": "authorization_code"},
                      {"response_types": 5}, {"response_types": [{"code": 1}]}):
            r = await http.post("/oauth/register", json={"redirect_uris": [URI_CLAUDE], **campi})
            assert r.status_code == 400 and r.json()["error"] == "invalid_client_metadata", campi


async def test_la_registrazione_accetta_claude_code_su_localhost(ambiente: Ambiente) -> None:
    await registra(ambiente, redirect_uris=["http://localhost:3118/callback"], client_name="Claude Code")


async def test_giro_completo_rinnovo_e_riuso_del_rinnovo(ambiente: Ambiente) -> None:
    mario = await accedi(ambiente, MARIO)
    client_id, primo = await collega(ambiente, mario)
    assert primo["token_type"] == "Bearer" and primo["scope"] == "sid" and primo["expires_in"] == 3600
    accesso = await ambiente.servizi.oauth.verifica_accesso(primo["access_token"])
    assert accesso is not None and accesso.utente_id == mario.utente_id and accesso.risorsa == RISORSA

    r = await rinnova(ambiente, client_id, primo["refresh_token"])
    assert r.status_code == 200, r.text
    secondo = r.json()
    assert secondo["refresh_token"] != primo["refresh_token"]
    assert await ambiente.servizi.oauth.verifica_accesso(secondo["access_token"]) is not None

    # Il rinnovo vecchio che torna: invalid_grant e via tutta la catena, anche i token nuovi
    r = await rinnova(ambiente, client_id, primo["refresh_token"])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert await ambiente.servizi.oauth.verifica_accesso(secondo["access_token"]) is None
    assert (await rinnova(ambiente, client_id, secondo["refresh_token"])).json()["error"] == "invalid_grant"


async def test_il_codice_vuole_il_verificatore_giusto_e_vale_una_volta(ambiente: Ambiente) -> None:
    mario = await accedi(ambiente, MARIO)
    client_id = await registra(ambiente)
    verificatore, sfida = pkce()
    codice = (await autorizza(mario, client_id, sfida))["code"][0]
    sbagliato = await scambia(ambiente, client_id, codice, pkce()[0])
    assert sbagliato.status_code == 400 and sbagliato.json()["error"] == "invalid_grant"
    # Provato una volta, il codice non vale più nemmeno col verificatore giusto
    assert (await scambia(ambiente, client_id, codice, verificatore)).json()["error"] == "invalid_grant"


async def test_il_token_risponde_senza_cache_e_vuole_il_modulo(ambiente: Ambiente) -> None:
    mario = await accedi(ambiente, MARIO)
    client_id = await registra(ambiente)
    verificatore, sfida = pkce()
    codice = (await autorizza(mario, client_id, sfida))["code"][0]
    r = await scambia(ambiente, client_id, codice, verificatore)
    assert r.headers["cache-control"] == "no-store"
    json = await da_claude(ambiente, "POST", "/oauth/token", json={"grant_type": "authorization_code"})
    assert json.status_code == 400 and json.json()["error"] == "invalid_request"


async def test_senza_accesso_il_consenso_passa_da_google(ambiente: Ambiente) -> None:
    client_id = await registra(ambiente)
    r = await ambiente.client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": URI_CLAUDE, "code_challenge": pkce()[1],
        "code_challenge_method": "S256", "state": "x"})
    consenso = await ambiente.client.get(r.headers["location"])
    assert consenso.status_code == 302
    assert consenso.headers["location"].startswith(f"{ORIGINE}/api/auth/google/inizio?dopo=%2Foauth%2Fconsenso")


async def test_il_modulo_del_consenso_passa_anche_con_origin_null(ambiente: Ambiente) -> None:
    """Collaudo del 03/12/2026: un modulo HTML inviato da una pagina con Referrer-Policy no-referrer arriva con
    «Origin: null». Vale come Origin assente: passa con Sec-Fetch-Site same-origin, non con cross-site."""
    mario = await accedi(ambiente, MARIO)
    client_id = await registra(ambiente)
    pagina = await apri_consenso(mario, client_id, pkce()[1])
    assert pagina.headers["referrer-policy"] == "strict-origin"
    modulo = {"r": _campo(pagina.text, "r"), "segreto": _campo(pagina.text, "segreto"), "scelta": "consenti"}
    estraneo = await mario.client.post("/oauth/decisione", data=modulo,
                                       headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"})
    assert estraneo.status_code == 403 and estraneo.json()["codice"] == "csrf"
    r = await mario.client.post("/oauth/decisione", data=modulo,
                                headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 303 and r.headers["location"].startswith(URI_CLAUDE + "?code=")


async def test_il_consenso_negato_torna_a_claude_con_access_denied(ambiente: Ambiente) -> None:
    mario = await accedi(ambiente, MARIO)
    risposta = await autorizza(mario, await registra(ambiente), pkce()[1], scelta="nega")
    assert risposta["error"] == ["access_denied"] and risposta["state"] == ["stato-1"]
    assert "code" not in risposta


async def test_client_sconosciuto_o_ritorno_non_suo_mostra_un_errore_senza_rimandare(ambiente: Ambiente) -> None:
    mario = await accedi(ambiente, MARIO)
    client_id = await registra(ambiente)
    for parametri in ({"client_id": "sid-inventato", "redirect_uri": URI_CLAUDE},
                      {"client_id": client_id, "redirect_uri": "https://claude.com/api/mcp/auth_callback"}):
        r = await mario.client.get("/oauth/authorize", params={
            "response_type": "code", "code_challenge": pkce()[1], "code_challenge_method": "S256", **parametri})
        assert r.status_code == 400 and "Collegamento non riuscito" in r.text
        assert "location" not in r.headers


async def test_senza_pkce_si_torna_a_claude_con_l_errore(ambiente: Ambiente) -> None:
    mario = await accedi(ambiente, MARIO)
    r = await mario.client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": await registra(ambiente), "redirect_uri": URI_CLAUDE, "state": "s"})
    assert r.status_code == 302
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["error"] == ["invalid_request"] and q["state"] == ["s"]


async def test_la_richiesta_di_un_utente_non_la_apre_un_altro(ambiente: Ambiente) -> None:
    mario, anna = await accedi(ambiente, MARIO), await accedi(ambiente, ANNA, ip="198.51.100.9")
    r = await mario.client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": await registra(ambiente), "redirect_uri": URI_CLAUDE,
        "code_challenge": pkce()[1], "code_challenge_method": "S256"})
    assert (await mario.client.get(r.headers["location"])).status_code == 200
    altrui = await anna.client.get(r.headers["location"])
    assert altrui.status_code == 400 and "scaduta o non è più valida" in altrui.text


async def test_collegamenti_nel_gestionale_e_revoca(ambiente: Ambiente) -> None:
    mario, anna = await accedi(ambiente, MARIO), await accedi(ambiente, ANNA, ip="198.51.100.9")
    _, token = await collega(ambiente, mario)
    elenco = (await mario.client.get("/api/collegamenti")).json()
    assert [c["nome_client"] for c in elenco] == ["Claude"]
    assert (await anna.client.get("/api/collegamenti")).json() == []
    # Anna non può togliere il collegamento di Mario
    assert (await anna.client.delete(f"/api/collegamenti/{elenco[0]['id']}")).status_code == 404
    assert (await mario.client.delete(f"/api/collegamenti/{elenco[0]['id']}")).status_code == 204
    assert await ambiente.servizi.oauth.verifica_accesso(token["access_token"]) is None
    assert (await mario.client.get("/api/collegamenti")).json() == []
