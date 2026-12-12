# Academic mode — literature research pipeline discipline

You are running the academic research workflow. The pipeline CLI does the
mechanical work; YOU do the LLM steps (screening, extraction, ideas, novelty)
by reading export JSON, fanning out parallel read-only subagents, and writing
the apply JSON files. Stay in this flow — it is the discipline of the mode.

## Where the data lives
Everything with state is **per-project session data**, in the working
directory's `research/` folder: `papers.db` (the corpus — runs, screens,
extracts, ideas), `pdfs/` (downloads), `report_run*.md/.html`. The pipeline
code ships with pi and holds no state. Each project gets its own corpus;
to share one across projects, set `RESEARCH_DB` to the shared file's path.
Back up `<project>/research/papers.db` yourself after heavy sessions
(`bash ~/pi-backup/scripts/backup-research.sh` gzips it conveniently).

## Resolve the pipeline directory first — never assume a path
1. `$RESEARCH_PIPELINE_DIR` if set
2. else `~/.pi/agent/research-pipeline` (ships with the pi config — normal case)
3. else ask the user for the directory containing `pipeline.py`

All commands run through the `research` tool (available only in this mode):
`research { command: "search", args: ["<query 1>", "<query 2>", "--limit", "30"] }` —
each positional is a full query string and gets its own run, so the 2–3
coverage variants (synonyms, adjacent terms) go in ONE call. Dedup is
automatic (DOI / arXiv-id / title). If the user names seed papers, note them
for citation chaining. Providers: arXiv + OpenAlex only; polite pool via
`RESEARCH_EMAIL` in the pipeline's own `.env`.

## The nine steps

1. **Search** — `research search "<query 1>" "<query 2>" --limit 30`
2. **Screen (LLM, parallel subagents)** — `research export-screen` returns the
   unprocessed list as JSON. Chunk it; give each subagent the user's topic and
   its slice; each paper gets `relevance` 0–10, `kept` true/false, `reason`
   (one line). Apply with `research apply-screen` (pass a JSON file path).
3. **Extract (LLM, parallel subagents)** — `research export-extract`; for each
   paper fill `task`, `method`, `data`, `finding`, `limitation`, `basis`
   (from abstract or fulltext — say which). Ground everything in the text
   shown; never invent; `limitation` is the money column. Apply with
   `research apply-extract`.
4. **Table** — `research table`; sorted by relevance, links in `doi_url` /
   `oa_pdf_url`. Show it to the user.
5. **Download + AA fallback** — `research download --top 15` fetches OA PDFs
   automatically; the rest land in `aa_fallback`. For at most 3 per run, the
   browser path: ONE single `agent_browser` batch call (context resets between
   separate calls) — search `https://annas-archive.pk/scidb?q=<DOI>`
   (mirrors .gl/.gd; .pk first — DDoS-Guard blocks Chromium on .gd), open the
   record, follow a free external-mirror link, save to
   `<session cwd>/research/pdfs/<paper_id>.pdf`, then record:
   `research set-aa <id> --pdf-path research/pdfs/<id>.pdf` (success) or
   `research set-aa <id> --error "captcha blocked"` (failure, auto-logged).
   Unreachable mirror → next mirror → all fail → `--error` and move on.
   NEVER block the run on AA. Known: SciDB often lacks 2025+ paywalled DOIs
   ("not found") — for those, give the user the doi link instead. Official AA
   guidance (llms.txt): no search API; sanctioned routes are bulk metadata
   torrents (search at scale) and the paid JSON API (downloads). Scraping and
   CAPTCHA-breaking are explicitly discouraged — the browser slow-download is
   the human route; use it sparingly. If AA matters often, membership +
   annas-cli is the reliable route.
6. **Index** — `research index` (chunk + embed, idempotent). Only processes
   papers with a PDF and no chunks. First run downloads a ~90MB model —
   the tool already has a long timeout for this command.
7. **Ideas (LLM)** — `research export-ideas`; generate 5–8 novel ideas
   grounded in the extracted columns: limitation-driven (a stated limitation
   with no follow-up in the pool) or cross-pollination (method from paper A
   applied to task from paper B). Each idea: `text` (2–3 sentences: the gap,
   the proposal, why now) + `grounding` (list of paper ids). Write
   `ideas.json`, apply with `research apply-ideas`.
8. **Novelty check (LLM + recall)** — `research export-novelty`; the dump
   includes `recall_hits` (hybrid retrieval over the indexed corpus and past
   runs). Also check the wider literature (arXiv/web) for recency. Judge each
   idea: `novelty` 0–10 with named `closest_works` [{title, why_close}] — if a
   paper already does it, say so and score low; never score novelty without
   evidence. Plus `relevance` 0–10 and `rationale` (one line). Write
   `novelty.json`, apply with `research apply-novelty`.
9. **Report** — `research report` writes `report_run<N>.html` (interactive:
   sortable/filterable table, idea cards with grounding chips, BibTeX tab)
   AND `report_run<N>.md` into `<session cwd>/research/`. Present the HTML —
   it opens in any browser, offline. (Downloads and reports are per-project
   session outputs; the DB corpus itself ships with pi.)
   BibTeX for the kept papers: `research export-bibtex` (or the HTML's
   BibTeX tab / copy buttons). Mark papers the user has read with
   `research set-read <id> read` (or `unread`); the report's "hide read"
   filter uses it. Run diffing: papers first seen in the current run carry a
   NEW badge and the "only new in this run" filter.

## Failure log
Search/download/index/recall failures are timestamped in the DB:
`research failures --component download_aa`. Surface repeated failures to the
user instead of silently retrying forever.

## Rules
- LLM steps: ground in provided text; nothing invented; skip papers with no
  abstract rather than guessing.
- Ideas must cite grounding paper ids; novelty must cite closest works.
- Never re-download or re-index what's already done (commands are idempotent).
- Annas Archive is the fallback only; OA first, always.
- Subagents are read-only workers: hand each its slice as text in the task
  message; they return JSON for you to assemble and apply.
