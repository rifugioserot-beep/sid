"""Client REST di Fatture in Cloud (API v2) per sid, in sola lettura: aziende del token, fatture ricevute, fatture
emesse, dettaglio con il link al documento.

Dalla documentazione ufficiale (developers.fattureincloud.it, letta il 03/12/2026): base `https://api-v2.fattureincloud.it`,
`Authorization: Bearer <token>`; liste paginate `{data, current_page, last_page, …}`; `fields` per scegliere i campi,
`sort=-date`, filtro `q` (`entity.name like '%x%' and date >= 'AAAA-MM-GG'`). Fatture ricevute: `type=expense`; il
dettaglio di una ricevuta ha `attachment_url`, quello di un'emessa `url` (link validi 7 giorni). Token «manuale» da
Impostazioni → Applicazioni collegate: non scade. Stesso schema di RS (`fattura/`, che usa l'SDK ufficiale).
"""
from __future__ import annotations

import httpx

FIC = "https://api-v2.fattureincloud.it"
CAMPI_RICEVUTE = "id,date,entity,amount_net,amount_vat,amount_gross,description,invoice_number,next_due_date"
CAMPI_EMESSE = "id,date,entity,number,numeration,amount_net,amount_vat,amount_gross,subject,next_due_date,url"


class ErroreFic(Exception):
    """Fatture in Cloud ha risposto con un errore o non risponde: il messaggio è per l'utente."""


def testo_q(valore: str) -> str:
    """Un testo dentro il filtro `q`, tra apici e con gli apici protetti."""
    return "'" + valore.replace("\\", "\\\\").replace("'", "\\'") + "'"


class ClienteFic:
    def __init__(self, http: httpx.AsyncClient, token: str):
        self._http = http
        self._token = token

    async def _get(self, percorso: str, parametri: dict | None = None) -> dict:
        try:
            r = await self._http.get(f"{FIC}{percorso}", params=parametri or {}, timeout=20,
                                     headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"})
        except httpx.HTTPError as e:
            raise ErroreFic("Fatture in Cloud non risponde: riprova tra poco.") from e
        if r.status_code == 401:
            raise ErroreFic("Fatture in Cloud non accetta il token: ricollegalo nel gestionale di sid.")
        if r.status_code == 403:
            raise ErroreFic("Il token di Fatture in Cloud non ha i permessi per questi documenti (servono «Documenti "
                            "ricevuti» e «Fatture» in lettura).")
        if r.status_code == 404:
            raise ErroreFic("Documento non trovato su Fatture in Cloud.")
        if r.status_code >= 400:
            raise ErroreFic(f"Fatture in Cloud ha risposto con un errore (HTTP {r.status_code}).")
        try:
            return r.json()
        except ValueError as e:
            raise ErroreFic("Fatture in Cloud ha risposto in modo inatteso.") from e

    async def aziende(self) -> list[dict]:
        dati = (await self._get("/user/companies")).get("data") or {}
        return [{"id": a.get("id"), "nome": a.get("name", "")} for a in dati.get("companies") or [] if a.get("id")]

    async def ricevute(self, azienda_id: int, *, q: str, per_pagina: int) -> list[dict]:
        parametri = {"type": "expense", "fields": CAMPI_RICEVUTE, "sort": "-date", "per_page": per_pagina, "page": 1}
        if q:
            parametri["q"] = q
        return list((await self._get(f"/c/{azienda_id}/received_documents", parametri)).get("data") or [])

    async def emesse(self, azienda_id: int, *, q: str, per_pagina: int) -> list[dict]:
        parametri = {"type": "invoice", "fields": CAMPI_EMESSE, "sort": "-date", "per_page": per_pagina, "page": 1}
        if q:
            parametri["q"] = q
        return list((await self._get(f"/c/{azienda_id}/issued_documents", parametri)).get("data") or [])

    async def ricevuta(self, azienda_id: int, documento_id: int) -> dict:
        return (await self._get(f"/c/{azienda_id}/received_documents/{documento_id}")).get("data") or {}

    async def emessa(self, azienda_id: int, documento_id: int) -> dict:
        return (await self._get(f"/c/{azienda_id}/issued_documents/{documento_id}")).get("data") or {}
