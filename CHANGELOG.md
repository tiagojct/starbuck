# Changes

Starbuck follows semantic versions. Before 1.0, a change in the second number (0.4) can add commands, options and result codes; the meaning of Fail, Check, Note and Pass does not change.

## 0.5.0 (2026-12-15)

Local web view, shared judge settings and review fixes.

- `starbuck web`: a single-user local browser view on 127.0.0.1. Drop a manuscript and its bibliography files, or enter a path on this computer; read the verdicts, findings and missing entries, and open the HTML report. The server uses a random link token, an HttpOnly SameSite=Strict cookie and same-origin JSON requests. Uploaded files are checked in a temporary folder that is removed after the check.
- Judge settings in the web view: enter the OpenAI-compatible endpoint, model and API key once. Settings are saved in `~/.config/starbuck/config.json` (or `STARBUCK_CONFIG`), readable only by the user, shared by the command line, the web view and the Sub-Sub References panel. Environment variables still take precedence.
- Level 4: successful judge answers are cached for 30 days, keyed by the model and the exact prompt; a rerun reuses them and asks again only for failed or changed claims. `STARBUCK_JUDGE_PARALLEL` sets judge concurrency (1 to 16). Expired cache rows are pruned when the cache opens.
- Word: citations in footnotes and endnotes are read; superscript citations are parsed in documents without heading styles; the document creation date is used as the manuscript date when no other date is given.
- Parsing: numbered citations attached to a preceding word or LaTeX command are found; author-year parsing ignores parenthetical phrases such as "(In 2019)", "(May 2020)" and "(Figure 2, 2020)"; author-year citation markup is removed before level 4 number checks; titles with commas and journal-year fragments are no longer mistaken for author lists; ISBN check digits are validated and lowercase or unspaced ISBN labels are detected.
- Level 3 and services: a PMID-only or arXiv-only reference uses the DOI supplied by its record to check Crossref update notices; PubMed's Expression of Concern publication type is flagged as a notice; partial service failures are counted in the summary and give exit code 3. Invalid URLs and unreadable doi.org answers are reported as service problems, not as missing references or crashes.
- Zotero: reads a consistent snapshot with SQLite's backup API and skips trashed items, notes and attachments when matching DOI or title.
- MCP: `record_claims` writes the verdicts to `<name>-claims.json`; level 4 preparation adds its services to the report's source list.
- Validation and CI: `validation/check_formats.py` replays LaTeX, numbered Markdown, author-year Markdown and Word cases against the validation recording; the tests workflow runs the reference, level 4 and format replays.
- Site and README updated for the local web view, shared judge settings and the Sub-Sub References panel.

## 0.4.2 (2026-11-15)

- A retracted article whose Crossref record lists its own notices in `update-to` (The Lancet does this for Mehra et al. 2020) is no longer reported as "a retraction notice, not the work itself". The retraction is still a Fail.

## 0.4.1 (2026-11-14)

- Word: citations inserted with Mendeley Cite (the current Mendeley add-in) and Citavi are read, with their records, like those of Zotero, Mendeley Desktop and EndNote. Paragraphs inside content controls are read.
- Validation: result and recording files carry the Starbuck version, so two runs on the same day do not replace each other. Level 4 judge results with Claude Sonnet 5.5: 48 of 60 SciFact cases and 25 of 40 PubMedQA cases with the expected verdict.

## 0.4.0 (2026-11-14)

Word, LaTeX and author-year manuscripts.

- Word (`.docx`): the citation fields of Zotero, Mendeley Desktop and EndNote give the cited records, so no bibliography file is needed. Without fields, the text is read: numbered, superscript and author-year citations, and the numbers of Word lists in the reference list. The report gives paragraph numbers.
- LaTeX (`.tex`): `\cite` and its natbib and biblatex forms, the `\bibliography` and `\addbibresource` files, and `thebibliography`.
- Author-year citations (APA, Harvard) with an unnumbered reference list.
- Numbered reference lists without a heading, and entries numbered `(1)` or `1 Name`.
- Sentences without a citation: the abstract, labelled paragraphs ("Results:"), conclusions, back matter, figure sections and sentences about the authors' own study are left out.
- `starbuck fix` never writes into a Word or LaTeX file.

## 0.3.0 (2026-11-14)

- References without an identifier are searched in PubMed, OpenAlex, DataCite and Open Library after Crossref. A PMCID is looked up in Europe PMC. A dead link gets its Wayback Machine copy.
- `starbuck fix` and the MCP tool `fix_references`: corrections that the records support, as a diff; `--in-place` applies them and keeps a `.bak` copy.
- Level 4: full texts from the Zotero library (`--zotero`), arXiv PDFs and open-access PDFs found through Unpaywall; a check of the numbers of the citing sentence; an optional second judge.
- A cache of the services' answers; several manuscripts in one run; `--if-cited`; retraction dates against the manuscript date; a GitHub Action and a pre-commit hook.
- A retraction that only OpenAlex reports is a Check; a DOI and a PMID with the same title are a Check; a web page that refuses programs is a Note.
- Fixes: DOIs with angle brackets (SICI), first authors and years in numbered entries, titles in their original language, unreadable service answers, BibTeX month macros, judges that refuse a temperature setting.
- Validation: 65 of 65 injected errors found with the expected result, 50 of 50 correct references passed.

## 0.2.0 (2026-10-05)

First public version: levels 1 to 4 for Markdown and Quarto manuscripts, a Quarto report in HTML or Word, a JSON result, and the MCP server used by Sub-Sub.
