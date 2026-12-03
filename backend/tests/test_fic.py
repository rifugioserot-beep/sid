"""F2: Fatture in Cloud in sid (token provato e cifrato, aziende dell'utente, fatture ricevute ed emesse col filtro
`q`, documento col link), col Fatture in Cloud finto."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests.conftest import ANNA, MARIO, Ambiente, Persona, accedi, client_http
from tests.finti import OrologioFinto
from tests.test_mcp import ClaudeMcp
from tests.test_oauth import IP_ANTHROPIC, collega

TOKEN = "a/eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.token-di-prova"


@pytest.fixture
def orologio() -> OrologioFinto:
    return OrologioFinto(datetime.now(UTC).replace(microsecond=0))


def fic_di_prova(amb: Ambiente) -> None:
    amb.fic.token[TOKEN] = [{"id": 1111, "name": "SHACK SRL"}]
    amb.fic.ricevute[1111] = [
        {"id": 1, "date": "2026-11-05", "entity": {"id": 9, "name": "CiaoBooking S.r.l."}, "amount_net": 100,
         "amount_vat": 22, "amount_gross": 122, "description": "Canone novembre", "invoice_number": "CB-77",
         "attachment_url": "https://files.fattureincloud.it/cb-77.pdf"},
        {"id": 2, "date": "2026-10-05", "entity": {"id": 9, "name": "CiaoBooking S.r.l."}, "amount_gross": 122,
         "description": "Canone ottobre", "invoice_number": "CB-61"},
        {"id": 3, "date": "2026-11-20", "entity": {"id": 4, "name": "Enel Energia"}, "amount_gross": 340,
         "description": "Bolletta", "invoice_number": "E-1"}]
    amb.fic.emesse[1111] = [{"id": 50, "date": "2026-11-30", "entity": {"name": "Mario Bianchi"}, "number": 12,
                             "numeration": "/A", "amount_gross": 450, "url": "https://files.fattureincloud.it/12a.pdf"}]


async def claude_di(amb: Ambiente, persona: Persona) -> ClaudeMcp:
    _, token = await collega(amb, persona)
    http = await amb.chiusure.enter_async_context(client_http(amb.app, ip=IP_ANTHROPIC))
    claude = ClaudeMcp(http, token["access_token"])
    await claude.inizia()
    return claude


async def test_token_provato_cifrato_e_isolato(ambiente: Ambiente) -> None:
    fic_di_prova(ambiente)
    mario, anna = await accedi(ambiente, MARIO), await accedi(ambiente, ANNA, ip="198.51.100.9")
    sbagliato = await mario.client.post("/api/fic", json={"token": "a/token-inventato-1234567890"})
    assert sbagliato.status_code == 422 and "non accetta il token" in sbagliato.json()["messaggio"]
    r = await mario.client.post("/api/fic", json={"token": TOKEN})
    assert r.status_code == 201 and [a["nome"] for a in r.json()] == ["SHACK SRL"]
    # Ricollegare lo stesso token non duplica l'azienda
    assert len((await mario.client.post("/api/fic", json={"token": TOKEN})).json()) == 1
    assert (await anna.client.get("/api/fic")).json() == []
    doc = await ambiente.servizi.db["aziende_fic"].find_one({})
    assert TOKEN not in str(doc)


async def test_fatture_ricevute_per_fornitore_e_documento_col_link(ambiente: Ambiente) -> None:
    fic_di_prova(ambiente)
    mario = await accedi(ambiente, MARIO)
    await mario.client.post("/api/fic", json={"token": TOKEN})
    claude = await claude_di(ambiente, mario)
    (azienda,) = (await claude.chiama("fic_fatture_ricevute", {"fornitore": "ciaobooking"}))["aziende"]
    assert [(f["numero"], f["totale"]) for f in azienda["fatture"]] == [("CB-77", 122), ("CB-61", 122)]
    assert ambiente.fic.richieste[-1]["q"] == "entity.name like '%ciaobooking%'"
    assert ambiente.fic.richieste[-1]["type"] == "expense" and ambiente.fic.richieste[-1]["sort"] == "-date"
    novembre = (await claude.chiama("fic_fatture_ricevute", {"dal": "2026-11-01", "al": "2026-11-30"}))["aziende"][0]
    assert [f["numero"] for f in novembre["fatture"]] == ["E-1", "CB-77"]

    documento = await claude.chiama("fic_documento", {"azienda": azienda["azienda_id"], "tipo": "ricevuta", "id": 1})
    assert documento["link"] == "https://files.fattureincloud.it/cb-77.pdf" and documento["valido_giorni"] == 7
    assert documento["controparte"] == "CiaoBooking S.r.l." and documento["numero"] == "CB-77"


async def test_fatture_emesse_col_pdf(ambiente: Ambiente) -> None:
    fic_di_prova(ambiente)
    mario = await accedi(ambiente, MARIO)
    await mario.client.post("/api/fic", json={"token": TOKEN})
    claude = await claude_di(ambiente, mario)
    (azienda,) = (await claude.chiama("fic_fatture_emesse", {"cliente": "bianchi"}))["aziende"]
    assert azienda["fatture"] == [{"id": 50, "numero": "12/A", "data": "2026-11-30", "cliente": "Mario Bianchi",
                                   "oggetto": None, "imponibile": None, "totale": 450, "scadenza": None,
                                   "pdf": "https://files.fattureincloud.it/12a.pdf"}]
    assert ambiente.fic.richieste[-1]["type"] == "invoice"


async def test_senza_fic_collegato_l_errore_lo_spiega(ambiente: Ambiente) -> None:
    mario = await accedi(ambiente, MARIO)
    claude = await claude_di(ambiente, mario)
    esito = (await claude.richiesta("tools/call", {"name": "fic_fatture_ricevute", "arguments": {}}))["result"]
    assert esito["isError"] is True and "Non hai ancora collegato Fatture in Cloud" in esito["content"][0]["text"]
