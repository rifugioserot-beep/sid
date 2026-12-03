"""Le due pagine HTML del server OAuth, rese dal backend: il consenso e l'errore. Semplici e senza script: ogni
valore passa da `html.escape`, e la CSP della pagina permette solo gli stili in linea e il modulo verso sid e verso
l'indirizzo di ritorno di Claude (Chrome applica `form-action` anche al rimando dopo l'invio del modulo)."""
from __future__ import annotations

from html import escape

from fastapi.responses import HTMLResponse

from app.oauth.servizio import Consenso

_STILE = """
body { font-family: system-ui, sans-serif; margin: 0; padding: 16px; background: #f6f6f4; color: #222; }
main { max-width: 460px; margin: 10vh auto 0; background: #fff; border-radius: 12px; padding: 24px;
       box-shadow: 0 1px 4px rgba(0,0,0,.08); }
h1 { font-size: 1.3rem; margin: 0 0 12px; }
p { line-height: 1.5; }
.pulsanti { display: flex; gap: 12px; margin-top: 20px; }
button { flex: 1; padding: 12px; font-size: 1rem; border-radius: 8px; border: 1px solid #bbb; background: #fff;
         cursor: pointer; }
button.si { background: #1a5d3a; color: #fff; border-color: #1a5d3a; }
.nota { font-size: .85rem; color: #666; margin-top: 20px; }
@media (prefers-color-scheme: dark) {
  body { background: #161616; color: #eee; } main { background: #222; box-shadow: none; }
  button { background: #2b2b2b; color: #eee; border-color: #555; } .nota { color: #aaa; }
}
"""


def _pagina(titolo: str, corpo: str, *, csp: str, stato: int = 200) -> HTMLResponse:
    html = (f'<!doctype html><html lang="it"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>{escape(titolo)} · sid</title>'
            f"<style>{_STILE}</style></head><body><main>{corpo}</main></body></html>")
    # strict-origin: il Referer porta solo l'origine (il token della richiesta «?r=…» non finisce nel Referer della
    # POST, che Apache scrive nel log) e il modulo del consenso arriva con l'Origin vero. Con no-referrer il browser
    # manda «Origin: null» e il controllo CSRF lo rifiutava (collaudo del 03/12/2026)
    return HTMLResponse(html, status_code=stato,
                        headers={"Content-Security-Policy": csp, "Referrer-Policy": "strict-origin"})


def pagina_consenso(c: Consenso, *, email: str) -> HTMLResponse:
    nome = escape(c.nome_client)
    corpo = (
        f"<h1>Collegare sid a {nome}?</h1>"
        f"<p><strong>{nome}</strong> chiede di usare sid con il tuo account <strong>{escape(email)}</strong>.</p>"
        "<p>Potrà usare gli strumenti di sid: per ora leggere la posta delle caselle che hai collegato e preparare "
        "bozze.</p>"
        f"<p>Dopo la scelta tornerai su <strong>{escape(c.host_ritorno)}</strong>.</p>"
        '<form method="post" action="/oauth/decisione">'
        f'<input type="hidden" name="r" value="{escape(c.token)}">'
        f'<input type="hidden" name="segreto" value="{escape(c.segreto)}">'
        '<div class="pulsanti"><button type="submit" name="scelta" value="nega">Nega</button>'
        '<button class="si" type="submit" name="scelta" value="consenti">Consenti</button></div></form>'
        '<p class="nota">Puoi togliere il collegamento quando vuoi dalla pagina «Collegamenti» di sid.</p>')
    csp = (f"default-src 'none'; style-src 'unsafe-inline'; form-action 'self' {c.origine_ritorno}; "
           "frame-ancestors 'none'; base-uri 'none'")
    return _pagina("Collegamento a Claude", corpo, csp=csp)


def pagina_errore(messaggio: str, *, stato: int = 400) -> HTMLResponse:
    corpo = f"<h1>Collegamento non riuscito</h1><p>{escape(messaggio)}</p>"
    return _pagina("Collegamento non riuscito", corpo, stato=stato,
                   csp="default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
