"""Le regole sulla posta: l'utente le detta a Claude (frase originale + condizioni + azione), sid le applica da solo
alla posta NUOVA della casella in arrivo, ogni 2 minuti (`compiti.py`), e scrive ogni azione nel registro.

- Quando una casella passa da nessuna regola attiva ad almeno una (regola nuova o riattivata) il punto di partenza va
  all'UID più alto: le mail già arrivate non si toccano (per vederle c'è `prova`, che non cambia nulla). Se in quel
  momento la casella non risponde, il punto si azzera e lo fissa il primo giro che la raggiunge.
- Se il server rinumera i messaggi (UIDVALIDITY cambiato, RFC 3501) si riparte dall'ultimo messaggio.
- Per una mail le regole si provano nell'ordine in cui sono state create; dopo un'azione che toglie la mail dalla
  posta in arrivo (cestino, sposta) le altre non servono più.
- Nel registro mittente e oggetto sono cifrati (legati all'utente): una copia del database non li mostra.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from bson import ObjectId
from bson.errors import InvalidId

from app.log_errori import registra_errore
from app.orologio import Orologio, adesso
from app.posta.imap import ClienteImap, Criteri, ErroreImap
from app.posta.messaggi import leggi_messaggio
from app.posta.servizio import ErrorePosta, ServizioPosta
from app.regole.motore import AZIONI_CHE_TOLGONO, CONDIZIONI, corrisponde, errore_regola, serve_testo, vale_senza_testo
from app.regole.repository import RepositoryRegole
from app.sicurezza.cifratura import Cifratura

log = logging.getLogger(__name__)

CARTELLA = "INBOX"
MASSIMO_PER_GIRO = 200
GIORNI_PROVA = 30


class ErroreRegole(Exception):
    """Regola non valida o operazione non possibile: il messaggio è per l'utente."""


def _pulite(condizioni: dict) -> dict:
    return {k: str(condizioni.get(k) or "").strip() for k in CONDIZIONI if str(condizioni.get(k) or "").strip()}


def _oid(valore: str) -> ObjectId | None:
    try:
        return ObjectId(valore)
    except (InvalidId, TypeError):
        return None


class ServizioRegole:
    def __init__(self, repo: RepositoryRegole, posta: ServizioPosta, imap: ClienteImap, cifratura: Cifratura, *,
                 orologio: Orologio = adesso):
        self._repo = repo
        self._posta = posta
        self._imap = imap
        self._cifratura = cifratura
        self._ora = orologio

    @staticmethod
    def _vista(d: dict) -> dict:
        return {"id": str(d["_id"]), "frase": d["frase"], "condizioni": d["condizioni"], "azione": d["azione"],
                "cartella": d.get("cartella", ""), "casella_id": str(d["casella_id"]) if d.get("casella_id") else None,
                "attiva": d["attiva"], "creato_il": d["creato_il"], "applicazioni": d.get("applicazioni", 0),
                "ultima_il": d.get("ultima_il")}

    async def _punto_di_partenza(self, doc: dict) -> None:
        punto = await self._imap.punto(self._posta.connessione(doc), cartella=CARTELLA)
        await self._posta.imposta_partenza(doc, punto.uid, punto.uidvalidity)

    async def _riparti(self, utente_id: ObjectId, caselle: list[dict], *, esclusa: ObjectId | None = None) -> None:
        """Il punto di partenza delle caselle che non hanno altre regole attive va all'ultimo messaggio: la posta
        arrivata mentre nessuna regola era attiva non si tocca. Se la casella non risponde lo fissa il giro."""
        attive = [r for r in await self._repo.di(utente_id) if r["attiva"] and r["_id"] != esclusa]
        for doc in caselle:
            if doc.get("ultimo_uid") is not None and any(r.get("casella_id") in (None, doc["_id"]) for r in attive):
                continue
            try:
                await self._punto_di_partenza(doc)
            except ErroreImap:
                await self._posta.imposta_partenza(doc, None, None)

    async def aggiungi(self, utente_id: ObjectId, *, frase: str, condizioni: dict, azione: str, cartella: str = "",
                       casella_id: str = "") -> dict:
        condizioni = _pulite(condizioni)
        errore = errore_regola(condizioni, azione, cartella)
        if errore:
            raise ErroreRegole(errore)
        try:
            caselle = ([await self._posta.casella_di(utente_id, casella_id)] if casella_id
                       else await self._posta.caselle_doc(utente_id))
        except ErrorePosta as e:
            raise ErroreRegole(str(e)) from e
        if not caselle:
            raise ErroreRegole("Non hai ancora collegato caselle di posta: aggiungile nel gestionale di sid.")
        await self._riparti(utente_id, caselle)
        doc = {"_id": ObjectId(), "utente_id": utente_id, "frase": frase.strip()[:500], "condizioni": condizioni,
               "azione": azione, "cartella": cartella.strip(), "casella_id": caselle[0]["_id"] if casella_id else None,
               "attiva": True, "creato_il": self._ora(), "applicazioni": 0}
        await self._repo.aggiungi(doc)
        return self._vista(doc)

    async def elenco(self, utente_id: ObjectId) -> list[dict]:
        return [self._vista(d) for d in await self._repo.di(utente_id)]

    async def imposta_attiva(self, utente_id: ObjectId, regola_id: str, attiva: bool) -> bool:
        oid = _oid(regola_id)
        regola = next((r for r in await self._repo.di(utente_id) if r["_id"] == oid), None)
        if regola is None:
            return False
        if attiva and not regola["attiva"]:
            caselle = await self._posta.caselle_doc(utente_id)
            await self._riparti(utente_id, [d for d in caselle if regola.get("casella_id") in (None, d["_id"])],
                                esclusa=oid)
        return await self._repo.imposta_attiva(utente_id, oid, attiva)

    async def elimina(self, utente_id: ObjectId, regola_id: str) -> bool:
        oid = _oid(regola_id)
        return oid is not None and await self._repo.togli(utente_id, oid)

    def _cifra(self, utente_id: ObjectId, testo: str) -> str:
        return self._cifratura.cifra(testo or "", contesto=f"registro_regole:{utente_id}")

    def _decifra(self, utente_id: ObjectId, valore: str) -> str:
        return self._cifratura.decifra(valore, contesto=f"registro_regole:{utente_id}") if valore else ""

    async def registro(self, utente_id: ObjectId, limite: int = 30) -> list[dict]:
        frasi = {d["_id"]: d["frase"] for d in await self._repo.di(utente_id)}
        voci = await self._repo.registro_di(utente_id, max(1, min(limite, 100)))
        return [{"il": v["il"], "regola": frasi.get(v["regola_id"], "(regola tolta)"), "uid": v["uid"],
                 "da": self._decifra(utente_id, v.get("da", "")),
                 "oggetto": self._decifra(utente_id, v.get("oggetto", "")), "azione": v["azione"],
                 "destinazione": v.get("destinazione", ""), "esito": v["esito"], "errore": v.get("errore")}
                for v in voci]

    async def prova(self, utente_id: ObjectId, *, condizioni: dict, casella_id: str = "") -> dict:
        """Le mail degli ultimi 30 giorni che la regola avrebbe preso (nessuna mail viene toccata)."""
        condizioni = _pulite(condizioni)
        if not condizioni:
            raise ErroreRegole("Serve almeno una condizione: mittente, dominio, oggetto o testo.")
        criteri = Criteri(mittente=condizioni.get("mittente") or condizioni.get("dominio", ""),
                          testo=condizioni.get("testo") or condizioni.get("oggetto", ""),
                          dal=self._ora().date() - timedelta(days=GIORNI_PROVA))
        try:
            risultati = await self._posta.cerca(utente_id, criteri, casella_id=casella_id, limite=50)
        except ErrorePosta as e:
            raise ErroreRegole(str(e)) from e
        # Il testo l'ha già cercato il server (TEXT): qui si ricontrollano mittente, dominio e oggetto
        senza_testo = {k: v for k, v in condizioni.items() if k != "testo"}
        trovate = [r for r in risultati if "errore" not in r
                   and (not senza_testo or corrisponde(senza_testo, da=r["da"], oggetto=r["oggetto"]))]
        return {"giorni": GIORNI_PROVA, "trovate": len(trovate), "esempi": trovate[:10],
                "nota": "Le regole valgono solo per la posta che arriva dopo averle aggiunte."}

    # ── il giro periodico ──

    async def ciclo_una_volta(self) -> int:
        """Applica le regole attive alla posta nuova di tutte le caselle interessate: le azioni fatte."""
        per_utente: dict[ObjectId, list[dict]] = {}
        for r in await self._repo.attive():
            per_utente.setdefault(r["utente_id"], []).append(r)
        fatte = 0
        for utente_id, regole in per_utente.items():
            for doc in await self._posta.caselle_doc(utente_id):
                sue = [r for r in regole if r.get("casella_id") in (None, doc["_id"])]
                if not sue:
                    continue
                try:
                    if doc.get("ultimo_uid") is None:
                        await self._punto_di_partenza(doc)
                        continue
                    fatte += await self._giro_casella(doc, sue)
                except ErroreImap as e:  # casella giù o password cambiata: riprova al giro dopo
                    log.warning("Regole: casella %s non raggiungibile in questo giro (%s)", doc["_id"],
                                type(e).__name__)
                except Exception as e:  # un guasto su una casella non ferma le regole delle altre
                    registra_errore(log, logging.ERROR, "Regole: giro della casella %s non riuscito", doc["_id"],
                                    errore=e)
        return fatte

    async def _giro_casella(self, doc: dict, regole: list[dict]) -> int:
        conn = self._posta.connessione(doc)
        nuove = await self._imap.nuove(conn, cartella=CARTELLA, dopo_uid=doc["ultimo_uid"], limite=MASSIMO_PER_GIRO)
        if nuove.uidvalidity != doc.get("uidvalidity"):
            # Il server ha rinumerato i messaggi: gli UID salvati non valgono più, si riparte dall'ultimo
            await self._punto_di_partenza(doc)
            return 0
        fatte, massimo = 0, doc["ultimo_uid"]
        for m in sorted(nuove.messaggi, key=lambda m: int(m.uid)):
            testo: str | None = None
            for r in regole:
                # Prima mittente, dominio e oggetto: il messaggio si scarica solo se serve davvero il testo
                if not vale_senza_testo(r["condizioni"], da=m.da, oggetto=m.oggetto):
                    continue
                if serve_testo(r["condizioni"]):
                    if testo is None:
                        grezzo = await self._imap.scarica(conn, cartella=CARTELLA, uid=m.uid)
                        testo = leggi_messaggio(grezzo).testo if grezzo else ""
                    if not corrisponde(r["condizioni"], da=m.da, oggetto=m.oggetto, testo=testo):
                        continue
                ora = self._ora()
                voce = {"utente_id": doc["utente_id"], "regola_id": r["_id"], "casella_id": doc["_id"], "uid": m.uid,
                        "da": self._cifra(doc["utente_id"], m.da), "oggetto": self._cifra(doc["utente_id"], m.oggetto),
                        "azione": r["azione"], "il": ora}
                try:
                    voce["destinazione"] = await self._imap.azione(conn, cartella=CARTELLA, uid=m.uid,
                                                                   tipo=r["azione"], destinazione=r.get("cartella", ""))
                    voce["esito"] = "fatta"
                    await self._repo.conta_applicazione(r["_id"], ora)
                    fatte += 1
                except ErroreImap as e:
                    voce |= {"esito": "errore", "errore": str(e)}
                await self._repo.registra(voce)
                if voce["esito"] == "fatta" and r["azione"] in AZIONI_CHE_TOLGONO:
                    break
            massimo = max(massimo, int(m.uid))
        if massimo != doc["ultimo_uid"]:
            await self._posta.imposta_partenza(doc, massimo, nuove.uidvalidity)
        return fatte
