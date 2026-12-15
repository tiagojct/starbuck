"""`starbuck web`: check a manuscript in a local browser view.

The server listens on 127.0.0.1 only. The first visit carries a random key in the URL, which
becomes an HttpOnly, SameSite=Strict cookie. Every other request needs that cookie, the right
Host header and, for POST, a same-origin JSON request. Manuscripts and reports stay on this
computer; the page and its assets are served from this module.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hmac
import json
import secrets
import sys
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .check import check_document
from .claims import (apply, judge, judge_parallel, judge_settings, judge_status, not_run, prepare,
                     remove_judge_settings, save_judge_settings, validate)
from .cli import make_sources
from .parse import ParseError, read_manuscript
from .render import RenderError, render
from .report import report_stem, write_outputs

ALLOWED = {".md", ".qmd", ".markdown", ".rmd", ".txt", ".docx", ".tex", ".ltx"}
BIBLIOGRAPHY = {".bib", ".bibtex", ".biblatex", ".json", ".yaml", ".yml"}
MAX_BODY = 48_000_000  # bytes of JSON (base64 included)
MAX_UPLOAD = 32_000_000  # bytes after decoding all uploaded files
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class WebError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _parse_cookies(header: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (header or "").split(";"):
        i = part.find("=")
        if i > 0:
            out[part[:i].strip()] = part[i + 1:].strip()
    return out


def check_request(method: str, pathname: str, key: str | None, headers: dict[str, str | None],
                  port: int, token: str) -> tuple[int, str, dict[str, str]]:
    """What the server does before routing: refuse, set the first-visit cookie, or allow."""
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    common = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
              "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
    if headers.get("host") not in hosts:
        return 403, "Wrong host.", common
    name = f"starbuck_{port}"
    if method == "GET" and pathname == "/" and key is not None:
        if not _same(key, token):
            return 403, "This link is not valid. Open Starbuck again.", common
        return 303, "", {**common, "Set-Cookie": f"{name}={token}; HttpOnly; SameSite=Strict; Path=/",
                         "Location": "/"}
    if not _same(_parse_cookies(headers.get("cookie")).get(name, ""), token):
        return 403, "Open Starbuck with the link in its terminal window.", common
    if method == "POST":
        origin = headers.get("origin")
        if origin and origin not in [f"http://{h}" for h in hosts]:
            return 403, "Wrong origin.", common
        site = headers.get("sec-fetch-site")
        if site and site != "same-origin":
            return 403, "Wrong origin.", common
        if not str(headers.get("content-type") or "").startswith("application/json"):
            return 415, "JSON only.", common
    return 0, "", common


async def _run_check(path: Path, out_dir: Path, claims: bool,
                     bibliography: list[Path] | None = None) -> tuple[dict, dict, bytes | None, Path | None, str]:
    doc = read_manuscript(path, bibliography or None)
    if doc.style == "none":
        raise WebError(400, "No citations were found. Add [@key] citations with a bibliography, or numbered [1] "
                            "citations with a numbered list under a References or Sources heading.")
    async with make_sources() as src:
        result = await check_document(doc, src)
        if claims:
            settings = judge_settings()
            if not settings:
                raise WebError(400, "No language model is configured for claim support. Set STARBUCK_JUDGE_URL and "
                                    "STARBUCK_JUDGE_MODEL, or turn off claim support.")
            prepared = await prepare(doc, result, src)
            verdicts = await judge(prepared["claims"], settings, None, parallel=judge_parallel(), cache=src.disk)
            apply(result, validate(prepared, verdicts), settings["model"])
            result["sources"] = sorted(src.used)
        else:
            not_run(result, "not requested (starbuck web)")
    paths = write_outputs(result, out_dir, report_stem(doc.path))
    html_bytes = None
    report_path = None
    render_error = ""
    try:
        rendered = render(paths["qmd"], ["html"])
        if "html" in rendered:
            report_path = rendered["html"]
            html_bytes = report_path.read_bytes()
    except RenderError as exc:
        render_error = str(exc)
    return result, paths, html_bytes, report_path, render_error


class StarbuckServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], handler: type[BaseHTTPRequestHandler], token: str, cwd: Path) -> None:
        super().__init__(addr, handler)
        self.token = token
        self.cwd = cwd
        self.busy = False
        self.busy_lock = threading.Lock()
        self.reports: dict[str, bytes] = {}
        self.reports_lock = threading.Lock()

    def remember_report(self, data: bytes) -> str:
        rid = secrets.token_urlsafe(8)
        with self.reports_lock:
            self.reports[rid] = data
            while len(self.reports) > 8:
                self.reports.pop(next(iter(self.reports)))
        return rid


class Handler(BaseHTTPRequestHandler):
    server: StarbuckServer

    def log_message(self, fmt: str, *args) -> None:
        return

    def _send(self, status: int, body: bytes | str, content_type: str, headers: dict[str, str] | None = None) -> None:
        raw = body.encode() if isinstance(body, str) else body
        h = {"Content-Type": content_type, "Content-Length": str(len(raw)),
             "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
        if headers:
            h.update(headers)
        self.send_response(status)
        for k, v in h.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _json(self, status: int, obj: object) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8",
                   {"X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"})

    def _read_json(self) -> dict:
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError:
            raise WebError(400, "Bad Content-Length.")
        if length > MAX_BODY:
            raise WebError(413, "The upload is too large.")
        data = self.rfile.read(length) if length else b""
        if not data.strip():
            return {}
        try:
            obj = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise WebError(400, "The request is not valid JSON.")
        if not isinstance(obj, dict):
            raise WebError(400, "The request must be a JSON object.")
        return obj

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        key = parse_qs(parsed.query).get("t", [None])[0]
        status, text, headers = check_request(
            "GET", parsed.path, key,
            {"host": self.headers.get("Host"), "cookie": self.headers.get("Cookie"),
             "content-type": self.headers.get("Content-Type")}, self.server.server_port, self.server.token)
        if status == 303:
            self._send(303, "", "text/plain; charset=utf-8", headers)
            return
        if status:
            self._send(status, text, "text/plain; charset=utf-8", headers)
            return
        if parsed.path in ("/", "/index.html"):
            self._send(200, INDEX_HTML, "text/html; charset=utf-8",
                       {"Content-Security-Policy": CSP, "X-Frame-Options": "DENY",
                        "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})
        elif parsed.path == "/app.css":
            self._send(200, APP_CSS, "text/css; charset=utf-8", {"Content-Security-Policy": CSP})
        elif parsed.path == "/app.js":
            self._send(200, APP_JS, "text/javascript; charset=utf-8", {"Content-Security-Policy": CSP})
        elif parsed.path == "/api/info":
            status = judge_status()
            self._json(200, {"version": __version__, "cwd": str(self.server.cwd),
                             "judge": status["configured"], "judge_status": status, "max_upload": MAX_UPLOAD})
        elif parsed.path == "/api/judge":
            self._json(200, judge_status())
        elif parsed.path.startswith("/report/"):
            rid = parsed.path[len("/report/"):]
            with self.server.reports_lock:
                data = self.server.reports.get(rid)
            if data is None:
                self._send(404, "Report not found.", "text/plain; charset=utf-8")
            else:
                self._send(200, data, "text/html; charset=utf-8")
        else:
            self._send(404, "Not found.", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        status, text, headers = check_request(
            "POST", parsed.path, None,
            {"host": self.headers.get("Host"), "cookie": self.headers.get("Cookie"),
             "origin": self.headers.get("Origin"), "sec-fetch-site": self.headers.get("Sec-Fetch-Site"),
             "content-type": self.headers.get("Content-Type")},
            self.server.server_port, self.server.token)
        if status:
            self._send(status, text, "text/plain; charset=utf-8", headers)
            return
        if parsed.path not in ("/api/check", "/api/judge"):
            self._json(404, {"error": "Not found."})
            return
        try:
            body = self._read_json()
            if parsed.path == "/api/judge":
                self._judge_change(body)
                return
            if not self.server.busy_lock.acquire(blocking=False):
                raise WebError(409, "A check is already running. Wait for it to finish.")
            self.server.busy = True
            try:
                response = self._check(body)
            finally:
                self.server.busy = False
                self.server.busy_lock.release()
            self._json(200, response)
        except WebError as exc:
            self._json(exc.status, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - the page shows the error and stays open
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _judge_change(self, body: dict) -> None:
        status = judge_status()
        if status["source"] == "environment":
            raise WebError(409, "The judge is set by STARBUCK_JUDGE_* environment variables. "
                                "Remove them to change it here.")
        try:
            if body.get("remove") is True:
                status = remove_judge_settings()
            else:
                status = save_judge_settings(str(body.get("url") or ""), str(body.get("model") or ""),
                                             str(body.get("key") or ""))
        except ValueError as exc:
            raise WebError(400, str(exc))
        self._json(200, status)

    def _check(self, body: dict) -> dict:
        claims = body.get("claims") is True
        if claims and judge_settings() is None:
            raise WebError(400, "No language model is configured for claim support.")
        uploaded = body.get("files")
        if uploaded is not None:
            if not isinstance(uploaded, list) or not uploaded:
                raise WebError(400, "No files were sent.")
            with tempfile.TemporaryDirectory(prefix="starbuck-web-") as tmp:
                folder = Path(tmp)
                total = 0
                names: set[str] = set()
                manuscript: Path | None = None
                bibliography: list[Path] = []
                for item in uploaded:
                    if not isinstance(item, dict):
                        raise WebError(400, "Bad file entry.")
                    name = str(item.get("name") or "").replace("\\", "/").split("/")[-1]
                    if not name or name in (".", ".."):
                        raise WebError(400, "A file has no name.")
                    if name in names:
                        raise WebError(400, f"Two files have the same name: {name}.")
                    names.add(name)
                    try:
                        raw = base64.b64decode(str(item.get("data") or ""), validate=True)
                    except (binascii.Error, ValueError):
                        raise WebError(400, f"The file {name} is not valid base64.")
                    total += len(raw)
                    if total > MAX_UPLOAD:
                        raise WebError(413, "The files are too large.")
                    dest = folder / name
                    dest.write_bytes(raw)
                    suffix = dest.suffix.lower()
                    if suffix in BIBLIOGRAPHY:
                        bibliography.append(dest)
                    if manuscript is None and suffix in ALLOWED:
                        manuscript = dest
                if manuscript is None:
                    raise WebError(400, "None of the files is a Word, LaTeX, Markdown or Quarto manuscript.")
                try:
                    result, _paths, html_bytes, _report_path, render_error = asyncio.run(
                        _run_check(manuscript, folder / "_starbuck", claims, bibliography))
                except ParseError as exc:
                    raise WebError(400, str(exc))
                report_path = None  # the temporary folder is removed after the response
                display = manuscript.name
                mpath = ""
        else:
            raw_path = str(body.get("path") or "").strip()
            if not raw_path:
                raise WebError(400, "Choose a manuscript file or enter its path.")
            p = Path(raw_path).expanduser()
            if not p.is_absolute():
                p = self.server.cwd / p
            p = p.resolve()
            if not p.is_file():
                raise WebError(404, f"No file at {raw_path}.")
            if p.suffix.lower() not in ALLOWED:
                raise WebError(415, "Starbuck reads Word (.docx), LaTeX (.tex), Markdown (.md) and Quarto (.qmd) files.")
            try:
                result, _paths, html_bytes, report_path, render_error = asyncio.run(
                    _run_check(p, p.parent / "_starbuck", claims))
            except ParseError as exc:
                raise WebError(400, str(exc))
            display = p.name
            mpath = str(p)
        report_url = ""
        if html_bytes is not None:
            report_url = f"/report/{self.server.remember_report(html_bytes)}"
        result["report_url"] = report_url
        return {"ok": True, "manuscript": {"name": display, "path": mpath}, "report": result,
                "report_url": report_url, "report_path": str(report_path) if report_path else "",
                "render_error": render_error}


def start_web(port: int = 0, cwd: Path | None = None) -> StarbuckServer:
    token = secrets.token_urlsafe(24)
    server = StarbuckServer(("127.0.0.1", max(0, port)), Handler, token, (cwd or Path.cwd()).resolve())
    return server


def web_main(args: argparse.Namespace) -> int:
    try:
        server = start_web(args.port)
    except OSError as exc:
        print(f"starbuck: cannot listen on port {args.port}: {exc}", file=sys.stderr)
        return 2
    url = f"http://127.0.0.1:{server.server_port}/?t={server.token}"
    print(f"Starbuck is running. Open:\n{url}\nTo stop it, press Ctrl+C.", flush=True)
    if not getattr(args, "no_open", False):
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


INDEX_HTML = r"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>Starbuck: reference checks</title>
<link rel="stylesheet" href="/app.css">
<script type="module" src="/app.js"></script>
</head>
<body class="probatio-scope">
<a class="skip-link" href="#main">Skip to content</a>
<header class="app-header">
  <div class="header-inner">
    <div class="brand">
      <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <rect x="4" y="4" width="16" height="16"></rect>
        <path d="M8 8.5h8M8 11.5h8M8 14.5h5" class="brand-rule"></path>
        <path d="M8 17.5h8" class="brand-accent"></path>
      </svg>
      <span>Starbuck</span>
    </div>
    <p class="meta header-note">Reference checks for manuscripts</p>
    <button type="button" id="theme-toggle" class="btn btn-quiet header-tool">Use light theme</button>
  </div>
</header>
<main id="main" class="container">
  <div class="workspace">
    <section class="intake" aria-labelledby="intake-title">
      <h1 id="intake-title">Check a manuscript</h1>
      <p class="lead">Find missing, mismatched and retracted references. Drop a manuscript with its bibliography files, or enter a path on this computer.</p>
      <form id="check-form" novalidate>
        <div id="dropzone" class="dropzone" tabindex="0" role="button" aria-describedby="drop-help">
          <p class="drop-title">Drop a manuscript here</p>
          <p id="drop-help" class="help">Word, LaTeX, Markdown or Quarto. Drop separate .bib, .json or .yaml files with it.</p>
          <button type="button" id="choose-btn" class="btn btn-secondary">Choose files</button>
          <input type="file" id="file-input" multiple hidden
                 accept=".docx,.tex,.ltx,.md,.qmd,.markdown,.rmd,.txt,.bib,.json,.yaml,.yml">
          <ul id="file-list" class="file-list" aria-live="polite"></ul>
        </div>
        <div class="or" aria-hidden="true"><span>or</span></div>
        <div class="field">
          <label for="path-input">File on this computer</label>
          <input id="path-input" class="input" type="text" spellcheck="false" autocomplete="off"
                 placeholder="/Users/you/paper.qmd">
          <p id="cwd-help" class="help"></p>
        </div>
        <label class="check" id="claims-row" hidden>
          <input type="checkbox" id="claims-check">
          <span>Check claim support (uses the configured judge model)</span>
        </label>
        <div class="judge-row">
          <span id="judge-status" class="help">No judge model configured</span>
          <button type="button" id="judge-btn" class="btn btn-quiet">Judge settings</button>
        </div>
        <p id="form-error" class="error" role="alert" hidden></p>
        <div class="actions">
          <button type="submit" id="run-btn" class="btn btn-primary">Check references</button>
          <span id="busy-status" class="status" role="status" aria-live="polite"></span>
        </div>
      </form>
    </section>
    <section id="results" class="results" aria-live="polite" aria-labelledby="results-title">
      <div id="empty-state" class="empty">
        <h2 id="results-title" class="section-title">What Starbuck checks</h2>
        <p>Each cited reference gets three checks: the identifier resolves or the work is found by search; title, first author and year match the record; and the work has no retraction, expression of concern or correction.</p>
        <p>It also lists citations without a bibliography entry, entries the text does not cite, and sentences that state a finding without a citation.</p>
      </div>
      <div id="result-view" hidden></div>
    </section>
  </div>
</main>
<dialog id="judge-dialog" class="judge-dialog" aria-labelledby="judge-title">
  <form id="judge-form" novalidate>
    <div class="judge-head">
      <h2 id="judge-title">Judge model</h2>
      <button type="button" id="judge-close" class="btn btn-quiet">Close</button>
    </div>
    <p class="help">Any OpenAI-compatible endpoint: a hosted provider or a local server such as Ollama. The key is saved on this computer and sent only to that endpoint.</p>
    <div class="field">
      <label for="judge-url">Endpoint</label>
      <input id="judge-url" class="input" type="text" spellcheck="false" autocomplete="off" placeholder="https://api.example.org/v1">
    </div>
    <div class="field">
      <label for="judge-model">Model</label>
      <input id="judge-model" class="input" type="text" spellcheck="false" autocomplete="off" placeholder="model-name">
    </div>
    <div class="field">
      <label for="judge-key">API key</label>
      <input id="judge-key" class="input" type="password" spellcheck="false" autocomplete="off">
      <p id="judge-key-help" class="help">Not needed for a local server.</p>
    </div>
    <p id="judge-env-note" class="note-block" hidden></p>
    <p id="judge-error" class="error" role="alert" hidden></p>
    <div class="actions judge-actions">
      <button type="button" id="judge-remove" class="btn btn-secondary" hidden>Remove</button>
      <button type="submit" id="judge-save" class="btn btn-primary">Save</button>
    </div>
  </form>
</dialog>
</body>
</html>
"""

APP_CSS = r""":root {
  --font-ui: "Public Sans", "JetBrains Mono", system-ui, -apple-system, "Segoe UI", sans-serif;
  --font-display: "IBM Plex Serif", Georgia, "Times New Roman", serif;
  --font-reading: "IBM Plex Serif", Georgia, "Times New Roman", serif;
  --font-code: "JetBrains Mono", ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  --bg: #151515;
  --surface: #101010;
  --raised: #1d1d1d;
  --overlay: #1d1d1d;
  --text: #e2e2e2;
  --text-2: #ababab;
  --text-3: #8f8f8f;
  --border-subtle: #363636;
  --border: #6e6e6e;
  --border-strong: #e2e2e2;
  --accent: #419cff;
  --accent-hover: #66b3ff;
  --accent-on: #12171c;
  --accent-subtle: #1e2835;
  --accent-2: #5fcc74;
  --accent-2-wash: #1e2b1f;
  --focus: #007aff;
  --selection-bg: #0059d1;
  --selection-text: #ffffff;
  --primary-bg: #e2e2e2;
  --primary-text: #151515;
  --primary-hover-bg: #419cff;
  --primary-hover-text: #12171c;
  --secondary-bg: #151515;
  --secondary-border: #6e6e6e;
  --secondary-text: #e2e2e2;
  --field-bg: #101010;
  --field-border: #6e6e6e;
  --field-text: #e2e2e2;
  --field-placeholder: #8f8f8f;
  --status-bg: #262626;
  --code-bg: #0b0b0b;
  --code-text: #e6e6e6;
  color-scheme: dark;
}

:root[data-theme="light"] {
  --bg: #ebebeb;
  --surface: #e0e0e0;
  --raised: #f6f6f6;
  --overlay: #f6f6f6;
  --text: #1a1a1a;
  --text-2: #464646;
  --text-3: #606060;
  --border-subtle: #c1c1c1;
  --border: #7b7b7b;
  --border-strong: #1a1a1a;
  --accent: #0059d1;
  --accent-hover: #0059d1;
  --accent-on: #ffffff;
  --accent-subtle: #d1daea;
  --accent-2: #0e6d2c;
  --accent-2-wash: #cfded1;
  --focus: #007aff;
  --selection-bg: #0064e1;
  --selection-text: #ffffff;
  --primary-bg: #1a1a1a;
  --primary-text: #ebebeb;
  --primary-hover-bg: #0059d1;
  --primary-hover-text: #ffffff;
  --secondary-bg: #ebebeb;
  --secondary-border: #7b7b7b;
  --secondary-text: #1a1a1a;
  --field-bg: #e0e0e0;
  --field-border: #7b7b7b;
  --field-text: #1a1a1a;
  --field-placeholder: #606060;
  --status-bg: #e0e0e0;
  --code-bg: #1a1a1a;
  --code-text: #e6e6e6;
  color-scheme: light;
}

*, *::before, *::after { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--font-ui);
  font-size: 1rem;
  line-height: 1.5;
  font-variant-numeric: lining-nums proportional-nums;
  caret-color: var(--focus);
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  scrollbar-color: var(--border) transparent;
}
::selection { background: var(--selection-bg); color: var(--selection-text); }
a { color: var(--accent); text-decoration-thickness: 1px; text-underline-offset: 0.2em; }
a:hover { color: var(--accent-hover); text-decoration-thickness: 2px; }
button, input { font: inherit; color: inherit; }
[hidden] { display: none !important; }
:focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
h1, h2, h3 { font-family: var(--font-display); font-optical-sizing: auto; font-weight: 600; line-height: 1.18; letter-spacing: -0.015em; text-wrap: balance; margin: 0 0 0.5rem; }
h1 { font-size: clamp(2rem, 4vw, 2.75rem); line-height: 1.08; }
h2 { font-size: 1.65rem; }
h3 { font-size: 1.12rem; }
p { margin: 0 0 0.85rem; text-wrap: pretty; }
code, pre { font-family: var(--font-code); font-size: 0.86rem; font-variant-ligatures: none; }
.meta { font-family: var(--font-code); font-size: 0.875rem; color: var(--text-3); letter-spacing: 0.02em; }
.help { color: var(--text-2); font-size: 0.875rem; margin: 0; }
.skip-link { position: absolute; left: 1rem; top: -4rem; z-index: 50; padding: 0.5rem 1rem; background: var(--text); color: var(--bg); text-decoration: none; }
.skip-link:focus { top: 0.5rem; }

.app-header { background: var(--bg); border-bottom: 1px solid var(--border-subtle); }
.header-inner { max-width: 76rem; margin: 0 auto; padding: 0.7rem clamp(1rem, 4vw, 2.5rem); display: flex; align-items: center; gap: 0.75rem 1.25rem; flex-wrap: wrap; min-height: 3.75rem; }
.brand { display: inline-flex; align-items: center; gap: 0.5rem; font-family: var(--font-display); font-size: 1.2rem; font-weight: 600; white-space: nowrap; }
.brand svg { width: 22px; height: 22px; fill: none; stroke: currentColor; stroke-width: 1.5; }
.brand svg .brand-rule { stroke: currentColor; }
.brand svg .brand-accent { stroke: var(--accent); }
.header-note { margin: 0; }
.header-tool { margin-left: auto; }

.container { max-width: 76rem; margin: 0 auto; padding: 0 clamp(1rem, 4vw, 2.5rem); }
.workspace { display: grid; grid-template-columns: minmax(18rem, 23rem) minmax(0, 1fr); gap: 2.5rem 3.5rem; padding: 2rem 0 4rem; align-items: start; }
.lead { color: var(--text-2); max-width: 42ch; margin-bottom: 1.25rem; }
.intake { min-width: 0; }

.btn { display: inline-flex; align-items: center; justify-content: center; gap: 0.4rem; min-height: 44px; padding: 0.5rem 1rem; border: 1px solid var(--primary-bg); border-radius: 2px; background: var(--primary-bg); color: var(--primary-text); font-family: var(--font-ui); font-size: 1rem; font-weight: 600; line-height: 1.2; text-decoration: none; cursor: pointer; transition: background-color 120ms ease-out, border-color 120ms ease-out, color 120ms ease-out; }
.btn:hover { background: var(--primary-hover-bg); border-color: var(--primary-hover-bg); color: var(--primary-hover-text); }
.btn:disabled { background: var(--surface); color: var(--text-3); border-color: var(--border-subtle); cursor: not-allowed; }
.btn-secondary { background: var(--secondary-bg); color: var(--secondary-text); border-color: var(--secondary-border); }
.btn-secondary:hover { background: var(--raised); color: var(--text); border-color: var(--text); }
.btn-quiet { background: transparent; color: var(--text); border-color: transparent; min-height: 36px; padding: 0.35rem 0.6rem; font-size: 0.875rem; font-weight: 500; }
.btn-quiet:hover { background: var(--raised); color: var(--text); border-color: var(--border-subtle); }

.dropzone { display: flex; flex-direction: column; align-items: flex-start; gap: 0.5rem; padding: 1.25rem; border: 1px dashed var(--border); background: var(--surface); transition: border-color 120ms ease-out, background-color 120ms ease-out; }
.dropzone.dragging { border-color: var(--accent); background: var(--accent-subtle); }
.dropzone:focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
.drop-title { font-family: var(--font-display); font-weight: 600; font-size: 1.1rem; margin: 0; }
.file-list { list-style: none; margin: 0.25rem 0 0; padding: 0; width: 100%; }
.file-list li { font-family: var(--font-code); font-size: 0.8rem; padding: 0.3rem 0; border-top: 1px solid var(--border-subtle); overflow-wrap: anywhere; }
.file-list li:first-child { border-top: 0; }
.file-list .file-note { color: var(--text-3); font-family: var(--font-ui); font-size: 0.875rem; }
.or { display: flex; align-items: center; gap: 0.65rem; margin: 1rem 0; color: var(--text-3); font-size: 0.875rem; }
.or::before, .or::after { content: ""; height: 1px; background: var(--border-subtle); flex: 1; }
.field { display: grid; gap: 0.25rem; margin-bottom: 0.9rem; }
.field label { font-size: 0.875rem; font-weight: 600; }
.input { width: 100%; min-height: 44px; padding: 0.5rem 0.75rem; border: 1px solid var(--field-border); border-radius: 0; background: var(--field-bg); color: var(--field-text); }
.input::placeholder { color: var(--field-placeholder); }
.input:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
.check { display: flex; align-items: flex-start; gap: 0.5rem; font-size: 0.9rem; color: var(--text-2); margin: 0 0 0.9rem; }
.check input { margin-top: 0.25rem; accent-color: var(--accent); width: 1rem; height: 1rem; }
.error { border: 1px solid var(--border); background: var(--status-bg); color: var(--text); padding: 0.65rem 0.8rem; margin: 0 0 0.9rem; font-size: 0.9rem; }
.actions { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
.status { color: var(--text-2); font-size: 0.875rem; }
.status:not(:empty)::after { content: "…"; display: inline-block; animation: dots 1.2s steps(3, end) infinite; width: 1.2em; text-align: left; overflow: hidden; vertical-align: bottom; }
@keyframes dots { 0% { width: 0; } 100% { width: 1.2em; } }

.results { min-width: 0; }
.empty { color: var(--text-2); max-width: 54ch; }
.section-title { font-size: 1.65rem; margin-bottom: 0.75rem; }
.result-head { display: flex; align-items: baseline; justify-content: space-between; gap: 1rem; flex-wrap: wrap; margin-bottom: 0.75rem; }
.result-file { font-family: var(--font-code); font-size: 0.9rem; margin: 0; color: var(--text); overflow-wrap: anywhere; }
.result-meta { margin: 0 0 1rem; color: var(--text-2); }
.counts { list-style: none; display: flex; flex-wrap: wrap; gap: 0.25rem 1.5rem; margin: 0 0 1rem; padding: 0.65rem 0; border-block: 2px solid var(--border); }
.counts li { display: flex; align-items: baseline; gap: 0.4rem; }
.counts .n { font-size: 1.2rem; font-weight: 600; font-variant-numeric: tabular-nums; }
.counts .lbl { font-size: 0.875rem; color: var(--text-2); }
.counts .count-pass .n { color: var(--accent-2); }
.counts .count-fail .n, .counts .count-error .n { color: var(--text); }
.report-line { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; margin: 0.75rem 0 1.25rem; }
.report-line .path { font-family: var(--font-code); font-size: 0.78rem; color: var(--text-3); overflow-wrap: anywhere; }
.section { margin-top: 1.75rem; }
.section > h3 { font-size: 1.12rem; padding-bottom: 0.35rem; border-bottom: 1px solid var(--border); }
.ref { padding: 0.85rem 0; border-top: 1px solid var(--border-subtle); }
.ref:first-of-type { border-top: 0; }
.ref-head { display: flex; align-items: baseline; gap: 0.75rem; flex-wrap: wrap; }
.ref-key { font-family: var(--font-code); font-size: 0.82rem; color: var(--text-2); }
.ref-verdict { font-size: 0.78rem; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; padding: 0.05rem 0.35rem; border: 1px solid var(--border); }
.ref-fail .ref-verdict, .ref-error .ref-verdict { border-color: var(--border-strong); color: var(--text); }
.ref-warn .ref-verdict { border-style: dashed; color: var(--text); }
.ref-note .ref-verdict { border-style: dotted; color: var(--text-2); }
.ref-pass .ref-verdict { border-color: var(--accent-2); color: var(--accent-2); }
.ref-label { font-family: var(--font-reading); margin: 0.3rem 0 0.4rem; overflow-wrap: anywhere; color: var(--text); }
.ref-findings { margin: 0 0 0.4rem; padding-left: 1.2rem; }
.ref-findings li { margin-bottom: 0.25rem; overflow-wrap: anywhere; }
.ref-note-line { color: var(--text-2); }
.ref-id { font-size: 0.82rem; color: var(--text-2); margin: 0.2rem 0; }
.ref-quote { margin: 0.35rem 0 0; padding-left: 0.75rem; border-left: 2px solid var(--border); color: var(--text-2); font-family: var(--font-reading); font-size: 0.95rem; overflow-wrap: anywhere; }
.ref-quote .line { font-family: var(--font-code); font-size: 0.75rem; color: var(--text-3); margin-right: 0.4rem; }
.list-plain { margin: 0; padding-left: 1.2rem; }
.list-plain li { margin-bottom: 0.3rem; overflow-wrap: anywhere; }
details { margin-top: 1rem; border-top: 1px solid var(--border-subtle); padding-top: 0.6rem; }
details > summary { cursor: pointer; font-weight: 600; color: var(--text-2); }
details > summary:hover { color: var(--text); }
.table-wrap { overflow-x: auto; margin-top: 0.6rem; }
table { width: 100%; min-width: 30rem; border-collapse: collapse; font-size: 0.92rem; font-variant-numeric: lining-nums tabular-nums; }
th, td { text-align: left; vertical-align: baseline; padding: 0.45rem 0.75rem 0.45rem 0; border-bottom: 1px solid var(--border-subtle); }
th { font-size: 0.875rem; font-weight: 600; color: var(--text-2); border-bottom-color: var(--border); }
.code { font-family: var(--font-code); font-size: 0.82rem; }
.small { font-size: 0.875rem; color: var(--text-2); }
.note-block { background: var(--accent-2-wash); border: 1px solid var(--accent-2); padding: 0.6rem 0.8rem; margin: 0.75rem 0; font-size: 0.9rem; }
.judge-row { display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; margin: 0 0 0.9rem; flex-wrap: wrap; }
.judge-dialog { border: 1px solid var(--border-strong); border-radius: 2px; background: var(--raised); color: var(--text); padding: 1.25rem; width: min(32rem, calc(100vw - 2rem)); max-height: calc(100dvh - 2rem); overflow-y: auto; }
.judge-dialog::backdrop { background: rgb(0 0 0 / 0.58); }
.judge-head { display: flex; align-items: center; justify-content: space-between; gap: 1rem; margin-bottom: 0.5rem; }
.judge-head h2 { margin: 0; }
.judge-dialog .field { margin-bottom: 0.75rem; }
.judge-actions { justify-content: flex-end; margin-top: 0.75rem; }

@media (max-width: 56rem) {
  .workspace { grid-template-columns: minmax(0, 1fr); gap: 2rem; padding-top: 1.5rem; }
  .lead { max-width: 60ch; }
  .header-note { display: none; }
}
@media (max-width: 34rem) {
  .header-inner { padding-inline: 1rem; }
  .container { padding-inline: 1rem; }
  .results { min-width: 0; }
  h1 { font-size: 1.9rem; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { transition: none !important; animation: none !important; }
}
@media print {
  .app-header, .intake, .skip-link { display: none; }
  .workspace { display: block; padding: 0; }
  body { background: #fff; color: #000; }
}
"""

APP_JS = r"""const $ = (id) => document.getElementById(id);
const MANUSCRIPT_EXT = new Set(["docx", "tex", "ltx", "md", "qmd", "markdown", "rmd", "txt"]);
const VERDICT_LABEL = { fail: "Fail", error: "Not checked", warn: "Check", note: "Note", pass: "Pass" };
const SEVERITY = { fail: 0, error: 1, warn: 2, note: 3, pass: 4 };
let files = [];
let busy = false;
let info = { judge: false, judge_status: { configured: false, source: "none", url: "", model: "", hasKey: false }, cwd: "" };
let judge = info.judge_status;

function renderJudge() {
  const status = $("judge-status");
  if (judge.configured) {
    status.textContent = `Judge: ${judge.model}${judge.source === "environment" ? " (environment)" : ""}`;
  } else {
    status.textContent = "No judge model configured";
  }
  $("claims-row").hidden = !judge.configured;
  if (!judge.configured) $("claims-check").checked = false;
}

function openJudgeDialog() {
  const env = judge.source === "environment";
  $("judge-error").hidden = true;
  $("judge-url").value = judge.url || "";
  $("judge-model").value = judge.model || "";
  $("judge-key").value = "";
  $("judge-key-help").textContent = judge.hasKey
    ? "A key is saved. Leave it empty to keep it for the same endpoint."
    : "Not needed for a local server.";
  $("judge-env-note").hidden = !env;
  $("judge-env-note").textContent = env
    ? "The judge is set by STARBUCK_JUDGE_* environment variables. Remove them to change it here."
    : "";
  for (const id of ["judge-url", "judge-model", "judge-key"]) $(id).disabled = env;
  $("judge-save").hidden = env;
  $("judge-remove").hidden = !(judge.configured && judge.source === "settings");
  if (!env) $("judge-remove").disabled = false;
  $("judge-dialog").showModal();
  if (!env) $("judge-url").focus();
}

function setJudge(status) {
  judge = status;
  info.judge = status.configured;
  if (info.judge_status) info.judge_status = status;
  renderJudge();
}

async function postJudge(payload) {
  const res = await fetch("/api/judge", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `The settings could not be saved (${res.status}).`);
  return data;
}

async function saveJudge(event) {
  event.preventDefault();
  const box = $("judge-error");
  box.hidden = true;
  try {
    const status = await postJudge({
      url: $("judge-url").value.trim(),
      model: $("judge-model").value.trim(),
      key: $("judge-key").value,
    });
    setJudge(status);
    $("judge-dialog").close();
  } catch (err) {
    box.textContent = err.message;
    box.hidden = false;
  }
}

async function removeJudge() {
  const box = $("judge-error");
  box.hidden = true;
  try {
    setJudge(await postJudge({ remove: true }));
    $("judge-dialog").close();
  } catch (err) {
    box.textContent = err.message;
    box.hidden = false;
  }
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child);
  }
  return node;
}

function appendLinked(parent, text) {
  const value = String(text || "");
  const re = /(https?:\/\/[^\s<>"']+|doi:10\.[^\s;,)]+)/g;
  let last = 0;
  for (const m of value.matchAll(re)) {
    if (m.index > last) parent.append(value.slice(last, m.index));
    let token = m[0].replace(/[.,;:]+$/, "");
    const suffix = m[0].slice(token.length);
    let href = token;
    if (token.startsWith("doi:")) href = "https://doi.org/" + token.slice(4);
    parent.append(el("a", { href, target: "_blank", rel: "noopener noreferrer", text: token }));
    if (suffix) parent.append(suffix);
    last = m.index + m[0].length;
  }
  if (last < value.length) parent.append(value.slice(last));
}

function setTheme(theme) {
  document.documentElement.dataset.theme = theme === "light" ? "light" : "dark";
  const button = $("theme-toggle");
  const light = document.documentElement.dataset.theme === "light";
  button.textContent = light ? "Use dark theme" : "Use light theme";
  button.setAttribute("aria-label", light ? "Use dark theme" : "Use light theme");
  try { localStorage.setItem("starbuck-web-theme", light ? "light" : "dark"); } catch {}
}

function setupTheme() {
  let saved = null;
  try { saved = localStorage.getItem("starbuck-web-theme"); } catch {}
  setTheme(saved === "light" ? "light" : "dark");
  $("theme-toggle").addEventListener("click", () => {
    setTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light");
  });
}

function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function renderFiles() {
  const list = $("file-list");
  list.replaceChildren();
  if (!files.length) return;
  const manuscript = files.find((f) => MANUSCRIPT_EXT.has((f.name.split(".").pop() || "").toLowerCase()));
  if (manuscript) {
    list.append(el("li", { class: "file-note", text: `Manuscript: ${manuscript.name}` }));
  } else {
    list.append(el("li", { class: "file-note", text: "No manuscript file (Word, LaTeX, Markdown or Quarto) selected." }));
  }
  for (const f of files) {
    if (f === manuscript) continue;
    list.append(el("li", { text: `${f.name} · ${formatSize(f.size)}` }));
  }
}

function setFiles(fileList) {
  files = Array.from(fileList || []);
  $("path-input").value = "";
  $("file-input").value = "";
  renderFiles();
}

function clearError() {
  const box = $("form-error");
  box.hidden = true;
  box.textContent = "";
}

function showError(message) {
  const box = $("form-error");
  box.textContent = message;
  box.hidden = false;
}

function setBusy(on) {
  busy = on;
  $("run-btn").disabled = on;
  $("choose-btn").disabled = on;
  $("path-input").disabled = on;
  $("claims-check").disabled = on;
  $("busy-status").textContent = on ? "Checking references" : "";
}

function readBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const s = String(reader.result || "");
      resolve(s.slice(s.indexOf(",") + 1));
    };
    reader.onerror = () => reject(new Error(`Could not read ${file.name}.`));
    reader.readAsDataURL(file);
  });
}

async function submitCheck(event) {
  event.preventDefault();
  if (busy) return;
  clearError();
  const path = $("path-input").value.trim();
  const claims = $("claims-check").checked;
  if (!path && !files.length) {
    showError("Choose a manuscript or enter its path.");
    return;
  }
  setBusy(true);
  try {
    const payload = { claims };
    if (path) payload.path = path;
    else {
      const total = files.reduce((n, f) => n + f.size, 0);
      if (total > info.max_upload) throw new Error("The selected files are too large.");
      payload.files = [];
      for (const f of files) payload.files.push({ name: f.name, data: await readBase64(f) });
    }
    const res = await fetch("/api/check", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `The check failed (${res.status}).`);
    renderResult(data);
  } catch (err) {
    showError(err.message || String(err));
  } finally {
    setBusy(false);
  }
}

function referenceBlock(r) {
  const wrap = el("article", { class: `ref ref-${r.verdict}` });
  const head = el("div", { class: "ref-head" },
    el("span", { class: "ref-key", text: r.key }),
    el("span", { class: "ref-verdict", text: VERDICT_LABEL[r.verdict] || r.verdict }));
  wrap.append(head);
  if (r.label) wrap.append(el("p", { class: "ref-label", text: r.label }));
  const findings = r.findings || [];
  const main = findings.filter((f) => f.level !== "note");
  const notes = findings.filter((f) => f.level === "note");
  if (main.length) {
    const ul = el("ul", { class: "ref-findings" });
    for (const f of main) {
      const li = el("li");
      appendLinked(li, f.message);
      ul.append(li);
    }
    wrap.append(ul);
  }
  for (const f of notes) {
    const p = el("p", { class: "ref-findings ref-note-line" });
    p.append("Note: ");
    appendLinked(p, f.message);
    wrap.append(p);
  }
  const ref = r.reference || {};
  const ids = [];
  if (ref.doi) ids.push(el("a", { href: "https://doi.org/" + encodeURI(ref.doi), target: "_blank", rel: "noopener noreferrer", text: "doi:" + ref.doi }));
  if (ref.pmid) ids.push(el("a", { href: "https://pubmed.ncbi.nlm.nih.gov/" + encodeURIComponent(ref.pmid) + "/", target: "_blank", rel: "noopener noreferrer", text: "PMID " + ref.pmid }));
  if (ref.arxiv) ids.push(el("a", { href: "https://arxiv.org/abs/" + encodeURI(ref.arxiv), target: "_blank", rel: "noopener noreferrer", text: "arXiv:" + ref.arxiv }));
  if (ref.isbn) ids.push(el("span", { text: "ISBN " + ref.isbn }));
  if (!ids.length && ref.url) ids.push(el("a", { href: ref.url, target: "_blank", rel: "noopener noreferrer", text: "link" }));
  if (ids.length) {
    const line = el("p", { class: "ref-id" });
    ids.forEach((node, i) => {
      if (i) line.append(" · ");
      line.append(node);
    });
    wrap.append(line);
  }
  const cites = (r.cited_in || []).slice(0, 2);
  for (const c of cites) {
    const q = el("blockquote", { class: "ref-quote" });
    q.append(el("span", { class: "line", text: `Line ${c.line}` }));
    q.append(c.sentence || "");
    wrap.append(q);
  }
  return wrap;
}

function claimLine(run) {
  if (!run || !run.run) return null;
  const v = run.verdicts || {};
  const parts = [
    `${v.supported || 0} supported`,
    `${v.partly_supported || 0} partly supported`,
    `${v.not_supported || 0} not supported`,
    `${v.cannot_assess || 0} cannot assess`,
  ];
  const recall = run.citation_recall;
  const precision = run.citation_precision;
  const score = (x) => (x && x.denominator ? `${x.numerator}/${x.denominator} (${Math.round(100 * x.value)}%)` : "no judgments");
  return `Claim support (${run.judged_by}): ${parts.join(", ")}. Citation recall ${score(recall)}; citation precision ${score(precision)}.`;
}

function renderResult(data) {
  const report = data.report || {};
  const summary = report.summary || {};
  const view = $("result-view");
  view.replaceChildren();
  $("empty-state").hidden = true;
  view.hidden = false;

  const head = el("div", { class: "result-head" },
    el("div", {},
      el("h2", { class: "section-title", text: "Results" }),
      el("p", { class: "result-file", text: data.manuscript?.name || "Manuscript" })));
  if (data.report_url) {
    head.append(el("a", { class: "btn btn-secondary", href: data.report_url, target: "_blank", rel: "noopener noreferrer", text: "Open report" }));
  }
  view.append(head);

  const checked = summary.references_checked ?? 0;
  view.append(el("p", { class: "result-meta", text: `${checked} reference${checked === 1 ? "" : "s"} checked${summary.missing_entries ? `, ${summary.missing_entries} cited without an entry` : ""}.` }));

  const counts = el("ul", { class: "counts" });
  for (const key of ["fail", "error", "warn", "note", "pass"]) {
    counts.append(el("li", { class: `count-${key}` },
      el("span", { class: "n", text: String(summary[key] ?? 0) }),
      el("span", { class: "lbl", text: VERDICT_LABEL[key] })));
  }
  view.append(counts);

  if (data.report_path) {
    const line = el("p", { class: "report-line" });
    line.append(el("span", { class: "small", text: "Report saved:" }));
    line.append(el("span", { class: "path", text: data.report_path }));
    view.append(line);
  }
  if (data.render_error) {
    view.append(el("p", { class: "note-block", text: `The HTML report was not rendered: ${data.render_error}` }));
  }
  const cl = claimLine(report.claims_run);
  if (cl) view.append(el("p", { class: "note-block", text: cl }));

  const references = (report.references || []).slice().sort((a, b) => (SEVERITY[a.verdict] ?? 9) - (SEVERITY[b.verdict] ?? 9));
  const attention = references.filter((r) => ["fail", "error", "warn"].includes(r.verdict));
  const notes = references.filter((r) => r.verdict === "note");
  const passed = references.filter((r) => r.verdict === "pass");

  if (attention.length) {
    const section = el("section", { class: "section" },
      el("h3", { text: `Needs attention (${attention.length})` }));
    for (const r of attention) section.append(referenceBlock(r));
    view.append(section);
  } else if (checked) {
    view.append(el("p", { class: "note-block", text: "No reference failed or needs checking." }));
  }
  if (notes.length) {
    const section = el("section", { class: "section" }, el("h3", { text: `Notes (${notes.length})` }));
    for (const r of notes) section.append(referenceBlock(r));
    view.append(section);
  }
  if (passed.length) {
    const details = el("details", {});
    details.append(el("summary", { text: `Passed references (${passed.length})` }));
    for (const r of passed) details.append(referenceBlock(r));
    view.append(details);
  }
  if (report.missing && report.missing.length) {
    const section = el("section", { class: "section" }, el("h3", { text: "Citations without an entry" }));
    const ul = el("ul", { class: "list-plain" });
    for (const m of report.missing) {
      ul.append(el("li", { text: `${m.key} (line${m.lines.length === 1 ? "" : "s"} ${m.lines.join(", ")})` }));
    }
    section.append(ul);
    view.append(section);
  }
  if (report.uncited && report.uncited.length) {
    const section = el("section", { class: "section" }, el("h3", { text: "Entries not cited" }));
    section.append(el("p", { class: "small", text: report.uncited.join(", ") }));
    view.append(section);
  }
  if (report.uncited_sentences && report.uncited_sentences.length) {
    const total = summary.uncited_sentences ?? report.uncited_sentences.length;
    const details = el("details", {});
    details.append(el("summary", { text: `Sentences without a citation (${total})` }));
    const ul = el("ul", { class: "list-plain" });
    for (const s of report.uncited_sentences) {
      ul.append(el("li", { text: `Line ${s.line}: ${s.sentence}` }));
    }
    details.append(ul);
    view.append(details);
  }
  if (report.warnings && report.warnings.length) {
    const details = el("details", {});
    details.append(el("summary", { text: `Warnings (${report.warnings.length})` }));
    const ul = el("ul", { class: "list-plain" });
    for (const w of report.warnings) ul.append(el("li", { text: w }));
    details.append(ul);
    view.append(details);
  }
  const all = el("details", {});
  all.append(el("summary", { text: `All references (${references.length})` }));
  const wrap = el("div", { class: "table-wrap" });
  const table = el("table");
  const thead = el("thead");
  const trh = el("tr");
  trh.replaceChildren(...["Key", "Result", "Title", "Status"].map((x) => el("th", { text: x })));
  thead.append(trh);
  table.append(thead);
  const tbody = el("tbody");
  for (const r of references) {
    const tr = el("tr");
    const status = (r.status && r.status.status) || "";
    tr.append(
      el("td", { class: "code", text: r.key }),
      el("td", { text: VERDICT_LABEL[r.verdict] || r.verdict }),
      el("td", { text: r.label || "" }),
      el("td", { text: status === "ok" ? "" : status.replaceAll("_", " ") })
    );
    tbody.append(tr);
  }
  table.append(tbody);
  wrap.append(table);
  all.append(wrap);
  view.append(all);
  $("results").scrollIntoView({ block: "nearest" });
}

async function init() {
  setupTheme();
  try {
    const res = await fetch("/api/info");
    if (res.ok) info = await res.json();
  } catch {}
  $("cwd-help").textContent = info.cwd ? `A relative path starts from ${info.cwd}` : "";
  judge = info.judge_status || { configured: Boolean(info.judge), source: info.judge ? "environment" : "none", url: "", model: "", hasKey: false };
  renderJudge();
  $("judge-btn").addEventListener("click", openJudgeDialog);
  $("judge-close").addEventListener("click", () => $("judge-dialog").close());
  $("judge-form").addEventListener("submit", saveJudge);
  $("judge-remove").addEventListener("click", removeJudge);
  const dz = $("dropzone");
  const input = $("file-input");
  $("choose-btn").addEventListener("click", (e) => { e.stopPropagation(); input.click(); });
  input.addEventListener("change", () => setFiles(input.files));
  dz.addEventListener("click", (e) => {
    if (e.target.closest("button")) return;
    input.click();
  });
  dz.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); }
  });
  for (const type of ["dragenter", "dragover"]) {
    dz.addEventListener(type, (e) => { e.preventDefault(); dz.classList.add("dragging"); });
  }
  for (const type of ["dragleave", "drop"]) {
    dz.addEventListener(type, (e) => { e.preventDefault(); dz.classList.remove("dragging"); });
  }
  dz.addEventListener("drop", (e) => {
    if (e.dataTransfer && e.dataTransfer.files.length) setFiles(e.dataTransfer.files);
  });
  $("path-input").addEventListener("input", () => {
    if ($("path-input").value.trim() && files.length) {
      files = [];
      $("file-input").value = "";
      renderFiles();
    }
  });
  $("check-form").addEventListener("submit", submitCheck);
}

init();
"""


def add_web_parser(sub) -> None:
    w = sub.add_parser("web", help="check a manuscript in a local browser view")
    w.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: a free port)")
    w.add_argument("--no-open", action="store_true", help="do not open the browser")
