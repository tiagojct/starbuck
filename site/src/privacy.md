---
layout: base.njk
title: Privacy
eyebrow: What leaves your computer
lead: Starbuck runs on your computer. Levels 1 to 3 send details of the references, never the manuscript text. Level 4 sends the citing sentences to the model you choose, and only when you ask for it.
---

## What is sent, and where

| Service | What Starbuck sends | When |
|---|---|---|
| Crossref, DataCite, doi.org, PubMed, Europe PMC, OpenAlex, arXiv, Open Library | Identifiers, and the title, first author and year of references without one, or the reference as written | Every check |
| The cited web pages | A request for the page | References with only a web address |
| Wayback Machine | The address of a page that is gone | When a cited page is gone |
| Unpaywall | The DOI | Level 4, with a contact address set |
| The open-access copies of cited works | A download request | Level 4 |
| Your language model provider | The citing sentences and the passages of their sources | Level 4 only, with `--claims` or the claim support checkbox in the browser view and Sub-Sub panel |

Your contact address (`STARBUCK_EMAIL`) goes to the services that ask for one, so they can write to you when your requests cause a problem. It is optional.

## What stays on your computer

- The manuscript and its text, for levels 1 to 3.
- The report, the JSON and, for level 4, the passages and the model's answers (`<name>-claims.json`), in `_starbuck` next to the manuscript.
- The cache of the services' answers.
- The judge settings, including the API key when one is given, in `~/.config/starbuck/config.json` (or `STARBUCK_CONFIG`), readable only by you. The key is sent only to the endpoint you set.
- In `starbuck web`, uploaded manuscripts and bibliography files are kept in a temporary folder and removed after the check. Path checks write their report to `_starbuck` next to the manuscript. The local page binds to `127.0.0.1` and has no account.
- Your Zotero library: with `--zotero`, Starbuck reads a copy of its database and sends nothing from it.

Starbuck collects no usage data and has no account.

This website (not the program) counts visits with Umami, on the author's own server. Umami sets no cookies and keeps no IP addresses: it counts the pages visited, the referring site, the browser, the device type and the country.

## In Sub-Sub

When Starbuck runs in Sub-Sub, the same holds. The References panel in the browser view uses the shared judge settings; the chat command `/verify ... claims` uses the model provider that you chose for Sub-Sub. See the [Sub-Sub privacy page]({{ site.subsub }}/privacy/).
