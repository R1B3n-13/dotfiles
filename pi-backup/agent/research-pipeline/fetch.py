"""Download (OA-first), PDF text extraction, chunking, embedding, indexing."""
import json
import os
import re
import sqlite3

import httpx

import db

MIN_CHUNK = 400
MAX_CHUNK = 1400
HEADING = re.compile(r"^(?:(?:\d+\.?\d*|[IVX]+\.?|[A-H])\s+)?[A-Z][A-Za-z ,:\-]{3,70}$")


def _pdf_path(paper_id: int) -> str:
    os.makedirs(db.PDF_DIR, exist_ok=True)
    return os.path.join(db.PDF_DIR, f"{paper_id}.pdf")


def download_oa(conn, paper_id: int) -> bool:
    """Fetch the OA PDF for one paper. AA fallback is left for the agent."""
    row = conn.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()
    if row is None:
        db.log_failure(conn, "download_oa", "paper not found", paper_id=paper_id)
        return False
    if row["fulltext_status"] in ("oa_downloaded", "aa_downloaded"):
        return True
    url = row["oa_pdf_url"]
    if not url:
        conn.execute("UPDATE papers SET fulltext_status='aa_fallback', updated_at=? WHERE id=?",
                     (db.now(), paper_id))
        conn.commit()
        print(f"  #{paper_id} no OA link -> aa_fallback (agent browser flow)")
        return False
    path = _pdf_path(paper_id)
    try:
        with httpx.Client(timeout=120, follow_redirects=True,
                          headers={"User-Agent": "research-pipeline/0.1"}) as c:
            r = c.get(url)
            r.raise_for_status()
            if not r.content.startswith(b"%PDF"):
                raise ValueError(f"not a PDF ({r.headers.get('content-type')})")
            with open(path, "wb") as f:
                f.write(r.content)
        conn.execute("UPDATE papers SET fulltext_status='oa_downloaded', pdf_path=?, "
                     "updated_at=? WHERE id=?", (path, db.now(), paper_id))
        conn.commit()
        print(f"  #{paper_id} downloaded {len(r.content)//1024}KB -> {path}")
        return True
    except Exception as e:
        db.log_failure(conn, "download_oa", f"{type(e).__name__}: {e}",
                       paper_id=paper_id, doi=row["doi"], details=url)
        conn.execute("UPDATE papers SET fulltext_status='failed', updated_at=? WHERE id=?",
                     (db.now(), paper_id))
        conn.commit()
        return False


def set_aa_result(conn, paper_id: int, pdf_path: str | None, error: str = "") -> None:
    """Agent records the manual AA-browser-fallback outcome here."""
    if pdf_path:
        status = "aa_downloaded"
    else:
        status = "failed" if error else "unavailable"
        db.log_failure(conn, "download_aa", error or "no copy found", paper_id=paper_id)
    conn.execute("UPDATE papers SET fulltext_status=?, pdf_path=COALESCE(?, pdf_path), "
                 "updated_at=? WHERE id=?",
                 (status, os.path.abspath(pdf_path) if pdf_path else None, db.now(), paper_id))
    conn.commit()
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
        pid, path = row["id"], row["pdf_path"]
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
        fts_q = query.replace('"', '""')
        try:
            for r in conn.execute(
                "SELECT c.id, c.paper_id, c.section, c.text, p.title, "
                "bm25(chunks_fts) AS score FROM chunks_fts f "
                "JOIN chunks c ON c.id=f.rowid JOIN papers p ON p.id=c.paper_id "
                'WHERE chunks_fts MATCH ? ORDER BY score LIMIT ?', (fts_q, k)):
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
