// Crea l'utente MongoDB di sid, sid_app: legge e scrive SOLO il database «sid» (ruolo readWrite), nient'altro (non è
// l'utente rs_app di RS né rstask_app di rsTask). Copia di /srv/rstask/deploy/crea-utente-mongo.js. Si esegue una
// volta, da root, SOLO con l'ok dell'owner per le credenziali di amministratore (/root/mongo-replica/ADMIN_CREDS.txt).
//
// Nessuna password in questo file né nella riga di comando (che ogni utente locale legge in /proc/<pid>/cmdline): lo
// script si autentica da sé come amministratore con tre variabili d'ambiente, visibili solo a root.
//   MONGO_ADMIN_UTENTE   utente amministratore del replica set (in /root/mongo-replica/ADMIN_CREDS.txt: «admin»)
//   MONGO_ADMIN_PASSWORD la sua password (riga «MongoDB admin=…» dello stesso file)
//   SID_MONGO_PASSWORD   la password di sid_app, la stessa scritta in MONGO_URL di /srv/sid/backend/.env
// Comandi, in UNA shell (27017 è il primario):
//
//   export MONGO_ADMIN_UTENTE=admin
//   export MONGO_ADMIN_PASSWORD="$(grep -oP '^MongoDB admin=\K.*' /root/mongo-replica/ADMIN_CREDS.txt)"
//   export SID_MONGO_PASSWORD="$(sed -n 's|^MONGO_URL=mongodb://sid_app:\([0-9a-f]\{1,\}\)@.*|\1|p' /srv/sid/backend/.env)"
//   mongosh --quiet "mongodb://127.0.0.1:27017/admin" /srv/sid/deploy/crea-utente-mongo.js
//   unset MONGO_ADMIN_UTENTE MONGO_ADMIN_PASSWORD SID_MONGO_PASSWORD
//
// Se manca una variabile, o l'amministratore non entra, si ferma senza modifiche e senza stampare password. Se
// l'utente esiste già non cambia nulla.
const UTENTE = "sid_app";
const DATABASE = "sid";
const VARIABILI = ["MONGO_ADMIN_UTENTE", "MONGO_ADMIN_PASSWORD", "SID_MONGO_PASSWORD"];

const ambiente = process.env;
const mancanti = VARIABILI.filter((nome) => !ambiente[nome]);
if (mancanti.length) {
  throw new Error(`Mancano le variabili d'ambiente ${mancanti.join(", ")}: nessuna modifica.`);
}
const password = ambiente.SID_MONGO_PASSWORD;
if (password.length < 32) {
  throw new Error("SID_MONGO_PASSWORD è troppo corta (almeno 32 caratteri, la stessa di MONGO_URL nel .env): " +
    "nessuna modifica.");
}

const amministratore = ambiente.MONGO_ADMIN_UTENTE;
try {
  db.getSiblingDB("admin").auth(amministratore, ambiente.MONGO_ADMIN_PASSWORD);
} catch (e) {
  const motivo = [ambiente.MONGO_ADMIN_PASSWORD, password].reduce((testo, segreto) => testo.split(segreto).join("***"),
    String(e && e.message));
  throw new Error(`MongoDB non accetta l'amministratore «${amministratore}» (${motivo}): controlla MONGO_ADMIN_UTENTE ` +
    "e MONGO_ADMIN_PASSWORD. Nessuna modifica.");
}

const admin = db.getSiblingDB("admin");
const esistente = admin.getUser(UTENTE);
if (esistente) {
  print(`L'utente ${UTENTE} esiste già: nessuna modifica. Ruoli: ${JSON.stringify(esistente.roles)}`);
} else {
  admin.createUser({
    user: UTENTE,
    pwd: password,
    roles: [{ role: "readWrite", db: DATABASE }],
    mechanisms: ["SCRAM-SHA-256"],
  });
  print(`Utente ${UTENTE} creato (readWrite solo sul database «${DATABASE}», SCRAM-SHA-256).`);
}
