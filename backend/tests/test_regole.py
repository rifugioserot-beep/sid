"""F4: regole sulla posta dettate a Claude (prova, aggiunta con la frase originale, giro sulla sola posta nuova,
azioni, registro cifrato, sospensione, isolamento) e azioni sui messaggi, col server IMAP finto."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.regole.motore import corrisponde, errore_regola
from tests.conftest import ANNA, MARIO, Ambiente, Persona, accedi, client_http
from tests.finti import OrologioFinto
from tests.imap_finto import messaggio
from tests.test_mcp import ClaudeMcp
from tests.test_oauth import IP_ANTHROPIC, collega
from tests.test_posta import CASELLA, HOST, aggiungi

ADESSO = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def orologio() -> OrologioFinto:
    return OrologioFinto(ADESSO)


def consegna(amb: Ambiente, da: str, oggetto: str, testo: str = "ciao") -> str:
    return amb.imap.consegna(HOST, CASELLA["utente"], messaggio(da=da, a=CASELLA["indirizzo"], oggetto=oggetto,
                                                                testo=testo, data=ADESSO - timedelta(hours=1)))


async def preparato(amb: Ambiente) -> tuple[Persona, dict, ClaudeMcp]:
    amb.imap.aggiungi_account(HOST, CASELLA["utente"], CASELLA["password"])
    mario = await accedi(amb, MARIO)
    casella = await aggiungi(mario)
    _, token = await collega(amb, mario)
    http = await amb.chiusure.enter_async_context(client_http(amb.app, ip=IP_ANTHROPIC))
    claude = ClaudeMcp(http, token["access_token"])
    await claude.inizia()
    return mario, casella, claude


def test_motore_delle_condizioni() -> None:
    da = "WuBook <noreply@notifiche.wubook.net>"
    assert corrisponde({"dominio": "wubook.net"}, da=da, oggetto="x")
    assert corrisponde({"mittente": "WUBOOK"}, da=da, oggetto="x")
    assert not corrisponde({"dominio": "book.net"}, da=da, oggetto="x")  # non basta la fine della parola
    assert corrisponde({"oggetto": "perche"}, da=da, oggetto="Perché no?")  # senza accenti né maiuscole
    assert not corrisponde({"testo": "fattura"}, da=da, oggetto="x", testo=None)
    assert not corrisponde({}, da=da, oggetto="x")
    assert errore_regola({}, "cestino", "") is not None
    assert errore_regola({"mittente": "x"}, "sposta", "") is not None
    assert errore_regola({"mittente": "x"}, "vola", "") is not None


async def test_regola_dettata_vale_solo_per_la_posta_nuova(ambiente: Ambiente) -> None:
    _, _, claude = await preparato(ambiente)
    vecchia = consegna(ambiente, "WuBook <noreply@wubook.net>", "Nuova prenotazione 1")  # prima della regola

    prova = await claude.chiama("regola_prova", {"dominio": "wubook.net"})
    assert prova["trovate"] == 1 and prova["esempi"][0]["oggetto"] == "Nuova prenotazione 1"
    regola = await claude.chiama("regola_aggiungi", {"frase": "cancella sempre le email che arrivano da WuBook",
                                                     "azione": "cestino", "dominio": "wubook.net"})
    assert regola["frase"] == "cancella sempre le email che arrivano da WuBook" and regola["attiva"] is True

    nuova = consegna(ambiente, "WuBook <noreply@wubook.net>", "Nuova prenotazione 2")
    amico = consegna(ambiente, "Amico <amico@example.com>", "Cena")
    assert await ambiente.servizi.regole.ciclo_una_volta() == 1
    assert ambiente.imap.messaggio_in(HOST, CASELLA["utente"], "INBOX", vecchia) is not None  # la vecchia resta
    assert ambiente.imap.messaggio_in(HOST, CASELLA["utente"], "INBOX", nuova) is None
    assert ambiente.imap.messaggio_in(HOST, CASELLA["utente"], "INBOX", amico) is not None
    assert len(ambiente.imap.messaggi(HOST, CASELLA["utente"], "[Gmail]/Cestino")) == 1
    assert await ambiente.servizi.regole.ciclo_una_volta() == 0  # già trattata: non si ripete

    (voce,) = (await claude.chiama("registro_azioni"))["azioni"]
    assert (voce["regola"], voce["oggetto"], voce["azione"], voce["esito"]) == (
        regola["frase"], "Nuova prenotazione 2", "cestino", "fatta")
    registro = await ambiente.servizi.db["registro_regole"].find_one({})
    assert "Nuova prenotazione 2" not in str(registro)  # mittente e oggetto cifrati
    assert (await claude.chiama("regole_elenco"))["regole"][0]["applicazioni"] == 1


async def test_etichetta_tiene_la_mail_in_arrivo_e_la_sospensione_ferma_la_regola(ambiente: Ambiente) -> None:
    mario, _, claude = await preparato(ambiente)
    regola = await claude.chiama("regola_aggiungi", {"frase": "segna come clienti le mail da booking",
                                                     "azione": "etichetta", "cartella": "Clienti",
                                                     "mittente": "booking"})
    uid = consegna(ambiente, "Booking.com <noreply@booking.com>", "Richiesta")
    assert await ambiente.servizi.regole.ciclo_una_volta() == 1
    assert ambiente.imap.messaggio_in(HOST, CASELLA["utente"], "INBOX", uid) is not None
    assert len(ambiente.imap.messaggi(HOST, CASELLA["utente"], "Clienti")) == 1

    assert (await claude.chiama("regola_sospendi", {"id": regola["id"], "attiva": False}))["attiva"] is False
    consegna(ambiente, "Booking.com <noreply@booking.com>", "Altra richiesta")
    assert await ambiente.servizi.regole.ciclo_una_volta() == 0
    elenco = (await mario.client.get("/api/regole")).json()
    assert elenco[0]["attiva"] is False


async def test_le_regole_di_un_utente_non_le_tocca_un_altro(ambiente: Ambiente) -> None:
    mario, _, claude = await preparato(ambiente)
    regola = await claude.chiama("regola_aggiungi", {"frase": "x", "azione": "letto", "mittente": "x"})
    anna = await accedi(ambiente, ANNA, ip="198.51.100.9")
    assert (await anna.client.delete(f"/api/regole/{regola['id']}")).status_code == 404
    assert (await anna.client.get("/api/regole")).json() == []
    assert (await mario.client.delete(f"/api/regole/{regola['id']}")).status_code == 204


async def test_posta_cestina_e_regola_senza_condizioni(ambiente: Ambiente) -> None:
    _, casella, claude = await preparato(ambiente)
    uid = consegna(ambiente, "Spam <spam@example.com>", "Offerta")
    esito = await claude.chiama("posta_cestina", {"casella": casella["id"], "uid": uid})
    assert esito["destinazione"] == "[Gmail]/Cestino"
    assert ambiente.imap.messaggio_in(HOST, CASELLA["utente"], "INBOX", uid) is None
    errore = (await claude.richiesta("tools/call", {"name": "regola_aggiungi", "arguments": {
        "frase": "cancella tutto", "azione": "cestino"}}))["result"]
    assert errore["isError"] is True and "almeno una condizione" in errore["content"][0]["text"]


async def test_riattivata_non_tocca_la_posta_arrivata_mentre_era_sospesa(ambiente: Ambiente) -> None:
    _, _, claude = await preparato(ambiente)
    regola = await claude.chiama("regola_aggiungi", {"frase": "cestina le newsletter", "azione": "cestino",
                                                     "oggetto": "newsletter"})
    await claude.chiama("regola_sospendi", {"id": regola["id"], "attiva": False})
    durante = consegna(ambiente, "Negozio <info@negozio.example>", "La newsletter di dicembre")
    await claude.chiama("regola_sospendi", {"id": regola["id"], "attiva": True})
    assert await ambiente.servizi.regole.ciclo_una_volta() == 0
    assert ambiente.imap.messaggio_in(HOST, CASELLA["utente"], "INBOX", durante) is not None
    dopo = consegna(ambiente, "Negozio <info@negozio.example>", "La newsletter di gennaio")
    assert await ambiente.servizi.regole.ciclo_una_volta() == 1
    assert ambiente.imap.messaggio_in(HOST, CASELLA["utente"], "INBOX", dopo) is None


async def test_server_che_rinumera_i_messaggi_fa_ripartire_dall_ultimo(ambiente: Ambiente) -> None:
    _, _, claude = await preparato(ambiente)
    for i in range(3):
        consegna(ambiente, "Amico <amico@example.com>", f"Cena {i}")
    await claude.chiama("regola_aggiungi", {"frase": "segna lette le mail di WuBook", "azione": "letto",
                                            "dominio": "wubook.net"})
    consegna(ambiente, "WuBook <noreply@wubook.net>", "Prima della migrazione")
    ambiente.imap.rinumera(HOST, CASELLA["utente"])  # UID da 1 e UIDVALIDITY nuovo: quella mail ora ha UID 4
    assert await ambiente.servizi.regole.ciclo_una_volta() == 0  # si riparte dall'ultimo, senza toccare nulla
    uid = consegna(ambiente, "WuBook <noreply@wubook.net>", "Dopo la migrazione")
    assert await ambiente.servizi.regole.ciclo_una_volta() == 1
    assert ambiente.imap.messaggio_in(HOST, CASELLA["utente"], "INBOX", uid).letto is True


async def test_il_testo_si_scarica_solo_se_mittente_e_oggetto_valgono(ambiente: Ambiente) -> None:
    _, _, claude = await preparato(ambiente)
    await claude.chiama("regola_aggiungi", {"frase": "metti in Fatture le fatture del fornitore",
                                            "azione": "sposta", "cartella": "Fatture",
                                            "mittente": "fornitore", "testo": "fattura"})
    consegna(ambiente, "Amico <amico@example.com>", "Ciao", testo="ti mando la fattura")
    consegna(ambiente, "Fornitore <ordini@fornitore.example>", "Ordine", testo="solo un ordine")
    uid = consegna(ambiente, "Fornitore <ordini@fornitore.example>", "Documento", testo="in allegato la fattura")
    ambiente.imap.operazioni.clear()
    assert await ambiente.servizi.regole.ciclo_una_volta() == 1
    assert ambiente.imap.operazioni.count("scarica") == 2  # non la mail dell'amico
    assert ambiente.imap.messaggio_in(HOST, CASELLA["utente"], "INBOX", uid) is None
    assert len(ambiente.imap.messaggi(HOST, CASELLA["utente"], "Fatture")) == 1


async def test_casella_giu_quando_nasce_la_regola(ambiente: Ambiente) -> None:
    _, _, claude = await preparato(ambiente)
    consegna(ambiente, "WuBook <noreply@wubook.net>", "Vecchia")
    ambiente.imap.cambia_password(HOST, CASELLA["utente"], "cambiata")
    regola = await claude.chiama("regola_aggiungi", {"frase": "x", "azione": "cestino", "dominio": "wubook.net"})
    assert regola["attiva"] is True  # la regola nasce lo stesso: il punto di partenza lo fissa il giro
    assert await ambiente.servizi.regole.ciclo_una_volta() == 0  # casella ancora giù: nessun errore che si propaga
    ambiente.imap.cambia_password(HOST, CASELLA["utente"], CASELLA["password"])
    assert await ambiente.servizi.regole.ciclo_una_volta() == 0  # fissa la partenza, la vecchia non si tocca
    consegna(ambiente, "WuBook <noreply@wubook.net>", "Nuova")
    assert await ambiente.servizi.regole.ciclo_una_volta() == 1
    assert len(ambiente.imap.messaggi(HOST, CASELLA["utente"], "INBOX")) == 1
