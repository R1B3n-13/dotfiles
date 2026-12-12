"""Download (OA-first), PDF text extraction, chunking, embedding, indexing."""
import json
import os
import re
import time
import sqlite3

import httpx

import db

MIN_CHUNK = 400
MAX_CHUNK = 1400
HEADING = re.compile(r"^(?:(?:\d+\.?\d*|[IVX]+\.?|[A-H])\s+)?[A-Z][A-Za-z ,:\-]{3,70}$")


def _pdf_path(paper_id: int) -> str:
    os.makedirs(db.PDF_DIR, exist_ok=True)
    return os.path.join(db.PDF_DIR, f"{paper_id}.pdf")


def _store_pdf_path(path: str) -> str:
    """pdf_path is stored RELATIVE to the DB dir (realpath'd) so the corpus
    dir stays portable (mv-safe). Resolve with _resolve_pdf_path at read."""
    try:
        return os.path.relpath(path, db.DB_DIR)
    except ValueError:
        return path  # different drive on Windows — keep absolute


def _resolve_pdf_path(stored: str) -> str:
    if not stored or os.path.isabs(stored):
        return stored
    return os.path.join(db.DB_DIR, stored)


def _migrate_pdf_paths(conn) -> None:
    """One-time migration on connect: absolute pdf_path values become DB-dir-
    relative. A stored path whose file is gone but whose corpus copy exists at
    <DB_DIR>/pdfs/<id>.pdf is re-pointed there (directory restructures)."""
    changed = 0
    rows = conn.execute(
        "SELECT id, pdf_path FROM papers WHERE pdf_path LIKE '/%'").fetchall()
    for r in rows:
        p = r["pdf_path"]
        rel = None
        try:
            cand = os.path.relpath(p, db.DB_DIR)
            if cand != p and os.path.isfile(p):
                rel = cand
        except ValueError:
            pass
        if rel is None:
            fallback = os.path.join(db.DB_DIR, "pdfs", f"{r['id']}.pdf")
            if os.path.isfile(fallback):
                rel = os.path.join("pdfs", f"{r['id']}.pdf")
        if rel:
            conn.execute("UPDATE papers SET pdf_path=? WHERE id=?", (rel, r["id"]))
            changed += 1
    if changed:
        conn.commit()
        print(f"  [migrate] {changed} pdf_path values made relative")


_UA = {"User-Agent": "research-pipeline/0.1"}


def _is_retryable(e: Exception) -> bool:
    """Transport errors, 5xx, 429, and HTML-instead-of-PDF (transient error
    pages) are retryable. Other 4xx are permanent for that URL."""
    if isinstance(e, httpx.TransportError):
        return True
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code >= 500 or e.response.status_code == 429
    if isinstance(e, ValueError) and "text/html" in str(e):
        return True
    return False


def _get_pdf(client: httpx.Client, url: str) -> bytes:
    r = client.get(url)
    r.raise_for_status()
    if not r.content.startswith(b"%PDF"):
        raise ValueError(f"not a PDF ({r.headers.get('content-type')})")
    if len(r.content) < 50_000:
        raise ValueError(f"suspiciously small PDF ({len(r.content)}B)")
    return r.content


def _fetch_with_retry(client: httpx.Client, url: str, attempts: int = 3) -> bytes:
    delay = 2.0
    last: Exception | None = None
    for i in range(attempts):
        try:
            return _get_pdf(client, url)
        except Exception as e:
            last = e
            if not _is_retryable(e) or i == attempts - 1:
                raise
            print(f"    retry {i + 1}/{attempts - 1} after {delay:.0f}s: {type(e).__name__}")
            time.sleep(delay)
            delay *= 4
    raise last  # unreachable


def _arxiv_preprint_url(conn, row) -> str | None:
    """OA preprint for a paywalled paper: known arxiv_id, else arXiv API by DOI/title."""
    arxiv = row["arxiv_id"]
    if arxiv:
        return f"https://arxiv.org/pdf/{arxiv}"
    q = row["title"] or ""
    try:
        import urllib.parse, urllib.request, xml.etree.ElementTree as ET
        api = ("http://export.arxiv.org/api/query?search_query=ti:%22"
               + urllib.parse.quote(q[:180]) + "%22&max_results=1")
        with urllib.request.urlopen(api, timeout=30) as resp:
            ns = "{http://www.w3.org/2005/Atom}"
            for entry in ET.parse(resp).getroot().iter(f"{ns}entry"):
                eid = entry.findtext(f"{ns}id", "")
                title = (entry.findtext(f"{ns}title", "") or "").strip().lower()
                if title and title != q.strip().lower():
                    continue  # API is fuzzy; require a title match
                m = re.search(r"arxiv\.org/abs/([\w./-]+?)(?:v\d+)?$", eid)
                if m:
                    return f"https://arxiv.org/pdf/{m.group(1)}"
    except Exception:
        pass
    return None


def download_oa(conn, paper_id: int) -> bool:
    """Fetch the OA PDF for one paper, with retries and an arXiv preprint
    fallback before Anna's Archive. AA is left for the agent."""
    row = conn.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()
    if row is None:
        db.log_failure(conn, "download_oa", "paper not found", paper_id=paper_id)
        return False
    if row["fulltext_status"] in ("oa_downloaded", "aa_downloaded", "manual"):
        return True

    # Candidate URLs, in order: publisher OA link, then an arXiv preprint.
    urls: list[tuple[str, str]] = []  # (url, component)
    if row["oa_pdf_url"]:
        urls.append((row["oa_pdf_url"], "download_oa"))
    preprint = _arxiv_preprint_url(conn, row)
    if preprint and preprint != row["oa_pdf_url"]:
        urls.append((preprint, "download_preprint"))
    if not urls:
        conn.execute("UPDATE papers SET fulltext_status='aa_fallback', updated_at=? WHERE id=?",
                     (db.now(), paper_id))
        conn.commit()
        print(f"  #{paper_id} no OA link -> aa_fallback (agent browser flow)")
        return False

    path = _pdf_path(paper_id)
    with httpx.Client(timeout=120, follow_redirects=True, headers=_UA) as client:
        for url, component in urls:
            try:
                content = _fetch_with_retry(client, url)
                with open(path, "wb") as f:
                    f.write(content)
                try:
                    extract_text(path)  # integrity: pypdf must open + read a page
                except Exception as e:
                    os.remove(path)
                    raise ValueError(f"integrity check failed ({type(e).__name__}: {str(e)[:60]})")
                conn.execute("UPDATE papers SET fulltext_status='oa_downloaded', pdf_path=?, "
                             "updated_at=? WHERE id=?", (_store_pdf_path(path), db.now(), paper_id))
                conn.commit()
                src = "" if component == "download_oa" else " (arXiv preprint)"
                print(f"  #{paper_id} downloaded {len(content)//1024}KB -> {path}{src}")
                return True
            except Exception as e:
                db.log_failure(conn, component, f"{type(e).__name__}: {e}",
                               paper_id=paper_id, doi=row["doi"], details=url)
                print(f"  #{paper_id} {component} failed: {type(e).__name__}: {str(e)[:90]}")
    conn.execute("UPDATE papers SET fulltext_status='failed', updated_at=? WHERE id=?",
                 (db.now(), paper_id))
    conn.commit()
    return False


def register_pdf(conn, paper_id: int, pdf_path: str, source: str = "aa") -> None:
    """Register a manually-obtained PDF. source: oa (OA copy, e.g. arXiv
    preprint), aa (Anna's Archive), manual (neither). set-aa = register_pdf
    with source=aa (kept for compatibility)."""
    status = {"oa": "oa_downloaded", "aa": "aa_downloaded", "manual": "manual"}[source]
    if pdf_path and not os.path.isabs(pdf_path):
        pdf_path = os.path.join(os.getcwd(), pdf_path)  # session-cwd relative
    if pdf_path and not os.path.isfile(pdf_path):
        raise SystemExit(f"register-pdf: file not found: {pdf_path} — nothing changed")
    if pdf_path:
        try:
            extract_text(pdf_path)
        except Exception as e:
            raise SystemExit(f"register-pdf: not a readable PDF ({type(e).__name__}: {str(e)[:80]}) — nothing changed")
    conn.execute("UPDATE papers SET fulltext_status=?, pdf_path=COALESCE(?, pdf_path), "
                 "updated_at=? WHERE id=?",
                 (status, _store_pdf_path(os.path.abspath(pdf_path)) if pdf_path else None,
                  db.now(), paper_id))
    conn.commit()


def set_aa_result(conn, paper_id: int, pdf_path: str | None, error: str = "") -> None:
    """Legacy alias: AA-browser outcome."""
    if not pdf_path:
        status = "failed" if error else "unavailable"
        db.log_failure(conn, "download_aa", error or "no copy found", paper_id=paper_id)
        conn.execute("UPDATE papers SET fulltext_status=?, updated_at=? WHERE id=?",
                     (status, db.now(), paper_id))
        conn.commit()
        return
    register_pdf(conn, paper_id, pdf_path, source="aa")
    print(f"  #{paper_id} aa result: {status}")


def extract_text(pdf_path: str) -> str:
    from pypdf import PdfReader
    reader = PdfReader(pdf_path)
    return "\n\n".join((pg.extract_text() or "") for pg in reader.pages)


def chunk_text(text: str) -> list[tuple[str, str]]:
    """Split into (section, chunk) pairs: section-aware, ~MAX_CHUNK chars."""
    paras = [p.strip() for p in text.split("\n") if p.strip()]
    out, section, buf = [], "", ""
    for p in paras:
        if len(p) < 80 and HEADING.match(p):
            if buf:
                out.append((section, buf))
            section, buf = p, ""
            continue
        if len(buf) + len(p) + 1 > MAX_CHUNK and len(buf) >= MIN_CHUNK:
            out.append((section, buf))
            buf = p
        else:
            buf = f"{buf}\n{p}".strip()
    if buf:
        out.append((section, buf))
    return out


def _embedder():
    from fastembed import TextEmbedding
    # Persistent cache: ~65MB model must survive reboots (default was /tmp).
    cache = os.environ.get(
        "FASTEMBED_CACHE_PATH",
        os.path.join(os.path.expanduser("~"), ".cache", "fastembed"),
    )
    os.makedirs(cache, exist_ok=True)
    return TextEmbedding("BAAI/bge-small-en-v1.5", cache_dir=cache)


def index_papers(conn, paper_ids: list[int] | None = None) -> int:
    """Extract text, chunk, embed, insert into FTS + vec. Idempotent."""
    if paper_ids is None:
        rows = conn.execute(
            "SELECT id, pdf_path FROM papers WHERE fulltext_status IN "
            "('oa_downloaded','aa_downloaded') AND id NOT IN "
            "(SELECT paper_id FROM chunks)").fetchall()
    else:
        q = ",".join("?" * len(paper_ids))
        rows = conn.execute(f"SELECT id, pdf_path FROM papers WHERE id IN ({q}) "
                            "AND fulltext_status IN ('oa_downloaded','aa_downloaded')",
                            paper_ids).fetchall()
    if not rows:
        print("nothing new to index")
        return 0
    model = _embedder()
    done = 0
    for row in rows:
        pid, path = row["id"], _resolve_pdf_path(row["pdf_path"])
        try:
            text = extract_text(path)
        except Exception as e:
            db.log_failure(conn, "index", f"pdf extract: {type(e).__name__}: {e}", paper_id=pid)
            continue
        chunks = chunk_text(text)
        if not chunks:
            db.log_failure(conn, "index", "no text extracted", paper_id=pid)
            continue
        # vec rows first: their rowids are chunk ids, which die with chunks
        conn.execute("DELETE FROM chunks_vec WHERE rowid IN "
                     "(SELECT id FROM chunks WHERE paper_id=?)", (pid,))
        conn.execute("DELETE FROM chunks WHERE paper_id=?", (pid,))
        vecs = list(model.embed([c[1] for c in chunks]))
        import sqlite_vec
        for (section, ctext), vec in zip(chunks, vecs):
            cur = conn.execute(
                "INSERT INTO chunks(paper_id, section, text, created_at) VALUES (?,?,?,?)",
                (pid, section, ctext, db.now()))
            conn.execute("INSERT INTO chunks_vec(rowid, embedding) VALUES (?,?)",
                         (cur.lastrowid, sqlite_vec.serialize_float32(vec.tolist())))
        conn.execute("UPDATE papers SET fulltext=?, extract_basis=COALESCE(NULLIF(extract_basis,''),'fulltext'), "
                     "updated_at=? WHERE id=?", (text[:2_000_000], db.now(), pid))
        conn.commit()
        done += 1
        print(f"  #{pid} indexed: {len(chunks)} chunks, {len(text)//1000}K chars")
    return done


def recall(conn, query: str, k: int = 8, mode: str = "both") -> list[dict]:
    """Semantic + lexical recall over chunks. mode: fts|vec|both."""
    results: dict[int, dict] = {}

    if mode in ("fts", "both"):
        # Self-heal: an empty FTS index over a non-empty chunks table means the
        # index was lost (corpus copied without shadow tables) — rebuild once.
        if conn.execute("SELECT COUNT(*) FROM chunks_fts_idx").fetchone()[0] == 0 \
                and conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] > 0:
            print("  [fts] empty index detected — rebuilding…")
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            conn.commit()
        tokens = re.findall(r"\w{3,}", query.lower())[:16]
        if not tokens:
            tokens = re.findall(r"\w{2,}", query.lower())[:16]
        # OR + bm25 ranking: documents hitting more (rarer) terms score better —
        # strict AND would zero out whenever one rare idea word is absent.
        fts_q = " OR ".join(f'"{t}"' for t in tokens) if tokens else None
        try:
            if not fts_q:
                results_key = None
            for r in (conn.execute(
                "SELECT c.id, c.paper_id, c.section, c.text, p.title, "
                "bm25(chunks_fts) AS score FROM chunks_fts f "
                "JOIN chunks c ON c.id=f.rowid JOIN papers p ON p.id=c.paper_id "
                'WHERE chunks_fts MATCH ? ORDER BY score LIMIT ?', (fts_q, k))
                    if fts_q else []):
                results[r["id"]] = {**dict(r), "via": ["fts"], "score": -r["score"]}  # bm25: lower=better
        except sqlite3.OperationalError as e:
            db.log_failure(conn, "recall", f"fts: {e}", details=query)

    if mode in ("vec", "both"):
        import sqlite_vec
        vec = list(_embedder().embed([f"query: {query}"]))[0]
        try:
            for r in conn.execute(
                "SELECT rowid, distance FROM chunks_vec WHERE embedding MATCH ? "
                "ORDER BY distance LIMIT ?",
                (sqlite_vec.serialize_float32(vec.tolist()), k)):
                cr = conn.execute(
                    "SELECT c.id, c.paper_id, c.section, c.text, p.title "
                    "FROM chunks c JOIN papers p ON p.id=c.paper_id WHERE c.id=?",
                    (r["rowid"],)).fetchone()
                if cr is None:
                    continue
                d = dict(cr)
                d["score"], d["distance"] = -r["distance"], r["distance"]
                d.setdefault("via", []).append("vec")
                old = results.get(r["rowid"])
                if old:
                    old["via"].append("vec")
                    old["score"] = min(old["score"], d["score"]) if "score" in old else d["score"]
                else:
                    results[r["rowid"]] = d
        except sqlite3.OperationalError as e:
            db.log_failure(conn, "recall", f"vec: {e}", details=query)

    out = sorted(results.values(), key=lambda r: r.get("score", 0), reverse=True)
    for r in out:
        r["text"] = r["text"][:400]
    return out
