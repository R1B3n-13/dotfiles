"""Search providers: arXiv, OpenAlex, Semantic Scholar. Dedup + upsert."""
import json
import re
import os
import time
import sys
import xml.etree.ElementTree as ET

import httpx

import db

ARXIV_API = "https://export.arxiv.org/api/query"
OPENALEX_API = "https://api.openalex.org/works"
EMAIL = os.environ.get("RESEARCH_EMAIL", "").strip()  # OpenAlex polite pool, set in .env
if not EMAIL:
	print(
		"WARNING: RESEARCH_EMAIL is not set — OpenAlex requests run WITHOUT the",
		"polite pool (rate-limited hard). Set it in the pipeline's .env:",
		"  RESEARCH_EMAIL=you@example.com   (see env.example)",
		file=sys.stderr,
	)


def _norm_doi(doi: str | None) -> str | None:
    if not doi:
        return None
    d = doi.strip().lower()
    d = re.sub(r"^https?://(dx\.)?doi\.org/", "", d)
    d = re.sub(r"^doi:\s*", "", d)
    return d or None


def _norm_arxiv(aid: str | None) -> str | None:
    if not aid:
        return None
    a = aid.strip()
    m = re.search(r"(\d{4}\.\d{4,5})(v\d+)?$", a)
    return m.group(1) if m else (a or None)


def _exists(conn, doi, arxiv_id, title) -> bool:
    if doi and conn.execute("SELECT 1 FROM papers WHERE doi=?", (doi,)).fetchone():
        return True
    if arxiv_id and conn.execute("SELECT 1 FROM papers WHERE arxiv_id=?", (arxiv_id,)).fetchone():
        return True
    t = re.sub(r"\s+", " ", (title or "").strip().lower())
    if t and conn.execute(
        "SELECT 1 FROM papers WHERE lower(title)=?", (t,)
    ).fetchone():
        return True
    return False


def _upsert(conn, p: dict, run_id: int | None) -> bool:
    """Insert one paper record. Returns True if newly added."""
    p["doi"] = _norm_doi(p.get("doi"))
    p["arxiv_id"] = _norm_arxiv(p.get("arxiv_id"))
    if _exists(conn, p.get("doi"), p.get("arxiv_id"), p.get("title")):
        return False
    if p.get("doi_url") is None and p.get("doi"):
        p["doi_url"] = f"https://doi.org/{p['doi']}"
    conn.execute(
        "INSERT INTO papers(title, authors, doi, arxiv_id, year, pub_date, venue,"
        " citations, abstract, oa_pdf_url, doi_url, source, run_id, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            (p.get("title") or "").strip(),
            json.dumps(p.get("authors") or [], ensure_ascii=False),
            p.get("doi"), p.get("arxiv_id"), p.get("year"), p.get("pub_date"),
            p.get("venue") or "", p.get("citations") or 0,
            (p.get("abstract") or "").strip(),
            p.get("oa_pdf_url"), p.get("doi_url"), p.get("source"), run_id,
            db.now(), db.now(),
        ),
    )
    return True


def search_arxiv(query: str, limit: int) -> list[dict]:
    q = query.replace('"', "")
    url = f"{ARXIV_API}?search_query=all:{q}&start=0&max_results={limit}&sortBy=relevance"
    r = _get_retry(url, headers={"User-Agent": "research-pipeline/0.1"})
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in ET.fromstring(r.text).findall("a:entry", ns):
        eid = (e.findtext("a:id", default="", namespaces=ns) or "").split("/abs/")[-1]
        doi_el = e.find("{http://arxiv.org/schemas/atom}doi")
        out.append({
            "title": re.sub(r"\s+", " ", e.findtext("a:title", default="", namespaces=ns)),
            "authors": [a.findtext("a:name", default="", namespaces=ns)
                        for a in e.findall("a:author", ns)],
            "arxiv_id": eid,
            "doi": doi_el.text if doi_el is not None else None,
            "pub_date": (e.findtext("a:published", default="", namespaces=ns) or "")[:10],
            "year": int((e.findtext("a:published", default="", namespaces=ns) or "0")[:4]) or None,
            "abstract": re.sub(r"\s+", " ", e.findtext("a:summary", default="", namespaces=ns)),
            "oa_pdf_url": f"https://arxiv.org/pdf/{eid}" if eid else None,
            "venue": "arXiv",
            "source": "arxiv",
        })
    return out




def _get_retry(url: str, *, params: dict | None = None, headers: dict | None = None,
               tries: int = 3, wait: float = 5.0) -> httpx.Response:
    """arXiv/S2 rate-limit hard (429). Back off and retry."""
    last = None
    for attempt in range(tries):
        if attempt:
            time.sleep(wait * attempt)
        try:
            r = httpx.get(url, params=params, timeout=30, headers=headers or {})
            r.raise_for_status()
            return r
        except httpx.HTTPStatusError as e:
            last = e
            if e.response.status_code != 429:
                raise
    raise last
def _openalex_abstract(inv: dict | None) -> str:
    if not inv:
        return ""
    pos = {i: w for w, idxs in inv.items() for i in idxs}
    return " ".join(pos[i] for i in sorted(pos))


def search_openalex(query: str, limit: int) -> list[dict]:
    params = {"search": query, "per-page": limit,
              "select": ("doi,title,display_name,authorships,publication_year,"
                         "publication_date,primary_location,cited_by_count,"
                         "abstract_inverted_index,open_access,best_oa_location,"
                         "locations,type"), "sort": "relevance_score:desc"}
    if EMAIL:
        params["mailto"] = EMAIL
    r = httpx.get(OPENALEX_API, params=params, timeout=30)
    r.raise_for_status()
    out = []
    for w in r.json().get("results", []):
        loc = w.get("best_oa_location") or w.get("primary_location") or {}
        oa = w.get("open_access") or {}
        out.append({
            "title": w.get("display_name") or w.get("title") or "",
            "authors": [a["author"]["display_name"]
                        for a in (w.get("authorships") or []) if a.get("author")],
            "doi": w.get("doi"),
            "year": w.get("publication_year"),
            "pub_date": w.get("publication_date"),
            "venue": ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or "",
            "citations": w.get("cited_by_count") or 0,
            "abstract": _openalex_abstract(w.get("abstract_inverted_index")),
            "oa_pdf_url": loc.get("pdf_url") or oa.get("oa_url") or None,
            "doi_url": f"https://doi.org/{_norm_doi(w.get('doi'))}" if w.get("doi") else None,
            "source": "openalex",
        })
    return out


PROVIDERS = {"arxiv": search_arxiv, "openalex": search_openalex}


def run_search(conn, query: str, limit: int, providers: list[str],
               run_id: int | None) -> tuple[int, int]:
    """Query each provider, dedup, insert. Returns (added, duplicates)."""
    added = dup = 0
    for name in providers:
        fn = PROVIDERS[name]
        try:
            results = fn(query, limit)
        except Exception as e:  # provider down must not kill the run
            db.log_failure(conn, f"search_{name}", f"{type(e).__name__}: {e}",
                           details=f"query={query!r}")
            continue
        for p in results:
            if _upsert(conn, p, run_id):
                added += 1
            else:
                dup += 1
        time.sleep(1)  # be polite across providers
    conn.commit()
    return added, dup
