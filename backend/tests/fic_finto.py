"""Fatture in Cloud finto per i test (host api-v2.fattureincloud.it): aziende per token, fatture ricevute ed emesse;
il filtro `q` si applica per il nome della controparte (like) e le date; `richieste` registra i parametri ricevuti."""
from __future__ import annotations

import re

import httpx

_LIKE = re.compile(r"entity\.name like '%(.*?)%'")
_DAL = re.compile(r"date >= '([\d-]+)'")
_AL = re.compile(r"date <= '([\d-]+)'")


class FicFinto:
    def __init__(self) -> None:
        self.token: dict[str, list[dict]] = {}       # token → aziende [{id, name}]
        self.ricevute: dict[int, list[dict]] = {}    # azienda → documenti
        self.emesse: dict[int, list[dict]] = {}
        self.richieste: list[dict] = []

    def per_host(self) -> dict[str, httpx.AsyncBaseTransport]:
        return {"api-v2.fattureincloud.it": httpx.MockTransport(self._gestisci)}

    def _gestisci(self, richiesta: httpx.Request) -> httpx.Response:
        token = richiesta.headers.get("authorization", "").removeprefix("Bearer ")
        aziende = self.token.get(token)
        if aziende is None:
            return httpx.Response(401, json={"error": {"message": "Unauthorized"}})
        parametri = dict(richiesta.url.params)
        self.richieste.append({"percorso": richiesta.url.path, **parametri})
        percorso = richiesta.url.path
        if percorso == "/user/companies":
            return httpx.Response(200, json={"data": {"companies": aziende}})
        trovato = re.fullmatch(r"/c/(\d+)/(received|issued)_documents(?:/(\d+))?", percorso)
        if not trovato or int(trovato.group(1)) not in {a["id"] for a in aziende}:
            return httpx.Response(404, json={})
        documenti = (self.ricevute if trovato.group(2) == "received" else self.emesse).get(int(trovato.group(1)), [])
        if trovato.group(3):
            doc = next((d for d in documenti if d["id"] == int(trovato.group(3))), None)
            return httpx.Response(200, json={"data": doc}) if doc else httpx.Response(404, json={})
        q = parametri.get("q", "")
        if (nome := _LIKE.search(q)) is not None:
            documenti = [d for d in documenti if nome.group(1).lower() in d["entity"]["name"].lower()]
        if (dal := _DAL.search(q)) is not None:
            documenti = [d for d in documenti if d["date"] >= dal.group(1)]
        if (al := _AL.search(q)) is not None:
            documenti = [d for d in documenti if d["date"] <= al.group(1)]
        documenti = sorted(documenti, key=lambda d: d["date"], reverse=True)[: int(parametri.get("per_page", 50))]
        return httpx.Response(200, json={"data": documenti, "current_page": 1, "last_page": 1})
