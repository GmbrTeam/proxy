"""
proxy.py — Proxy reverso de player, roda separado do server.py
Uso: python proxy.py
Porta padrão: 9013 (server.py usa 9012)

Como funciona:
  GET /p?url=https://warezcdn.site/filme/123
    → busca o HTML do player
    → reescreve todas as URLs internas para passarem por /p?url=...
    → serve no seu domínio (same-origin) → JS tem controle total

Deploy no Render:
  - Novo Web Service apontando para este arquivo
  - Start command: python proxy.py
  - Variável de ambiente: PROXY_SECRET=qualquer_string_aleatoria
"""

from flask import Flask, request, Response, abort
import requests
import re
import os
from urllib.parse import urljoin, urlparse, quote, unquote
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

PORT   = int(os.environ.get("PROXY_PORT", 9013))
SECRET = os.environ.get("PROXY_SECRET", "")   # opcional: exige ?secret= na URL

# ── Headers que simulam um browser real ───────────────────────────────────────
BROWSER_HEADERS = {
    "User-Agent":      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "DNT":             "1",
    "Connection":      "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest":  "document",
    "Sec-Fetch-Mode":  "navigate",
    "Sec-Fetch-Site":  "none",
    "Sec-CH-UA":       '"Chromium";v="124", "Google Chrome";v="124"',
    "Sec-CH-UA-Mobile":"?0",
    "Sec-CH-UA-Platform": '"Windows"',
}

# ── Domínios permitidos para proxy (whitelist de segurança) ───────────────────
ALLOWED_DOMAINS = [
    "warezcdn.site",
    "vidsrc-embed.ru",
    "vidsrc.me",
    "vidsrc.to",
    "vidsrc.win",
    "moviesapi.club",
    "multiembed.mov",
    "rivestream.org",
    "embed.su",
    "2embed.cc",
    "smashy.stream",
    "player.videasy.net",
]


def is_allowed(url: str) -> bool:
    try:
        host = urlparse(url).netloc.lower()
        return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)
    except Exception:
        return False


def proxy_url(target_url: str) -> str:
    """Gera URL local que aponta para o proxy."""
    return f"/p?url={quote(target_url, safe='')}"


def rewrite_html(html: str, base_url: str) -> str:
    """
    Reescreve URLs no HTML para passar pelo proxy.
    Cobre: src=, href=, action=, url(), fetch(), XMLHttpRequest, window.open.
    Injeta script anti-popup no <head>.
    """

    def rewrite_attr(match):
        attr  = match.group(1)   # src, href, action...
        quote = match.group(2)   # " ou '
        url   = match.group(3)
        if url.startswith("data:") or url.startswith("blob:") or url.startswith("#"):
            return match.group(0)
        abs_url = urljoin(base_url, url)
        if is_allowed(abs_url):
            return f'{attr}={quote}{proxy_url(abs_url)}{quote}'
        return match.group(0)

    # Reescreve atributos HTML (src, href, action, data-src)
    html = re.sub(
        r'(src|href|action|data-src)\s*=\s*(["\'])([^"\']+)\2',
        rewrite_attr,
        html,
        flags=re.IGNORECASE
    )

    # Reescreve fetch() e XMLHttpRequest com URLs de players conhecidos
    for domain in ALLOWED_DOMAINS:
        html = html.replace(
            f'https://{domain}',
            f'/p?url=https://{domain}'
        )

    # Injeta script de controle no <head> (bloqueia window.open, intercepta fetch)
    inject = """
<script>
(function(){
    // Bloqueia window.open (ads)
    var _open = window.open;
    window.open = function(url, name, specs) {
        if (!url || url === 'about:blank') return null;
        console.warn('[PROXY] window.open bloqueado:', url);
        return null;
    };

    // Intercepta fetch para reescrever URLs externas
    var _fetch = window.fetch;
    window.fetch = function(input, init) {
        if (typeof input === 'string' && input.startsWith('http') && !input.startsWith(location.origin)) {
            input = '/p?url=' + encodeURIComponent(input);
        }
        return _fetch.call(this, input, init);
    };

    // Intercepta XMLHttpRequest
    var _XHR = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function(method, url) {
        if (typeof url === 'string' && url.startsWith('http') && !url.startsWith(location.origin)) {
            url = '/p?url=' + encodeURIComponent(url);
        }
        return _XHR.apply(this, arguments);
    };

    // Bloqueia location redirect
    try {
        var _desc = Object.getOwnPropertyDescriptor(window, 'location');
        if (!_desc || _desc.configurable) {
            Object.defineProperty(window, 'location', {
                configurable: true,
                get: function() { return window._loc || (window._loc = location); },
                set: function(v) { console.warn('[PROXY] location redirect bloqueado:', v); }
            });
        }
    } catch(e) {}
})();
</script>
"""
    # Injeta antes do primeiro <script> ou após <head>
    if "<head>" in html:
        html = html.replace("<head>", "<head>" + inject, 1)
    elif "<head " in html.lower():
        html = re.sub(r'(<head[^>]*>)', r'\1' + inject, html, count=1, flags=re.IGNORECASE)
    else:
        html = inject + html

    return html


def rewrite_css(css: str, base_url: str) -> str:
    """Reescreve url() no CSS."""
    def rewrite_css_url(match):
        url = match.group(1).strip("'\"")
        if url.startswith("data:") or url.startswith("blob:"):
            return match.group(0)
        abs_url = urljoin(base_url, url)
        if is_allowed(abs_url):
            return f'url({proxy_url(abs_url)})'
        return match.group(0)
    return re.sub(r'url\(([^)]+)\)', rewrite_css_url, css)


@app.route("/p")
def proxy():
    target = request.args.get("url", "")
    if not target:
        abort(400, "Parâmetro ?url= ausente")

    # Validação de segurança: exige secret se configurado
    if SECRET and request.args.get("secret") != SECRET:
        abort(403, "Secret inválido")

    # Validação de domínio permitido
    if not is_allowed(target):
        abort(403, f"Domínio não permitido: {urlparse(target).netloc}")

    # Monta headers — inclui Referer e Origin do site alvo para parecer navegação real
    parsed   = urlparse(target)
    origin   = f"{parsed.scheme}://{parsed.netloc}"
    headers  = {**BROWSER_HEADERS, "Referer": origin, "Origin": origin}

    # Repassa cookies do browser do usuário (ajuda em sites com sessão)
    if request.cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in request.cookies.items())
        headers["Cookie"] = cookie_str

    try:
        resp = requests.get(
            target,
            headers=headers,
            timeout=20,
            allow_redirects=True,
            stream=True,
        )
    except requests.exceptions.RequestException as e:
        abort(502, f"Erro ao buscar {target}: {e}")

    content_type = resp.headers.get("Content-Type", "")
    body         = resp.content

    # Reescreve HTML
    if "text/html" in content_type:
        try:
            text = body.decode("utf-8", errors="replace")
        except Exception:
            text = body.decode("latin-1", errors="replace")
        text = rewrite_html(text, target)
        body = text.encode("utf-8")
        content_type = "text/html; charset=utf-8"

    # Reescreve CSS
    elif "text/css" in content_type:
        try:
            text = body.decode("utf-8", errors="replace")
        except Exception:
            text = body.decode("latin-1", errors="replace")
        text = rewrite_css(text, target)
        body = text.encode("utf-8")

    # Monta resposta — remove headers que atrapalham (CORS, CSP, X-Frame-Options)
    excluded = {
        "content-encoding", "transfer-encoding", "content-length",
        "x-frame-options", "content-security-policy",
        "content-security-policy-report-only",
        "x-content-type-options", "strict-transport-security",
    }
    out_headers = {
        k: v for k, v in resp.headers.items()
        if k.lower() not in excluded
    }
    out_headers["Content-Type"]                   = content_type
    out_headers["Access-Control-Allow-Origin"]     = "*"
    out_headers["Access-Control-Allow-Headers"]    = "*"
    out_headers["X-Proxy-Target"]                  = target

    return Response(body, status=resp.status_code, headers=out_headers)


@app.route("/health")
def health():
    return {"status": "ok", "allowed_domains": ALLOWED_DOMAINS}


if __name__ == "__main__":
    print(f"[PROXY] Rodando na porta {PORT}")
    print(f"[PROXY] Domínios permitidos: {', '.join(ALLOWED_DOMAINS)}")
    if SECRET:
        print(f"[PROXY] Secret ativo — exige ?secret={SECRET}")
    app.run(host="0.0.0.0", port=PORT, debug=False)
