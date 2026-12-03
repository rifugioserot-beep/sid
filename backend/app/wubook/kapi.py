"""Client di WuBook KAPI (Zak) per sid, in sola lettura: dati della struttura (tipologie, prodotti, listini), valori dei
listini (prezzi, disponibilità, restrizioni), prenotazioni e cliente di una prenotazione.

Formato verificato da RS (`wubook/client.py`, prova reale del 02/12/2026): POST form-encoded su
`https://kapi.wubook.net/kp/<percorso>` con l'intestazione `x-api-key` della struttura; risposta `{"data": …}` oppure
`{"error": …}`; date dd/mm/yyyy. KAPI limita le chiamate PER STRUTTURA («Too many requests per property», condiviso con
RS): chi chiama va un passo alla volta, e qui un rifiuto per troppe richieste si riprova una volta dopo 2 secondi.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date

import httpx

KAPI = "https://kapi.wubook.net/kp"
_TROPPE = "too many requests"
_ATTESA_RIPROVA_S = 2.0


class ErroreWuBook(Exception):
    """KAPI ha risposto con un errore o non risponde: il messaggio è per l'utente."""


def data_eu(giorno: date) -> str:
    return giorno.strftime("%d/%m/%Y")


class ClienteKapi:
    def __init__(self, http: httpx.AsyncClient, chiave: str, *, attesa_riprova_s: float = _ATTESA_RIPROVA_S):
        self._http = http
        self._chiave = chiave
        self._attesa = attesa_riprova_s

    async def _post(self, percorso: str, dati: dict | None = None) -> object:
        for tentativo in (1, 2):
            try:
                r = await self._http.post(f"{KAPI}/{percorso}", data=dati or {}, headers={"x-api-key": self._chiave},
                                          timeout=20)
            except httpx.HTTPError as e:
                raise ErroreWuBook("WuBook non risponde: riprova tra poco.") from e
            if r.status_code in (401, 403):
                raise ErroreWuBook("WuBook non accetta la chiave API: controllala nel gestionale di sid.")
            try:
                corpo = r.json()
            except ValueError as e:
                raise ErroreWuBook(f"WuBook ha risposto in modo inatteso (HTTP {r.status_code}).") from e
            errore = corpo.get("error") if isinstance(corpo, dict) else None
            if errore:
                if _TROPPE in str(errore).lower() and tentativo == 1:
                    await asyncio.sleep(self._attesa)
                    continue
                if _TROPPE in str(errore).lower():
                    raise ErroreWuBook("WuBook ha ricevuto troppe richieste per questa struttura: riprova tra un "
                                       "minuto.")
                raise ErroreWuBook(f"WuBook ha rifiutato la richiesta: {errore}")
            if r.status_code >= 400:
                raise ErroreWuBook(f"WuBook ha risposto con un errore (HTTP {r.status_code}).")
            return corpo.get("data", corpo) if isinstance(corpo, dict) else corpo
        raise ErroreWuBook("WuBook non ha risposto.")  # non si arriva qui: il secondo giro esce sempre

    async def tipologie(self) -> list[dict]:
        return list(await self._post("property/fetch_room_types") or [])

    async def prodotti(self) -> list[dict]:
        return list(await self._post("property/fetch_products") or [])

    async def listini(self) -> list[dict]:
        return list(await self._post("property/fetch_rates") or [])

    async def valori_listino(self, listino_id: int, dal: date, giorni: int) -> dict:
        """{id del prodotto (stringa): [un dizionario per giorno da `dal`]}, con le chiavi di `regole.py`."""
        valori = await self._post("inventory/fetch_rate_values", {"rate": listino_id, "from": data_eu(dal),
                                                                   "n": giorni})
        return valori if isinstance(valori, dict) else {}

    async def prenotazioni(self, arrivo_dal: date, arrivo_al: date) -> list[dict]:
        """Le prenotazioni con arrivo nell'intervallo, tutte le pagine (KAPI ammette pagine da 8, 16, 32 o 64)."""
        tutte: list[dict] = []
        for scostamento in range(0, 64 * 20, 64):  # al massimo 1280 prenotazioni per richiesta
            filtri = {"arrival": {"from": data_eu(arrivo_dal), "to": data_eu(arrivo_al)},
                      "pager": {"limit": 64, "offset": scostamento}}
            dati = await self._post("reservations/fetch_reservations", {"filters": json.dumps(filtri)})
            pagina = dati.get("reservations", dati) if isinstance(dati, dict) else dati
            pagina = list(pagina or [])
            tutte += pagina
            if len(pagina) < 64:
                break
        return tutte

    async def cliente(self, cliente_id: int) -> dict:
        dati = await self._post("customers/fetch_one", {"id": cliente_id})
        dati = dati if isinstance(dati, dict) else {}
        principale, contatti = dati.get("main_info") or {}, dati.get("contacts") or {}
        return {"nome": principale.get("name", ""), "cognome": principale.get("surname", ""),
                "paese": principale.get("country", ""), "email": contatti.get("email", ""),
                "telefono": contatti.get("phone", "")}
