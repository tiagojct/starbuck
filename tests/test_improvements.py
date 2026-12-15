"""Tests for the five follow-up improvements."""

import json
import sqlite3
import zipfile
from xml.sax.saxutils import escape

import httpx

from fake_services import FakeServices
from starbuck.check import check_given, check_references
from starbuck.cli import exit_code, parser, run_ids
from starbuck.claims import judge, judge_parallel
from starbuck.models import Reference
from starbuck.parse import read_manuscript
from starbuck.sources import Sources


QUANJER_TITLE = ("Multi-ethnic reference values for spirometry for the 3-95-yr age range: "
                 "the global lung function 2012 equations")


async def test_pmid_only_reference_uses_crossref_updates_on_pubmed_doi():
    import fake_services as fs
    fs.UPDATES[fs.QUANJER["DOI"]] = [{"DOI": "10.1000/eoc-q", "update-to": [
        {"DOI": fs.QUANJER["DOI"], "type": "expression_of_concern", "source": "publisher",
         "updated": {"date-parts": [[2024, 1]]}}]}]
    try:
        fake = FakeServices()
        async with Sources(transport=fake.transport(), pacing=False, retry_delay=0) as src:
            ref = Reference(key="q", kind="csl", title=QUANJER_TITLE, authors=["Quanjer"], year="2012",
                            pmid="22743675")
            res = (await check_references([ref], src))[0]
    finally:
        del fs.UPDATES[fs.QUANJER["DOI"]]
    assert res["status"]["status"] == "concern" and res["verdict"] == "warn"
    assert "Crossref" in res["status"]["checked_with"]


async def test_pubmed_expression_of_concern_publication_type_is_a_notice():
    import fake_services as fs
    fs.PUBMED["30000099"] = {"title": "Expression of concern: a trial.", "doi": "", "authors": [("Concern", "A")],
                             "journal": "Lancet", "year": "2024", "types": ["Expression of Concern"], "comments": []}
    try:
        fake = FakeServices()
        async with Sources(transport=fake.transport(), pacing=False, retry_delay=0) as src:
            ref = Reference(key="n", kind="csl", title="Expression of concern: a trial", authors=["Concern"],
                            year="2024", pmid="30000099")
            res = (await check_references([ref], src))[0]
    finally:
        del fs.PUBMED["30000099"]
    assert res["verdict"] == "warn" and res["status"]["status"] == "notice"
    assert "is_notice" in [f["code"] for f in res["findings"]]


async def test_partial_service_failure_is_flagged_and_exit_code_3(capsys):
    fake = FakeServices(down={"api.openalex.org"})
    ref = Reference(key="q", kind="csl", title=QUANJER_TITLE, authors=["Quanjer"], year="2012",
                    doi="10.1183/09031936.00080312")
    async with Sources(transport=fake.transport(), pacing=False, retry_delay=0) as src:
        result = await check_given([ref], src)
    assert result["summary"]["checks_incomplete"] == 1
    assert result["references"][0]["verdict"] == "note"
    assert exit_code(result) == 3
    code = await run_ids(parser().parse_args(["ids", "10.1183/09031936.00080312"]), transport=fake.transport())
    assert code == 3
    capsys.readouterr()


def _p(runs: str) -> str:
    return f"<w:p>{runs}</w:p>"


def _t(text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


def _sup(text: str) -> str:
    return f'<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:t>{text}</w:t></w:r>'


def _docx(path, body: str, footnotes: str = "") -> None:
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml",
                   f'<?xml version="1.0"?><w:document {ns}><w:body>{body}</w:body></w:document>')
        if footnotes:
            z.writestr("word/footnotes.xml", f'<?xml version="1.0"?><w:footnotes {ns}>{footnotes}</w:footnotes>')


def test_word_superscripts_without_headings_and_footnote_citation(tmp_path):
    from starbuck.formats import docx_to_markdown

    no_heading = tmp_path / "letter.docx"
    _docx(no_heading,
          _p(_t("A letter about spirometry") + _sup("1")) +
          _p(_t("Spirometry needs standards") + _sup("1") + _t(".")) +
          _p(_t("References")) +
          _p(_t("1. Miller MR et al. Standardisation of spirometry. Eur Respir J 2005.")))
    text = docx_to_markdown(no_heading)[0]
    assert "spirometry1" in text and "standards [1]." in text
    doc = read_manuscript(no_heading)
    assert doc.style == "numbered" and [(c.key, c.line) for c in doc.citations] == [("1", 2)]

    footnote = tmp_path / "notes.docx"
    _docx(footnote,
          _p(_t("Spirometry needs standards") +
             '<w:r><w:footnoteReference w:id="2"/></w:r>' + _t(".")) +
          _p(_t("References")) +
          _p(_t("1. Miller MR et al. Standardisation of spirometry. Eur Respir J 2005.")),
          '<w:footnote w:id="2"><w:p>' + _t("See the standards [1].") + "</w:p></w:footnote>")
    doc = read_manuscript(footnote)
    assert doc.style == "numbered" and [(c.key, c.line) for c in doc.citations] == [("1", 1)]
    assert "See the standards [1]." in docx_to_markdown(footnote)[0]


def test_zotero_ignores_trashed_and_attachment_items_and_reads_wal(tmp_path):
    from starbuck.zotero import ZoteroLibrary
    con = sqlite3.connect(tmp_path / "zotero.sqlite")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.executescript("""
    CREATE TABLE fields (fieldID INT, fieldName TEXT);
    CREATE TABLE itemDataValues (valueID INT, value TEXT);
    CREATE TABLE itemData (itemID INT, fieldID INT, valueID INT);
    CREATE TABLE items (itemID INT, key TEXT, itemTypeID INT);
    CREATE TABLE itemTypes (itemTypeID INT, typeName TEXT);
    CREATE TABLE deletedItems (itemID INT);
    CREATE TABLE itemAttachments (itemID INT, parentItemID INT, contentType TEXT, path TEXT);
    INSERT INTO fields VALUES (1, 'DOI'), (2, 'title');
    INSERT INTO itemTypes VALUES (1, 'journalArticle'), (2, 'attachment'), (3, 'note');
    INSERT INTO items VALUES (10, 'ACTIVE01', 1), (11, 'ATTACH01', 2), (20, 'DELETED1', 1),
                             (30, 'ATTACH2', 2), (40, 'NOTE0001', 3);
    INSERT INTO deletedItems VALUES (20);
    INSERT INTO itemDataValues VALUES (1, '10.1000/active'), (2, 'An active paper title long enough'),
                                     (3, '10.1000/deleted'), (4, 'A deleted paper title long enough'),
                                     (5, '10.1000/attachment'), (6, 'An attachment title long enough'),
                                     (7, 'A note title that is long enough');
    INSERT INTO itemData VALUES (10,1,1),(10,2,2),(20,1,3),(20,2,4),(30,1,5),(30,2,6),(40,2,7);
    INSERT INTO itemAttachments VALUES (11, 10, 'application/pdf', 'storage:a.pdf');
    """)
    con.commit()
    folder = tmp_path / "storage" / "ATTACH01"
    folder.mkdir(parents=True)
    (folder / ".zotero-ft-cache").write_text("active words " * 150)
    try:
        z = ZoteroLibrary(tmp_path)  # reads the uncheckpointed WAL through the snapshot
        assert z.text(doi="10.1000/active")[1] == "Zotero full text (ATTACH01)"
        assert z.text(doi="10.1000/deleted") is None
        assert z.text(doi="10.1000/attachment") is None
        assert z.text(title="A deleted paper title long enough") is None
        assert z.text(title="A note title that is long enough") is None
    finally:
        con.close()


def _claim(cid: str = "c1") -> dict:
    return {"id": cid, "key": "k", "line": 1, "sentence": "A sentence with a claim.", "label": "L",
            "basis": "abstract", "source": "PubMed", "status": "ready",
            "passages": [{"section": "", "text": "some passage long enough here"}]}


async def test_judge_cache_reuses_success_and_retries_failures(tmp_path):
    from starbuck.cache import DiskCache
    calls: list[httpx.Request] = []
    state = {"fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if state["fail"]:
            return httpx.Response(400, json={"error": {"message": "bad request"}})
        answer = {"verdict": "supported", "quote": "some passage long enough here", "reason": "ok"}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    settings = {"url": "https://judge.test/v1/chat/completions", "model": "m", "key": ""}
    cache = DiskCache(tmp_path)
    try:
        first = await judge([_claim()], settings, httpx.MockTransport(handler), cache=cache)
        assert first["c1"]["verdict"] == "cannot_assess" and len(calls) == 1  # failures are not cached
        state["fail"] = False
        second = await judge([_claim()], settings, httpx.MockTransport(handler), cache=cache)
        assert second["c1"]["verdict"] == "supported" and len(calls) == 2
        third = await judge([_claim()], settings, httpx.MockTransport(handler), cache=cache)
        assert third["c1"] == second["c1"] and len(calls) == 2  # cached: no request
    finally:
        cache.close()


def test_judge_parallel_and_cache_ttl_and_pruning(tmp_path):
    from starbuck.cache import DiskCache, ttl
    assert judge_parallel({}) == 2
    assert judge_parallel({"STARBUCK_JUDGE_PARALLEL": "5"}) == 5
    assert judge_parallel({"STARBUCK_JUDGE_PARALLEL": "0"}) == 1
    assert judge_parallel({"STARBUCK_JUDGE_PARALLEL": "99"}) == 16
    assert judge_parallel({"STARBUCK_JUDGE_PARALLEL": "x"}) == 2
    assert ttl("jc:abc", {"verdict": "supported"}) == 30 * 86400
    c = DiskCache(tmp_path)
    c.db.execute("INSERT INTO answers VALUES ('cr:old', 0, 1, '{}')")
    c.db.commit()
    c.close()
    c2 = DiskCache(tmp_path)
    assert c2.db.execute("SELECT COUNT(*) FROM answers").fetchone()[0] == 0
    c2.close()
