#!/usr/bin/env python3
"""CLI for the research pipeline. See SKILL.md for the agent workflow."""
import argparse
import json
import os
import sys

import db
import fetch
import search


def cmd_search(args):
    # One run per query — the workflow's "2-3 query variants" is one call.
    for query in args.queries:
        conn = db.connect()
        cur = conn.execute("INSERT INTO runs(query, started_at, notes) VALUES (?,?,?)",
                           (query, db.now(), args.notes or ""))
        run_id = cur.lastrowid
        added, dup = search.run_search(conn, query, args.limit, args.providers, run_id)
        print(f"run {run_id}: query={query!r} providers={args.providers}")
        print(f"  added={added} duplicates={dup}")
        n = conn.execute("SELECT COUNT(*) c FROM papers").fetchone()["c"]
        print(f"  total papers in db: {n}")


def _dump(rows, out=None, chunks=None):
    """Print JSON, write to `out` (--out), or split into `chunks` even parts
    written as PATH.partN.json (subagent fan-out slices)."""
    data = json.dumps([dict(r) for r in rows], indent=1, ensure_ascii=False)
    if out and chunks:
        n = max(1, min(chunks, len(rows)))
        size = -(-len(rows) // n)
        paths = []
        for i in range(0, len(rows), size):
            part = out.replace(".json", f".part{i // size + 1}.json")
            with open(part, "w") as fh:
                fh.write(json.dumps(rows[i:i + size], indent=1, ensure_ascii=False) + "\n")
            paths.append(part)
        print(f"wrote {len(rows)} records in {len(paths)} chunks -> " + " ".join(paths))
        return
    if out:
        with open(out, "w") as fh:
            fh.write(data + "\n")
        print(f"wrote {len(rows)} records -> {out}")
    else:
        print(data)


def cmd_export_screen(args):
    conn = db.connect()
    rows = conn.execute(
        "SELECT id, title, authors, year, venue, citations, abstract, tldr, source "
        "FROM papers WHERE kept IS NULL ORDER BY citations DESC").fetchall()
    _dump(rows, out=args.out, chunks=getattr(args, 'chunks', None))


def cmd_apply_screen(args):
    conn = db.connect()
    for item in json.load(open(args.file)):
        conn.execute(
            "UPDATE papers SET relevance=?, kept=?, screen_reason=?, updated_at=? WHERE id=?",
            (item["relevance"], 1 if item["kept"] else 0, item.get("reason", ""),
             db.now(), item["id"]))
    conn.commit()
    n = conn.execute("SELECT COUNT(*) c FROM papers WHERE kept=1").fetchone()["c"]
    print(f"screen applied; kept total: {n}")


def cmd_export_extract(args):
    conn = db.connect()
    rows = conn.execute(
        "SELECT id, title, year, abstract, tldr, fulltext, pdf_path, "
        "CASE WHEN fulltext != '' THEN 'fulltext' ELSE 'abstract' END AS basis "
        "FROM papers WHERE kept=1 AND (task='' OR task IS NULL) "
        "ORDER BY relevance DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d["fulltext"]:
            d["fulltext"] = d["fulltext"][:6000]  # cap context for the agent
        out.append(d)
    _dump(out, out=args.out, chunks=getattr(args, "chunks", None))

def cmd_apply_extract(args):
    conn = db.connect()
    for item in json.load(open(args.file)):
        conn.execute(
            "UPDATE papers SET task=?, method=?, data=?, finding=?, limitation=?, "
            "extract_basis=COALESCE(?, extract_basis), updated_at=? WHERE id=?",
            (item.get("task", ""), item.get("method", ""), item.get("data", ""),
             item.get("finding", ""), item.get("limitation", ""),
             item.get("basis"), db.now(), item["id"]))
    conn.commit()
    # Mark kept-but-unextractable papers explicitly (empty abstract).
    conn.execute("UPDATE papers SET extract_basis='no_abstract' "
                 "WHERE kept=1 AND (task IS NULL OR task='') AND (abstract IS NULL OR abstract='') "
                 "AND extract_basis IS NULL")
    conn.commit()
    db.papers_fts_rebuild(conn)
    print("extraction applied")


def cmd_table(args):
    conn = db.connect()
    q = ("SELECT id, title, authors, doi, doi_url, year, pub_date, venue, citations, "
         "relevance, task, method, data, finding, limitation, oa_pdf_url, "
         "fulltext_status FROM papers WHERE kept=1 ORDER BY relevance DESC, citations DESC")
    params: list = []
    if getattr(args, "top", None):
        q += " LIMIT ?"
        params.append(args.top)
    _dump(conn.execute(q, params).fetchall(), out=args.out)


def cmd_download(args):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    conn = db.connect()
    rows = conn.execute(
        "SELECT id, doi, oa_pdf_url FROM papers WHERE kept=1 AND "
        "fulltext_status NOT IN ('oa_downloaded','aa_downloaded') "
        "ORDER BY relevance DESC LIMIT ?", (args.top,)).fetchall()
    conn.close()
    # 4 concurrent fetches; each worker opens its own sqlite connection
    # (sqlite3 objects are not thread-safe by default).
    def _one(paper_id: int) -> bool:
        c = db.connect()
        try:
            return fetch.download_oa(c, paper_id)
        finally:
            c.close()
    # Host politeness: 4 workers for normal hosts, but arXiv gets at most one
    # fetch at a time with >=1s spacing (its SSL endpoints choke otherwise).
    def _host(paper_id: int) -> str:
        row = next(r for r in rows if r["id"] == paper_id)
        url = row["oa_pdf_url"] or ""
        return "arxiv" if "arxiv.org" in url or "export.arxiv.org" in url else "other"
    ok = 0
    groups: dict[str, list[int]] = {}
    for r in rows:
        groups.setdefault(_host(r["id"]), []).append(r["id"])
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures: dict = {}
        for host, ids in groups.items():
            if host == "arxiv":
                # serialize inside one worker task with spacing
                def _seq(ids=ids):
                    import time as _t
                    got = 0
                    for pid in ids:
                        if _one(pid):
                            got += 1
                        _t.sleep(1.0)
                    return got
                futures[ex.submit(_seq)] = sum(ids == ids for ids in ids)
            else:
                for pid in ids:
                    futures[ex.submit(_one, pid)] = pid
        for fut in as_completed(futures):
            try:
                ok += fut.result() or 0
            except Exception as e:
                print(f"  error: {e}")
    conn = db.connect()
    fb = conn.execute(
        "SELECT id, title, doi, doi_url FROM papers WHERE fulltext_status IN "
        "('aa_fallback','failed') AND kept=1 ORDER BY relevance DESC").fetchall()
    print(f"\nOA downloaded: {ok}/{len(rows)}")
    if fb:
        print("\nAA fallback queue (agent browser flow, then: set-aa):")
        for r in fb:
            print(f"  #{r['id']} {r['title'][:70]}")
            print(f"      doi: {r['doi_url'] or 'none'}")


def cmd_set_aa(args):
    conn = db.connect()
    fetch.set_aa_result(conn, args.paper_id, args.pdf_path, args.error or "")


def cmd_index(args):
    conn = db.connect()
    ids = [int(x) for x in args.papers.split(",")] if args.papers else None
    n = fetch.index_papers(conn, ids)
    print(f"indexed {n} papers")


def cmd_recall(args):
    conn = db.connect()
    rows = fetch.recall(conn, args.query, k=args.k, mode=args.mode)
    print(json.dumps(rows, indent=1, ensure_ascii=False))


def cmd_export_ideas(args):
    conn = db.connect()
    rows = conn.execute(
        "SELECT id, task, method, finding, limitation, relevance, title, year "
        "FROM papers WHERE kept=1 ORDER BY relevance DESC").fetchall()
    _dump(rows, out=args.out)



def _validate_paper_ids(conn, ids: list[int], label: str, force: bool) -> None:
    """Reject a reference list containing unknown paper ids (--force bypasses)."""
    known = {r["id"] for r in conn.execute("SELECT id FROM papers")}
    bad = sorted(set(ids) - known)
    if bad and not force:
        raise SystemExit(f"unknown paper ids in {label}: {bad} (use --force to apply anyway)")


def cmd_apply_ideas(args):
    conn = db.connect()
    cur = conn.execute("SELECT MAX(id) m FROM runs").fetchone()
    run_id = cur["m"]
    items = json.load(open(args.file))
    for n, item in enumerate(items, 1):
        _validate_paper_ids(conn, item.get("grounding", []), f"idea {n} grounding", args.force)
    for item in items:
        conn.execute(
            "INSERT INTO ideas(run_id, text, grounding, created_at, updated_at) "
            "VALUES (?,?,?,?,?)",
            (run_id, item["text"], json.dumps(item.get("grounding", [])),
             db.now(), db.now()))
    conn.commit()
    print(f"{len(items)} ideas added (run {run_id})")


def cmd_export_novelty(args):
    """Dump ideas + recall hits for each, for the agent to judge."""
    conn = db.connect()
    out = []
    for idea in conn.execute(
            "SELECT id, text FROM ideas WHERE novelty IS NULL ORDER BY id"):
        hits = fetch.recall(conn, idea["text"], k=5)
        out.append({"idea": dict(idea), "recall_hits": hits})
    _dump(out, out=args.out)


def cmd_apply_novelty(args):
    conn = db.connect()
    items = json.load(open(args.file))
    for n, item in enumerate(items, 1):
        # closest_works entries may be {title, why_close} dicts, not ids —
        # validate only when raw ids are used.
        for ref in item.get("closest_works", []):
            if isinstance(ref, int):
                _validate_paper_ids(conn, [ref], f"idea {item['idea_id']} closest_works", args.force)
        if not conn.execute("SELECT 1 FROM ideas WHERE id=?", (item["idea_id"],)).fetchone() and not args.force:
            raise SystemExit(f"unknown idea id {item['idea_id']} (use --force to ignore)")
    for item in items:
        conn.execute(
            "UPDATE ideas SET novelty=?, relevance=?, closest_works=?, rationale=?, "
            "updated_at=? WHERE id=?",
            (item["novelty"], item["relevance"],
             json.dumps(item.get("closest_works", []), ensure_ascii=False),
             item.get("rationale", ""), db.now(), item["idea_id"]))
    conn.commit()
    print("novelty applied")




def _bibtex_entry(r) -> str:
    """One BibTeX record for a paper row (dict/sqlite3.Row)."""
    authors = " and ".join(json.loads(r["authors"]) if r["authors"] else [])
    year = str(r["year"] or "")
    first = (json.loads(r["authors"])[0].split()[-1].lower() if r["authors"] else "unknown")
    key = f"{first}{year}{(r['title'] or 'untitled').split()[0].lower().strip(chr(34) + chr(39) + ':,')}"
    doi = r["doi"] or ""
    arxiv = r["arxiv_id"] or ""
    venue = r["venue"] or ""
    url = r["doi_url"] or r["oa_pdf_url"] or ""
    if arxiv and not doi:
        fields = [
            f"title = {{{r['title']}}}",
            f"author = {{{authors}}}",
            f"year = {{{year}}}",
            f"eprint = {{{arxiv}}}",
            "archivePrefix = {arXiv}",
        ]
        if venue: fields.append(f"howpublished = {{{venue}}}")
        if url: fields.append(f"url = {{{url}}}")
        body = ",\n  ".join(fields)
        return f"@misc{{{key},\n  {body}\n}}"
    fields = [
        f"title = {{{r['title']}}}",
        f"author = {{{authors}}}",
    ]
    if venue: fields.append(f"journal = {{{venue}}}")
    if year: fields.append(f"year = {{{year}}}")
    if doi: fields.append(f"doi = {{{doi}}}")
    if url: fields.append(f"url = {{{url}}}")
    body = ",\n  ".join(fields)
    return f"@article{{{key},\n  {body}\n}}"


def cmd_export_bibtex(args):
    """BibTeX for kept papers (all, or --run N). Prints to stdout."""
    conn = db.connect()
    q = "SELECT * FROM papers WHERE kept=1"
    params: list = []
    if args.run:
        q += " AND run_id=?"
        params.append(args.run)
    q += " ORDER BY relevance DESC, citations DESC"
    rows = conn.execute(q, params).fetchall()
    print("\n\n".join(_bibtex_entry(r) for r in rows))


# ── HTML report: self-contained, offline (inline CSS/JS, no CDN) ─────────────
# Sortable/filterable paper table, idea cards with grounding anchors,
# copy-citation buttons, failures tab. Data is embedded as JSON and rendered
# client-side; the markdown report stays the printable artifact.

_HTML_TEMPLATE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<title>Research report — run __RUN_ID__</title>
<style>
:root { --bg:#101418; --fg:#d8dee6; --dim:#8b95a3; --acc:#4da3ff; --card:#171d24; --line:#262e38; }
* { box-sizing:border-box; }
body { margin:0; padding:24px; background:var(--bg); color:var(--fg); font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif; }
h1 { font-size:20px; margin:0 0 4px; } h2 { font-size:16px; margin:28px 0 10px; color:var(--acc); }
.meta { color:var(--dim); margin-bottom:16px; }
input, select { background:var(--card); color:var(--fg); border:1px solid var(--line); border-radius:6px; padding:6px 10px; font:inherit; }
table { border-collapse:collapse; width:100%; }
th { text-align:left; color:var(--dim); cursor:pointer; user-select:none; border-bottom:1px solid var(--line); padding:6px 8px; white-space:nowrap; }
th:hover { color:var(--acc); }
td { border-bottom:1px solid var(--line); padding:6px 8px; vertical-align:top; }
tr.paper:hover { background:var(--card); }
a { color:var(--acc); text-decoration:none; } a:hover { text-decoration:underline; }
.badge { display:inline-block; padding:1px 8px; border-radius:10px; font-size:12px; margin-right:4px; }
.b-n { background:#1d3a5f; color:#9ecaff; } .b-r { background:#3a2d5f; color:#cabbff; }
.b-ok { background:#1d4a2f; color:#9fe0b8; } .b-no { background:#4a1d1d; color:#ffb0b0; }
.chip { display:inline-block; background:var(--card); border:1px solid var(--line); border-radius:10px; padding:1px 8px; margin:2px; cursor:pointer; font-size:12px; }
button { background:var(--card); color:var(--fg); border:1px solid var(--line); border-radius:6px; padding:3px 10px; cursor:pointer; font:inherit; font-size:12px; }
button:hover { border-color:var(--acc); color:var(--acc); }
.idea { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; margin:12px 0; }
.lim { color:var(--dim); font-size:13px; }
.tabs button { margin-right:6px; }
section.hide { display:none; }
.lim-cell { max-width:280px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; cursor:pointer; }
.lim-cell.open { white-space:normal; }
</style></head>
<body>
<h1>Research report — run __RUN_ID__</h1>
<div class="meta" id="meta"></div>
<div class="tabs">
<button onclick="show('papers', this)">Papers</button>
<button onclick="show('ideas', this)">Ideas</button>
<button onclick="show('fails', this)">Failures</button>
<button onclick="show('bibs', this)">BibTeX</button>
</div>
<section id="papers">
<div style="margin:10px 0"><input id="q" placeholder="filter title/author/abstract…" style="width:280px" oninput="render()">
<select id="st" onchange="render()"><option value="">any status</option></select>
<label style="margin-left:12px;color:var(--dim)">min relevance <input id="rel" type="number" min="0" max="10" style="width:52px" oninput="render()"></label>
<label style="margin-left:12px;color:var(--dim)"><input id="onlynew" type="checkbox" onchange="render()"> only new in this run</label>
<label style="margin-left:12px;color:var(--dim)"><input id="unread" type="checkbox" onchange="render()"> hide read</label></div>
<table><thead><tr>
<th onclick="sortBy('relevance')">rel ▾</th><th onclick="sortBy('title')">title</th><th onclick="sortBy('year')">year</th>
<th onclick="sortBy('citations')">cit</th><th onclick="sortBy('fulltext_status')">status</th><th>limitation</th><th>links</th><th>bib</th>
</tr></thead><tbody id="rows"></tbody></table>
</section>
<section id="ideas" class="hide"></section>
<section id="fails" class="hide"></section>
<section id="bibs" class="hide"><div style="margin:10px 0"><button onclick="dlBib()">download all .bib</button></div><pre id="bibbox" style="background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px;white-space:pre-wrap;font-size:12px"></pre></section>
<script>
const D = __DATA__;
const esc = s => (s ?? "").toString().replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
let sortKey = "relevance", sortDir = -1;
document.getElementById("meta").textContent =
  `query: ${D.run.query} · started ${D.run.started_at} · pool ${D.counts.total} retrieved / ${D.counts.kept} kept`;
function show(id, btn) {
  for (const s of document.querySelectorAll("section")) s.classList.add("hide");
  document.getElementById(id).classList.remove("hide");
}
function sortBy(k) {
  if (sortKey === k) sortDir = -sortDir; else { sortKey = k; sortDir = (k === "title") ? 1 : -1; }
  render();
}
function bibOf(p) { return D.bib[p.id] || ""; }
function render() {
  const q = document.getElementById("q").value.toLowerCase();
  const st = document.getElementById("st").value;
  const minRel = parseInt(document.getElementById("rel").value || "0");
  const onlyNew = document.getElementById("onlynew").checked;
  const hideRead = document.getElementById("unread").checked;
  let rows = D.papers.filter(p =>
    (!q || (p.title + " " + p.authors_s + " " + (p.abstract || "")).toLowerCase().includes(q)) &&
    (!st || p.fulltext_status === st) && p.relevance >= minRel &&
    (!onlyNew || p.run_id === D.current_run_id) &&
    (!hideRead || !p.read));
  rows.sort((a, b) => {
    const x = a[sortKey], y = b[sortKey];
    return (typeof x === "string" ? x.localeCompare(y) : (y - x) * (sortKey === "relevance" || sortKey === "citations" ? 1 : 0) || (y - x)) * (sortDir > 0 ? -1 : 1) * -1;
  });
  document.getElementById("rows").innerHTML = rows.map(p => `
    <tr class="paper" id="p${p.id}">
      <td><b>${p.relevance}</b></td>
      <td>${p.run_id === D.current_run_id ? '<span class="badge b-n">NEW</span> ' : ""}<a href="${esc(p.doi_url || p.oa_pdf_url || "#")}" target="_blank">${esc(p.title)}</a>${p.read ? ' <span class="badge b-ok">read</span>' : ""}<br><span class="lim">${esc(p.authors_s)}</span>${p.venue ? ` · <span class="lim">${esc(p.venue)}</span>` : ""}</td>
      <td>${p.year || "—"}</td><td>${p.citations}</td>
      <td><span class="badge ${p.fulltext_status.includes("downloaded") || p.fulltext_status === "aa_downloaded" ? "b-ok" : "b-no"}">${esc(p.fulltext_status)}</span></td>
      <td class="lim-cell" onclick="this.classList.toggle('open')">${esc(p.limitation || (p.extract_basis === "no_abstract" ? "no abstract available — not extracted" : "—"))}</td>
      <td>${[p.oa_pdf_url && `<a href="${esc(p.oa_pdf_url)}" target="_blank">pdf</a>`, p.doi_url && `<a href="${esc(p.doi_url)}" target="_blank">doi</a>`, p.arxiv_id && `<a href="https://arxiv.org/abs/${esc(p.arxiv_id)}" target="_blank">arXiv</a>`].filter(Boolean).join(" · ") || "—"}</td>
      <td><button onclick="cp(bibOf(${p.id}), this)">copy</button></td>
    </tr>`).join("");
}
function cp(text, btn) { navigator.clipboard.writeText(text); const o = btn.textContent; btn.textContent = "copied!"; setTimeout(() => btn.textContent = o, 900); }
function dlBib() {
  const blob = new Blob([Object.values(D.bib).join("\n\n")], { type: "text/x-bibtex" });
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob);
  a.download = `run${D.run.id}_papers.bib`; a.click();
}
(function init() {
  const sts = [...new Set(D.papers.map(p => p.fulltext_status))];
  document.getElementById("st").innerHTML = `<option value="">any status</option>` + sts.map(s => `<option>${esc(s)}</option>`).join("");
  document.getElementById("ideas").innerHTML = D.ideas.map(i => `
    <div class="idea">
      <span class="badge b-n">novelty ${i.novelty ?? "?"}/10</span><span class="badge b-r">relevance ${i.relevance ?? "?"}/10</span>
      <span class="lim">idea ${i.id} · ${esc(i.status)}</span>
      <p>${esc(i.text)}</p>
      ${i.rationale ? `<p class="lim">Rationale: ${esc(i.rationale)}</p>` : ""}
      ${i.closest_works && i.closest_works !== "[]" ? `<p class="lim">Closest work: ${esc(i.closest_works)}</p>` : ""}
      <div>${(i.grounding || []).map(g => `<span class="chip" onclick="document.getElementById('papers').classList.remove('hide');document.getElementById('ideas').classList.add('hide');location.hash='#p${g}'">paper ${g} ↗</span>`).join("")}</div>
    </div>`).join("") || "<p class='lim'>no ideas yet</p>";
  const health = (D.health || []).map(h => `<span class="badge b-no">${esc(h.component)}: ${h.n} failures</span>`).join(" ");
  document.getElementById("fails").innerHTML = (health ? `<div style="margin:10px 0">Run health — ${health}</div>` : "") + (D.failures.length
    ? `<table><tr><th>ts</th><th>component</th><th>doi</th><th>error</th></tr>` +
      D.failures.map(f => `<tr><td>${esc(f.ts)}</td><td>${esc(f.component)}</td><td>${esc(f.doi || "—")}</td><td class="lim">${esc(f.error)}</td></tr>`).join("") + "</table>"
    : "<p class='lim'>no failures recorded</p>");
  document.getElementById("bibbox").textContent = Object.values(D.bib).join("\n\n");
  render();
})();
</script></body></html>"""


def cmd_report(args):
    conn = db.connect()
    lines = []
    run = conn.execute(
        "SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    if run is None:
        sys.exit("no runs yet")
    lines.append(f"# Research report — run {run['id']}")
    lines.append(f"**Query:** {run['query']}  \n**Started:** {run['started_at']}\n")
    total = conn.execute("SELECT COUNT(*) c FROM papers").fetchone()["c"]
    kept = conn.execute("SELECT COUNT(*) c FROM papers WHERE kept=1").fetchone()["c"]
    lines.append(f"Pool: {total} retrieved, {kept} kept after screening.\n")
    lines.append("## Papers (sorted by relevance)\n")
    lines.append("| rel | title | authors | doi | year | citations | links | status |")
    lines.append("|---|---|---|---|---|---|---|---|")
    new_ids = {r["id"] for r in conn.execute(
        "SELECT id FROM papers WHERE run_id=?", (run["id"],))}
    for r in conn.execute(
            "SELECT * FROM papers WHERE kept=1 ORDER BY relevance DESC, citations DESC"):
        links = " · ".join(x for x in [r["oa_pdf_url"], r["doi_url"]] if x)
        tags = (" NEW" if r["id"] in new_ids else "") + (" READ" if r["read"] else "") \
               + (" [no abstract — not extracted]" if r["extract_basis"] == "no_abstract" else "")
        lines.append(f"| {r['relevance']} | {r['title']}{tags} | "
                     f"{', '.join(json.loads(r['authors'])[:3])} | {r['doi'] or '—'} | "
                     f"{r['year'] or '—'} | {r['citations']} | {links} | "
                     f"{r['fulltext_status']} |")
    lines.append("\n## Ideas (sorted by novelty)\n")
    for r in conn.execute(
            "SELECT * FROM ideas WHERE run_id=? ORDER BY novelty DESC, relevance DESC",
            (run["id"],)):
        lines.append(f"### [{r['novelty']}/10 novelty, {r['relevance']}/10 relevance] "
                     f"idea {r['id']} ({r['status']})\n")
        lines.append(r["text"] + "\n")
        if r["rationale"]:
            lines.append(f"_Rationale:_ {r['rationale']}\n")
        if r["closest_works"] and r["closest_works"] != "[]":
            lines.append(f"_Closest existing work:_ {r['closest_works']}\n")
    fails = conn.execute(
        "SELECT ts, component, error, doi FROM failures ORDER BY ts DESC LIMIT 10"
    ).fetchall()
    # Run health: failures grouped by component since the run started.
    health = conn.execute(
        "SELECT component, COUNT(*) n, MAX(ts) last FROM failures "
        "WHERE ts >= ? GROUP BY component ORDER BY n DESC", (run["started_at"],)).fetchall()
    if health:
        lines.append("\n## Run health\n")
        for h in health:
            lines.append(f"- {h['component']}: {h['n']} failures, last {h['last']} — see `failures --component {h['component']}`")
    os.makedirs(db.REPORT_DIR, exist_ok=True)
    path = os.path.join(db.REPORT_DIR, f"report_run{run['id']}.md")
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")

    # ── self-contained HTML report ──
    papers = [dict(r) for r in conn.execute(
        "SELECT * FROM papers WHERE kept=1 ORDER BY relevance DESC, citations DESC")]
    for p in papers:
        try: p["authors_s"] = ", ".join(json.loads(p["authors"])[:4])
        except Exception: p["authors_s"] = p["authors"] or ""
    ideas = [dict(r) for r in conn.execute(
        "SELECT * FROM ideas WHERE run_id=? ORDER BY novelty DESC, relevance DESC", (run["id"],))]
    for i in ideas:
        try: i["grounding"] = json.loads(i["grounding"]) if i["grounding"] else []
        except Exception: i["grounding"] = []
    fails = [dict(r) for r in conn.execute(
        "SELECT ts, component, doi, error FROM failures ORDER BY ts DESC LIMIT 40")]
    health = [dict(r) for r in conn.execute(
        "SELECT component, COUNT(*) n, MAX(ts) last FROM failures "
        "WHERE ts >= ? GROUP BY component ORDER BY n DESC", (run["started_at"],))]
    all_kept = [dict(r) for r in conn.execute(
        "SELECT * FROM papers WHERE kept=1 ORDER BY relevance DESC, citations DESC")]
    bib = {p["id"]: _bibtex_entry(p) for p in all_kept}
    counts = {
        "total": conn.execute("SELECT COUNT(*) c FROM papers").fetchone()["c"],
        "kept": conn.execute("SELECT COUNT(*) c FROM papers WHERE kept=1").fetchone()["c"],
    }
    data = {"run": dict(run), "papers": papers, "ideas": ideas, "failures": fails,
            "bib": bib, "counts": counts, "current_run_id": run["id"], "health": health}
    html = (_HTML_TEMPLATE
            .replace("__RUN_ID__", str(run["id"]))
            .replace("__DATA__", json.dumps(data, ensure_ascii=False)))
    html_path = os.path.join(db.REPORT_DIR, f"report_run{run['id']}.html")
    with open(html_path, "w") as fh:
        fh.write(html)
    print(path)
    print(html_path)


def cmd_fts_rebuild(args):
    conn = db.connect()
    conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
    conn.execute("INSERT INTO papers_fts(papers_fts) VALUES('rebuild')")
    conn.commit()
    print("FTS indexes rebuilt:",
          conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0], "chunks,",
          conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0], "papers")


def cmd_set_read(args):
    conn = db.connect()
    state = 1 if args.state == "read" else 0
    cur = conn.execute("UPDATE papers SET read=?, updated_at=? WHERE id=?",
                       (state, db.now(), args.paper_id))
    conn.commit()
    if cur.rowcount == 0:
        sys.exit(f"paper {args.paper_id} not found")
    print(f"paper {args.paper_id} -> {'read' if state else 'unread'}")


def cmd_failures(args):
    conn = db.connect()
    q = "SELECT ts, component, paper_id, doi, error FROM failures"
    if args.component:
        q += f" WHERE component LIKE '%{args.component}%'"
    q += " ORDER BY ts DESC LIMIT ?"
    for r in conn.execute(q, (args.limit,)):
        print(f"{r['ts']}  {r['component']:<14} paper={r['paper_id']} "
              f"doi={r['doi'] or '—'}  {r['error'][:110]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search"); s.add_argument("queries", nargs="+", metavar="QUERY"); s.add_argument(
        "--limit", type=int, default=30); s.add_argument(
        "--providers", nargs="+", default=["arxiv", "openalex"]); s.add_argument(
        "--notes", default="")
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("export-screen"); s.add_argument("--out", default=None); s.add_argument("--chunks", type=int, default=None); s.set_defaults(fn=cmd_export_screen)
    s = sub.add_parser("apply-screen"); s.add_argument("file"); s.set_defaults(fn=cmd_apply_screen)
    s = sub.add_parser("export-extract"); s.add_argument("--out", default=None); s.add_argument("--chunks", type=int, default=None); s.set_defaults(fn=cmd_export_extract)
    s = sub.add_parser("apply-extract"); s.add_argument("file"); s.set_defaults(fn=cmd_apply_extract)
    s = sub.add_parser("table"); s.add_argument("--top", type=int, default=None); s.add_argument("--out", default=None); s.set_defaults(fn=cmd_table)

    s = sub.add_parser("download"); s.add_argument("--top", type=int, default=15)
    s.set_defaults(fn=cmd_download)
    s = sub.add_parser("register-pdf"); s.add_argument("paper_id", type=int)
    s.add_argument("--pdf-path", required=True)
    s.add_argument("--source", choices=["oa", "aa", "manual"], default="aa")
    s.set_defaults(fn=lambda a: fetch.register_pdf(db.connect(), a.paper_id, a.pdf_path, a.source) or print(f"paper {a.paper_id} -> {a.source} ({a.pdf_path})"))
    s = sub.add_parser("set-aa"); s.add_argument("paper_id", type=int); s.add_argument(
        "--pdf-path"); s.add_argument("--error", default="")
    s.set_defaults(fn=cmd_set_aa)

    s = sub.add_parser("index"); s.add_argument("--papers", default=None)
    s.set_defaults(fn=cmd_index)
    s = sub.add_parser("recall"); s.add_argument("query"); s.add_argument(
        "--k", type=int, default=8); s.add_argument(
        "--mode", choices=["fts", "vec", "both"], default="both")
    s.set_defaults(fn=cmd_recall)

    s = sub.add_parser("export-ideas"); s.add_argument("--out", default=None); s.set_defaults(fn=cmd_export_ideas)
    s = sub.add_parser("apply-ideas"); s.add_argument("file"); s.add_argument("--force", action="store_true"); s.set_defaults(fn=cmd_apply_ideas)
    s = sub.add_parser("export-novelty"); s.add_argument("--out", default=None); s.set_defaults(fn=cmd_export_novelty)
    s = sub.add_parser("apply-novelty"); s.add_argument("file"); s.add_argument("--force", action="store_true"); s.set_defaults(fn=cmd_apply_novelty)

    s = sub.add_parser("report"); s.set_defaults(fn=cmd_report)
    s = sub.add_parser("export-bibtex"); s.add_argument("--run", type=int, default=None); s.add_argument("--out", default=None); s.set_defaults(fn=cmd_export_bibtex)
    s = sub.add_parser("set-read"); s.add_argument("paper_id", type=int); s.add_argument("state", choices=["read", "unread"]); s.set_defaults(fn=cmd_set_read)
    s = sub.add_parser("fts-rebuild"); s.set_defaults(fn=cmd_fts_rebuild)
    s = sub.add_parser("failures"); s.add_argument("--limit", type=int, default=20)
    s.add_argument("--component", default=None)
    s.set_defaults(fn=cmd_failures)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
