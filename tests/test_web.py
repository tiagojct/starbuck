"""The local web view: security rules, checking, uploads and the report route."""

import base64
import json
import os
import stat
import threading

import httpx
import pytest

from fake_services import FakeServices
from starbuck import web
from starbuck.cli import parser
from starbuck.sources import Sources

MS = """---
title: Draft
bibliography: refs.json
---

Spirometry needs standards [@miller].
"""
REFS = [{"id": "miller", "title": "Standardisation of spirometry", "author": [{"family": "Miller"}],
         "issued": {"date-parts": [[2005]]}, "DOI": "10.1183/09031936.05.00034805"}]


@pytest.fixture
def server(tmp_path, monkeypatch):
    fake = FakeServices()
    monkeypatch.setattr(web, "make_sources",
                        lambda: Sources(transport=fake.transport(), pacing=False, retry_delay=0))

    def fake_render(qmd, formats):
        html = qmd.with_suffix(".html")
        html.write_text("<html><body>report</body></html>", encoding="utf-8")
        return {"html": html}

    monkeypatch.setattr(web, "render", fake_render)
    monkeypatch.delenv("STARBUCK_JUDGE_URL", raising=False)
    monkeypatch.delenv("STARBUCK_JUDGE_MODEL", raising=False)
    s = web.start_web(0, cwd=tmp_path)
    t = threading.Thread(target=s.serve_forever, daemon=True)
    t.start()
    try:
        yield s
    finally:
        s.shutdown()
        s.server_close()
        t.join(timeout=5)


def logged_in(server) -> httpx.Client:
    client = httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", follow_redirects=False)
    res = client.get(f"/?t={server.token}")
    assert res.status_code == 303 and "starbuck_" in res.headers.get("set-cookie", "")
    return client


def test_request_rules_and_assets(server):
    base = f"http://127.0.0.1:{server.server_port}"
    with httpx.Client(base_url=base) as anon:
        assert anon.get("/").status_code == 403
        assert anon.get("/?t=wrong").status_code == 403
        assert anon.get("/", headers={"Host": "evil.example"}).status_code == 403
    client = logged_in(server)
    try:
        page = client.get("/")
        assert page.status_code == 200 and "Starbuck" in page.text
        assert "default-src 'none'" in page.headers["content-security-policy"]
        css = client.get("/app.css")
        js = client.get("/app.js")
        assert css.status_code == 200 and "--accent:" in css.text
        assert js.status_code == 200 and "submitCheck" in js.text
        info = client.get("/api/info").json()
        assert info["version"] and info["judge"] is False
        bad_type = client.post("/api/check", content="{}", headers={"Content-Type": "text/plain"})
        assert bad_type.status_code == 415
        bad_origin = client.post("/api/check", json={}, headers={"Origin": "https://evil.example"})
        assert bad_origin.status_code == 403
    finally:
        client.close()


def test_check_path_and_open_report(server, tmp_path):
    (tmp_path / "refs.json").write_text(json.dumps(REFS), encoding="utf-8")
    paper = tmp_path / "paper.md"
    paper.write_text(MS, encoding="utf-8")
    client = logged_in(server)
    try:
        res = client.post("/api/check", json={"path": str(paper)})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["report"]["summary"]["pass"] == 1
        assert data["manuscript"]["name"] == "paper.md"
        assert data["report_url"].startswith("/report/")
        assert (tmp_path / "_starbuck" / "paper-references.json").exists()
        report = client.get(data["report_url"])
        assert report.status_code == 200 and "<html>" in report.text
    finally:
        client.close()


def test_check_uploaded_files_and_errors(server, tmp_path):
    client = logged_in(server)
    try:
        files = [
            {"name": "paper.md", "data": base64.b64encode(MS.encode()).decode()},
            {"name": "refs.json", "data": base64.b64encode(json.dumps(REFS).encode()).decode()},
        ]
        res = client.post("/api/check", json={"files": files})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["report"]["summary"]["pass"] == 1
        assert data["manuscript"]["name"] == "paper.md"
        assert data["report_path"] == ""
        empty = client.post("/api/check", json={})
        assert empty.status_code == 400 and "path" in empty.json()["error"]
        plain = {"name": "plain.md", "data": base64.b64encode(b"No citations here.\n").decode()}
        no_cites = client.post("/api/check", json={"files": [plain]})
        assert no_cites.status_code == 400 and "No citations" in no_cites.json()["error"]
        claims = client.post("/api/check", json={"path": str(tmp_path / "x.md"), "claims": True})
        assert claims.status_code == 400 and "language model" in claims.json()["error"]
        missing = client.post("/api/check", json={"path": "does-not-exist.qmd"})
        assert missing.status_code == 404
    finally:
        client.close()


def test_uploaded_plain_manuscript_uses_dropped_bibliography(server):
    bib = """@article{miller,
  title = {Standardisation of spirometry},
  author = {Miller, M. R.},
  year = {2005},
  doi = {10.1183/09031936.05.00034805}
}
"""
    client = logged_in(server)
    try:
        files = [
            {"name": "paper.md", "data": base64.b64encode(b"Spirometry needs standards [@miller].\n").decode()},
            {"name": "refs.bib", "data": base64.b64encode(bib.encode()).decode()},
        ]
        res = client.post("/api/check", json={"files": files})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["report"]["summary"]["references_checked"] == 1
        assert data["report"]["summary"]["pass"] == 1
        assert data["report"]["summary"]["missing_entries"] == 0
        assert data["report"]["missing"] == []
    finally:
        client.close()


def test_parser_has_web_command():
    args = parser().parse_args(["web", "--no-open", "--port", "8765"])
    assert args.command == "web" and args.no_open is True and args.port == 8765


def test_saved_judge_settings_are_shared_private_and_env_wins(tmp_path, monkeypatch):
    from starbuck.claims import judge_settings, judge_status, remove_judge_settings, save_judge_settings
    cfg = tmp_path / "config.json"
    monkeypatch.setenv("STARBUCK_CONFIG", str(cfg))
    for key in ("STARBUCK_JUDGE_URL", "STARBUCK_JUDGE_MODEL", "STARBUCK_JUDGE_KEY"):
        monkeypatch.delenv(key, raising=False)
    assert judge_status() == {"configured": False, "source": "none", "url": "", "model": "", "hasKey": False}
    assert judge_settings() is None
    status = save_judge_settings("https://api.example.org/v1", "judge-model", "secret")
    assert status == {"configured": True, "source": "settings", "url": "https://api.example.org/v1",
                      "model": "judge-model", "hasKey": True}
    assert judge_settings() == {"url": "https://api.example.org/v1/chat/completions", "model": "judge-model",
                                "key": "secret"}
    assert judge_status()["hasKey"] is True and "key" not in judge_status()
    if os.name != "nt":
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    assert save_judge_settings("https://api.example.org/v1/", "judge-model", "")["hasKey"] is True
    assert save_judge_settings("https://other.example.org/v1", "judge-model", "")["hasKey"] is False
    with pytest.raises(ValueError):
        save_judge_settings("http://example.org/v1", "judge-model", "")
    with pytest.raises(ValueError):
        save_judge_settings("https://api.example.org/v1", "bad model", "")
    monkeypatch.setenv("STARBUCK_JUDGE_URL", "https://env.example.org/v1")
    monkeypatch.setenv("STARBUCK_JUDGE_MODEL", "env-model")
    assert judge_status()["source"] == "environment"
    assert judge_settings()["model"] == "env-model"
    monkeypatch.delenv("STARBUCK_JUDGE_URL")
    monkeypatch.delenv("STARBUCK_JUDGE_MODEL")
    assert remove_judge_settings()["configured"] is False
    assert not cfg.exists() or "judge" not in json.loads(cfg.read_text())


def test_judge_settings_route(server, monkeypatch):
    client = logged_in(server)
    try:
        saved = client.post("/api/judge", json={"url": "https://api.example.org/v1", "model": "judge-model", "key": "k"})
        assert saved.status_code == 200, saved.text
        data = saved.json()
        assert data["configured"] is True and data["source"] == "settings" and data["hasKey"] is True
        assert "k" not in json.dumps(client.get("/api/judge").json())
        info = client.get("/api/info").json()
        assert info["judge"] is True and info["judge_status"]["model"] == "judge-model"
        bad = client.post("/api/judge", json={"url": "http://example.org/v1", "model": "m", "key": ""})
        assert bad.status_code == 400
        removed = client.post("/api/judge", json={"remove": True}).json()
        assert removed["configured"] is False
        monkeypatch.setenv("STARBUCK_JUDGE_URL", "https://env.example.org/v1")
        monkeypatch.setenv("STARBUCK_JUDGE_MODEL", "env-model")
        assert client.get("/api/judge").json()["source"] == "environment"
        refused = client.post("/api/judge", json={"url": "https://api.example.org/v1", "model": "m", "key": ""})
        assert refused.status_code == 409
    finally:
        client.close()
