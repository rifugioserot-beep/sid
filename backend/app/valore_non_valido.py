"""`ValoreNonValido`: il ValueError dei NOSTRI validatori, con un messaggio per l'utente.

Pydantic trasforma ogni ValueError sollevato in un validatore in un errore di tipo `value_error`. Il gestore dei 422
(`app/errori.py`) mette in `dettagli.messaggi[campo]` solo il messaggio di questa sottoclasse: lo scriviamo noi, in
italiano, dice cosa non va e come rimediare e **non contiene mai il valore inviato** (potrebbe essere un dato
personale). Gli altri ValueError (per esempio quelli della libreria standard, che a volte ripetono il valore) e gli
errori di Pydantic (in inglese) restano senza messaggio.

Modulo senza dipendenze: lo importano anche i moduli puri del motore delle ricorrenze, che non devono tirarsi dietro
FastAPI.
"""
from __future__ import annotations


class ValoreNonValido(ValueError):
    """Valore rifiutato da un nostro validatore; `str(errore)` è il messaggio da mostrare accanto al campo."""
