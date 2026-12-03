"""Registro degli eventi di sicurezza, conservato 12 mesi (indice TTL) con l'IP cifrato.

Copiato da Corda Rossa (`registro/eventi.py`). Serve a ricostruire un abuso o a rispondere a una richiesta
dell'autorità: contiene evento, utente, IP cifrato e ora, mai email, nomi, token o contenuti.
Eventi: `registrazione` (account creato al primo accesso), `accesso`, `accesso_rifiutato` (con il `motivo`, il
codice del rifiuto), `uscita`. Dal rilascio 1B (famiglia, Task 7), scritti dopo il commit e con i soli id nei dettagli
(`gruppo`, `componente`, `invito`): `gruppo_creato`, `gruppo_eliminato`, `uscita_gruppo`, `componente_rimosso`,
`moderatore_passato`, `invito_creato`, `invito_revocato`, `invito_accettato`. Dalla fase 2 (Task T3):
`attivazione_richiesta` (`gruppo`) e `attivazione_decisa` (`gruppo`, `decisione`, `motivo` per una sospensione; con
l'utente dell'admin che ha deciso, ruling R1 del giro 1). Dal T7, senza utente (le rotte a token non sanno chi è):
`disiscrizione` e `riattivazione_email` (`recapito`, l'id del recapito del link).
"""
from __future__ import annotations

from datetime import timedelta

from bson import ObjectId
from pymongo import IndexModel
from pymongo.asynchronous.database import AsyncDatabase

from app.database import collezione_invii
from app.orologio import Orologio, adesso
from app.sicurezza.cifratura import Cifratura

CONSERVAZIONE = timedelta(days=365)
CONTESTO_IP = "registro_sicurezza.ip"

INDICI = {
    "registro_sicurezza": [IndexModel("quando", expireAfterSeconds=int(CONSERVAZIONE.total_seconds()))],
}


class RegistroSicurezza:
    def __init__(self, db: AsyncDatabase, cifratura: Cifratura, *, orologio: Orologio = adesso):
        # Fuori transazione con `SCRITTURA_INVII` (w:1, j:true esplicito): non dipende da un `majority` globale
        # che con un nodo dati fermo la lascerebbe appesa (ruling del controller al T6b-1)
        self._c = collezione_invii(db, "registro_sicurezza")
        self._cifratura = cifratura
        self._ora = orologio

    async def scrivi(self, evento: str, *, utente_id: ObjectId | None = None, ip: str = "", **dettagli: str) -> None:
        await self._c.insert_one({
            "evento": evento,
            "utente_id": utente_id,
            "ip": self._cifratura.cifra(ip, contesto=CONTESTO_IP) if ip else None,
            "quando": self._ora(),
            "dettagli": dettagli or None,
        })
