import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Injectable, inject, signal } from '@angular/core';
import { firstValueFrom } from 'rxjs';

export interface Utente {
  id: string;
  nome: string;
  email: string;
  admin: boolean;
}
export interface Configurazione {
  nome_sito: string;
  google_attivo: boolean;
  url_mcp: string;
}
export interface Casella {
  id: string;
  nome: string;
  indirizzo: string;
  imap_host: string;
  imap_porta: number;
  cartella_bozze: string | null;
  creato_il: string;
  provata_il: string | null;
}
export interface NuovaCasella {
  nome: string;
  indirizzo: string;
  imap_host: string;
  imap_porta: number;
  utente: string;
  password: string;
}
export interface Collegamento {
  id: string;
  nome_client: string;
  creato_il: string;
  ultimo_uso_il: string | null;
}

export interface Regola {
  id: string;
  frase: string;
  azione: string;
  cartella: string;
  attiva: boolean;
  applicazioni: number;
}

export interface VoceRegistro {
  il: string;
  regola: string;
  da: string;
  oggetto: string;
  azione: string;
  esito: string;
}

export interface AziendaFic {
  id: string;
  nome: string;
  azienda_id: number;
  creato_il: string;
}

export interface StrutturaWuBook {
  id: string;
  nome: string;
  creato_il: string;
}

/** Il messaggio dell'errore del backend (`messaggio`), oppure il testo di riserva se il server non ha spiegato. */
export function messaggioErrore(e: unknown, riserva: string): string {
  if (e instanceof HttpErrorResponse && typeof e.error?.messaggio === 'string') {
    return e.error.messaggio;
  }
  return riserva;
}

/** Le API del gestionale di sid; lo stato condiviso sta qui, nei signal. */
@Injectable({ providedIn: 'root' })
export class Api {
  private readonly http = inject(HttpClient);

  readonly utente = signal<Utente | null>(null);
  readonly configurazione = signal<Configurazione | null>(null);
  readonly caselle = signal<Casella[]>([]);
  readonly collegamenti = signal<Collegamento[]>([]);
  readonly strutture = signal<StrutturaWuBook[]>([]);
  readonly aziende = signal<AziendaFic[]>([]);
  readonly regole = signal<Regola[]>([]);
  readonly registro = signal<VoceRegistro[]>([]);

  async caricaRegole(): Promise<void> {
    const [regole, registro] = await Promise.all([
      firstValueFrom(this.http.get<Regola[]>('/api/regole')),
      firstValueFrom(this.http.get<VoceRegistro[]>('/api/regole/registro')),
    ]);
    this.regole.set(regole);
    this.registro.set(registro);
  }

  async attivaRegola(id: string, attiva: boolean): Promise<void> {
    await firstValueFrom(this.http.post(`/api/regole/${id}/attiva`, { attiva }));
    await this.caricaRegole();
  }

  async togliRegola(id: string): Promise<void> {
    await firstValueFrom(this.http.delete(`/api/regole/${id}`));
    await this.caricaRegole();
  }

  async caricaAziende(): Promise<void> {
    this.aziende.set(await firstValueFrom(this.http.get<AziendaFic[]>('/api/fic')));
  }

  async collegaFic(token: string): Promise<void> {
    this.aziende.set(await firstValueFrom(this.http.post<AziendaFic[]>('/api/fic', { token })));
  }

  async togliAzienda(id: string): Promise<void> {
    await firstValueFrom(this.http.delete(`/api/fic/${id}`));
    await this.caricaAziende();
  }

  async carica(): Promise<void> {
    const [sessione, configurazione] = await Promise.all([
      firstValueFrom(this.http.get<{ utente: Utente | null }>('/api/auth/sessione')),
      firstValueFrom(this.http.get<Configurazione>('/api/configurazione')),
    ]);
    this.configurazione.set(configurazione);
    this.utente.set(sessione.utente);
    if (sessione.utente) {
      await Promise.all([
        this.caricaCaselle(),
        this.caricaCollegamenti(),
        this.caricaStrutture(),
        this.caricaAziende(),
        this.caricaRegole(),
      ]);
    }
  }

  async caricaStrutture(): Promise<void> {
    this.strutture.set(await firstValueFrom(this.http.get<StrutturaWuBook[]>('/api/wubook')));
  }

  async aggiungiStruttura(nome: string, chiave: string): Promise<void> {
    await firstValueFrom(this.http.post<StrutturaWuBook>('/api/wubook', { nome, chiave }));
    await this.caricaStrutture();
  }

  async togliStruttura(id: string): Promise<void> {
    await firstValueFrom(this.http.delete(`/api/wubook/${id}`));
    await this.caricaStrutture();
  }

  async caricaCaselle(): Promise<void> {
    this.caselle.set(await firstValueFrom(this.http.get<Casella[]>('/api/caselle')));
  }

  async caricaCollegamenti(): Promise<void> {
    this.collegamenti.set(await firstValueFrom(this.http.get<Collegamento[]>('/api/collegamenti')));
  }

  async aggiungiCasella(nuova: NuovaCasella): Promise<void> {
    await firstValueFrom(this.http.post<Casella>('/api/caselle', nuova));
    await this.caricaCaselle();
  }

  async riprovaCasella(id: string): Promise<void> {
    await firstValueFrom(this.http.post<Casella>(`/api/caselle/${id}/prova`, {}));
    await this.caricaCaselle();
  }

  async togliCasella(id: string): Promise<void> {
    await firstValueFrom(this.http.delete(`/api/caselle/${id}`));
    await this.caricaCaselle();
  }

  async togliCollegamento(id: string): Promise<void> {
    await firstValueFrom(this.http.delete(`/api/collegamenti/${id}`));
    await this.caricaCollegamenti();
  }

  async esci(): Promise<void> {
    await firstValueFrom(this.http.post('/api/auth/esci', {}));
    this.utente.set(null);
    this.caselle.set([]);
    this.collegamenti.set([]);
  }
}
