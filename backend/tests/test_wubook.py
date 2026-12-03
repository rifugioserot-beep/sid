"""F2: WuBook in sid (strutture con chiave KAPI provata e cifrata, camere libere e prezzi con le regole del booking di
RS, prenotazioni), col KAPI finto."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import ANNA, MARIO, Ambiente, Persona, accedi, client_http
from tests.finti import OrologioFinto
from tests.test_mcp import ClaudeMcp
from tests.test_oauth import IP_ANTHROPIC, collega

CHIAVE = "chiave-kapi-di-prova-0123456789"
OGGI = datetime.now(ZoneInfo("Europe/Rome")).date()
ARRIVO = OGGI + timedelta(days=30)


@pytest.fixture
def orologio() -> OrologioFinto:
    return OrologioFinto(datetime.now(UTC).replace(microsecond=0))


def _giorni(primo, n: int, **valori) -> dict[str, dict]:
    return {(primo + timedelta(days=i)).isoformat(): dict(valori) for i in range(n)}


def struttura_di_prova(amb: Ambiente) -> None:
    amb.kapi.aggiungi_struttura(
        CHIAVE,
        tipologie=[{"id": 1, "name": "Doppia"}, {"id": 2, "name": "Tripla"}],
        prodotti=[{"id": 10, "id_zak_room_type": 1, "occupancy": {"adults": 2}},
                  {"id": 11, "id_zak_room_type": 1, "occupancy": {"adults": 1}},
                  {"id": 20, "id_zak_room_type": 2, "occupancy": {"adults": 3}}],
        listini=[{"id": 100, "name": "Standard", "board": "bb"}, {"id": 200, "name": "Non rimborsabile", "board": "bb"},
                 {"id": 300, "name": "Booking OTA", "board": "bb"}],
        valori={100: {"10": _giorni(ARRIVO, 3, p=90, a=3), "20": _giorni(ARRIVO, 3, p=120, a=1, c=1)},
                200: {"10": _giorni(ARRIVO, 3, p=80, a=2)},
                300: {"10": _giorni(ARRIVO, 3, p=70, a=3)}},
        prenotazioni=[{"id": 1, "id_human": "RS-0002", "status": "confirmed", "booker": 7, "price": {"total": 360},
                       "payment": {"amount": 100}, "origin": {"channel": "Booking.com"},
                       "rooms": [{"id_zak_room_type": 1, "dfrom": (ARRIVO + timedelta(days=1)).strftime("%d/%m/%Y"),
                                  "dto": (ARRIVO + timedelta(days=3)).strftime("%d/%m/%Y"),
                                  "occupancy": {"adults": 2, "children": 1}}]},
                      {"id": 2, "id_human": "RS-0001", "status": "confirmed", "price": {"total": 90},
                       "rooms": [{"id_zak_room_type": 2, "dfrom": ARRIVO.strftime("%d/%m/%Y"),
                                  "dto": (ARRIVO + timedelta(days=1)).strftime("%d/%m/%Y"),
                                  "occupancy": {"adults": 1}}]}],
        clienti={7: {"main_info": {"name": "Lucia", "surname": "Bianchi"}, "contacts": {"email": "l@esempio.it"}}})


async def collega_struttura(persona: Persona) -> dict:
    r = await persona.client.post("/api/wubook", json={"nome": "Rifugio di prova", "chiave": CHIAVE})
    assert r.status_code == 201, r.text
    return r.json()


async def claude_di(amb: Ambiente, persona: Persona) -> ClaudeMcp:
    _, token = await collega(amb, persona)
    http = await amb.chiusure.enter_async_context(client_http(amb.app, ip=IP_ANTHROPIC))
    claude = ClaudeMcp(http, token["access_token"])
    await claude.inizia()
    return claude


async def test_struttura_con_chiave_provata_e_isolata(ambiente: Ambiente) -> None:
    struttura_di_prova(ambiente)
    mario, anna = await accedi(ambiente, MARIO), await accedi(ambiente, ANNA, ip="198.51.100.9")
    sbagliata = await mario.client.post("/api/wubook", json={"nome": "X", "chiave": "chiave-inventata-123"})
    assert sbagliata.status_code == 422 and "rifiutato" in sbagliata.json()["messaggio"]
    struttura = await collega_struttura(mario)
    assert [s["nome"] for s in (await mario.client.get("/api/wubook")).json()] == ["Rifugio di prova"]
    assert (await anna.client.get("/api/wubook")).json() == []
    assert (await anna.client.delete(f"/api/wubook/{struttura['id']}")).status_code == 404
    doc = await ambiente.servizi.db["strutture_wubook"].find_one({})
    assert CHIAVE not in str(doc)


async def test_camere_libere_con_occupazione_esatta_senza_ota_e_restrizioni(ambiente: Ambiente) -> None:
    struttura_di_prova(ambiente)
    mario = await accedi(ambiente, MARIO)
    await collega_struttura(mario)
    claude = await claude_di(ambiente, mario)
    partenza = (ARRIVO + timedelta(days=2)).isoformat()

    (risultato,) = (await claude.chiama("camere_disponibili", {"arrivo": ARRIVO.isoformat(),
                                                                "partenza": partenza}))["strutture"]
    assert risultato["notti"] == 2
    assert [(o["tipologia"], o["listino"], o["totale"], o["camere_libere"]) for o in risultato["opzioni"]] == [
        ("Doppia", "Non rimborsabile", 160.0, 2), ("Doppia", "Standard", 180.0, 3)]  # OTA esclusa
    tre = (await claude.chiama("camere_disponibili", {"arrivo": ARRIVO.isoformat(), "partenza": partenza,
                                                      "adulti": 3}))["strutture"][0]
    assert tre["opzioni"] == []  # la Tripla è chiusa (c=1)
    uno = (await claude.chiama("camere_disponibili", {"arrivo": ARRIVO.isoformat(), "partenza": partenza,
                                                      "adulti": 1}))["strutture"][0]
    assert uno["opzioni"] == []  # nessun valore per la Doppia uso singola: non si vende

    # Stessa ricerca entro 2 minuti: i valori dei listini vengono dalla cache, nessuna nuova chiamata a KAPI
    prima = ambiente.kapi.chiamate.count("inventory/fetch_rate_values")
    await claude.chiama("camere_disponibili", {"arrivo": ARRIVO.isoformat(), "partenza": partenza})
    assert ambiente.kapi.chiamate.count("inventory/fetch_rate_values") == prima


async def test_troppe_richieste_si_riprova_una_volta(ambiente: Ambiente) -> None:
    struttura_di_prova(ambiente)
    mario = await accedi(ambiente, MARIO)
    await collega_struttura(mario)
    claude = await claude_di(ambiente, mario)
    ambiente.kapi.troppe = 1
    (risultato,) = (await claude.chiama("camere_disponibili", {
        "arrivo": ARRIVO.isoformat(), "partenza": (ARRIVO + timedelta(days=1)).isoformat()}))["strutture"]
    assert "errore" not in risultato and risultato["opzioni"]


async def test_prenotazioni_con_cliente_e_canale(ambiente: Ambiente) -> None:
    struttura_di_prova(ambiente)
    mario = await accedi(ambiente, MARIO)
    await collega_struttura(mario)
    claude = await claude_di(ambiente, mario)
    (risultato,) = (await claude.chiama("prenotazioni_camere", {
        "arrivi_dal": ARRIVO.isoformat(), "arrivi_al": (ARRIVO + timedelta(days=5)).isoformat()}))["strutture"]
    assert [(p["codice"], p["cliente"], p["camere"], p["adulti"], p["bambini"], p["canale"])
            for p in risultato["prenotazioni"]] == [("RS-0001", "", ["Tripla"], 1, 0, "diretta"),
                                                   ("RS-0002", "Lucia Bianchi", ["Doppia"], 2, 1, "Booking.com")]


async def test_date_non_valide_spiegate(ambiente: Ambiente) -> None:
    struttura_di_prova(ambiente)
    mario = await accedi(ambiente, MARIO)
    await collega_struttura(mario)
    claude = await claude_di(ambiente, mario)
    esito = (await claude.richiesta("tools/call", {"name": "camere_disponibili", "arguments": {
        "arrivo": ARRIVO.isoformat(), "partenza": ARRIVO.isoformat()}}))["result"]
    assert esito["isError"] is True and "notti" in esito["content"][0]["text"]
