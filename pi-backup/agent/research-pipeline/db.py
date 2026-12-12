"""Shared DB layer: schema, connection, failure log."""
import os
BASE = os.path.dirname(os.path.abspath(__file__))


def _load_env() -> None:
    """Pick up RESEARCH_* / HF vars from pipeline/.env if present."""
    path = os.path.join(BASE, ".env")
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"'))


_load_env()

import sqlite3
from datetime import datetime, timezone

import sqlite_vec

BASE = os.path.dirname(os.path.abspath(__file__))
# EVERYTHING with state is session data in the CURRENT WORKING DIRECTORY
# (grouped under research/): the corpus DB, downloaded PDFs, reports. Nothing
# user-generated ships with the pipeline. The corpus is per-project; point
# RESEARCH_DB at a shared file to reuse a corpus across projects.
OUT_BASE = os.path.join(os.getcwd(), "research")
DB_PATH = os.environ.get("RESEARCH_DB", os.path.join(OUT_BASE, "papers.db"))
# realpath'd DB dir: pdf_path values are stored relative to this, so symlink
# webs in the corpus layout don't break resolution.
DB_DIR = os.path.dirname(os.path.realpath(DB_PATH))
PDF_DIR = os.environ.get("RESEARCH_PDFS", os.path.join(OUT_BASE, "pdfs"))
REPORT_DIR = os.environ.get("RESEARCH_REPORTS", OUT_BASE)
EMB_DIM = 384  # BAAI/bge-small-en-v1.5

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY,
  query TEXT NOT NULL,
  started_at TEXT NOT NULL,
  notes TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS papers(
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  authors TEXT DEFAULT '[]',
  doi TEXT UNIQUE,
  arxiv_id TEXT UNIQUE,
  year INTEGER,
  pub_date TEXT,
  venue TEXT DEFAULT '',
  citations INTEGER DEFAULT 0,
  abstract TEXT DEFAULT '',
  tldr TEXT DEFAULT '',
  oa_pdf_url TEXT,
  doi_url TEXT,
  source TEXT DEFAULT '',
  run_id INTEGER REFERENCES runs(id),
  -- LLM screening
  relevance REAL,
  screen_reason TEXT DEFAULT '',
  kept INTEGER,
  -- LLM extraction
  task TEXT DEFAULT '', method TEXT DEFAULT '', data TEXT DEFAULT '',
  finding TEXT DEFAULT '', limitation TEXT DEFAULT '',
  extract_basis TEXT DEFAULT '',          -- 'abstract' | 'fulltext'
  -- download / indexing
  fulltext_status TEXT DEFAULT 'none',    -- none|oa_downloaded|aa_downloaded|aa_fallback|failed|unavailable
  pdf_path TEXT,
  fulltext TEXT DEFAULT '',
  created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_papers_kept ON papers(kept, relevance);
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY,
  paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  section TEXT DEFAULT '',
  text TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  text, content='chunks', content_rowid='id'
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec USING vec0(embedding float[384]);
CREATE TABLE IF NOT EXISTS ideas(
  id INTEGER PRIMARY KEY,
  run_id INTEGER REFERENCES runs(id),
  text TEXT NOT NULL,
  grounding TEXT DEFAULT '[]',            -- JSON list of paper ids
  novelty REAL, relevance REAL,
  closest_works TEXT DEFAULT '',          -- JSON list of {title, why_close}
  rationale TEXT DEFAULT '',
  status TEXT DEFAULT 'new',              -- new|pursued|rejected
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS failures(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,                       -- UTC ISO timestamp of the failure
  component TEXT NOT NULL,                -- search|download_oa|download_aa|index|recall|...
  paper_id INTEGER,
  doi TEXT,
  error TEXT NOT NULL,
  details TEXT DEFAULT ''
);
-- external-content FTS for papers, kept fresh by triggers + periodic rebuild
CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(
  title, abstract, task, method, finding, limitation,
  content='papers', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS papers_fts_ins AFTER INSERT ON papers BEGIN
  INSERT INTO papers_fts(rowid, title, abstract, task, method, finding, limitation)
  VALUES (new.id, new.title, new.abstract, new.task, new.method, new.finding, new.limitation);
END;
CREATE TRIGGER IF NOT EXISTS papers_fts_del AFTER DELETE ON papers BEGIN
  INSERT INTO papers_fts(papers_fts, rowid, title, abstract, task, method, finding, limitation)
  VALUES ('delete', old.id, old.title, old.abstract, old.task, old.method, old.finding, old.limitation);
END;
CREATE TRIGGER IF NOT EXISTS papers_fts_upd AFTER UPDATE ON papers BEGIN
  INSERT INTO papers_fts(papers_fts, rowid, title, abstract, task, method, finding, limitation)
  VALUES ('delete', old.id, old.title, old.abstract, old.task, old.method, old.finding, old.limitation);
  INSERT INTO papers_fts(rowid, title, abstract, task, method, finding, limitation)
  VALUES (new.id, new.title, new.abstract, new.task, new.method, new.finding, new.limitation);
END;
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.executescript(SCHEMA)
    # Migration: read-state (added post-v1); idempotent.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(papers)")]
    if "read" not in cols:
        conn.execute("ALTER TABLE papers ADD COLUMN read INTEGER DEFAULT 0")
        conn.commit()
    import fetch  # circular-safe: fetch imports db lazily at module top only
    fetch._migrate_pdf_paths(conn)
    return conn


def log_failure(conn: sqlite3.Connection, component: str, error: str,
                paper_id: int | None = None, doi: str | None = None,
                details: str = "") -> None:
    """Timed failure log — one row per incident, UTC timestamped."""
    conn.execute(
        "INSERT INTO failures(ts, component, paper_id, doi, error, details) "
        "VALUES (?,?,?,?,?,?)",
        (now(), component, paper_id, doi, error[:500], details[:2000]),
    )
    conn.commit()
    print(f"  [failure logged] {component}: {error[:120]}")





def papers_fts_rebuild(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO papers_fts(papers_fts) VALUES('rebuild')")
