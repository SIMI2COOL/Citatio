"""
Academic paper search runner for Citatio.

Primary source: OpenAlex API (free, no API key required, no CAPTCHAs).
Fallbacks: Crossref API, then Semantic Scholar API if OpenAlex is unreachable.

Returns `(headers, rows)` with stable column order:
["Rank", "Author", "Title", "Citations", "Year", "Venue", "Abstract", "Source", "PDF", "cit/year"]
"""

from __future__ import annotations

import datetime
import html
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, Union

import requests

APP_USER_AGENT = "Citatio/1.1.0 (https://github.com/SIMI2COOL/Citatio)"

HEADERS = [
    "Rank",
    "Author",
    "Title",
    "Citations",
    "Year",
    "Venue",
    "Abstract",
    "Source",
    "PDF",
    "cit/year",
]

OPENALEX_WORKS_URL = "https://api.openalex.org/works"
OPENALEX_SOURCES_URL = "https://api.openalex.org/sources"
CROSSREF_WORKS_URL = "https://api.crossref.org/works"
SEMANTIC_SCHOLAR_URL = "https://api.semanticscholar.org/graph/v1/paper/search"

# OpenAlex expects ISO 639-1 two-letter language codes.
_LANG_ALIASES = {
    "zh-cn": "zh",
    "zh-tw": "zh",
}

_FIELD_TOKEN_RE = re.compile(
    r'(?<!\S)(author|source):(?:"([^"]+)"|\'([^\']+)\'|([^\s()]+))',
    re.IGNORECASE,
)
_EXCLUSION_RE = re.compile(r'(?<!\S)-(?:"([^"]+)"|\'([^\']+)\'|([^\s()]+))')
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class ParsedQuery:
    search_text: str
    exact_title: Optional[str]
    author_filter: Optional[str]
    source_filter: Optional[str]
    excluded_terms: Tuple[str, ...]


def _parse_query(raw_keyword: str) -> ParsedQuery:
    """Parse user query into OpenAlex-friendly search text and structured filters."""
    text = (raw_keyword or "").strip()
    if not text:
        return ParsedQuery("", None, None, None, ())

    # Exact title match when entire input is wrapped in matching quotes.
    if len(text) >= 2 and (
        (text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")
    ):
        inner = text[1:-1].strip()
        if inner and text[0] not in inner:
            return ParsedQuery(inner, inner, None, None, ())

    authors: List[str] = []
    sources: List[str] = []

    def _collect_field(match: re.Match[str]) -> str:
        kind = match.group(1).lower()
        val = (match.group(2) or match.group(3) or match.group(4) or "").strip()
        if val:
            if kind == "author":
                authors.append(val)
            else:
                sources.append(val)
        return " "

    remaining = _FIELD_TOKEN_RE.sub(_collect_field, text)

    excluded: List[str] = []

    def _replace_exclusion(match: re.Match[str]) -> str:
        quoted_d = match.group(1)
        quoted_s = match.group(2)
        bare = match.group(3)
        term = (quoted_d or quoted_s or bare or "").strip()
        if not term:
            return " "
        excluded.append(term.lower())
        if quoted_d or quoted_s:
            return f'NOT "{term}"'
        return f"NOT {term}"

    remaining = _EXCLUSION_RE.sub(_replace_exclusion, remaining)
    remaining = re.sub(r"\s+", " ", remaining).strip()

    # OpenAlex requires a positive term alongside NOT; if the user only passed
    # field filters, remaining can be empty, which is valid for filter-only queries.
    return ParsedQuery(
        search_text=remaining,
        exact_title=None,
        author_filter=" ".join(authors) if authors else None,
        source_filter=" ".join(sources) if sources else None,
        excluded_terms=tuple(excluded),
    )


def _normalize_lang(langfilter: Union[str, list]) -> Optional[str]:
    if not langfilter or langfilter == "All":
        return None
    if isinstance(langfilter, list):
        if not langfilter:
            return None
        code = str(langfilter[0]).strip()
    else:
        code = str(langfilter).strip()
    if not code or code.lower() == "all":
        return None
    return _LANG_ALIASES.get(code.lower(), code.split("-")[0].lower())


def _compute_cit_per_year(citations: int, year: int, ref_year: int) -> int:
    if not year:
        return 0
    denom = max(1, ref_year + 1 - min(year, ref_year))
    return int(round(citations / denom, 0))


def _reconstruct_abstract(inverted_index: Any) -> str:
    if not isinstance(inverted_index, dict) or not inverted_index:
        return "No abstract available"
    positions: List[Tuple[int, str]] = []
    for word, idxs in inverted_index.items():
        if not isinstance(idxs, list):
            continue
        for pos in idxs:
            if isinstance(pos, int):
                positions.append((pos, str(word)))
    if not positions:
        return "No abstract available"
    positions.sort(key=lambda item: item[0])
    return " ".join(word for _, word in positions)


def _clean_jats_text(raw: Optional[str]) -> str:
    if not raw:
        return "No abstract available"
    cleaned = _TAG_RE.sub(" ", str(raw))
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "No abstract available"


def _get_json_with_retries(
    session: requests.Session,
    url: str,
    params: Dict[str, Any],
    timeout: float,
    max_retries: int = 2,
) -> Dict[str, Any]:
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            resp = session.get(url, params=params, timeout=timeout)
            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                if attempt < max_retries:
                    time.sleep(1.5 * (2**attempt) + random.uniform(0, 0.4))
                    continue
                if resp.status_code == 429:
                    raise RuntimeError("Rate limit reached (HTTP 429). Wait a moment and try again.")
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and data.get("error"):
                raise RuntimeError(str(data.get("message") or data.get("error")))
            return data
        except RuntimeError:
            raise
        except (requests.Timeout, requests.RequestException, ValueError) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(1.2 * (2**attempt))
                continue
    raise RuntimeError(f"Request failed: {last_exc}") from last_exc


def _resolve_openalex_source_id(
    session: requests.Session,
    source_name: str,
    timeout: float,
) -> Optional[str]:
    try:
        data = _get_json_with_retries(
            session,
            OPENALEX_SOURCES_URL,
            {"search": source_name, "per-page": 5},
            timeout=timeout,
            max_retries=1,
        )
        results = data.get("results") or []
        if not results:
            return None
        lowered = source_name.lower()
        for item in results:
            display = (item.get("display_name") or "").strip().lower()
            if display == lowered:
                return str(item.get("id", "")).split("/")[-1] or None
        return str(results[0].get("id", "")).split("/")[-1] or None
    except Exception:
        return None


def _extract_openalex_row(work: Dict[str, Any], ref_year: int) -> List[Any]:
    title = (work.get("title") or work.get("display_name") or "").strip() or "No title"

    authorships = work.get("authorships") or []
    author_names = [
        (a.get("author") or {}).get("display_name", "").strip()
        for a in authorships
        if isinstance(a, dict)
    ]
    author_names = [name for name in author_names if name]
    if len(author_names) > 6:
        author = ", ".join(author_names[:6]) + " et al."
    elif author_names:
        author = ", ".join(author_names)
    else:
        author = "Unknown"

    citations = int(work.get("cited_by_count") or 0)
    year_val = work.get("publication_year")
    year = int(year_val) if year_val else 0

    primary = work.get("primary_location") or {}
    source_obj = primary.get("source") or {}
    venue = (source_obj.get("display_name") or "").strip() or "—"

    abstract = _reconstruct_abstract(work.get("abstract_inverted_index"))

    source_url = (
        primary.get("landing_page_url")
        or work.get("doi")
        or work.get("id")
        or ""
    )

    best_oa = work.get("best_oa_location") or {}
    oa_info = work.get("open_access") or {}
    pdf_link = (
        primary.get("pdf_url")
        or best_oa.get("pdf_url")
        or oa_info.get("oa_url")
        or "No PDF link"
    )

    cit_per_year = _compute_cit_per_year(citations, year, ref_year)
    return [0, author, title, citations, year, venue, abstract, source_url, pdf_link, cit_per_year]


def _search_openalex(
    session: requests.Session,
    parsed: ParsedQuery,
    target_results: int,
    sortby: str,
    start_year: Optional[int],
    end_year: Optional[int],
    lang: Optional[str],
    ref_year: int,
    timeout: float,
) -> List[List[Any]]:
    filters: List[str] = []

    if parsed.exact_title:
        clean_title = parsed.exact_title.replace('"', "").replace(",", " ").strip()
        filters.append(f'title.search:"{clean_title}"')

    if parsed.author_filter:
        clean_author = parsed.author_filter.replace(",", " ").strip()
        filters.append(f"raw_author_name.search:{clean_author}")

    unresolved_source: Optional[str] = None
    if parsed.source_filter:
        source_id = _resolve_openalex_source_id(session, parsed.source_filter, timeout)
        if source_id:
            filters.append(f"primary_location.source.id:{source_id}")
        else:
            unresolved_source = parsed.source_filter.lower()

    if start_year:
        filters.append(f"from_publication_date:{int(start_year)}-01-01")
    if end_year:
        filters.append(f"to_publication_date:{int(end_year)}-12-31")
    if lang:
        filters.append(f"language:{lang}")

    # Fetch extra rows when sorting by cit/year or applying local post-filters.
    needs_extra = sortby == "cit/year" or bool(unresolved_source or parsed.exact_title)
    per_page = min(200, max(target_results * 3 if needs_extra else target_results, 25))

    params: Dict[str, Any] = {
        "per-page": per_page,
        "sort": "cited_by_count:desc",
    }
    if parsed.search_text and not parsed.exact_title:
        params["search"] = parsed.search_text
    if filters:
        params["filter"] = ",".join(filters)

    data = _get_json_with_retries(session, OPENALEX_WORKS_URL, params, timeout=timeout)
    works = data.get("results") or []

    rows: List[List[Any]] = []
    for work in works:
        row = _extract_openalex_row(work, ref_year)
        if parsed.exact_title and parsed.exact_title.lower() not in str(row[2]).lower():
            continue
        if unresolved_source and unresolved_source not in str(row[5]).lower():
            continue
        if parsed.excluded_terms:
            haystack = f"{row[2]} {row[6]}".lower()
            if any(term in haystack for term in parsed.excluded_terms):
                continue
        rows.append(row)

    return rows


def _search_crossref(
    session: requests.Session,
    parsed: ParsedQuery,
    target_results: int,
    sortby: str,
    start_year: Optional[int],
    end_year: Optional[int],
    ref_year: int,
    timeout: float,
) -> List[List[Any]]:
    query_str = parsed.exact_title or parsed.search_text
    if not query_str and parsed.author_filter:
        query_str = parsed.author_filter

    fetch_rows = min(100, max(target_results * 2 if sortby == "cit/year" else target_results, 20))
    params: Dict[str, Any] = {
        "rows": fetch_rows,
        "sort": "is-referenced-by-count",
        "order": "desc",
    }
    if parsed.exact_title:
        params["query.title"] = parsed.exact_title
    elif query_str:
        params["query"] = query_str
    if parsed.author_filter:
        params["query.author"] = parsed.author_filter
    if parsed.source_filter:
        params["query.container-title"] = parsed.source_filter

    cr_filters: List[str] = []
    if start_year:
        cr_filters.append(f"from-pub-date:{int(start_year)}-01-01")
    if end_year:
        cr_filters.append(f"until-pub-date:{int(end_year)}-12-31")
    if cr_filters:
        params["filter"] = ",".join(cr_filters)

    data = _get_json_with_retries(session, CROSSREF_WORKS_URL, params, timeout=timeout)
    items = (data.get("message") or {}).get("items") or []

    rows: List[List[Any]] = []
    for item in items:
        titles = item.get("title") or []
        title = str(titles[0]).strip() if titles else "No title"

        if parsed.exact_title and parsed.exact_title.lower() not in title.lower():
            continue

        raw_authors = item.get("author") or []
        author_names: List[str] = []
        for a in raw_authors:
            if not isinstance(a, dict):
                continue
            full = " ".join(part for part in (a.get("given"), a.get("family")) if part).strip()
            name = full or (a.get("name") or "").strip()
            if name:
                author_names.append(name)
        if len(author_names) > 6:
            author = ", ".join(author_names[:6]) + " et al."
        elif author_names:
            author = ", ".join(author_names)
        else:
            author = "Unknown"

        citations = int(item.get("is-referenced-by-count") or 0)
        year = 0
        for date_key in ("published-print", "published-online", "published", "issued", "created"):
            parts = ((item.get(date_key) or {}).get("date-parts") or [[]])[0]
            if parts and isinstance(parts[0], int):
                year = parts[0]
                break

        container = item.get("container-title") or []
        venue = str(container[0]).strip() if container else "—"
        abstract = _clean_jats_text(item.get("abstract"))
        source_url = (item.get("URL") or "").strip()

        pdf_link = "No PDF link"
        for link in item.get("link") or []:
            if isinstance(link, dict) and "pdf" in str(link.get("content-type", "")).lower():
                if link.get("URL"):
                    pdf_link = str(link["URL"])
                    break

        if parsed.excluded_terms:
            haystack = f"{title} {abstract}".lower()
            if any(term in haystack for term in parsed.excluded_terms):
                continue

        cit_per_year = _compute_cit_per_year(citations, year, ref_year)
        rows.append([0, author, title, citations, year, venue, abstract, source_url, pdf_link, cit_per_year])

    return rows


def _search_semantic_scholar(
    session: requests.Session,
    parsed: ParsedQuery,
    target_results: int,
    start_year: Optional[int],
    end_year: Optional[int],
    ref_year: int,
    timeout: float,
) -> List[List[Any]]:
    query_parts = [p for p in (parsed.exact_title or parsed.search_text, parsed.author_filter) if p]
    query_str = " ".join(query_parts).strip()
    if not query_str:
        return []

    params: Dict[str, Any] = {
        "query": query_str,
        "limit": min(100, max(target_results, 20)),
        "fields": "title,year,citationCount,authors,url,abstract,venue,openAccessPdf",
    }
    if start_year or end_year:
        y_from = str(start_year) if start_year else ""
        y_to = str(end_year) if end_year else ""
        params["year"] = f"{y_from}-{y_to}"

    data = _get_json_with_retries(session, SEMANTIC_SCHOLAR_URL, params, timeout=timeout, max_retries=1)
    papers = data.get("data") or []

    rows: List[List[Any]] = []
    for paper in papers:
        title = (paper.get("title") or "").strip() or "No title"
        if parsed.exact_title and parsed.exact_title.lower() not in title.lower():
            continue

        authors_list = paper.get("authors") or []
        author_names = [(a.get("name") or "").strip() for a in authors_list if isinstance(a, dict)]
        author_names = [name for name in author_names if name]
        author = ", ".join(author_names[:6]) + (" et al." if len(author_names) > 6 else "") if author_names else "Unknown"

        citations = int(paper.get("citationCount") or 0)
        year_val = paper.get("year")
        year = int(year_val) if year_val else 0
        venue = (paper.get("venue") or "").strip() or "—"
        abstract = (paper.get("abstract") or "").strip() or "No abstract available"
        source_url = (paper.get("url") or "").strip()
        oa = paper.get("openAccessPdf")
        pdf_link = (oa.get("url") if isinstance(oa, dict) else None) or "No PDF link"

        if parsed.excluded_terms:
            haystack = f"{title} {abstract}".lower()
            if any(term in haystack for term in parsed.excluded_terms):
                continue

        cit_per_year = _compute_cit_per_year(citations, year, ref_year)
        rows.append([0, author, title, citations, year, venue, abstract, source_url, pdf_link, cit_per_year])

    return rows


def run_search(
    keyword: str,
    nresults: int = 100,
    sortby: str = "Citations",
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
    langfilter: Union[str, list] = "All",
    debug: bool = False,
    delay_seconds: float = 0,
    request_timeout: float = 15,
) -> Tuple[List[str], List[List[Any]]]:
    """
    Search academic works via OpenAlex, with Crossref and Semantic Scholar fallbacks.
    """
    del debug, delay_seconds  # Kept in signature for caller compatibility.

    parsed = _parse_query(keyword)
    if not any((parsed.search_text, parsed.exact_title, parsed.author_filter, parsed.source_filter)):
        return (HEADERS, [])

    now_year = datetime.datetime.now().year
    ref_year = end_year or now_year
    target_results = max(10, min(100, int(nresults)))
    lang = _normalize_lang(langfilter)

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": APP_USER_AGENT,
            "Accept": "application/json",
        }
    )

    errors: List[str] = []
    rows: Optional[List[List[Any]]] = None

    backends = (
        ("OpenAlex", lambda: _search_openalex(session, parsed, target_results, sortby, start_year, end_year, lang, ref_year, request_timeout)),
        ("Crossref", lambda: _search_crossref(session, parsed, target_results, sortby, start_year, end_year, ref_year, request_timeout)),
        ("Semantic Scholar", lambda: _search_semantic_scholar(session, parsed, target_results, start_year, end_year, ref_year, request_timeout)),
    )

    for name, fn in backends:
        try:
            rows = fn()
            break
        except Exception as exc:
            errors.append(f"{name}: {exc}")

    if rows is None:
        raise RuntimeError("All academic search providers failed.\n" + "\n".join(errors))

    sort_idx = 9 if sortby == "cit/year" else 3
    try:
        rows.sort(key=lambda r: r[sort_idx], reverse=True)
    except Exception:
        rows.sort(key=lambda r: r[3], reverse=True)

    rows = rows[:target_results]
    for i, row in enumerate(rows, 1):
        row[0] = i

    return (HEADERS, rows)


# Backwards-compatible alias for callers importing the previous symbol name.
run_search_semantic_scholar = run_search
