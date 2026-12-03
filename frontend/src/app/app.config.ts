import { ApplicationConfig, provideBrowserGlobalErrorListeners } from '@angular/core';
import { provideHttpClient, withXsrfConfiguration } from '@angular/common/http';

// Il backend vuole sulle richieste che scrivono l'intestazione X-CSRF-Token uguale al cookie __Host-sid-csrf
// (doppio invio, come rsTask): HttpClient la aggiunge da sé alle richieste verso lo stesso sito.
export const appConfig: ApplicationConfig = {
  providers: [
    provideBrowserGlobalErrorListeners(),
    provideHttpClient(
      withXsrfConfiguration({ cookieName: '__Host-sid-csrf', headerName: 'X-CSRF-Token' }),
    ),
  ],
};
