"""Async Internet Archive & Wayback Machine API client, HTML extractor, and diff engine.

Uses official public APIs only:
- Wayback Machine CDX Server API: https://web.archive.org/cdx/search/cdx
- Wayback Machine Raw Capture Endpoint: https://web.archive.org/web/{ts}id_/{url}
- Internet Archive Advanced Search API: https://archive.org/advancedsearch.php

Uses `httpx`, `beautifulsoup4`, and `pydantic` when installed (production Apify
Docker container) with zero-dependency Python stdlib fallbacks so local testing
and CLI usage work seamlessly even outside a virtualenv.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable, Sequence

try:  # Optional in minimal local environments; installed via requirements.txt in Docker
    import httpx
except ImportError:  # pragma: no cover - covered by local fallback tests
    httpx = None  # type: ignore[assignment]

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None  # type: ignore[assignment]

try:
    from pydantic import BaseModel, ConfigDict, Field, ValidationError
except ImportError:  # pragma: no cover
    BaseModel = None  # type: ignore[assignment]
    ConfigDict = None  # type: ignore[assignment]
    Field = None  # type: ignore[assignment]
    ValidationError = Exception  # type: ignore[assignment]

logger = logging.getLogger(__name__)

WAYBACK_CDX_URL = "https://web.archive.org/cdx/search/cdx"
WAYBACK_WEB_BASE = "https://web.archive.org/web"
ARCHIVE_SEARCH_URL = "https://archive.org/advancedsearch.php"
ARCHIVE_BASE_URL = "https://archive.org"

DEFAULT_USER_AGENT = (
    "InternetArchiveMCPActor/1.0 (+https://apify.com; respectful-research-bot)"
)

VALID_MODES = (
    "wayback_snapshots",
    "wayback_diff_extract",
    "archive_catalog_search",
)
VALID_COLLAPSE = (
    "digest",
    "timestamp:8",
    "timestamp:6",
    "urlkey",
    "none",
)
VALID_MATCH_TYPES = (
    "exact",
    "prefix",
    "host",
    "domain",
)
VALID_MEDIATYPES = (
    "all",
    "texts",
    "data",
    "software",
    "audio",
    "movies",
    "image",
    "web",
)
VALID_SORTS = (
    "downloads desc",
    "publicdate desc",
    "date desc",
    "date asc",
    "avg_rating desc",
    "titleSorter asc",
)
PPE_EVENTS = (
    "actor-start",
    "snapshot-item",
    "diff-analysis",
    "catalog-item",
)

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
ARCHIVE_CATALOG_FIELDS = (
    "identifier",
    "title",
    "description",
    "creator",
    "date",
    "year",
    "mediatype",
    "downloads",
    "language",
    "subject",
    "collection",
    "item_size",
    "avg_rating",
    "num_reviews",
)

_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe"}
_WAYBACK_TOOLBAR_IDS = {"wm-ipp-base", "wm-ipp", "donato"}
_BLOCK_TAGS = {
    "address",
    "article",
    "aside",
    "blockquote",
    "br",
    "dd",
    "div",
    "dl",
    "dt",
    "figcaption",
    "figure",
    "footer",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "td",
    "th",
    "tr",
    "ul",
}
_VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}

_FIELD_ALIASES = {
    "from_date": "fromDate",
    "to_date": "toDate",
    "status_filter": "statusFilter",
    "match_type": "matchType",
    "from_timestamp": "fromTimestamp",
    "to_timestamp": "toTimestamp",
    "max_diff_lines": "maxDiffLines",
    "include_text_preview": "includeTextPreview",
    "year_from": "yearFrom",
    "year_to": "yearTo",
    "timeout_seconds": "timeoutSeconds",
    "max_retries": "maxRetries",
    "charge_events": "chargeEvents",
}


class ArchiveClientError(RuntimeError):
    """Raised when an Archive.org / Wayback Machine request fails permanently."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class HttpResponse:
    """Normalized HTTP response returned by httpx, urllib fallback, or test mocks."""

    status_code: int
    text: str
    headers: dict[str, str] = field(default_factory=dict)
    url: str = ""

    def json(self) -> Any:
        return json.loads(self.text)


RequestFn = Callable[
    [str, str, Sequence[tuple[str, str]]],
    Awaitable[HttpResponse],
]
SleepFn = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class ActorInput:
    """Validated, normalized configuration for all three Actor modes."""

    mode: str = "wayback_snapshots"
    url: str = ""
    from_date: str = ""
    to_date: str = ""
    status_filter: str = "200"
    collapse: str = "digest"
    match_type: str = "exact"
    limit: int = 25
    from_timestamp: str = ""
    to_timestamp: str = ""
    max_diff_lines: int = 120
    include_text_preview: bool = True
    query: str = ""
    mediatype: str = "all"
    year_from: int | None = None
    year_to: int | None = None
    language: str = ""
    sort: str = "downloads desc"
    timeout_seconds: int = 30
    max_retries: int = 3
    charge_events: bool = True


if BaseModel is not None:  # pragma: no cover - active inside Docker / pydantic envs

    class _PydanticActorInput(BaseModel):
        model_config = ConfigDict(populate_by_name=True, extra="ignore")

        mode: str | None = "wayback_snapshots"
        url: str | None = ""
        fromDate: str | None = ""
        toDate: str | None = ""
        statusFilter: str | None = "200"
        collapse: str | None = "digest"
        matchType: str | None = "exact"
        limit: int | None = 25
        fromTimestamp: str | None = ""
        toTimestamp: str | None = ""
        maxDiffLines: int | None = 120
        includeTextPreview: bool | None = True
        query: str | None = ""
        mediatype: str | None = "all"
        yearFrom: int | None = None
        yearTo: int | None = None
        language: str | None = ""
        sort: str | None = "downloads desc"
        timeoutSeconds: int | None = 30
        maxRetries: int | None = 3
        chargeEvents: bool | None = True


def normalize_wayback_timestamp(value: str, field_name: str = "timestamp") -> str:
    """Normalize a Wayback date/timestamp into digits (4-14 chars).

    Accepts compact Wayback formats (YYYY, YYYYMM, YYYYMMDD, YYYYMMDDhhmmss)
    as well as ISO-like strings such as `2024-01-15` or `2024-01-15T12:30:00Z`.
    """
    cleaned = value.strip()
    if not cleaned:
        return ""
    digits = re.sub(r"[-:\sTZtz/]", "", cleaned)
    if not digits.isdigit() or not (4 <= len(digits) <= 14):
        raise ValueError(
            f"Invalid {field_name} '{value}': expected 4 to 14 digits "
            "(e.g., YYYY, YYYYMMDD, YYYYMMDDhhmmss, or YYYY-MM-DD)."
        )
    return digits


def wayback_timestamp_to_iso(timestamp: str) -> str:
    """Convert a Wayback timestamp (e.g., 20240315142210) into an ISO-8601 UTC string."""
    digits = re.sub(r"\D", "", timestamp or "")
    if len(digits) >= 14:
        return (
            f"{digits[0:4]}-{digits[4:6]}-{digits[6:8]}"
            f"T{digits[8:10]}:{digits[10:12]}:{digits[12:14]}Z"
        )
    if len(digits) >= 8:
        return f"{digits[0:4]}-{digits[4:6]}-{digits[6:8]}T00:00:00Z"
    if len(digits) >= 6:
        return f"{digits[0:4]}-{digits[4:6]}-01T00:00:00Z"
    if len(digits) >= 4:
        return f"{digits[0:4]}-01-01T00:00:00Z"
    return ""


def normalize_target_url(value: str) -> str:
    """Normalize a user-supplied URL or bare domain for Wayback Machine queries."""
    cleaned = value.strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Invalid url '{value}': expected an http(s) URL or domain name."
        )
    return cleaned


def build_wayback_url(timestamp: str, original_url: str, raw: bool = False) -> str:
    """Construct an official Wayback Machine viewer or raw (`id_`) capture URL."""
    modifier = "id_" if raw else ""
    return f"{WAYBACK_WEB_BASE}/{timestamp}{modifier}/{original_url}"


def _coerce_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    return bool(value)


def _coerce_int(
    value: Any,
    field_name: str,
    minimum: int,
    maximum: int,
    default: int | None = None,
) -> int | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"Field '{field_name}' must be an integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Field '{field_name}' must be an integer.") from exc
    if parsed < minimum or parsed > maximum:
        raise ValueError(
            f"Field '{field_name}' must be between {minimum} and {maximum} (got {parsed})."
        )
    return parsed


def parse_actor_input(raw: dict[str, Any] | None) -> ActorInput:
    """Validate and normalize raw Apify / MCP / CLI input into an `ActorInput`."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("Actor input must be a JSON object.")

    canonical: dict[str, Any] = {}
    for key, value in raw.items():
        mapped = _FIELD_ALIASES.get(key, key)
        if mapped not in canonical or canonical[mapped] in (None, ""):
            canonical[mapped] = value

    # Normalize empty strings for optional integer fields before Pydantic validation
    for int_field in ("limit", "maxDiffLines", "yearFrom", "yearTo", "timeoutSeconds", "maxRetries"):
        if canonical.get(int_field) == "":
            canonical[int_field] = None

    if BaseModel is not None:  # pragma: no cover - pydantic path in Docker
        try:
            model = _PydanticActorInput.model_validate(canonical)
            canonical = model.model_dump()
        except ValidationError as exc:
            raise ValueError(f"Invalid actor input: {exc}") from exc

    mode = str(canonical.get("mode", "wayback_snapshots") or "wayback_snapshots").strip()
    if mode not in VALID_MODES:
        raise ValueError(
            f"Invalid mode '{mode}'. Expected one of: {', '.join(VALID_MODES)}."
        )

    url_raw = str(canonical.get("url", "") or "").strip()
    url = normalize_target_url(url_raw) if url_raw else ""

    from_date = normalize_wayback_timestamp(
        str(canonical.get("fromDate", "") or ""), "fromDate"
    )
    to_date = normalize_wayback_timestamp(
        str(canonical.get("toDate", "") or ""), "toDate"
    )
    if from_date and to_date:
        min_len = min(len(from_date), len(to_date))
        if from_date[:min_len] > to_date[:min_len]:
            raise ValueError(
                f"fromDate ({from_date}) cannot be later than toDate ({to_date})."
            )

    from_timestamp = normalize_wayback_timestamp(
        str(canonical.get("fromTimestamp", "") or ""), "fromTimestamp"
    )
    to_timestamp = normalize_wayback_timestamp(
        str(canonical.get("toTimestamp", "") or ""), "toTimestamp"
    )

    status_filter = str(
        "200" if canonical.get("statusFilter") is None else canonical.get("statusFilter")
    ).strip()
    if status_filter and not re.fullmatch(r"\d{3}", status_filter):
        raise ValueError(
            f"Invalid statusFilter '{status_filter}': expected a 3-digit HTTP status code (e.g., '200') or empty."
        )

    collapse = str(canonical.get("collapse", "digest") or "none").strip()
    if collapse not in VALID_COLLAPSE:
        raise ValueError(
            f"Invalid collapse '{collapse}'. Expected one of: {', '.join(VALID_COLLAPSE)}."
        )

    match_type = str(canonical.get("matchType", "exact") or "exact").strip()
    if match_type not in VALID_MATCH_TYPES:
        raise ValueError(
            f"Invalid matchType '{match_type}'. Expected one of: {', '.join(VALID_MATCH_TYPES)}."
        )

    limit = _coerce_int(canonical.get("limit"), "limit", 1, 500, default=25)
    max_diff_lines = _coerce_int(
        canonical.get("maxDiffLines"), "maxDiffLines", 10, 1000, default=120
    )
    timeout_seconds = _coerce_int(
        canonical.get("timeoutSeconds"), "timeoutSeconds", 5, 120, default=30
    )
    max_retries = _coerce_int(
        canonical.get("maxRetries"), "maxRetries", 0, 6, default=3
    )

    include_text_preview = _coerce_bool(canonical.get("includeTextPreview"), True)
    charge_events = _coerce_bool(canonical.get("chargeEvents"), True)

    query = str(canonical.get("query", "") or "").strip()
    mediatype = str(canonical.get("mediatype", "all") or "all").strip().lower()
    if mediatype not in VALID_MEDIATYPES:
        raise ValueError(
            f"Invalid mediatype '{mediatype}'. Expected one of: {', '.join(VALID_MEDIATYPES)}."
        )

    year_from = _coerce_int(canonical.get("yearFrom"), "yearFrom", 1500, 2100, default=None)
    year_to = _coerce_int(canonical.get("yearTo"), "yearTo", 1500, 2100, default=None)
    if year_from is not None and year_to is not None and year_from > year_to:
        raise ValueError(
            f"yearFrom ({year_from}) cannot be greater than yearTo ({year_to})."
        )

    language = str(canonical.get("language", "") or "").strip()
    sort = str(canonical.get("sort", "downloads desc") or "downloads desc").strip()
    if sort not in VALID_SORTS:
        raise ValueError(
            f"Invalid sort '{sort}'. Expected one of: {', '.join(VALID_SORTS)}."
        )

    if mode in ("wayback_snapshots", "wayback_diff_extract") and not url:
        raise ValueError(f"Field 'url' is required when mode is '{mode}'.")
    if mode == "archive_catalog_search" and not query:
        raise ValueError("Field 'query' is required when mode is 'archive_catalog_search'.")

    assert limit is not None
    assert max_diff_lines is not None
    assert timeout_seconds is not None
    assert max_retries is not None

    return ActorInput(
        mode=mode,
        url=url,
        from_date=from_date,
        to_date=to_date,
        status_filter=status_filter,
        collapse=collapse,
        match_type=match_type,
        limit=limit,
        from_timestamp=from_timestamp,
        to_timestamp=to_timestamp,
        max_diff_lines=max_diff_lines,
        include_text_preview=include_text_preview,
        query=query,
        mediatype=mediatype,
        year_from=year_from,
        year_to=year_to,
        language=language,
        sort=sort,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
        charge_events=charge_events,
    )


@dataclass(frozen=True)
class ExtractedPage:
    """Structured readable content extracted from an archived HTML document."""

    title: str
    meta_description: str
    canonical_url: str
    headings: list[dict[str, str]]
    lines: list[str]
    text: str
    word_count: int


def _normalize_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _clean_lines(raw_text: str) -> list[str]:
    lines: list[str] = []
    for raw_line in raw_text.splitlines():
        normalized = _normalize_whitespace(raw_line)
        if normalized:
            lines.append(normalized)
    return lines


class _FallbackHTMLTextParser(HTMLParser):
    """Stdlib HTML parser fallback mirroring the BeautifulSoup extractor."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.meta_description: str = ""
        self.canonical_url: str = ""
        self.headings: list[dict[str, str]] = []
        self._text_chunks: list[str] = []
        self._skip_stack: list[str] = []
        self._in_title: bool = False
        self._current_heading_level: str | None = None
        self._current_heading_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag_l == "meta":
            name = attr_map.get("name", "").lower()
            prop = attr_map.get("property", "").lower()
            content = _normalize_whitespace(attr_map.get("content", ""))
            if content and not self.meta_description and (
                name == "description" or prop == "og:description"
            ):
                self.meta_description = content
            return

        if tag_l == "link":
            rel = attr_map.get("rel", "").lower().split()
            href = attr_map.get("href", "").strip()
            if "canonical" in rel and href and not self.canonical_url:
                self.canonical_url = href
            return

        if self._skip_stack:
            if tag_l not in _VOID_TAGS:
                self._skip_stack.append(tag_l)
            return

        elem_id = attr_map.get("id", "").strip().lower()
        if tag_l in _SKIP_TAGS or elem_id in _WAYBACK_TOOLBAR_IDS:
            if tag_l not in _VOID_TAGS:
                self._skip_stack.append(tag_l)
            return

        if tag_l == "title":
            self._in_title = True
            return

        if tag_l in ("h1", "h2", "h3"):
            self._current_heading_level = tag_l
            self._current_heading_parts = []

        if tag_l in _BLOCK_TAGS:
            self._text_chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._skip_stack:
            if tag_l == self._skip_stack[-1]:
                self._skip_stack.pop()
            elif tag_l in self._skip_stack:
                while self._skip_stack and self._skip_stack[-1] != tag_l:
                    self._skip_stack.pop()
                if self._skip_stack:
                    self._skip_stack.pop()
            return

        if tag_l == "title":
            self._in_title = False
            return

        if self._current_heading_level and tag_l == self._current_heading_level:
            heading_text = _normalize_whitespace("".join(self._current_heading_parts))
            if heading_text:
                self.headings.append(
                    {"level": self._current_heading_level, "text": heading_text}
                )
            self._current_heading_level = None
            self._current_heading_parts = []

        if tag_l in _BLOCK_TAGS:
            self._text_chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._current_heading_level:
            self._current_heading_parts.append(data)
        self._text_chunks.append(data)


def extract_page_content(html: str) -> ExtractedPage:
    """Extract clean readable text, title, metadata, and H1-H3 headings from HTML."""
    if not html or not html.strip():
        return ExtractedPage(
            title="",
            meta_description="",
            canonical_url="",
            headings=[],
            lines=[],
            text="",
            word_count=0,
        )

    if BeautifulSoup is not None:  # pragma: no cover - active in Docker / bs4 envs
        soup = BeautifulSoup(html, "html.parser")
        title = _normalize_whitespace(soup.title.get_text(" ", strip=True)) if soup.title else ""

        meta_description = ""
        meta_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
        if not meta_tag:
            meta_tag = soup.find(
                "meta", attrs={"property": re.compile(r"^og:description$", re.I)}
            )
        if meta_tag and meta_tag.get("content"):
            meta_description = _normalize_whitespace(str(meta_tag["content"]))

        canonical_url = ""
        canonical_tag = soup.find("link", attrs={"rel": re.compile(r"canonical", re.I)})
        if canonical_tag and canonical_tag.get("href"):
            canonical_url = str(canonical_tag["href"]).strip()

        for unwanted in soup.find_all(list(_SKIP_TAGS)):
            unwanted.decompose()
        for wb_id in _WAYBACK_TOOLBAR_IDS:
            wb_el = soup.find(id=wb_id)
            if wb_el is not None:
                wb_el.decompose()
        if soup.title is not None:
            soup.title.decompose()

        headings: list[dict[str, str]] = []
        for h_tag in soup.find_all(["h1", "h2", "h3"]):
            h_text = _normalize_whitespace(h_tag.get_text(" ", strip=True))
            if h_text:
                headings.append({"level": h_tag.name.lower(), "text": h_text})

        raw_text = soup.get_text(separator="\n")
        lines = _clean_lines(raw_text)
    else:
        parser = _FallbackHTMLTextParser()
        parser.feed(html)
        parser.close()
        title = _normalize_whitespace("".join(parser.title_parts))
        meta_description = parser.meta_description
        canonical_url = parser.canonical_url
        headings = parser.headings
        lines = _clean_lines("".join(parser._text_chunks))

    # Deduplicate consecutive identical headings and cap at 50 for compact LLM output
    deduped_headings: list[dict[str, str]] = []
    for item in headings:
        if not deduped_headings or deduped_headings[-1] != item:
            deduped_headings.append(item)
        if len(deduped_headings) >= 50:
            break

    text = "\n".join(lines)
    word_count = len(re.findall(r"\S+", text))

    return ExtractedPage(
        title=title,
        meta_description=meta_description,
        canonical_url=canonical_url,
        headings=deduped_headings,
        lines=lines,
        text=text,
        word_count=word_count,
    )


def compute_page_diff(
    before: ExtractedPage,
    after: ExtractedPage,
    max_diff_lines: int = 120,
) -> dict[str, Any]:
    """Compute a structured, LLM-friendly change analysis between two extracted pages."""
    matcher = difflib.SequenceMatcher(a=before.lines, b=after.lines, autojunk=False)

    all_added: list[str] = []
    all_removed: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "insert":
            all_added.extend(after.lines[j1:j2])
        elif tag == "delete":
            all_removed.extend(before.lines[i1:i2])
        elif tag == "replace":
            all_removed.extend(before.lines[i1:i2])
            all_added.extend(after.lines[j1:j2])

    if not before.lines and not after.lines:
        similarity_ratio = 1.0
    else:
        similarity_ratio = round(matcher.ratio(), 4)
    diff_ratio = round(max(0.0, min(1.0, 1.0 - similarity_ratio)), 4)

    word_delta = after.word_count - before.word_count
    if before.word_count == 0:
        word_delta_pct: float | None = 0.0 if after.word_count == 0 else None
    else:
        word_delta_pct = round((word_delta / before.word_count) * 100.0, 2)

    before_heading_keys = [f"{h['level'].upper()}: {h['text']}" for h in before.headings]
    after_heading_keys = [f"{h['level'].upper()}: {h['text']}" for h in after.headings]
    before_heading_set = set(before_heading_keys)
    after_heading_set = set(after_heading_keys)

    headings_added = [h for h in after_heading_keys if h not in before_heading_set]
    headings_removed = [h for h in before_heading_keys if h not in after_heading_set]

    title_changed = before.title != after.title
    meta_changed = before.meta_description != after.meta_description
    changed = bool(all_added or all_removed or title_changed or meta_changed)

    added_lines = all_added[:max_diff_lines]
    removed_lines = all_removed[:max_diff_lines]
    diff_truncated = len(all_added) > max_diff_lines or len(all_removed) > max_diff_lines

    if not changed:
        summary = "No substantive text or metadata changes detected between the two snapshots."
    else:
        pct_text = f"{diff_ratio * 100:.1f}%"
        delta_sign = "+" if word_delta >= 0 else ""
        if diff_ratio >= 0.4:
            magnitude = "Major"
        elif diff_ratio >= 0.1:
            magnitude = "Moderate"
        else:
            magnitude = "Minor"
        summary = (
            f"{magnitude} changes detected (diff ratio {pct_text}): "
            f"+{len(all_added)} / -{len(all_removed)} lines, "
            f"word count {before.word_count} -> {after.word_count} "
            f"({delta_sign}{word_delta} words)."
        )

    return {
        "changed": changed,
        "similarityRatio": similarity_ratio,
        "diffRatio": diff_ratio,
        "wordCountBefore": before.word_count,
        "wordCountAfter": after.word_count,
        "wordDelta": word_delta,
        "wordDeltaPct": word_delta_pct,
        "lineCountBefore": len(before.lines),
        "lineCountAfter": len(after.lines),
        "addedLineCount": len(all_added),
        "removedLineCount": len(all_removed),
        "addedLines": added_lines,
        "removedLines": removed_lines,
        "diffTruncated": diff_truncated,
        "titleChanged": title_changed,
        "titleBefore": before.title,
        "titleAfter": after.title,
        "metaDescriptionBefore": before.meta_description,
        "metaDescriptionAfter": after.meta_description,
        "headingsAdded": headings_added,
        "headingsRemoved": headings_removed,
        "summary": summary,
    }


def _first_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        for item in value:
            text = str(item).strip()
            if text:
                return text
        return ""
    return str(value).strip()


def _to_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).strip()
    return [text] if text else []


def _safe_int(value: Any) -> int | None:
    if value is None or value == "" or value == "-":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any) -> float | None:
    if value is None or value == "" or value == "-":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_retry_after(headers: dict[str, str]) -> float | None:
    for key, value in headers.items():
        if key.lower() == "retry-after":
            try:
                seconds = float(value.strip())
                return max(0.1, min(seconds, 30.0))
            except ValueError:
                return None
    return None


class InternetArchiveClient:
    """Polite async client for Wayback Machine CDX, raw captures, and Archive.org Search."""

    def __init__(
        self,
        timeout_seconds: int = 30,
        max_retries: int = 3,
        base_backoff_seconds: float = 1.0,
        user_agent: str = DEFAULT_USER_AGENT,
        request_fn: RequestFn | None = None,
        sleep_fn: SleepFn | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.base_backoff_seconds = base_backoff_seconds
        self.user_agent = user_agent
        self._request_fn = request_fn
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._httpx_client: Any = None

    async def __aenter__(self) -> InternetArchiveClient:
        if self._request_fn is None and httpx is not None:
            self._httpx_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds),
                headers={"User-Agent": self.user_agent, "Accept": "application/json, text/html;q=0.9, */*;q=0.5"},
                follow_redirects=True,
            )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._httpx_client is not None:
            await self._httpx_client.aclose()
            self._httpx_client = None

    async def _raw_request(
        self,
        method: str,
        url: str,
        params: Sequence[tuple[str, str]] = (),
    ) -> HttpResponse:
        if self._request_fn is not None:
            return await self._request_fn(method, url, params)

        if self._httpx_client is not None:
            resp = await self._httpx_client.request(method, url, params=list(params))
            return HttpResponse(
                status_code=resp.status_code,
                text=resp.text,
                headers=dict(resp.headers),
                url=str(resp.url),
            )

        # Stdlib fallback when httpx is not installed locally
        return await asyncio.to_thread(self._urllib_request, method, url, params)

    def _urllib_request(
        self,
        method: str,
        url: str,
        params: Sequence[tuple[str, str]],
    ) -> HttpResponse:
        full_url = url
        if params:
            query_str = urllib.parse.urlencode(list(params), doseq=True)
            sep = "&" if "?" in url else "?"
            full_url = f"{url}{sep}{query_str}"

        req = urllib.request.Request(
            full_url,
            method=method,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "application/json, text/html;q=0.9, */*;q=0.5",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                raw_bytes = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
                text = raw_bytes.decode(charset, errors="replace")
                return HttpResponse(
                    status_code=resp.getcode() or 200,
                    text=text,
                    headers=dict(resp.headers.items()),
                    url=resp.geturl(),
                )
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", errors="replace") if err.fp else ""
            return HttpResponse(
                status_code=err.code,
                text=body,
                headers=dict(err.headers.items()) if err.headers else {},
                url=full_url,
            )

    async def _get_with_retries(
        self,
        url: str,
        params: Sequence[tuple[str, str]] = (),
    ) -> HttpResponse:
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = await self._raw_request("GET", url, params)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < self.max_retries:
                    delay = self.base_backoff_seconds * (2**attempt)
                    logger.warning(
                        "Transient request error on %s (attempt %d/%d): %s; retrying in %.1fs",
                        url,
                        attempt + 1,
                        self.max_retries + 1,
                        exc,
                        delay,
                    )
                    await self._sleep_fn(delay)
                    continue
                raise ArchiveClientError(
                    f"Request to {url} failed after {self.max_retries + 1} attempts: {exc}"
                ) from exc

            if response.status_code in RETRYABLE_STATUS_CODES:
                if attempt < self.max_retries:
                    retry_after = _parse_retry_after(response.headers)
                    delay = (
                        retry_after
                        if retry_after is not None
                        else self.base_backoff_seconds * (2**attempt)
                    )
                    logger.warning(
                        "HTTP %d from %s (attempt %d/%d); retrying in %.1fs",
                        response.status_code,
                        url,
                        attempt + 1,
                        self.max_retries + 1,
                        delay,
                    )
                    await self._sleep_fn(delay)
                    continue
                raise ArchiveClientError(
                    f"HTTP {response.status_code} from {url} after {self.max_retries + 1} attempts.",
                    status_code=response.status_code,
                )

            if response.status_code >= 400:
                raise ArchiveClientError(
                    f"HTTP {response.status_code} from {url}: {response.text[:240]}",
                    status_code=response.status_code,
                )

            return response

        raise ArchiveClientError(
            f"Unexpected retry exhaustion for {url}: {last_error}"
        )

    async def get_wayback_snapshots(self, cfg: ActorInput) -> list[dict[str, Any]]:
        """Mode 1: Query Wayback Machine CDX API and return structured snapshot records."""
        params: list[tuple[str, str]] = [
            ("url", cfg.url),
            ("output", "json"),
            ("fl", "urlkey,timestamp,original,mimetype,statuscode,digest,length"),
            ("limit", str(cfg.limit)),
        ]
        if cfg.from_date:
            params.append(("from", cfg.from_date))
        if cfg.to_date:
            params.append(("to", cfg.to_date))
        if cfg.status_filter:
            params.append(("filter", f"statuscode:{cfg.status_filter}"))
        if cfg.collapse and cfg.collapse != "none":
            params.append(("collapse", cfg.collapse))
        if cfg.match_type and cfg.match_type != "exact":
            params.append(("matchType", cfg.match_type))

        response = await self._get_with_retries(WAYBACK_CDX_URL, params=params)
        if not response.text.strip():
            return []

        try:
            rows = response.json()
        except json.JSONDecodeError as exc:
            raise ArchiveClientError(
                f"Invalid JSON returned by Wayback CDX API: {exc}"
            ) from exc

        if not isinstance(rows, list) or len(rows) <= 1:
            return []

        headers = [str(h) for h in rows[0]]
        results: list[dict[str, Any]] = []
        for raw_row in rows[1:]:
            if not isinstance(raw_row, list):
                continue
            record = dict(zip(headers, raw_row))
            timestamp = str(record.get("timestamp", "")).strip()
            original_url = str(record.get("original", cfg.url)).strip() or cfg.url
            mime_type = str(record.get("mimetype", "")).strip()
            status_code = _safe_int(record.get("statuscode"))
            digest = str(record.get("digest", "")).strip()
            length_bytes = _safe_int(record.get("length"))
            iso_date = wayback_timestamp_to_iso(timestamp)
            archive_url = build_wayback_url(timestamp, original_url, raw=False)
            raw_archive_url = build_wayback_url(timestamp, original_url, raw=True)

            summary = (
                f"Captured {iso_date or timestamp} | HTTP {status_code or 'n/a'} | "
                f"{mime_type or 'unknown'} | {length_bytes if length_bytes is not None else 'n/a'} bytes"
            )

            results.append(
                {
                    "mode": "wayback_snapshots",
                    "recordType": "snapshot",
                    "title": f"Snapshot {iso_date or timestamp}",
                    "url": original_url,
                    "originalUrl": original_url,
                    "urlKey": str(record.get("urlkey", "")).strip(),
                    "timestamp": timestamp,
                    "isoDate": iso_date,
                    "statusCode": status_code,
                    "mimeType": mime_type,
                    "digest": digest,
                    "lengthBytes": length_bytes,
                    "archiveUrl": archive_url,
                    "rawArchiveUrl": raw_archive_url,
                    "summary": summary,
                }
            )

        return results

    async def diff_wayback_snapshots(self, cfg: ActorInput) -> dict[str, Any]:
        """Mode 2: Fetch two archived snapshots (`id_` raw mode) and compute structured diff."""
        from_ts = cfg.from_timestamp
        to_ts = cfg.to_timestamp
        from_url = cfg.url
        to_url = cfg.url
        discovered_count: int | None = None

        if not from_ts or not to_ts:
            lookup_cfg = ActorInput(
                mode="wayback_snapshots",
                url=cfg.url,
                from_date=cfg.from_date,
                to_date=cfg.to_date,
                status_filter=cfg.status_filter,
                collapse=cfg.collapse,
                match_type="exact",
                limit=max(cfg.limit, 50),
                timeout_seconds=cfg.timeout_seconds,
                max_retries=cfg.max_retries,
            )
            snapshots = await self.get_wayback_snapshots(lookup_cfg)
            discovered_count = len(snapshots)
            snapshots_sorted = sorted(snapshots, key=lambda item: item["timestamp"])

            if not snapshots_sorted:
                return {
                    "mode": "wayback_diff_extract",
                    "recordType": "diff_report",
                    "status": "insufficient_snapshots",
                    "title": f"Diff unavailable: {cfg.url}",
                    "url": cfg.url,
                    "timestamp": "",
                    "statusCode": None,
                    "archiveUrl": "",
                    "availableSnapshotCount": 0,
                    "changed": False,
                    "summary": (
                        f"No Wayback Machine snapshots found for {cfg.url} "
                        f"matching the requested date/status filters."
                    ),
                }

            if not from_ts:
                from_ts = snapshots_sorted[0]["timestamp"]
                from_url = snapshots_sorted[0]["originalUrl"]
            if not to_ts:
                to_ts = snapshots_sorted[-1]["timestamp"]
                to_url = snapshots_sorted[-1]["originalUrl"]

            if from_ts == to_ts:
                only = snapshots_sorted[0]
                return {
                    "mode": "wayback_diff_extract",
                    "recordType": "diff_report",
                    "status": "insufficient_snapshots",
                    "title": f"Single snapshot only: {cfg.url}",
                    "url": cfg.url,
                    "timestamp": only["timestamp"],
                    "statusCode": only["statusCode"],
                    "archiveUrl": only["archiveUrl"],
                    "availableSnapshotCount": len(snapshots_sorted),
                    "fromTimestamp": from_ts,
                    "fromIsoDate": wayback_timestamp_to_iso(from_ts),
                    "toTimestamp": to_ts,
                    "toIsoDate": wayback_timestamp_to_iso(to_ts),
                    "changed": False,
                    "summary": (
                        f"Only 1 unique snapshot ({only['isoDate']}) was found for {cfg.url}; "
                        "at least 2 distinct snapshots are required to compute a diff."
                    ),
                }

        from_raw_url = build_wayback_url(from_ts, from_url, raw=True)
        to_raw_url = build_wayback_url(to_ts, to_url, raw=True)
        from_viewer_url = build_wayback_url(from_ts, from_url, raw=False)
        to_viewer_url = build_wayback_url(to_ts, to_url, raw=False)

        # Fetch sequentially to stay polite to web.archive.org rate limits
        before_resp = await self._get_with_retries(from_raw_url)
        after_resp = await self._get_with_retries(to_raw_url)

        before_page = extract_page_content(before_resp.text)
        after_page = extract_page_content(after_resp.text)
        diff_metrics = compute_page_diff(
            before_page, after_page, max_diff_lines=cfg.max_diff_lines
        )

        from_iso = wayback_timestamp_to_iso(from_ts)
        to_iso = wayback_timestamp_to_iso(to_ts)

        result: dict[str, Any] = {
            "mode": "wayback_diff_extract",
            "recordType": "diff_report",
            "status": "completed",
            "title": after_page.title or before_page.title or cfg.url,
            "url": cfg.url,
            "timestamp": f"{from_ts} -> {to_ts}",
            "statusCode": after_resp.status_code,
            "archiveUrl": to_viewer_url,
            "fromTimestamp": from_ts,
            "fromIsoDate": from_iso,
            "fromArchiveUrl": from_viewer_url,
            "fromRawArchiveUrl": from_raw_url,
            "toTimestamp": to_ts,
            "toIsoDate": to_iso,
            "toArchiveUrl": to_viewer_url,
            "toRawArchiveUrl": to_raw_url,
            "canonicalUrlBefore": before_page.canonical_url,
            "canonicalUrlAfter": after_page.canonical_url,
            "headingsBefore": before_page.headings,
            "headingsAfter": after_page.headings,
            **diff_metrics,
        }
        if discovered_count is not None:
            result["availableSnapshotCount"] = discovered_count
        if cfg.include_text_preview:
            result["textPreviewBefore"] = before_page.text[:1500]
            result["textPreviewAfter"] = after_page.text[:1500]

        return result

    @staticmethod
    def build_catalog_lucene_query(cfg: ActorInput) -> str:
        """Assemble an Internet Archive Advanced Search Lucene query string."""
        clauses = [f"({cfg.query})"]
        if cfg.mediatype and cfg.mediatype != "all":
            clauses.append(f"mediatype:{cfg.mediatype}")
        if cfg.year_from is not None or cfg.year_to is not None:
            start = str(cfg.year_from) if cfg.year_from is not None else "0000"
            end = str(cfg.year_to) if cfg.year_to is not None else "9999"
            clauses.append(f"year:[{start} TO {end}]")
        if cfg.language:
            safe_lang = cfg.language.replace('"', "").strip()
            if safe_lang:
                clauses.append(f'language:("{safe_lang}")')
        return " AND ".join(clauses)

    async def search_archive_catalog(
        self, cfg: ActorInput
    ) -> tuple[list[dict[str, Any]], int]:
        """Mode 3: Query Internet Archive Advanced Search API and normalize items."""
        lucene_query = self.build_catalog_lucene_query(cfg)
        params: list[tuple[str, str]] = [
            ("q", lucene_query),
            ("output", "json"),
            ("rows", str(cfg.limit)),
            ("page", "1"),
            ("sort[]", cfg.sort),
        ]
        for field_name in ARCHIVE_CATALOG_FIELDS:
            params.append(("fl[]", field_name))

        response = await self._get_with_retries(ARCHIVE_SEARCH_URL, params=params)
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise ArchiveClientError(
                f"Invalid JSON returned by Archive.org Search API: {exc}"
            ) from exc

        body = payload.get("response", {}) if isinstance(payload, dict) else {}
        total_found = _safe_int(body.get("numFound")) or 0
        docs = body.get("docs", []) if isinstance(body, dict) else []

        items: list[dict[str, Any]] = []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            identifier = _first_str(doc.get("identifier"))
            if not identifier:
                continue
            title = _first_str(doc.get("title")) or identifier
            description = _first_str(doc.get("description"))
            creator = _first_str(doc.get("creator"))
            mediatype = _first_str(doc.get("mediatype"))
            date_str = _first_str(doc.get("date"))
            year = _safe_int(doc.get("year"))
            downloads = _safe_int(doc.get("downloads")) or 0
            languages = _to_str_list(doc.get("language"))
            subjects = _to_str_list(doc.get("subject"))
            collections = _to_str_list(doc.get("collection"))
            item_size = _safe_int(doc.get("item_size"))
            avg_rating = _safe_float(doc.get("avg_rating"))
            num_reviews = _safe_int(doc.get("num_reviews"))

            encoded_id = urllib.parse.quote(identifier, safe="")
            detail_url = f"{ARCHIVE_BASE_URL}/details/{encoded_id}"
            download_url = f"{ARCHIVE_BASE_URL}/download/{encoded_id}"
            metadata_url = f"{ARCHIVE_BASE_URL}/metadata/{encoded_id}"

            summary_parts = [f"{mediatype or 'item'}"]
            if year is not None:
                summary_parts.append(str(year))
            if creator:
                summary_parts.append(f"by {creator}")
            summary_parts.append(f"{downloads:,} downloads")

            items.append(
                {
                    "mode": "archive_catalog_search",
                    "recordType": "catalog_item",
                    "identifier": identifier,
                    "title": title,
                    "description": description[:600],
                    "creator": creator,
                    "mediatype": mediatype,
                    "date": date_str,
                    "year": year,
                    "downloads": downloads,
                    "language": ", ".join(languages),
                    "languages": languages,
                    "subjects": subjects[:15],
                    "collections": collections[:10],
                    "itemSizeBytes": item_size,
                    "avgRating": avg_rating,
                    "numReviews": num_reviews,
                    "url": detail_url,
                    "archiveUrl": detail_url,
                    "detailUrl": detail_url,
                    "downloadUrl": download_url,
                    "metadataUrl": metadata_url,
                    "timestamp": date_str or (str(year) if year else ""),
                    "statusCode": 200,
                    "summary": " | ".join(summary_parts),
                    "queryUsed": lucene_query,
                }
            )

        return items, total_found
