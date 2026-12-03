"""Connessione a MongoDB con il driver async di PyMongo (Motor è deprecato) e transazioni.

Ogni modulo dichiara i suoi indici in una costante `INDICI` (collezione → elenco di IndexModel);
`crea_indici()` li applica all'avvio. Un modulo nuovo porta i suoi indici senza modificare questo file.

Ogni operazione con più scritture passa da `in_transazione` (il database `rstask` sta sul replica set di RS, e nei
test il mongod usa-e-getta è un replica set a un nodo): tutto o niente, nessuno stato lasciato a metà. Le scritture
fuori transazione del percorso d'invio (fase 2) passano da `collezione_invii`, col write concern `SCRITTURA_INVII`;
dal T6b-1 anche quelle di sessioni, limiti, token monouso e registro di sicurezza (scritte sempre fuori transazione).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

from pymongo import AsyncMongoClient, IndexModel
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import PyMongoError
from pymongo.monitoring import CommandListener
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from app.errori import ServizioNonDisponibile
from app.log_errori import registra_errore

log = logging.getLogger(__name__)

Indici = Mapping[str, list[IndexModel]]

# Pausa (in secondi, prima della parte casuale) prima del tentativo 2, 3, …, 8 di una transazione
PAUSE_S = (0.01, 0.02, 0.05, 0.1, 0.2, 0.4, 0.5)
CONFERME = 3  # commitTransaction ripetuto fino a 3 volte se il suo esito è sconosciuto
_TEMPO_MASSIMO_COMMIT_MS = 3000
# Tetto all'attesa di abortTransaction (triage finale del rilascio 1A, punto D del Task 7): l'annullamento gira anche
# DOPO la scadenza del tempo massimo (è lì che si annulla la transazione rimasta aperta), e senza tetto un primario che
# non risponde allungherebbe l'attesa di tutto il tempo della selezione del server. Oltre il tetto si smette di
# aspettare: la transazione sul server la annulla comunque Mongo (la sessione riusata con una transazione nuova, o il
# tempo di vita delle transazioni, 60 s), e PyMongo la segna annullata anche quando l'attesa si interrompe
TEMPO_MASSIMO_ANNULLAMENTO_S = 1.0
_MAX_TIME_MS_EXPIRED = 50  # codice di Mongo: il commit ha superato maxTimeMS (non si ripete)
MESSAGGIO_OCCUPATO = "Il database è momentaneamente occupato: riprova tra qualche secondo."
# Il commit è partito ma il suo esito non si sa (ruling F1-R17): un nuovo tentativo alla cieca potrebbe duplicare
MESSAGGIO_ESITO_INCERTO = "Forse è stato salvato: ricarica la pagina prima di riprovare."

SCRITTURA_INVII = WriteConcern(w=1, j=True)
"""Write concern ESPLICITO delle scritture fuori transazione del percorso d'invio e delle azioni dai messaggi (fase 2,
F2-R8 e F2-D12): presa, esito, contatori, token, disattivazioni, segni, rimandi diretti. Sul replica set PSA di
produzione, con un nodo dati fermo, `majority` non si conferma mai (senza `wtimeout` la scrittura aspetterebbe per
sempre), e il predefinito del cluster può essere stato cambiato da RS con `setDefaultRWConcern`: l'invio deve andare
avanti lo stesso. `w:1` conferma sul primario, `j:true` dopo il journal (un riavvio di mongod non perde l'esito).
Rischio residuo: il rollback dopo un'elezione può riportare un invio già «inviato» a «programmato» e farlo ripartire
(doppione raro, attenuato da Message-ID, Topic e controllo fresco). Dal T6b-1 (ruling del controller, difesa a basso
costo) lo usano anche `sessioni` (creazione, rinnovo, chiusura), `limiti`, `token_monouso` e `registro_sicurezza`: il
predefinito implicito di una PSA senza `setDefaultRWConcern` è già w:1 (provato), ma queste scritture non devono
dipendere da un `majority` globale messo in futuro. Le transazioni restano `majority`
(`in_transazione`): dentro una transazione il driver non manda il write concern della collezione, vale quello del
commit."""


def collezione_invii(db: AsyncDatabase, nome: str) -> AsyncCollection:
    """La collezione `nome` con `SCRITTURA_INVII`: la maniglia `_ci` dei repository del percorso d'invio, per le
    scritture fuori transazione (accanto a `_c`, quella predefinita, per le transazioni)."""
    return db.get_collection(nome, write_concern=SCRITTURA_INVII)


def crea_client(url: str, *, ascoltatori: Sequence[CommandListener] = ()) -> AsyncMongoClient:
    """Client Mongo dell'app. `ascoltatori`: CommandListener di PyMongo (solo i test: vedono ogni comando)."""
    # tz_aware: le date tornano in UTC con il fuso e si confrontano con quelle dell'orologio
    return AsyncMongoClient(url, tz_aware=True, serverSelectionTimeoutMS=5000, appname="sid",
                            event_listeners=list(ascoltatori))


async def crea_indici(db: AsyncDatabase, gruppi: Iterable[Indici]) -> None:
    for gruppo in gruppi:
        for collezione, indici in gruppo.items():
            await db[collezione].create_indexes(indici)


async def database_raggiungibile(db: AsyncDatabase) -> bool:
    """True se Mongo risponde al ping (al massimo entro serverSelectionTimeoutMS)."""
    try:
        await db.command("ping")
    except PyMongoError as e:
        # Solo il tipo: il messaggio di PyMongo elenca indirizzi e configurazione del server
        registra_errore(log, logging.WARNING, "Il database non risponde al ping", errore=e, traccia=False)
        return False
    return True


def durata_pausa(tentativo: int) -> float:
    """Secondi di pausa dopo il tentativo `tentativo` fallito per un errore transitorio, prima del successivo:
    `PAUSE_S[tentativo - 1]` moltiplicata per un fattore casuale tra 0,5 e 1,5 (in tutto da 0,6 a 1,9 s)."""
    return PAUSE_S[tentativo - 1] * random.uniform(0.5, 1.5)  # noqa: S311 (dispersione nel tempo, non un segreto)


def _transitorio(errore: BaseException) -> bool:
    """Errore che vale la pena ripetere da capo: WriteConflict con un'altra transazione, elezione del primario…"""
    return isinstance(errore, PyMongoError) and errore.has_error_label("TransientTransactionError")


class _EsitoSconosciuto(Exception):
    """Il commit non ha dato un esito certo nemmeno dopo `CONFERME` prove (rete, elezione), oppure ha superato
    maxTimeMS (la maggioranza non ha confermato in tempo: sul replica set PSA di produzione succede a ogni commit
    con un nodo dati fermo, e il documento è già scritto sul primario): forse è riuscito."""


async def _conferma(s: AsyncClientSession) -> None:
    """commitTransaction, ripetuto fino a `CONFERME` volte se l'esito è sconosciuto (UnknownTransactionCommitResult:
    ripetere un commit già riuscito è innocuo, mentre ripetere tutta la transazione no), mai dopo un maxTimeMS
    superato. Un errore TransientTransactionError senza esito sconosciuto esce: si ripete tutta la transazione."""
    for prova in range(1, CONFERME + 1):
        try:
            await s.commit_transaction()
            return
        except PyMongoError as e:
            if not e.has_error_label("UnknownTransactionCommitResult"):
                raise
            if prova == CONFERME or getattr(e, "code", None) == _MAX_TIME_MS_EXPIRED:
                raise _EsitoSconosciuto(type(e).__name__) from e


async def _annulla(s: AsyncClientSession) -> None:
    """abortTransaction con il suo tetto (`TEMPO_MASSIMO_ANNULLAMENTO_S`). PyMongo ignora già gli errori
    dell'annullamento (lo dice la specifica delle transazioni) e nel suo `finally` segna la transazione annullata,
    anche quando l'attesa si interrompe: la sessione si chiude senza un secondo annullamento."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(TEMPO_MASSIMO_ANNULLAMENTO_S):
            await s.abort_transaction()


async def in_transazione[T](db: AsyncDatabase, lavoro: Callable[[AsyncClientSession], Awaitable[T]], *,
                            tentativi: int = 8, tempo_massimo_s: float = 5.0) -> T:
    """Esegue `lavoro(s)` in una transazione (lettura snapshot, commit con maggioranza) e restituisce il suo valore.

    Un errore con l'etichetta TransientTransactionError (WriteConflict con un'altra transazione aperta, elezione del
    primario…) annulla e ripete tutto da capo, al massimo `tentativi` volte, con una pausa crescente e casuale prima
    di ogni nuovo tentativo (`durata_pausa`): MongoDB risponde SUBITO WriteConflict a chi scrive un documento già
    scritto da una transazione non ancora confermata, e senza pausa chi perde un doppio tocco brucerebbe i tentativi
    prima del commit dell'altra. Due 503 diversi (`ServizioNonDisponibile`, ruling F1-R17):
    - `riprova_tra_poco` («riprova tra qualche secondo»): nessun commit è partito, quindi nulla è scritto (tentativi
      esauriti, oppure più di `tempo_massimo_s` secondi in tutto mentre girava la callback);
    - `esito_incerto` («Forse è stato salvato: ricarica la pagina prima di riprovare.»): il commit è partito ma il suo
      esito non si sa (UnknownTransactionCommitResult dopo `CONFERME` prove, WTimeoutError o MaxTimeMSExpired al
      commit, o il tempo massimo scaduto durante il commit). Forse è scritto: chi ripete alla cieca una creazione la
      duplicherebbe (la chiave d'idempotenza sulle creazioni è del rilascio 1B).
    Ogni altra eccezione (un `ErroreApp`, un `DuplicateKeyError`…) annulla la transazione ed esce così com'è, al
    primo tentativo. L'annullamento ha il suo tetto (`TEMPO_MASSIMO_ANNULLAMENTO_S`, 1 s): l'attesa più lunga è
    `tempo_massimo_s` più quel secondo, anche con un primario che non risponde.

    Regole per chi scrive `lavoro` (verificate in revisione):
    1. ogni operazione Mongo passa `session=s`: una scrittura senza sessione è fuori dalla transazione e resta anche
       se la transazione viene annullata;
    2. niente `except` di errori di scrittura (`DuplicateKeyError`, `BulkWriteError`, `WriteError`): si traducono
       FUORI, dopo l'uscita da `in_transazione` (inghiottiti qui, la transazione andrebbe in commit a metà);
    3. nessun effetto fuori dal database (niente registro di sicurezza, niente HTTP): `lavoro` può girare più volte;
       restituisce un valore, e registro e risposta si costruiscono dopo il commit;
    4. una transazione che decide in base a un documento letto SCRIVE un documento conteso (`$inc versione`,
       `aggiornato_il`, la condizione sullo `stato`): una transazione che si limita a leggere non entra in conflitto
       con chi cambia quel documento nel frattempo (write skew).

    `tentativi` va da 1 a `len(PAUSE_S) + 1` (ValueError altrimenti): con 0 la callback non girerebbe, e oltre
    mancherebbe la pausa prima dell'ultimo tentativo.
    """
    if not 1 <= tentativi <= len(PAUSE_S) + 1:
        raise ValueError(f"tentativi deve essere tra 1 e {len(PAUSE_S) + 1} (uno in più delle pause di PAUSE_S)")
    limite = asyncio.timeout(tempo_massimo_s)
    commit_partito = False  # il tempo massimo che scade durante il commit lascia l'esito incerto
    try:
        async with limite, db.client.start_session() as s:
            for tentativo in range(1, tentativi + 1):
                commit_partito = False
                await s.start_transaction(read_concern=ReadConcern("snapshot"),
                                          write_concern=WriteConcern("majority"),
                                          max_commit_time_ms=_TEMPO_MASSIMO_COMMIT_MS)
                try:
                    risultato = await lavoro(s)
                    commit_partito = True
                    await _conferma(s)
                    return risultato
                except BaseException as e:
                    # Anche la cancellazione (tempo massimo superato) annulla la transazione aperta, con un tetto
                    # all'attesa: in tutto al massimo `tempo_massimo_s` + `TEMPO_MASSIMO_ANNULLAMENTO_S`
                    if s.in_transaction:
                        await _annulla(s)
                    if not _transitorio(e) or tentativo == tentativi:
                        raise
                    commit_partito = False  # un commit transitorio è annullato: nella pausa nulla è in viaggio
                await asyncio.sleep(durata_pausa(tentativo))
    except TimeoutError as e:
        if not limite.expired():
            raise  # un TimeoutError nato nella callback, non il tempo massimo di in_transazione
        errore: BaseException = e
        incerto = commit_partito
    except _EsitoSconosciuto as e:
        errore, incerto = e.__cause__ or e, True
    except PyMongoError as e:
        if not _transitorio(e):
            raise
        errore, incerto = e, False  # ancora transitorio all'ultimo tentativo: la transazione è stata annullata
    codice, messaggio = ("esito_incerto", MESSAGGIO_ESITO_INCERTO) if incerto else ("riprova_tra_poco",
                                                                                   MESSAGGIO_OCCUPATO)
    # Solo il tipo: il messaggio di PyMongo può contenere indirizzi, configurazione e valori dei documenti
    registra_errore(log, logging.WARNING, "Transazione non riuscita, il client riceve 503 %s", codice,
                    errore=errore, traccia=False)
    raise ServizioNonDisponibile(messaggio, codice=codice) from errore
