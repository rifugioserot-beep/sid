import { Component, OnInit, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { Api, NuovaCasella, messaggioErrore } from './api';

interface Fornitore {
  nome: string;
  host: string;
  nota: string;
}

// Server IMAP (porta 993) dei fornitori più comuni. Outlook e Hotmail non ci sono: non accettano più la password
// per IMAP, vogliono un accesso con OAuth (arriverà con Microsoft Graph).
const FORNITORI: Fornitore[] = [
  {
    nome: 'Gmail',
    host: 'imap.gmail.com',
    nota: 'Serve una «password per le app»: account Google → Sicurezza → Verifica in due passaggi → Password per le app.',
  },
  { nome: 'PEC Aruba', host: 'imaps.pec.aruba.it', nota: '' },
  { nome: 'Aruba', host: 'imaps.aruba.it', nota: '' },
  { nome: 'Libero', host: 'imapmail.libero.it', nota: '' },
  {
    nome: 'iCloud',
    host: 'imap.mail.me.com',
    nota: 'Serve una password specifica per le app, da appleid.apple.com.',
  },
  {
    nome: 'Altro',
    host: '',
    nota: 'Il server IMAP (porta 993) te lo dice il tuo fornitore di posta.',
  },
];

// I codici con cui il backend rimanda alla pagina di accesso (app/account/servizio.py)
const ERRORI_ACCESSO: Record<string, string> = {
  accesso_non_valido: "L'accesso è scaduto o è partito da un'altra finestra: riprova.",
  accesso_annullato: "Hai annullato l'accesso su Google.",
  google_non_riuscito: 'Google non ha risposto come doveva: riprova tra poco.',
  email_non_verificata: "L'email di questo account Google non è verificata.",
  email_gia_collegata: 'Questa email è già collegata a un altro account Google.',
  account_disattivato: 'Questo account è disattivato.',
  google_non_attivo: "L'accesso con Google non è ancora configurato su sid.",
  troppi_tentativi: 'Troppi tentativi da questa connessione: aspetta qualche minuto.',
};

@Component({
  selector: 'app-root',
  imports: [FormsModule, DatePipe],
  templateUrl: './app.html',
})
export class App implements OnInit {
  protected readonly api = inject(Api);
  protected readonly fornitori = FORNITORI;
  protected readonly pronto = signal(false);
  protected readonly erroreAccesso = signal('');
  protected readonly messaggio = signal('');
  protected readonly errore = signal('');
  protected readonly occupato = signal(false);
  protected readonly copiato = signal(false);
  protected fornitore: Fornitore = FORNITORI[0];
  protected nuova: NuovaCasella = this.casellaVuota();

  async ngOnInit(): Promise<void> {
    const codice = new URLSearchParams(window.location.search).get('errore');
    if (codice) {
      this.erroreAccesso.set(ERRORI_ACCESSO[codice] ?? 'Accesso non riuscito: riprova.');
    }
    try {
      await this.api.carica();
    } catch (e) {
      this.errore.set(messaggioErrore(e, 'sid non risponde: riprova tra poco.'));
    }
    this.pronto.set(true);
  }

  protected scegliFornitore(nome: string): void {
    this.fornitore = FORNITORI.find((f) => f.nome === nome) ?? FORNITORI[FORNITORI.length - 1];
    this.nuova.imap_host = this.fornitore.host;
    if (!this.nuova.nome || FORNITORI.some((f) => f.nome === this.nuova.nome)) {
      this.nuova.nome = this.fornitore.nome === 'Altro' ? '' : this.fornitore.nome;
    }
  }

  protected async aggiungi(): Promise<void> {
    await this.esegui(async () => {
      await this.api.aggiungiCasella({
        ...this.nuova,
        utente: this.nuova.utente || this.nuova.indirizzo,
      });
      this.nuova = this.casellaVuota();
      this.fornitore = FORNITORI[0];
      return 'Casella collegata: sid è riuscito a entrare e ha trovato la cartella delle bozze.';
    }, 'Non sono riuscito a collegare la casella.');
  }

  protected async riprova(id: string): Promise<void> {
    await this.esegui(async () => {
      await this.api.riprovaCasella(id);
      return 'La casella risponde.';
    }, 'La casella non risponde.');
  }

  protected async togli(id: string, nome: string): Promise<void> {
    if (confirm(`Togliere la casella «${nome}» da sid?`)) {
      await this.esegui(async () => {
        await this.api.togliCasella(id);
        return 'Casella tolta.';
      }, 'Non sono riuscito a togliere la casella.');
    }
  }

  protected async togliCollegamento(id: string): Promise<void> {
    if (
      confirm(
        'Togliere questo collegamento? Claude non potrà più usare sid finché non lo ricolleghi.',
      )
    ) {
      await this.esegui(async () => {
        await this.api.togliCollegamento(id);
        return 'Collegamento tolto.';
      }, 'Non sono riuscito a togliere il collegamento.');
    }
  }

  protected async copia(testo: string): Promise<void> {
    await navigator.clipboard.writeText(testo);
    this.copiato.set(true);
    setTimeout(() => this.copiato.set(false), 2000);
  }

  protected async attivaRegola(id: string, attiva: boolean): Promise<void> {
    await this.esegui(async () => {
      await this.api.attivaRegola(id, attiva);
      return attiva ? 'Regola riattivata.' : 'Regola sospesa.';
    }, 'Non sono riuscito a cambiare la regola.');
  }

  protected async togliRegola(id: string): Promise<void> {
    if (confirm('Togliere questa regola?')) {
      await this.esegui(async () => {
        await this.api.togliRegola(id);
        return 'Regola tolta.';
      }, 'Non sono riuscito a togliere la regola.');
    }
  }

  protected tokenFic = '';

  protected async collegaFic(): Promise<void> {
    await this.esegui(async () => {
      await this.api.collegaFic(this.tokenFic);
      this.tokenFic = '';
      return 'Fatture in Cloud collegato.';
    }, 'Non sono riuscito a collegare Fatture in Cloud.');
  }

  protected async togliAzienda(id: string, nome: string): Promise<void> {
    if (confirm(`Togliere «${nome}» da sid?`)) {
      await this.esegui(async () => {
        await this.api.togliAzienda(id);
        return 'Azienda tolta.';
      }, "Non sono riuscito a togliere l'azienda.");
    }
  }

  protected nuovaStruttura = { nome: '', chiave: '' };

  protected async aggiungiStruttura(): Promise<void> {
    await this.esegui(async () => {
      await this.api.aggiungiStruttura(this.nuovaStruttura.nome, this.nuovaStruttura.chiave);
      this.nuovaStruttura = { nome: '', chiave: '' };
      return 'Struttura WuBook collegata: la chiave funziona.';
    }, 'Non sono riuscito a collegare la struttura.');
  }

  protected async togliStruttura(id: string, nome: string): Promise<void> {
    if (confirm(`Togliere la struttura «${nome}» da sid?`)) {
      await this.esegui(async () => {
        await this.api.togliStruttura(id);
        return 'Struttura tolta.';
      }, 'Non sono riuscito a togliere la struttura.');
    }
  }

  protected async esci(): Promise<void> {
    await this.esegui(async () => {
      await this.api.esci();
      return '';
    }, 'Uscita non riuscita.');
  }

  private async esegui(azione: () => Promise<string>, riserva: string): Promise<void> {
    this.occupato.set(true);
    this.messaggio.set('');
    this.errore.set('');
    try {
      this.messaggio.set(await azione());
    } catch (e) {
      this.errore.set(messaggioErrore(e, riserva));
    } finally {
      this.occupato.set(false);
    }
  }

  private casellaVuota(): NuovaCasella {
    return {
      nome: 'Gmail',
      indirizzo: '',
      imap_host: FORNITORI[0].host,
      imap_porta: 993,
      utente: '',
      password: '',
    };
  }
}
