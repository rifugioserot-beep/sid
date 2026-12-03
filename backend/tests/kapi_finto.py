"""WuBook KAPI finto per i test (trasporto httpx per l'host kapi.wubook.net): strutture per chiave API con tipologie,
prodotti, listini, valori per giorno, prenotazioni e clienti; `troppe` = quante risposte «Too many requests per
property» dare prima di rispondere davvero; `chiamate` = i percorsi chiamati, nell'ordine."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from urllib.parse import parse_qsl

import httpx


class KapiFinto:
    def __init__(self) -> None:
        self.strutture: dict[str, dict] = {}
        self.chiamate: list[str] = []
        self.troppe = 0

    def aggiungi_struttura(self, chiave: str, *, tipologie: list[dict], prodotti: list[dict], listini: list[dict],
                           valori: dict[int, dict[str, dict[str, dict]]] | None = None,
                           prenotazioni: list[dict] | None = None, clienti: dict[int, dict] | None = None) -> None:
        """`valori`: {listino: {prodotto: {data ISO: valori del giorno}}}; un giorno assente = nessun valore."""
        self.strutture[chiave] = {"tipologie": tipologie, "prodotti": prodotti, "listini": listini,
                                  "valori": valori or {}, "prenotazioni": prenotazioni or [], "clienti": clienti or {}}

    def per_host(self) -> dict[str, httpx.AsyncBaseTransport]:
        return {"kapi.wubook.net": httpx.MockTransport(self._gestisci)}

    def _gestisci(self, richiesta: httpx.Request) -> httpx.Response:
        percorso = richiesta.url.path.removeprefix("/kp/")
        struttura = self.strutture.get(richiesta.headers.get("x-api-key", ""))
        if struttura is None:
            return httpx.Response(200, json={"error": "Invalid api key"})
        self.chiamate.append(percorso)
        if self.troppe:
            self.troppe -= 1
            return httpx.Response(200, json={"error": "Too many requests per property, please improve your api"})
        modulo = dict(parse_qsl(richiesta.content.decode()))
        if percorso == "property/fetch_room_types":
            return httpx.Response(200, json={"data": struttura["tipologie"]})
        if percorso == "property/fetch_products":
            return httpx.Response(200, json={"data": struttura["prodotti"]})
        if percorso == "property/fetch_rates":
            return httpx.Response(200, json={"data": struttura["listini"]})
        if percorso == "inventory/fetch_rate_values":
            dal = datetime.strptime(modulo["from"], "%d/%m/%Y").date()
            giorni = [(dal + timedelta(days=i)).isoformat() for i in range(int(modulo["n"]))]
            per_prodotto = struttura["valori"].get(int(modulo["rate"]), {})
            return httpx.Response(200, json={"data": {p: [v.get(g, {}) for g in giorni]
                                                      for p, v in per_prodotto.items()}})
        if percorso == "reservations/fetch_reservations":
            filtri = json.loads(modulo["filters"])
            dal = datetime.strptime(filtri["arrival"]["from"], "%d/%m/%Y").date()
            al = datetime.strptime(filtri["arrival"]["to"], "%d/%m/%Y").date()

            def arrivo(r: dict) -> date:
                return min(datetime.strptime(c["dfrom"], "%d/%m/%Y").date() for c in r["rooms"])
            trovate = [r for r in struttura["prenotazioni"] if dal <= arrivo(r) <= al]
            inizio, quante = filtri["pager"]["offset"], filtri["pager"]["limit"]
            return httpx.Response(200, json={"data": {"reservations": trovate[inizio:inizio + quante]}})
        if percorso == "customers/fetch_one":
            return httpx.Response(200, json={"data": struttura["clienti"].get(int(modulo["id"]), {})})
        raise AssertionError(f"Chiamata inattesa a KAPI: {percorso}")
