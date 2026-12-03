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
  connettore/      server MCP (SDK mcp 2.3.0, MCPServer): VerificatoreToken, strumenti profilo e posta_*
  posta/           caselle IMAP (imap.py con imaplib in thread, messaggi.py, servizio.py, rotte /api/caselle)
backend/tests/     pytest con mongod temporaneo, Google finto, IMAP finto (tests/imap_finto.py), client MCP minimo
frontend/          Angular 21 (zoneless): accesso, caselle, collegamenti a Claude, istruzioni
deploy/            vhost (copia del live), servizio systemd, script dell'utente Mongo
```

## Comandi
```bash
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

## Endpoint
| Percorso | Chi lo usa |
|---|---|
| `GET /api/salute`, `GET /api/configurazione` | controllo dei siti, frontend |
| `/api/auth/*` | accesso con Google al gestionale |
| `GET/POST /api/caselle`, `POST /api/caselle/{id}/prova`, `DELETE /api/caselle/{id}` | gestionale |
| `GET /api/collegamenti`, `DELETE /api/collegamenti/{id}` | gestionale (revoca dei collegamenti a Claude) |
| `GET /api/allegati/{token}` | link firmato dato da Claude all'utente |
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

## Stato e prossime fasi
F1 in linea il 03/12/2026, in attesa del collaudo dell'owner dentro Claude. Repo: `git@github.com:rifugioserot-beep/
sid.git` (privato; push via SSH come rsTask: l'HTTPS del server non ha credenziali per questo repo). Poi F2 WuBook e
Fatture in Cloud, F3 MCP di rsTask, F4 regole sulla posta, F5 Drive e calendari, F6 MCP di RS (dettagli nel piano).
