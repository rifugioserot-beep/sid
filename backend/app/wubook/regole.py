"""Regole pure del soggiorno su WuBook (nessun I/O): COPIA di `wubook/regole_soggiorno.py` di RS (03/12/2026, si copia
e non si importa). Se cambia là per un motivo di WuBook, va riportato qui.

I valori arrivano da KAPI `inventory/fetch_rate_values` (verificato sul Serot il 02/12/2026): per ogni prodotto
una lista con un dizionario per giorno, a partire dalla data chiesta, con le chiavi di `inventory/fetch_symbols`:

    p  prezzo della notte (IVA inclusa)        a  camere libere della tipologia
    c  vendita chiusa                          m / M    soggiorno minimo / massimo
    ma / Ma  minimo / massimo se si arriva quel giorno
    ni niente arrivi quel giorno               no niente partenze quel giorno
    mx anticipo minimo (ore)                   Mx anticipo massimo (giorni)

Chiave assente = nessuna restrizione (valori di serie della documentazione KAPI), tranne `a` e `p`: senza
disponibilità o senza prezzo la notte non si vende (meglio una camera in meno che una prenotazione sbagliata).
Per controllare `no` del giorno di partenza i valori vanno chiesti per notti + 1 giorni (`giorni_da_chiedere`).

Il prodotto di Zak è una tipologia per una precisa occupazione (es. Quadrupla 2 adulti + 1 bambino) e ha il suo
prezzo: si vende solo il prodotto la cui occupazione è ESATTAMENTE quella chiesta (come il booking di WuBook).
"""
from __future__ import annotations

CATEGORIE_OSPITI = ("adults", "children", "teens", "babies")


def giorni_da_chiedere(notti: int) -> int:
    """Giorni di valori da chiedere a KAPI: le notti più il giorno della partenza (restrizione `no`)."""
    return notti + 1


def occupazione_combacia(occupazione_prodotto: dict | None, richiesta: dict) -> bool:
    occ = occupazione_prodotto or {}
    return all(int(occ.get(k) or 0) == int(richiesta.get(k) or 0) for k in CATEGORIE_OSPITI)


def ospiti_del_prodotto(occupazione_prodotto: dict | None) -> int:
    occ = occupazione_prodotto or {}
    return sum(int(occ.get(k) or 0) for k in CATEGORIE_OSPITI)


def _intero(valore, predefinito: int) -> int:
    try:
        return int(valore)
    except (TypeError, ValueError):
        return predefinito


def motivo_non_prenotabile(
    giorni: list[dict],
    notti: int,
    *,
    camere: int = 1,
    ore_all_arrivo: float | None = None,
    giorni_all_arrivo: int | None = None,
) -> str | None:
    """None se il soggiorno si può vendere, altrimenti il motivo (per i log e i test).

    `giorni` parte dal giorno d'arrivo; `camere` = camere della stessa tipologia che servono.
    """
    if notti <= 0:
        return "date_non_valide"
    if len(giorni) < notti:
        return "valori_mancanti"
    for giorno in giorni[:notti]:
        if giorno.get("p") is None:
            return "prezzo_mancante"
        if giorno.get("c"):
            return "chiuso"
        if _intero(giorno.get("a"), 0) < camere:
            return "esaurito"
        if notti < _intero(giorno.get("m"), 1):
            return "soggiorno_minimo"
        massimo = _intero(giorno.get("M"), 0)
        if massimo and notti > massimo:
            return "soggiorno_massimo"
    arrivo = giorni[0]
    if arrivo.get("ni"):
        return "arrivo_non_consentito"
    if notti < _intero(arrivo.get("ma"), 1):
        return "soggiorno_minimo"
    massimo_arrivo = _intero(arrivo.get("Ma"), 0)
    if massimo_arrivo and notti > massimo_arrivo:
        return "soggiorno_massimo"
    if len(giorni) > notti and giorni[notti].get("no"):
        return "partenza_non_consentita"
    anticipo_minimo = _intero(arrivo.get("mx"), 0)
    if anticipo_minimo and ore_all_arrivo is not None and ore_all_arrivo < anticipo_minimo:
        return "anticipo_minimo"
    anticipo_massimo = _intero(arrivo.get("Mx"), 0)
    if anticipo_massimo and giorni_all_arrivo is not None and giorni_all_arrivo > anticipo_massimo:
        return "anticipo_massimo"
    return None


def camere_libere(giorni: list[dict], notti: int) -> int:
    """Camere libere per tutto il soggiorno: il minimo di `a` sulle notti (0 se manca un giorno)."""
    if notti <= 0 or len(giorni) < notti:
        return 0
    return min(_intero(g.get("a"), 0) for g in giorni[:notti])


def prezzi_notti(giorni: list[dict], notti: int, sconto_percentuale: float = 0) -> list[float]:
    """Prezzo di ogni notte, col codice sconto applicato notte per notte (arrotondato al centesimo)."""
    fattore = 1.0 - float(sconto_percentuale or 0) / 100.0
    prezzi = [float(g["p"]) for g in giorni[:notti]]
    if sconto_percentuale:
        prezzi = [round(p * fattore, 2) for p in prezzi]
    return prezzi


def totale(prezzi: list[float]) -> float:
    return round(sum(prezzi), 2)
