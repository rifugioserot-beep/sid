# CLAUDE.md — «sid», l'assistente personale da usare dentro Claude (https://sid.restservice.it)

Progetto **separato da RS e da rsTask** (stesso VPS, nessuna dipendenza di codice: **si copia, non si importa**, come
rsTask). Owner: Roberto. Piano approvato il 03/12/2026: `/root/.claude/plans/sid-assistente-personale-su-claude.md`
(fasi F0-F6, decisioni, rischi). Tutto in italiano: codice, commenti, commit, messaggi.

## Cos'è
L'utente usa **Claude** (web, desktop, app sul telefono) come chat; sid è un **connettore personalizzato** (server MCP
remoto con OAuth) più un piccolo **gestionale** dove l'utente collega i suoi account. Multi-utente dal primo giorno:
ogni persona entra con Google e vede solo i suoi dati.

## Struttura
```
backend/app/
  main.py          crea_app → AppSid: /mcp e /.well-known/oauth-protected-resource al server MCP (prima dei
                   middleware), tutto il resto all'app FastAPI (gestionale, accesso, OAuth)
  impostazioni.py  variabili d'ambiente (fail fast); url_mcp = ORIGINE/mcp
  account/         accesso con Google (copiato da rsTask): /api/auth/google/inizio, /google/callback, /sessione, /esci
  sicurezza/       sessioni (__Host-sid), CSRF (__Host-sid-csrf), cifratura AES-GCM, intestazioni, limiti (da rsTask)
  oauth/           server OAuth per Claude: metadati RFC 8414, DCR RFC 7591, authorize + consenso, token, collegamenti
  connettore/      server MCP (SDK mcp 2.3.0, MCPServer): VerificatoreToken e strumenti, un file per area
                   (strumenti_posta, strumenti_wubook, strumenti_fic, strumenti_regole)
  posta/           caselle IMAP (imap.py con imaplib in thread, messaggi.py, servizio.py, rotte /api/caselle)
  cache.py         CacheMemoria con durata (usata da WuBook)
  wubook/          KAPI diretta (kapi.py), regole di vendita copiate da RS (regole.py), chiave per struttura cifrata
  fic/             Fatture in Cloud API v2 (client.py), token manuale cifrato, tutte le aziende che il token vede
  regole/          regole sulla posta: motore.py (condizioni, puro), servizio.py (prova, aggiunta, giro sulla posta
                   nuova, registro), compiti.py (giro ogni 2 minuti), rotte /api/regole
backend/tests/     pytest con mongod temporaneo, Google finto, IMAP finto (tests/imap_finto.py), client MCP minimo
frontend/          Angular 21 (zoneless): accesso, caselle, collegamenti a Claude, istruzioni
deploy/            vhost (copia del live), servizio systemd, script dell'utente Mongo
```

## Comandi
```bash
cd /srv/sid/backend && venv/bin/pip install -r requirements-dev.txt -c constraints.txt  # venv da zero
cd /srv/sid/backend && venv/bin/pip freeze --exclude-editable  # → constraints.txt (sotto le 3 righe di intestazione) dopo ogni cambio di requirements
cd /srv/sid/backend && venv/bin/python -m pytest -q          # test (mongod temporaneo, nessuna rete)
cd /srv/sid/backend && venv/bin/ruff check app tests         # stile (riga massima 120)
cd /srv/sid/frontend && npx ng build && rsync -a --delete dist/frontend/browser/ /var/www/sid/browser/
systemctl restart sid-backend && journalctl -u sid-backend -n 50 --no-pager
curl -s https://sid.restservice.it/api/salute
```
Dopo ogni modifica: test verdi, ruff pulito, commit + push. Il backend gira con **systemd** (`sid-backend.service`,
utente `sid`, 127.0.0.1:8007, stesse protezioni di rsTask), **mai con PM2**.

## Dati e segreti
- Un database `sid` (utente Mongo **`sid_app`**, readWrite solo su `sid`, creato con `deploy/crea-utente-mongo.js`
  e le credenziali di amministratore SOLO con l'ok dell'owner). Ogni documento dell'utente ha `utente_id`: i
  repository filtrano sempre per utente (un utente Mongo limitato non può usare un database per utente).
- Segreti solo in `backend/.env` (600 root, letto da systemd): chiavi di cifratura, password di `sid_app`, client
  Google. Mai nei log, mai nel repo.

## Decisioni di sicurezza (non cambiarle senza parlarne con l'owner)
- OAuth: **solo DCR, niente CIMD** (il CIMD obbligherebbe a scaricare indirizzi scelti da chi chiama); indirizzi di
  ritorno ammessi solo `https://claude.ai/api/mcp/auth_callback`, `https://claude.com/api/mcp/auth_callback` e
  http su localhost/127.0.0.1 (Claude Code); client pubblici con PKCE S256; codici monouso; token opachi salvati solo
  come impronta, legati alla risorsa `ORIGINE/mcp`; rinnovo a rotazione con revoca della catena al riuso.
- Consenso reso dal backend: pagina senza script, CSP con `form-action` verso il solo ritorno di Claude, richiesta
  legata all'utente, segreto monouso del modulo (`/oauth/decisione` è solo-Origin nel CSRF).
- MCP: l'utente viene SEMPRE dal token (`utente_del_token()`), mai dai parametri; strumenti di lettura e scrittura
  separati con annotazioni; `posta_bozza` salva in Bozze e non invia.
- Posta: solo server con indirizzi pubblici e porta 993; nome utente e password cifrati col contesto
  `caselle.<campo>:<utente>:<casella>`; cartelle aperte in sola lettura (EXAMINE, BODY.PEEK); link agli allegati di
  10 minuti (solo l'impronta nel database).
- Apache: `/mcp`, `/oauth/token` e `/oauth/register` solo dagli IP di uscita di Anthropic (160.79.104.0/21,
  153.61.208.0/20) e dal server stesso.
- WuBook: chiave API per struttura cifrata (`wubook.chiave:<utente>:<struttura>`), provata prima di salvarla;
  chiamate in fila con un solo nuovo tentativo dopo 2 s (il limite «per property» è condiviso con RS), cache 6 h dei
  dati fissi e 2 min dei prezzi; listini col nome «OTA» esclusi, occupazione esatta, restrizioni di soggiorno.
- Fatture in Cloud: token cifrato per azienda (`fic.token:<utente>:<doc>`); i link ai documenti li dà FIC (7 giorni).
- Regole: `regola_aggiungi`, `regola_elimina` e `posta_cestina` sono annotate DISTRUTTIVE (Claude chiede conferma);
  la regola salva la frase dell'utente così com'è; valgono solo per la posta NUOVA della casella in arrivo; nel
  registro (`registro_regole`, 90 giorni) mittente e oggetto sono cifrati (`registro_regole:<utente>`). Spostamenti
  con MOVE se il server lo annuncia DOPO l'accesso, altrimenti COPY + \Deleted + UID EXPUNGE solo di quel messaggio:
  mai un EXPUNGE di tutta la cartella. Nomi delle cartelle in UTF-7 modificato (RFC 3501).

## Endpoint
| Percorso | Chi lo usa |
|---|---|
| `GET /api/salute`, `GET /api/configurazione` | controllo dei siti, frontend |
| `/api/auth/*` | accesso con Google al gestionale |
| `GET/POST /api/caselle`, `POST /api/caselle/{id}/prova`, `DELETE /api/caselle/{id}` | gestionale |
| `GET /api/collegamenti`, `DELETE /api/collegamenti/{id}` | gestionale (revoca dei collegamenti a Claude) |
| `GET /api/allegati/{token}` | link firmato dato da Claude all'utente |
| `GET/POST /api/wubook`, `DELETE /api/wubook/{id}` | gestionale (strutture WuBook) |
| `GET/POST /api/fic`, `DELETE /api/fic/{id}` | gestionale (aziende di Fatture in Cloud) |
| `GET /api/regole`, `GET /api/regole/registro`, `POST /api/regole/{id}/attiva`, `DELETE /api/regole/{id}` | gestionale (le regole nuove si dettano a Claude) |
| `GET /.well-known/oauth-authorization-server`, `/oauth/*` | Claude (registrazione, autorizzazione, token) |
| `POST/GET/DELETE /mcp`, `GET /.well-known/oauth-protected-resource/mcp` | Claude (server MCP) |

## Messa in linea (03/12/2026)
- DNS A su IONOS (`IonosDnsClient` di RS), vhost `/etc/apache2/sites-available/sid.conf` + `sid-ssl.conf` (copie in
  `deploy/`; quello segnaposto in `/root/backups/sid-ssl.conf.segnaposto-20261203`).
- Utente Mongo `sid_app` creato con `deploy/crea-utente-mongo.js` (ok dell'owner del 03/12 alle credenziali admin).
- `sid-backend.service` abilitato e avviato; frontend in `/var/www/sid/browser` (build senza CSS critico in linea:
  il suo `onload` lo bloccherebbe la CSP, come in rsTask).
- Nel controllo dei siti (`/root/scripts/controllo-siti.sh`, SITI) e nei backup notturni
  (`/root/scripts/backup-files-and-send.sh`: `/srv/sid`, l'unità systemd e il dump del database con `sid_app`).
  Copie di prima: `*.bak-20261203-sid`.
- Client Google del progetto «sid»: ambiti solo `openid`, `userinfo.email`, `userinfo.profile`.

## Collezioni
`utenti`, `sessioni`, `limiti`, `registro` (sicurezza), `oauth_client`/`oauth_richieste`/`oauth_codici`/`oauth_token`/
`oauth_collegamenti`, `caselle` (con `ultimo_uid` + `uidvalidity`: fin dove il giro delle regole ha guardato la
posta in arrivo; None = da fissare al prossimo giro), `download`, `strutture_wubook`, `aziende_fic`, `regole`,
`registro_regole` (TTL 90 giorni). Indici in `INDICI` di ogni repository, creati all'avvio.

## Compiti in background
Solo con `COMPITI_ATTIVI=true` nel `.env` (acceso in produzione dal 03/12, spento nei test): `ciclo_regole`
(`regole/compiti.py`) ogni 2 minuti applica le regole attive alla posta nuova; una casella giù salta il giro con un
avviso nel log, un guasto su una casella non ferma le altre. Limite noto: una connessione IMAP per operazione (anche
per ogni azione di un giro): va bene coi volumi di oggi, da rivedere se un giro fa decine di azioni.

## Stato e prossime fasi
Repo: `git@github.com:rifugioserot-beep/sid.git` (privato; push via SSH come rsTask: l'HTTPS del server non ha
credenziali per questo repo). In linea dal 03/12/2026: F1 (accesso, OAuth per Claude, posta), F2 (WuBook, Fatture in
Cloud), F4 (regole sulla posta, azioni sui messaggi). Da collaudare dall'owner dentro Claude. F3 (MCP di rsTask) e F6
(MCP di RS) si fanno nei rispettivi progetti; F5 (Drive e calendari) in attesa di decisione; le regole «di
significato» aspettano una chiave API per Haiku (dettagli nel piano).
