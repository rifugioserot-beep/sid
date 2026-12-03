"""WuBook in sid: le strutture dell'utente (chiave KAPI cifrata), disponibilità e prezzi delle camere, prenotazioni.

Regole come il booking di RS (`wubook/booking_service.search_availability`): si propone solo il prodotto la cui
occupazione è ESATTAMENTE quella chiesta, nel rispetto delle restrizioni di `regole.py`; i listini con «OTA» nel nome
(commissione dei portali dentro il prezzo) restano fuori. KAPI limita le chiamate per struttura, e il limite è
condiviso con RS: una struttura e un listino alla volta, dati statici in cache 6 ore, valori dei listini 2 minuti,
clienti 6 ore (cache iniettata, `app/cache.py`).
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from bson import ObjectId
from bson.errors import InvalidId

from app.cache import CacheMemoria
from app.orologio import Orologio, adesso
from app.sicurezza.cifratura import Cifratura
from app.wubook.kapi import ClienteKapi, ErroreWuBook
from app.wubook.regole import (
    camere_libere,
    giorni_da_chiedere,
    motivo_non_prenotabile,
    occupazione_combacia,
    prezzi_notti,
    totale,
)
from app.wubook.repository import RepositoryStruttureWuBook

FUSO = ZoneInfo("Europe/Rome")
TTL_STATICI = timedelta(hours=6)
TTL_VALORI = timedelta(minutes=2)
TTL_CLIENTI = timedelta(hours=6)
MASSIMO_NOTTI = 30
MASSIMO_GIORNI_PRENOTAZIONI = 62
MASSIMO_CLIENTI = 30  # nomi letti per richiesta: un cliente è una chiamata a KAPI
_LISTINO_OTA = re.compile(r"\bota\b", re.IGNORECASE)


def _iso_da_eu(valore: str) -> str:
    try:
        return datetime.strptime(valore, "%d/%m/%Y").date().isoformat()
    except (TypeError, ValueError):
        return valore or ""


class ServizioWuBook:
    def __init__(self, repo: RepositoryStruttureWuBook, cifratura: Cifratura, http: httpx.AsyncClient,
                 cache: CacheMemoria, *, orologio: Orologio = adesso, attesa_riprova_s: float = 2.0):
        self._repo = repo
        self._cifratura = cifratura
        self._http = http
        self._cache = cache
        self._ora = orologio
        self._attesa = attesa_riprova_s

    # ── strutture (gestionale) ──

    @staticmethod
    def _contesto(utente_id: ObjectId, struttura_id: ObjectId) -> str:
        return f"wubook.chiave:{utente_id}:{struttura_id}"

    def _kapi(self, chiave: str) -> ClienteKapi:
        return ClienteKapi(self._http, chiave, attesa_riprova_s=self._attesa)

    def _kapi_di(self, doc: dict) -> ClienteKapi:
        return self._kapi(self._cifratura.decifra(doc["chiave"], contesto=self._contesto(doc["utente_id"], doc["_id"])))

    @staticmethod
    def _vista(doc: dict) -> dict:
        return {"id": str(doc["_id"]), "nome": doc["nome"], "creato_il": doc["creato_il"]}

    async def aggiungi(self, utente_id: ObjectId, nome: str, chiave: str) -> dict:
        await self._kapi(chiave.strip()).listini()  # la prova: una chiave sbagliata dà ErroreWuBook
        struttura_id = ObjectId()
        doc = {"_id": struttura_id, "utente_id": utente_id, "nome": nome.strip(), "creato_il": self._ora(),
               "chiave": self._cifratura.cifra(chiave.strip(), contesto=self._contesto(utente_id, struttura_id))}
        await self._repo.aggiungi(doc)
        return self._vista(doc)

    async def elenco(self, utente_id: ObjectId) -> list[dict]:
        return [self._vista(d) for d in await self._repo.di(utente_id)]

    async def togli(self, utente_id: ObjectId, struttura_id: str) -> bool:
        try:
            oid = ObjectId(struttura_id)
        except (InvalidId, TypeError):
            return False
        self._cache.togli_prefisso(("wubook", str(oid)))
        return await self._repo.togli(utente_id, oid)

    async def _strutture(self, utente_id: ObjectId, struttura_id: str) -> list[dict]:
        if struttura_id:
            try:
                doc = await self._repo.una(utente_id, ObjectId(struttura_id))
            except (InvalidId, TypeError):
                doc = None
            if doc is None:
                raise ErroreWuBook("Struttura WuBook non trovata: usa l'id indicato nei risultati o nel gestionale.")
            return [doc]
        strutture = await self._repo.di(utente_id)
        if not strutture:
            raise ErroreWuBook("Non hai ancora collegato strutture WuBook: aggiungi la chiave API nel gestionale "
                               "di sid.")
        return strutture

    # ── dati con cache (un passo alla volta per struttura) ──

    async def _statici(self, doc: dict, kapi: ClienteKapi) -> dict:
        chiave = ("wubook", str(doc["_id"]), "statici")
        dati = self._cache.leggi(chiave)
        if dati is None:
            tipologie = await kapi.tipologie()
            dati = {"tipologie": {t.get("id"): t.get("name", "") for t in tipologie},
                    "prodotti": await kapi.prodotti(), "listini": await kapi.listini()}
            self._cache.scrivi(chiave, dati, durata=TTL_STATICI)
        return dati  # type: ignore[return-value]

    async def _valori(self, doc: dict, kapi: ClienteKapi, listino_id: int, arrivo: date, giorni: int) -> dict:
        chiave = ("wubook", str(doc["_id"]), "valori", listino_id, arrivo.isoformat(), giorni)
        valori = self._cache.leggi(chiave)
        if valori is None:
            valori = await kapi.valori_listino(listino_id, arrivo, giorni)
            self._cache.scrivi(chiave, valori, durata=TTL_VALORI)
        return valori  # type: ignore[return-value]

    async def _cliente(self, doc: dict, kapi: ClienteKapi, cliente_id: int) -> dict:
        chiave = ("wubook", str(doc["_id"]), "cliente", cliente_id)
        dati = self._cache.leggi(chiave)
        if dati is None:
            dati = await kapi.cliente(cliente_id)
            self._cache.scrivi(chiave, dati, durata=TTL_CLIENTI)
        return dati  # type: ignore[return-value]

    def _tempo_all_arrivo(self, arrivo: date) -> dict:
        adesso_roma = self._ora().astimezone(FUSO)
        mezzanotte = datetime(arrivo.year, arrivo.month, arrivo.day, tzinfo=FUSO)
        return {"ore_all_arrivo": (mezzanotte - adesso_roma).total_seconds() / 3600,
                "giorni_all_arrivo": (arrivo - adesso_roma.date()).days}

    # ── disponibilità e prezzi ──

    async def disponibilita(self, utente_id: ObjectId, arrivo: date, partenza: date, ospiti: dict, *,
                            struttura_id: str = "") -> list[dict]:
        notti = (partenza - arrivo).days
        if not 1 <= notti <= MASSIMO_NOTTI:
            raise ErroreWuBook(f"La partenza deve essere da 1 a {MASSIMO_NOTTI} notti dopo l'arrivo.")
        if arrivo < self._ora().astimezone(FUSO).date():
            raise ErroreWuBook("La data di arrivo è già passata.")
        if sum(int(v or 0) for v in ospiti.values()) < 1:
            raise ErroreWuBook("Serve almeno un ospite.")
        risultati = []
        for doc in await self._strutture(utente_id, struttura_id):
            base = {"struttura": doc["nome"], "struttura_id": str(doc["_id"]), "arrivo": arrivo.isoformat(),
                    "partenza": partenza.isoformat(), "notti": notti}
            try:
                base["opzioni"] = await self._opzioni(doc, arrivo, notti, ospiti)
            except ErroreWuBook as e:
                base["errore"] = str(e)
            risultati.append(base)
        return risultati

    async def _opzioni(self, doc: dict, arrivo: date, notti: int, ospiti: dict) -> list[dict]:
        kapi = self._kapi_di(doc)
        statici = await self._statici(doc, kapi)
        listini = [r for r in statici["listini"] if r.get("id") and not _LISTINO_OTA.search(r.get("name") or "")]
        prodotti = [p for p in statici["prodotti"] if occupazione_combacia(p.get("occupancy"), ospiti)]
        if not prodotti:
            return []
        tempo = self._tempo_all_arrivo(arrivo)
        valori = {}
        for listino in listini:  # uno alla volta: KAPI limita le chiamate per struttura
            valori[listino["id"]] = await self._valori(doc, kapi, listino["id"], arrivo, giorni_da_chiedere(notti))
        opzioni = []
        for prodotto in prodotti:
            tipologia = statici["tipologie"].get(prodotto.get("id_zak_room_type")) or prodotto.get("rname") or "Camera"
            for listino in listini:
                giorni = valori[listino["id"]].get(str(prodotto.get("id"))) or []
                if motivo_non_prenotabile(giorni, notti, **tempo):
                    continue
                prezzi = prezzi_notti(giorni, notti)
                opzioni.append({"tipologia": tipologia, "listino": listino.get("name", ""),
                                "trattamento": listino.get("board", ""), "prezzi_notti": prezzi,
                                "totale": totale(prezzi), "valuta": listino.get("currency") or "EUR",
                                "camere_libere": camere_libere(giorni, notti)})
        return sorted(opzioni, key=lambda o: (o["totale"], o["tipologia"]))

    # ── prenotazioni ──

    async def prenotazioni(self, utente_id: ObjectId, dal: date, al: date, *, struttura_id: str = "") -> list[dict]:
        if al < dal or (al - dal).days > MASSIMO_GIORNI_PRENOTAZIONI:
            raise ErroreWuBook(f"L'intervallo degli arrivi va da 1 a {MASSIMO_GIORNI_PRENOTAZIONI} giorni.")
        risultati = []
        for doc in await self._strutture(utente_id, struttura_id):
            base = {"struttura": doc["nome"], "struttura_id": str(doc["_id"]), "arrivi_dal": dal.isoformat(),
                    "arrivi_al": al.isoformat()}
            try:
                base["prenotazioni"] = await self._prenotazioni_di(doc, dal, al)
            except ErroreWuBook as e:
                base["errore"] = str(e)
            risultati.append(base)
        return risultati

    async def _prenotazioni_di(self, doc: dict, dal: date, al: date) -> list[dict]:
        kapi = self._kapi_di(doc)
        tipologie = (await self._statici(doc, kapi))["tipologie"]
        elenco = []
        for i, res in enumerate(sorted(await kapi.prenotazioni(dal, al),
                                       key=lambda r: [_iso_da_eu(c.get("dfrom", "")) for c in r.get("rooms") or []])):
            camere = res.get("rooms") or []
            occupazioni = [c.get("occupancy") or {} for c in camere]
            cliente = ""
            if res.get("booker") and i < MASSIMO_CLIENTI:
                dati = await self._cliente(doc, kapi, res["booker"])
                cliente = f"{dati.get('nome', '')} {dati.get('cognome', '')}".strip()
            prezzo = res.get("price") or {}
            elenco.append({
                "codice": res.get("id_human", ""), "stato": res.get("status", ""), "cliente": cliente,
                "arrivo": min((_iso_da_eu(c.get("dfrom", "")) for c in camere), default=""),
                "partenza": max((_iso_da_eu(c.get("dto", "")) for c in camere), default=""),
                "camere": [tipologie.get(c.get("id_zak_room_type")) or f"camera {c.get('id_zak_room', '')}".strip()
                           for c in camere],
                "adulti": sum(int(o.get("adults") or 0) for o in occupazioni),
                "bambini": sum(int(o.get(k) or 0) for o in occupazioni for k in ("children", "teens", "babies")),
                "totale": prezzo.get("total", 0), "pagato": (res.get("payment") or {}).get("amount", 0),
                "canale": (res.get("origin") or {}).get("channel") or "diretta",
            })
        return elenco
