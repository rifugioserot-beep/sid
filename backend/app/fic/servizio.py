"""Fatture in Cloud in sid: aziende collegate col token dell'utente (cifrato), fatture ricevute ed emesse, dettaglio con
il link al documento (PDF o XML, valido 7 giorni). Sempre per un utente; più aziende interrogate una alla volta."""
from __future__ import annotations

from datetime import date

import httpx
from bson import ObjectId
from bson.errors import InvalidId

from app.fic.client import ClienteFic, ErroreFic, testo_q
from app.fic.repository import RepositoryAziendeFic
from app.orologio import Orologio, adesso
from app.sicurezza.cifratura import Cifratura

MASSIMO_RISULTATI = 50
VALIDITA_LINK_GIORNI = 7


def _oid(valore: str) -> ObjectId:
    try:
        return ObjectId(valore)
    except (InvalidId, TypeError) as e:
        raise ErroreFic("Azienda non trovata: usa l'id indicato nei risultati o nel gestionale.") from e


def filtro(*, campo_nome: str, nome: str = "", testo: str = "", dal: date | None = None,
           al: date | None = None) -> str:
    """Il filtro `q` di Fatture in Cloud: nome (contiene), descrizione (contiene), date comprese."""
    parti = []
    if nome:
        parti.append(f"{campo_nome} like {testo_q('%' + nome + '%')}")
    if testo:
        parti.append(f"description like {testo_q('%' + testo + '%')}")
    if dal:
        parti.append(f"date >= '{dal.isoformat()}'")
    if al:
        parti.append(f"date <= '{al.isoformat()}'")
    return " and ".join(parti)


class ServizioFic:
    def __init__(self, repo: RepositoryAziendeFic, cifratura: Cifratura, http: httpx.AsyncClient, *,
                 orologio: Orologio = adesso):
        self._repo = repo
        self._cifratura = cifratura
        self._http = http
        self._ora = orologio

    @staticmethod
    def _contesto(utente_id: ObjectId, doc_id: ObjectId) -> str:
        return f"fic.token:{utente_id}:{doc_id}"

    def _cliente(self, doc: dict) -> ClienteFic:
        token = self._cifratura.decifra(doc["token"], contesto=self._contesto(doc["utente_id"], doc["_id"]))
        return ClienteFic(self._http, token)

    @staticmethod
    def _vista(doc: dict) -> dict:
        return {"id": str(doc["_id"]), "nome": doc["nome"], "azienda_id": doc["azienda_id"],
                "creato_il": doc["creato_il"]}

    # ── gestionale ──

    async def collega(self, utente_id: ObjectId, token: str) -> list[dict]:
        token = token.strip()
        aziende = await ClienteFic(self._http, token).aziende()
        if not aziende:
            raise ErroreFic("Il token non vede nessuna azienda: in Fatture in Cloud scegli l'azienda quando colleghi "
                            "l'applicazione.")
        for azienda in aziende:
            nuovo_id = ObjectId()
            campi = {"nome": azienda["nome"], "creato_il": self._ora()}
            doc_id = await self._repo.salva(utente_id, azienda["id"], campi, nuovo_id=nuovo_id)
            await self._repo.salva(utente_id, azienda["id"], {
                "token": self._cifratura.cifra(token, contesto=self._contesto(utente_id, doc_id))}, nuovo_id=nuovo_id)
        return await self.elenco(utente_id)

    async def elenco(self, utente_id: ObjectId) -> list[dict]:
        return [self._vista(d) for d in await self._repo.di(utente_id)]

    async def togli(self, utente_id: ObjectId, doc_id: str) -> bool:
        try:
            return await self._repo.togli(utente_id, ObjectId(doc_id))
        except (InvalidId, TypeError):
            return False

    async def _aziende(self, utente_id: ObjectId, azienda: str) -> list[dict]:
        if azienda:
            doc = await self._repo.una(utente_id, _oid(azienda))
            if doc is None:
                raise ErroreFic("Azienda non trovata: usa l'id indicato nei risultati o nel gestionale.")
            return [doc]
        docs = await self._repo.di(utente_id)
        if not docs:
            raise ErroreFic("Non hai ancora collegato Fatture in Cloud: aggiungi il token nel gestionale di sid.")
        return docs

    # ── strumenti MCP ──

    async def ricevute(self, utente_id: ObjectId, *, fornitore: str = "", testo: str = "", dal: date | None = None,
                       al: date | None = None, limite: int = 20, azienda: str = "") -> list[dict]:
        q = filtro(campo_nome="entity.name", nome=fornitore, testo=testo, dal=dal, al=al)
        risultati = []
        for doc in await self._aziende(utente_id, azienda):
            base = {"azienda": doc["nome"], "azienda_id": str(doc["_id"])}
            try:
                base["fatture"] = [{
                    "id": d.get("id"), "fornitore": (d.get("entity") or {}).get("name", ""), "data": d.get("date"),
                    "numero": d.get("invoice_number"), "descrizione": d.get("description"),
                    "imponibile": d.get("amount_net"), "iva": d.get("amount_vat"), "totale": d.get("amount_gross"),
                    "scadenza": d.get("next_due_date"),
                } for d in await self._cliente(doc).ricevute(doc["azienda_id"], q=q,
                                                              per_pagina=max(1, min(limite, MASSIMO_RISULTATI)))]
            except ErroreFic as e:
                base["errore"] = str(e)
            risultati.append(base)
        return risultati

    async def emesse(self, utente_id: ObjectId, *, cliente: str = "", dal: date | None = None,
                     al: date | None = None, limite: int = 20, azienda: str = "") -> list[dict]:
        q = filtro(campo_nome="entity.name", nome=cliente, dal=dal, al=al)
        risultati = []
        for doc in await self._aziende(utente_id, azienda):
            base = {"azienda": doc["nome"], "azienda_id": str(doc["_id"])}
            try:
                base["fatture"] = [{
                    "id": d.get("id"), "numero": f"{d.get('number') or ''}{d.get('numeration') or ''}",
                    "data": d.get("date"), "cliente": (d.get("entity") or {}).get("name", ""),
                    "oggetto": d.get("subject"), "imponibile": d.get("amount_net"), "totale": d.get("amount_gross"),
                    "scadenza": d.get("next_due_date"), "pdf": d.get("url"),
                } for d in await self._cliente(doc).emesse(doc["azienda_id"], q=q,
                                                            per_pagina=max(1, min(limite, MASSIMO_RISULTATI)))]
            except ErroreFic as e:
                base["errore"] = str(e)
            risultati.append(base)
        return risultati

    async def documento(self, utente_id: ObjectId, azienda: str, tipo: str, documento_id: int) -> dict:
        if tipo not in {"ricevuta", "emessa"}:
            raise ErroreFic("Il tipo del documento è «ricevuta» o «emessa».")
        doc = (await self._aziende(utente_id, azienda))[0]
        cliente = self._cliente(doc)
        if tipo == "ricevuta":
            d = await cliente.ricevuta(doc["azienda_id"], documento_id)
            link = d.get("attachment_url")
        else:
            d = await cliente.emessa(doc["azienda_id"], documento_id)
            link = d.get("url") or d.get("attachment_url")
        return {"azienda": doc["nome"], "tipo": tipo, "id": d.get("id"),
                "controparte": (d.get("entity") or {}).get("name", ""), "data": d.get("date"),
                "numero": d.get("invoice_number") or f"{d.get('number') or ''}{d.get('numeration') or ''}",
                "totale": d.get("amount_gross"), "descrizione": d.get("description") or d.get("subject"),
                "link": link, "valido_giorni": VALIDITA_LINK_GIORNI if link else None}
