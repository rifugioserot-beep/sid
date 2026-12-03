"""F1 T5: caselle IMAP nel gestionale (prova, cifratura legata all'utente, isolamento) e strumenti MCP della posta
(caselle, cerca, leggi, allegato con link firmato, bozza di risposta), con il server IMAP finto."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes
from email.policy import default as POLITICA

import pytest
from bson import ObjectId

from app.posta.imap import Criteri, cartella_bozze, criteri_imap, data_imap, leggi_list
from app.posta.messaggi import testo_da_html
from app.posta.servizio import host_pubblico
from tests.conftest import ANNA, MARIO, Ambiente, Persona, accedi, client_http
from tests.finti import OrologioFinto
from tests.imap_finto import messaggio
from tests.test_mcp import ClaudeMcp
from tests.test_oauth import IP_ANTHROPIC, collega

HOST = "imap.gmail.prova.invalid"
PEC = "imaps.pec.prova.invalid"
CASELLA = {"nome": "Gmail personale", "indirizzo": "mario.rossi@gmail.com", "imap_host": HOST, "imap_porta": 993,
           "utente": "mario.rossi@gmail.com", "password": "abcd efgh ijkl mnop"}


@pytest.fixture
def orologio() -> OrologioFinto:
    """L'ora vera, al secondo: il middleware dell'SDK MCP controlla la scadenza del token con l'orologio di sistema."""
    return OrologioFinto(datetime.now(UTC).replace(microsecond=0))


async def aggiungi(persona: Persona, **campi) -> dict:
    r = await persona.client.post("/api/caselle", json={**CASELLA, **campi})
    assert r.status_code == 201, r.text
    return r.json()


# ── gestionale ──

async def test_aggiunta_con_prova_e_password_cifrata(ambiente: Ambiente) -> None:
    ambiente.imap.aggiungi_account(HOST, CASELLA["utente"], CASELLA["password"])
    mario = await accedi(ambiente, MARIO)
    casella = await aggiungi(mario)
    assert (casella["nome"], casella["indirizzo"], casella["cartella_bozze"]) == (
        "Gmail personale", "mario.rossi@gmail.com", "[Gmail]/Bozze")
    assert "password" not in casella and "utente" not in casella
    doc = await ambiente.servizi.db["caselle"].find_one({"_id": ObjectId(casella["id"])})
    assert CASELLA["password"] not in str(doc) and CASELLA["utente"] not in str(doc)
    assert [c["id"] for c in (await mario.client.get("/api/caselle")).json()] == [casella["id"]]


async def test_password_sbagliata_porta_o_server_non_ammessi(ambiente: Ambiente) -> None:
    ambiente.imap.aggiungi_account(HOST, CASELLA["utente"], CASELLA["password"])
    mario = await accedi(ambiente, MARIO)
    sbagliata = await mario.client.post("/api/caselle", json={**CASELLA, "password": "sbagliata"})
    assert sbagliata.status_code == 422 and "rifiutato" in sbagliata.json()["messaggio"]
    porta = await mario.client.post("/api/caselle", json={**CASELLA, "imap_porta": 143})
    assert porta.status_code == 422 and "993" in porta.json()["messaggio"]
    interno = await mario.client.post("/api/caselle", json={**CASELLA, "imap_host": "mongo.interno"})
    assert interno.status_code == 422 and "indirizzo pubblico" in interno.json()["messaggio"]
    assert (await mario.client.get("/api/caselle")).json() == []


async def test_le_caselle_di_un_utente_non_le_vede_ne_toglie_un_altro(ambiente: Ambiente) -> None:
    ambiente.imap.aggiungi_account(HOST, CASELLA["utente"], CASELLA["password"])
    mario, anna = await accedi(ambiente, MARIO), await accedi(ambiente, ANNA, ip="198.51.100.9")
    casella = await aggiungi(mario)
    assert (await anna.client.get("/api/caselle")).json() == []
    assert (await anna.client.delete(f"/api/caselle/{casella['id']}")).status_code == 404
    assert (await anna.client.post(f"/api/caselle/{casella['id']}/prova")).status_code == 422
    assert (await mario.client.delete(f"/api/caselle/{casella['id']}")).status_code == 204


# ── strumenti MCP ──

async def _con_claude(amb: Ambiente, persona: Persona) -> tuple[ClaudeMcp, object]:
    _, token = await collega(amb, persona)
    http = await amb.chiusure.enter_async_context(client_http(amb.app, ip=IP_ANTHROPIC))
    claude = ClaudeMcp(http, token["access_token"])
    await claude.inizia()
    return claude, http


async def test_cerca_in_tutte_le_caselle_e_legge_con_gli_allegati(ambiente: Ambiente) -> None:
    imap, ieri = ambiente.imap, datetime.now(UTC) - timedelta(days=1)
    imap.aggiungi_account(HOST, CASELLA["utente"], CASELLA["password"])
    imap.aggiungi_account(PEC, "mario@pec.it", "segreta-pec", bozze=None)
    imap.consegna(HOST, CASELLA["utente"], messaggio(
        da="CiaoBooking <fatture@ciaobooking.example>", a=CASELLA["indirizzo"], oggetto="Fattura novembre",
        testo="In allegato la fattura.", data=ieri, allegati=(("fattura-11.pdf", "application/pdf", b"%PDF-1.7 x"),)))
    imap.consegna(HOST, CASELLA["utente"], messaggio(
        da="Amico <amico@example.com>", a=CASELLA["indirizzo"], oggetto="Cena", testo="Sabato?", data=ieri))
    imap.consegna(PEC, "mario@pec.it", messaggio(
        da="Agenzia <pec@agenzia.example>", a="mario@pec.it", oggetto="Avviso fattura elettronica",
        html="<p>Ricevuta la <b>fattura</b>.</p><script>x()</script>", data=ieri + timedelta(hours=1)))
    mario = await accedi(ambiente, MARIO)
    gmail = await aggiungi(mario)
    await aggiungi(mario, nome="PEC", indirizzo="mario@pec.it", imap_host=PEC, utente="mario@pec.it",
                   password="segreta-pec")
    claude, _ = await _con_claude(ambiente, mario)

    caselle = (await claude.chiama("posta_caselle"))["caselle"]
    assert [c["nome"] for c in caselle] == ["Gmail personale", "PEC"]
    ricerca = await claude.chiama("posta_cerca", {"testo": "fattura"})
    trovati = ricerca["messaggi"]
    assert [t["oggetto"] for t in trovati] == ["Avviso fattura elettronica", "Fattura novembre"]  # dal più recente
    assert ricerca["caselle_con_errori"] == []
    dal_mittente = (await claude.chiama("posta_cerca", {"mittente": "ciaobooking", "casella": gmail["id"]}))["messaggi"]
    assert [t["oggetto"] for t in dal_mittente] == ["Fattura novembre"]

    letto = await claude.chiama("posta_leggi", {"casella": gmail["id"], "uid": dal_mittente[0]["uid"]})
    assert letto["testo"] == "In allegato la fattura."
    assert letto["allegati"] == [{"indice": 0, "nome": "fattura-11.pdf", "tipo": "application/pdf", "dimensione": 10}]
    html = await claude.chiama("posta_leggi", {"casella": caselle[1]["id"], "uid": trovati[0]["uid"]})
    assert html["testo"] == "Ricevuta la fattura."

    link = await claude.chiama("posta_allegato", {"casella": gmail["id"], "uid": dal_mittente[0]["uid"], "indice": 0})
    assert link["nome"] == "fattura-11.pdf" and link["valido_minuti"] == 10
    scaricato = await ambiente.client.get(link["link"].removeprefix("https://sid.restservice.it"))
    assert scaricato.status_code == 200 and scaricato.content == b"%PDF-1.7 x"
    assert "fattura-11.pdf" in scaricato.headers["content-disposition"]
    assert (await ambiente.client.get("/api/allegati/inventato")).status_code == 404


async def test_bozza_di_risposta_nella_cartella_bozze(ambiente: Ambiente) -> None:
    imap = ambiente.imap
    imap.aggiungi_account(HOST, CASELLA["utente"], CASELLA["password"])
    uid = imap.consegna(HOST, CASELLA["utente"], messaggio(
        da="Fornitore <ordini@fornitore.example>", a=CASELLA["indirizzo"], oggetto="Conferma ordine",
        testo="Confermate?", data=datetime.now(UTC), message_id="<ordine-42@fornitore.example>"))
    mario = await accedi(ambiente, MARIO)
    gmail = await aggiungi(mario)
    claude, _ = await _con_claude(ambiente, mario)
    strumenti = {s["name"]: s for s in (await claude.richiesta("tools/list"))["result"]["tools"]}
    assert strumenti["posta_bozza"]["annotations"]["readOnlyHint"] is False
    assert strumenti["posta_bozza"]["annotations"]["destructiveHint"] is False

    esito = await claude.chiama("posta_bozza", {"casella": gmail["id"], "testo": "Confermo, grazie.",
                                                "rispondi_a_uid": uid})
    assert esito["salvata"] is True and esito["cartella"] == "[Gmail]/Bozze"
    (bozza,) = imap.messaggi(HOST, CASELLA["utente"], "[Gmail]/Bozze")
    m = message_from_bytes(bozza, policy=POLITICA)
    assert str(m["Subject"]) == "Re: Conferma ordine"
    assert str(m["To"]) == "Fornitore <ordini@fornitore.example>"
    assert str(m["In-Reply-To"]) == "<ordine-42@fornitore.example>"
    assert m.get_body().get_content().strip() == "Confermo, grazie."


async def test_gli_strumenti_non_vedono_le_caselle_di_altri(ambiente: Ambiente) -> None:
    ambiente.imap.aggiungi_account(HOST, CASELLA["utente"], CASELLA["password"])
    mario, anna = await accedi(ambiente, MARIO), await accedi(ambiente, ANNA, ip="198.51.100.9")
    gmail = await aggiungi(mario)
    claude_anna, _ = await _con_claude(ambiente, anna)
    assert await claude_anna.chiama("posta_caselle") == {"caselle": []}
    esito = (await claude_anna.richiesta("tools/call", {"name": "posta_leggi",
                                                        "arguments": {"casella": gmail["id"], "uid": "1"}}))["result"]
    assert esito["isError"] is True and "Casella non trovata" in esito["content"][0]["text"]


# ── funzioni pure del client IMAP e dei messaggi ──

def test_criteri_della_ricerca_imap() -> None:
    argomenti, letterale = criteri_imap(Criteri(testo="fattura", mittente="Ciao", dal=date(2026, 12, 1),
                                                al=date(2026, 12, 3), solo_non_lette=True))
    assert argomenti == ["SINCE", "01-Dec-2026", "BEFORE", "04-Dec-2026", "UNSEEN", "FROM", '"Ciao"', "TEXT",
                         '"fattura"']
    assert letterale is None
    argomenti, letterale = criteri_imap(Criteri(testo="perché"))
    assert argomenti == ["CHARSET", "UTF-8", "TEXT"] and letterale == "perché".encode()
    assert criteri_imap(Criteri()) == (["ALL"], None)
    assert data_imap(date(2026, 1, 5)) == "05-Jan-2026"


def test_cartelle_di_gmail_e_bozze() -> None:
    righe = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasChildren \\Noselect) "/" "[Gmail]"',
             b'(\\Drafts \\HasNoChildren) "/" "[Gmail]/Bozze"', b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Posta inviata"']
    cartelle = leggi_list(righe)
    assert [nome for _, nome in cartelle] == ["INBOX", "[Gmail]", "[Gmail]/Bozze", "[Gmail]/Posta inviata"]
    assert cartella_bozze(cartelle) == "[Gmail]/Bozze"
    assert cartella_bozze(leggi_list([b'(\\HasNoChildren) "." "INBOX.Drafts"'])) == "INBOX.Drafts"


def test_testo_da_html() -> None:
    assert testo_da_html("<style>p{}</style><p>Ciao&nbsp;Mario</p><br>a <i>presto</i>") == "Ciao\xa0Mario\n\na presto"


async def test_solo_server_con_indirizzi_pubblici() -> None:
    assert await host_pubblico("127.0.0.1", 993) is False
    assert await host_pubblico("10.1.2.3", 993) is False
    assert await host_pubblico("1.1.1.1", 993) is True
