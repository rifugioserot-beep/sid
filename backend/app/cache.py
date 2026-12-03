"""Cache in memoria con scadenza, una sola per il processo e iniettata nei servizi che ne hanno bisogno (lezione di
RS: niente cache private sparse per le classi). Serve a WuBook, che limita le chiamate per struttura: dati statici
della struttura, valori dei listini per 2 minuti, clienti delle prenotazioni."""
from __future__ import annotations

from collections.abc import Hashable
from datetime import timedelta

from app.orologio import Orologio, adesso

_MASSIMO_VOCI = 5000


class CacheMemoria:
    def __init__(self, *, orologio: Orologio = adesso):
        self._ora = orologio
        self._voci: dict[Hashable, tuple[object, object]] = {}

    def leggi(self, chiave: Hashable) -> object | None:
        voce = self._voci.get(chiave)
        if voce is None:
            return None
        scade, valore = voce
        if scade <= self._ora():  # type: ignore[operator]
            self._voci.pop(chiave, None)
            return None
        return valore

    def scrivi(self, chiave: Hashable, valore: object, *, durata: timedelta) -> None:
        if len(self._voci) >= _MASSIMO_VOCI:
            ora = self._ora()
            self._voci = {k: v for k, v in self._voci.items() if v[0] > ora}  # type: ignore[operator]
            if len(self._voci) >= _MASSIMO_VOCI:
                self._voci.clear()
        self._voci[chiave] = (self._ora() + durata, valore)

    def togli_prefisso(self, prefisso: tuple) -> None:
        """Toglie le voci la cui chiave (tupla) comincia con `prefisso` (es. tutto di una struttura)."""
        n = len(prefisso)
        self._voci = {k: v for k, v in self._voci.items() if not (isinstance(k, tuple) and k[:n] == prefisso)}
