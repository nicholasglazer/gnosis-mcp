"""File ingestion: scan files, convert to markdown, chunk by headings, load into database.

Supported formats (zero third-party dependencies):
- .md  — Markdown (native, pass-through)
- .txt — Plain text (wrapped with H1 title)
- .ipynb — Jupyter notebooks (stdlib json, markdown + code cells)
- .toml — TOML config files (stdlib tomllib, sections per top-level key)
- .csv  — CSV data (stdlib csv, rendered as markdown table)
- .json — JSON documents (stdlib json, top-level keys as H2 sections)

Optional format extras:
- .rst — reStructuredText (requires pip install gnosis-mcp[rst])
- .pdf — PDF documents (requires pip install gnosis-mcp[pdf])
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import posixpath
import re
import tomllib
from collections.abc import Container
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "IngestResult",
    "content_hash",
    "parse_frontmatter",
    "extract_relates_to",
    "extract_typed_relations",
    "extract_content_links",
    "extract_title",
    "chunk_by_headings",
    "scan_files",
    "ingest_path",
    "diff_path",
    "prune_stale",
    "TYPED_RELATION_ALLOWLIST",
]

log = logging.getLogger("gnosis_mcp")

_BASE_EXTS = frozenset({".md", ".txt", ".ipynb", ".toml", ".csv", ".json"})


def _supported_exts() -> frozenset[str]:
    """Build supported extension set, adding optional formats if deps installed."""
    exts = set(_BASE_EXTS)
    try:
        import docutils  # noqa: F401

        exts.add(".rst")
    except ImportError:
        pass
    try:
        import pypdf  # noqa: F401

        exts.add(".pdf")
    except ImportError:
        pass
    return frozenset(exts)


_SUPPORTED_EXTS = _supported_exts()

# Frontmatter key: value parser (no yaml dependency)
_FM_KV_RE = re.compile(r"^(\w+)\s*:\s*(.+)$", re.MULTILINE)
_H1_RE = re.compile(r"^# (.+)$", re.MULTILINE)
_H2_RE = re.compile(r"^## (.+)$", re.MULTILINE)
_HEADING_RE = re.compile(r"^(#{2,4}) (.+)$", re.MULTILINE)
_FENCED_CODE_RE = re.compile(r"^(`{3,}|~{3,})", re.MULTILINE)
_TABLE_SEPARATOR_RE = re.compile(r"^\|(?:\s*:?-+:?\s*\|)+$")


@dataclass
class IngestResult:
    """Result of ingesting a single file."""

    path: str
    chunks: int
    action: str  # "ingested", "unchanged", "skipped", "error"
    detail: str = ""


def content_hash(text: str) -> str:
    """Short SHA-256 hash for change detection."""
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _file_digest(path: Path, text: str | None = None) -> str:
    """Change-detection digest for a file on disk — the single hashing rule.

    `ingest_path` stores this digest and `diff_path` recomputes it, so both must
    hash exactly the same view of the file or every file looks modified forever.
    That view is the decoded text (``errors="replace"``, universal newlines):
    PDFs used to be hashed as raw bytes by `ingest_path` only, which could never
    match the text digest `diff_path` computed for them.

    Pass ``text`` when the caller already read the file, to avoid a second read.
    """
    if text is None:
        text = path.read_text(encoding="utf-8", errors="replace")
    return content_hash(text)


def parse_frontmatter(markdown: str) -> tuple[dict[str, str], str]:
    """Parse YAML-like frontmatter without a yaml dependency.

    Supports simple ``key: value`` pairs (strings only).
    Returns (metadata_dict, body_without_frontmatter).
    """
    if not markdown.startswith("---"):
        return {}, markdown

    end = markdown.find("\n---", 3)
    if end == -1:
        return {}, markdown

    fm_block = markdown[4:end]
    body = markdown[end + 4 :].lstrip("\n")

    meta: dict[str, str] = {}
    for match in _FM_KV_RE.finditer(fm_block):
        key, val = match.group(1).strip(), match.group(2).strip().strip("\"'")
        meta[key] = val

    return meta, body


def extract_relates_to(markdown: str) -> list[str]:
    """Extract ``relates_to`` paths from frontmatter.

    Supports two formats:

    Comma-separated::

        relates_to: guides/setup.md, architecture/overview.md

    YAML list::

        relates_to:
          - guides/setup.md
          - architecture/overview.md

    Skips glob patterns (containing ``*`` or ``?``).
    Returns a list of clean path strings.
    """
    if not markdown.startswith("---"):
        return []

    end = markdown.find("\n---", 3)
    if end == -1:
        return []

    fm_block = markdown[4:end]
    lines = fm_block.split("\n")

    paths: list[str] = []
    in_list = False

    for line in lines:
        # Check for "relates_to: value" (inline comma-separated)
        match = re.match(r"^relates_to\s*:\s*(.+)$", line)
        if match:
            val = match.group(1).strip()
            if val:
                # Comma-separated values on the same line
                for v in val.split(","):
                    v = v.strip().strip("\"'- ")
                    if v:
                        paths.append(v)
                in_list = False
                continue

        # Check for "relates_to:" with no value (YAML list header)
        if re.match(r"^relates_to\s*:\s*$", line):
            in_list = True
            continue

        # Parse YAML list items
        if in_list:
            item_match = re.match(r"^\s+-\s+(.+)$", line)
            if item_match:
                v = item_match.group(1).strip().strip("\"'")
                if v:
                    paths.append(v)
            elif line.strip():
                # Non-empty, non-list line: end of list
                in_list = False

    # Filter out glob patterns
    return [p for p in paths if "*" not in p and "?" not in p]


# ---------------------------------------------------------------------------
# Typed relations (relations: frontmatter block)
# ---------------------------------------------------------------------------

#: Allowlist of valid relation types for the ``relations:`` frontmatter block.
#: Extend this list to support new semantic edge types — no other changes needed.
TYPED_RELATION_ALLOWLIST: frozenset[str] = frozenset(
    {
        "related",
        "prerequisite",
        "depends_on",
        "summarizes",
        "summarized_by",
        "extends",
        "extended_by",
        "replaces",
        "replaced_by",
        "audited_by",
        "audits",
        "implements",
        "implemented_by",
        "tests",
        "tested_by",
        "example_of",
        "references",
    }
)


def extract_typed_relations(markdown: str) -> list[tuple[str, str]]:
    """Extract typed relation entries from a ``relations:`` frontmatter block.

    Supports YAML sequence-of-mappings entries in two equivalent notations::

        relations:
          - { path: "guides/billing-architecture.md", type: "prerequisite" }
          - path: "audits/billing-audit-2026-03.md"
            type: "audited_by"

    Each entry must have both ``path`` and ``type`` keys.
    Entries with an unknown ``type`` are warned and skipped.
    Glob patterns in ``path`` are silently skipped.

    Returns:
        List of ``(path, relation_type)`` tuples.
    """
    if not markdown.startswith("---"):
        return []

    end = markdown.find("\n---", 3)
    if end == -1:
        return []

    fm_block = markdown[4:end]
    lines = fm_block.split("\n")

    results: list[tuple[str, str]] = []
    in_relations = False
    # Accumulator for the current multi-line mapping entry
    current_path: str | None = None
    current_type: str | None = None

    def _flush_entry() -> None:
        """Validate and commit the current accumulated entry."""
        nonlocal current_path, current_type
        if current_path is None and current_type is None:
            return
        if current_path and current_type:
            if "*" in current_path or "?" in current_path:
                pass  # skip glob paths silently
            elif current_type not in TYPED_RELATION_ALLOWLIST:
                log.warning(
                    "extract_typed_relations: unknown relation type %r (skipping). "
                    "Allowed types: %s",
                    current_type,
                    ", ".join(sorted(TYPED_RELATION_ALLOWLIST)),
                )
            else:
                results.append((current_path, current_type))
        elif current_path or current_type:
            log.warning(
                "extract_typed_relations: incomplete entry (path=%r, type=%r) — skipping",
                current_path,
                current_type,
            )
        current_path = None
        current_type = None

    for line in lines:
        # Detect "relations:" list header
        if re.match(r"^relations\s*:\s*$", line):
            in_relations = True
            continue

        # Any other top-level key ends the block
        if in_relations and re.match(r"^\S", line) and not re.match(r"^\s*-", line):
            _flush_entry()
            in_relations = False
            continue

        if not in_relations:
            continue

        stripped = line.strip()
        if not stripped:
            continue

        # New list item  ---------------------------------------------------
        # Inline-brace form: - { path: "...", type: "..." }
        brace_match = re.match(
            r"^-\s*\{([^}]+)\}",
            stripped,
        )
        if brace_match:
            _flush_entry()
            inner = brace_match.group(1)
            p_match = re.search(r"""path\s*:\s*["']?([^"',}]+)["']?""", inner)
            t_match = re.search(r"""type\s*:\s*["']?([^"',}]+)["']?""", inner)
            if p_match and t_match:
                path_val = p_match.group(1).strip().strip("\"'")
                type_val = t_match.group(1).strip().strip("\"'")
                current_path = path_val
                current_type = type_val
            _flush_entry()
            continue

        # New list item: bare "- " prefix starts a fresh entry
        new_item_match = re.match(r"^-\s+(.+)$", stripped)
        if new_item_match:
            _flush_entry()
            # Inline "- path: foo" or "- type: bar"
            kv = new_item_match.group(1)
            p_match = re.match(r"""path\s*:\s*["']?(.+?)["']?\s*$""", kv)
            t_match = re.match(r"""type\s*:\s*["']?(.+?)["']?\s*$""", kv)
            if p_match:
                current_path = p_match.group(1).strip().strip("\"'")
            elif t_match:
                current_type = t_match.group(1).strip().strip("\"'")
            continue

        # Continuation key inside current entry (indented, no leading "-")
        p_cont = re.match(r"""path\s*:\s*["']?(.+?)["']?\s*$""", stripped)
        t_cont = re.match(r"""type\s*:\s*["']?(.+?)["']?\s*$""", stripped)
        if p_cont:
            current_path = p_cont.group(1).strip().strip("\"'")
        elif t_cont:
            current_type = t_cont.group(1).strip().strip("\"'")

    # Flush the last accumulated entry
    _flush_entry()

    return results


# `[^()\n]*` stops at the next parenthesis, which keeps the scan linear: a pattern that
# also matches the link text backtracks for seconds on a few kB of repeated "[x](".
_MD_LINK_TARGET_RE = re.compile(r"\]\(([^()\n]*)\)")
_URL_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")


def _link_path(raw: str) -> str | None:
    """Return the ``.md`` path in a markdown link destination, or None.

    Drops an optional ``"title"`` and an optional ``#anchor``.
    """
    target = raw.strip()
    if target[-1:] in ("'", '"'):
        start = target.find(target[-1])
        if start > 0 and target[start - 1].isspace():
            target = target[:start].rstrip()
    target = target.split("#", 1)[0]
    return target if target.endswith(".md") and target != ".md" else None


def extract_content_links(
    markdown: str,
    source_path: str | None = None,
    known_paths: Container[str] = (),
) -> list[str]:
    """Extract markdown links ``[text](path.md)`` and ``[[wikilinks]]`` from body content.

    Only extracts links to local files (skips URLs, globs). A ``#anchor`` or a
    ``"title"`` after the path is dropped. With ``source_path`` (the linking
    document's own path), markdown links are resolved against its directory the
    way a renderer would, so ``../arch/x.md`` from ``guides/a.md`` becomes
    ``arch/x.md``; links that resolve above the root, or to the document itself,
    are skipped. A link that resolves to nothing in ``known_paths`` but matches
    one of them as written was meant relative to the docs root and is kept so.
    Returns deduplicated list of path strings.
    """
    if markdown.startswith("---"):
        end = markdown.find("---", 3)
        body = markdown[end + 3 :] if end != -1 else markdown
    else:
        body = markdown

    paths: list[str] = []
    for m in _MD_LINK_TARGET_RE.finditer(body):
        target = _link_path(m.group(1))
        if target is None or _URL_SCHEME_RE.match(target):
            continue
        if source_path is not None and not target.startswith("/"):
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source_path), target))
            if resolved not in known_paths and target in known_paths:
                resolved = target
            if resolved == source_path or resolved == ".." or resolved.startswith("../"):
                continue
            target = resolved
        paths.append(target)
    # Wikilinks: [[path]] or [[path.md]]
    for m in re.finditer(r"\[\[([^\[\]|]+)\]\]", body):
        paths.append(m.group(1))

    # Dedupe, skip URLs, skip globs
    seen: set[str] = set()
    result: list[str] = []
    for p in paths:
        p = p.strip()
        if p in seen or p.startswith(("http://", "https://")) or "*" in p or "?" in p:
            continue
        seen.add(p)
        result.append(p)
    return result


def extract_title(markdown: str) -> str | None:
    """Extract the first H1 heading from markdown."""
    hit = _H1_RE.search(markdown)
    return hit.group(1).strip() if hit else None


def _find_protected_ranges(text: str) -> list[tuple[int, int]]:
    """Find byte ranges of fenced code blocks and tables that must not be split."""
    ranges: list[tuple[int, int]] = []

    # Fenced code blocks: ``` or ~~~
    in_fence = False
    fence_start = 0
    fence_marker = ""
    for match in _FENCED_CODE_RE.finditer(text):
        marker = match.group(1)
        if not in_fence:
            in_fence = True
            fence_start = match.start()
            fence_marker = marker[0]  # ` or ~
        elif marker[0] == fence_marker:
            ranges.append((fence_start, match.end()))
            in_fence = False
    # Unclosed fence — protect to end
    if in_fence:
        ranges.append((fence_start, len(text)))

    # Tables: consecutive lines starting with |
    lines = text.split("\n")
    pos = 0
    table_start = -1
    for line in lines:
        stripped = line.strip()
        is_table = stripped.startswith("|") and stripped.endswith("|")
        if is_table and table_start == -1:
            table_start = pos
        elif not is_table and table_start != -1:
            ranges.append((table_start, pos))
            table_start = -1
        pos += len(line) + 1  # +1 for \n
    if table_start != -1:
        ranges.append((table_start, len(text)))

    return sorted(ranges)


def _is_in_protected(pos: int, ranges: list[tuple[int, int]]) -> bool:
    """Check if a position falls inside any protected range."""
    for start, end in ranges:
        if start <= pos < end:
            return True
        if start > pos:
            break
    return False


def _split_oversized_tables(text: str, max_size: int) -> list[str]:
    """Cut tables longer than max_size into smaller tables of whole rows.

    Each part repeats the header and separator rows, so it is still a valid table and its
    columns keep their names. A row longer than max_size stays whole, and tables inside
    fenced code blocks are left alone. Text around a table comes back as separate parts.
    """
    lines = text.split("\n")
    parts: list[str] = []
    buf: list[str] = []
    fence = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        marker = _FENCED_CODE_RE.match(stripped)
        if marker and (not fence or marker.group(1)[0] == fence):
            fence = "" if fence else marker.group(1)[0]
        is_row = not fence and stripped.startswith("|") and stripped.endswith("|")
        if not is_row:
            buf.append(line)
            i += 1
            continue
        end = i
        while end < len(lines) and (s := lines[end].strip()).startswith("|") and s.endswith("|"):
            end += 1
        table = lines[i:end]
        has_header = len(table) > 2 and _TABLE_SEPARATOR_RE.match(table[1].strip())
        if not has_header or len("\n".join(table)) <= max_size:
            buf.extend(table)
            i = end
            continue
        if buf:
            parts.append("\n".join(buf))
            buf = []
        header = table[:2]
        size = len("\n".join(header))
        rows: list[str] = []
        rows_len = 0
        for row in table[2:]:
            if rows and size + rows_len + 1 + len(row) > max_size:
                parts.append("\n".join(header + rows))
                rows, rows_len = [], 0
            rows.append(row)
            rows_len += 1 + len(row)
        parts.append("\n".join(header + rows))
        i = end
    if buf:
        parts.append("\n".join(buf))
    return [p for p in parts if p.strip()] or [text]


def _split_paragraphs_safe(text: str, max_size: int) -> list[str]:
    """Split text at paragraph boundaries, never inside code blocks or tables."""
    if len(text) <= max_size:
        return [text]

    protected = _find_protected_ranges(text)

    # Find safe split points (double-newline positions outside protected ranges)
    split_points: list[int] = []
    idx = 0
    while True:
        idx = text.find("\n\n", idx)
        if idx == -1:
            break
        if not _is_in_protected(idx, protected):
            split_points.append(idx)
        idx += 2

    # Build segments between split points
    boundaries = [0] + [sp + 2 for sp in split_points] + [len(text)]
    segments: list[str] = []
    for i in range(len(boundaries) - 1):
        seg = text[boundaries[i] : boundaries[i + 1]]
        if len(seg) <= max_size:
            segments.append(seg)
            continue
        # An oversized table is the one protected range that can be cut safely: by rows.
        # Anything else that is too large is kept whole (better too large than broken).
        segments.extend(p + "\n\n" for p in _split_oversized_tables(seg, max_size))

    # Greedily pack segments into chunks
    chunks: list[str] = []
    current_parts: list[str] = []
    current_len = 0

    for seg in segments:
        seg_len = len(seg)
        if current_parts and current_len + seg_len > max_size:
            chunk_text = "".join(current_parts).strip()
            if chunk_text:
                chunks.append(chunk_text)
            current_parts = [seg]
            current_len = seg_len
        else:
            current_parts.append(seg)
            current_len += seg_len

    if current_parts:
        chunk_text = "".join(current_parts).strip()
        if chunk_text:
            chunks.append(chunk_text)

    return chunks if chunks else [text]


def _split_section_by_subheadings(
    content: str, doc_title: str, parent_title: str, level: int, max_size: int
) -> list[dict]:
    """Split an oversized section by sub-headings (H3 inside H2, etc.)."""
    sub_re = re.compile(rf"^{'#' * (level + 1)} (.+)$", re.MULTILINE)
    matches = list(sub_re.finditer(content))

    if not matches:
        # No sub-headings — split by paragraphs
        parts = _split_paragraphs_safe(content, max_size)
        if len(parts) == 1:
            return [
                {
                    "title": parent_title,
                    "content": content.strip(),
                    "section_path": f"{doc_title} > {parent_title}",
                }
            ]
        return [
            {
                "title": parent_title if i == 0 else f"{parent_title} (cont.)",
                "content": p,
                "section_path": f"{doc_title} > {parent_title}",
            }
            for i, p in enumerate(parts)
            if p.strip()
        ]

    chunks = []

    # Text above the first sub-heading — the parent heading itself and any
    # intro prose — was previously dropped: the loop below starts at
    # matches[0], so that region became no chunk at all. The same region was
    # dropped at the document level until it got a preamble chunk (see
    # chunk_by_headings); this mirrors that fix one level down. A heading-only
    # head is still worth a chunk — it is what makes the section title
    # searchable.
    head = content[: matches[0].start()].strip()
    if head:
        if len(head) <= max_size:
            chunks.append(
                {
                    "title": parent_title,
                    "content": head,
                    "section_path": f"{doc_title} > {parent_title}",
                }
            )
        else:
            parts = _split_paragraphs_safe(head, max_size)
            for j, p in enumerate(parts):
                if not p.strip():
                    continue
                chunks.append(
                    {
                        "title": parent_title if j == 0 else f"{parent_title} (cont.)",
                        "content": p,
                        "section_path": f"{doc_title} > {parent_title}",
                    }
                )

    for i, match in enumerate(matches):
        title = match.group(1).strip()
        start = match.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
        section = content[start:end].strip()

        if len(section) < 20:
            continue

        if len(section) > max_size and level + 1 < 4:
            # Recurse deeper
            chunks.extend(
                _split_section_by_subheadings(section, doc_title, title, level + 1, max_size)
            )
        elif len(section) > max_size:
            # Deepest level — split by paragraphs
            parts = _split_paragraphs_safe(section, max_size)
            for j, p in enumerate(parts):
                if not p.strip():
                    continue
                chunks.append(
                    {
                        "title": title if j == 0 else f"{title} (cont.)",
                        "content": p,
                        "section_path": f"{doc_title} > {title}",
                    }
                )
        else:
            chunks.append(
                {"title": title, "content": section, "section_path": f"{doc_title} > {title}"}
            )

    return chunks


def chunk_by_headings(markdown: str, file_path: str, max_chunk_size: int = 4000) -> list[dict]:
    """Split markdown into chunks by headings with structure-aware boundaries.

    Strategy:
    1. Text before the first H2 (H1 title + intro) becomes a preamble chunk
    2. Split at H2 boundaries (primary)
    3. Oversized H2 sections split at H3, then H4
    4. Still too large: split at paragraph boundaries
    5. Never splits inside fenced code blocks or tables
    6. No headings: paragraph-based recursive splitting

    Returns list of {"title", "content", "section_path"}.
    """
    matches = list(_H2_RE.finditer(markdown))
    doc_title = extract_title(markdown) or Path(file_path).stem

    if not matches:
        # No H2 headers — try paragraph splitting if oversized
        stripped = markdown.strip()
        if len(stripped) <= max_chunk_size:
            return [{"title": doc_title, "content": stripped, "section_path": doc_title}]
        parts = _split_paragraphs_safe(stripped, max_chunk_size)
        return [
            {
                "title": doc_title if i == 0 else f"{doc_title} (cont.)",
                "content": p,
                "section_path": doc_title,
            }
            for i, p in enumerate(parts)
            if p.strip()
        ] or [{"title": doc_title, "content": stripped, "section_path": doc_title}]

    chunks = []

    # Everything above the first H2 — the H1 title and any intro prose — was
    # previously dropped: the H2 loop started at matches[0], so that region was
    # neither searchable nor reflected in the document's title (read from the
    # first chunk, which made an H1-titled doc look titled after its first H2).
    # It belongs in a preamble chunk of its own, titled by the document title.
    preamble = markdown[: matches[0].start()].strip()
    if preamble:
        if len(preamble) <= max_chunk_size:
            chunks.append({"title": doc_title, "content": preamble, "section_path": doc_title})
        else:
            # Oversized preamble: same paragraph-safe split as the no-H2 path.
            chunks.extend(
                [
                    {
                        "title": doc_title if i == 0 else f"{doc_title} (cont.)",
                        "content": p,
                        "section_path": doc_title,
                    }
                    for i, p in enumerate(_split_paragraphs_safe(preamble, max_chunk_size))
                    if p.strip()
                ]
            )

    for i, match in enumerate(matches):
        title = match.group(1).strip()
        start = match.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)
        content = markdown[start:end].strip()

        if len(content) < 20:
            continue

        if len(content) > max_chunk_size:
            # Oversized — try sub-heading split
            chunks.extend(
                _split_section_by_subheadings(content, doc_title, title, 2, max_chunk_size)
            )
        else:
            chunks.append(
                {
                    "title": title,
                    "content": content,
                    "section_path": f"{doc_title} > {title}",
                }
            )

    return chunks or [{"title": doc_title, "content": markdown.strip(), "section_path": doc_title}]


def _convert_to_markdown(text: str, file_path: Path) -> str:
    """Convert supported file formats to markdown for chunking. No-op for .md.

    Dispatch is registry-driven so new formats plug in with a single map entry.
    """
    ext = file_path.suffix.lower()
    converter = _CONVERTERS.get(ext)
    if converter is None:
        return text
    return converter(text, file_path)


def _looks_binary(path: Path, sample_size: int = 2048) -> bool:
    """Return True if the file's head contains NUL bytes — the strongest
    unambiguous marker that this isn't text. Without this guard, binary files
    mis-extensioned as ``.txt`` (a PNG written as ``image.txt``, a compiled
    object, a zipped archive with no sniff hint) get UTF-8-replaced into
    garbage (``� ^Z`` noise) and ingested as-if-markdown, polluting both
    FTS5 and dense vector indexes with junk tokens.
    """
    try:
        with path.open("rb") as fh:
            head = fh.read(sample_size)
    except OSError:
        return False
    return b"\x00" in head


def _parse_tags_value(raw: str) -> list[str]:
    """Normalize a frontmatter `tags:` value into a clean list.

    Accepts:
      - comma-separated:  ``tags: alpha, beta``
      - YAML inline list: ``tags: [alpha, beta]`` (bracket-stripped before split)
      - single value:     ``tags: alpha``

    YAML block-list (``tags:\\n  - alpha\\n  - beta``) isn't handled here —
    parse_frontmatter only retains the final line after the key, so block
    syntax would need the same upgrade relates_to got. Callers that need it
    should move to the typed-relations block or the dedicated `relates_to`
    parser.
    """
    stripped = raw.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        stripped = stripped[1:-1]
    return [t.strip().strip("\"'") for t in stripped.split(",") if t.strip()]


def _convert_txt(text: str, file_path: Path) -> str:
    """Plain text: add H1 title from filename."""
    title = file_path.stem.replace("-", " ").replace("_", " ").title()
    return f"# {title}\n\n{text}"


def _convert_ipynb(text: str, file_path: Path) -> str:
    """Jupyter notebook: extract markdown + code cells."""
    try:
        nb = json.loads(text)
    except (ValueError, KeyError):
        return text

    cells = nb.get("cells", [])
    if not cells:
        # Empty notebook — return empty string so the post-convert size guard
        # skips it. Falling back to the raw JSON blob here would index the
        # notebook wrapper (`{"cells": [], ...}`) as content, polluting search.
        return ""

    # Detect kernel language for code fences
    meta = nb.get("metadata", {})
    lang = meta.get("kernelspec", {}).get("language", "") or meta.get("language_info", {}).get(
        "name", ""
    )

    parts: list[str] = []
    for cell in cells:
        cell_type = cell.get("cell_type", "")
        source = cell.get("source", [])
        if isinstance(source, list):
            source = "".join(source)
        source = source.strip()
        if not source:
            continue

        if cell_type == "markdown":
            parts.append(source)
        elif cell_type == "code":
            parts.append(f"```{lang}\n{source}\n```")
        elif cell_type == "raw":
            parts.append(source)

    return "\n\n".join(parts) if parts else text


def _convert_toml(text: str, file_path: Path) -> str:
    """TOML: render top-level keys as H2 sections."""
    try:
        data = tomllib.loads(text)
    except Exception:
        return f"# {file_path.name}\n\n```toml\n{text}\n```"

    parts: list[str] = [f"# {file_path.name}"]

    for key, value in data.items():
        if isinstance(value, dict):
            parts.append(f"## {key}")
            for k, v in value.items():
                if isinstance(v, (dict, list)):
                    parts.append(f"**{k}**:\n```\n{json.dumps(v, indent=2)}\n```")
                else:
                    parts.append(f"- **{k}**: {v}")
        elif isinstance(value, list):
            parts.append(f"## {key}")
            for item in value:
                if isinstance(item, dict):
                    line = ", ".join(f"{k}={v}" for k, v in item.items())
                    parts.append(f"- {line}")
                else:
                    parts.append(f"- {item}")
        else:
            parts.append(f"- **{key}**: {value}")

    return "\n\n".join(parts)


def _convert_csv(text: str, file_path: Path) -> str:
    """CSV: render as markdown table."""
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if len(rows) < 2:
        return text

    header = rows[0]
    ncols = len(header)
    lines = [
        f"# {file_path.stem}",
        "",
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    for row in rows[1:]:
        padded = (row + [""] * ncols)[:ncols]
        lines.append("| " + " | ".join(padded) + " |")

    return "\n".join(lines)


def _convert_json(text: str, file_path: Path) -> str:
    """JSON: top-level dict keys as H2 sections, arrays as code block."""
    try:
        data = json.loads(text)
    except ValueError:
        return text

    if isinstance(data, dict) and data:
        parts: list[str] = [f"# {file_path.name}"]
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                rendered = json.dumps(value, indent=2)
                parts.append(f"## {key}\n\n```json\n{rendered}\n```")
            else:
                parts.append(f"- **{key}**: {value}")
        return "\n\n".join(parts)

    return f"# {file_path.name}\n\n```json\n{json.dumps(data, indent=2)}\n```"


def _convert_rst(text: str, file_path: Path) -> str:
    """reStructuredText: convert to markdown-like text via docutils."""
    try:
        from docutils.core import publish_parts

        parts = publish_parts(
            text,
            writer="html",
            settings_overrides={
                "file_insertion_enabled": False,  # block .. include:: directives
                "raw_enabled": False,  # block .. raw:: directives
                "halt_level": 5,  # never halt on warnings/errors
            },
        )
        html = parts["html_body"]
        # Convert HTML headings to markdown
        clean = re.sub(
            r"<h(\d)[^>]*>(.*?)</h\1>",
            lambda m: "#" * int(m.group(1)) + " " + m.group(2),
            html,
        )
        # Strip remaining HTML tags
        clean = re.sub(r"<[^>]+>", "", clean)
        # Clean up whitespace
        clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
        return clean if clean else f"# {file_path.stem}\n\n{text}"
    except ImportError:
        # docutils not installed — wrap as plain text
        return f"# {file_path.stem}\n\n{text}"
    except Exception:
        log.warning("RST conversion failed for %s, treating as plain text", file_path)
        return f"# {file_path.stem}\n\n{text}"


# Text-format converter registry. PDF is binary and dispatched separately.
# Use .setdefault in case an optional dep failed to import at module load.
_CONVERTERS: dict[str, "Callable[[str, Path], str]"] = {  # noqa: F821
    ".md": lambda text, _path: text,
    ".txt": _convert_txt,
    ".ipynb": _convert_ipynb,
    ".toml": _convert_toml,
    ".csv": _convert_csv,
    ".json": _convert_json,
    ".rst": _convert_rst,
}


def _convert_pdf(raw_bytes: bytes, file_path: Path) -> str:
    """PDF: extract text via pypdf."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw_bytes))
        pages: list[str] = []
        for i, page in enumerate(reader.pages):
            content = page.extract_text() or ""
            if content.strip():
                pages.append(f"## Page {i + 1}\n\n{content.strip()}")
        if pages:
            return f"# {file_path.stem}\n\n" + "\n\n".join(pages)
        return ""
    except ImportError:
        return ""


def scan_files(root: Path, exclude: tuple[str, ...] = ()) -> list[Path]:
    """Recursively find all supported files under root, sorted.

    Args:
        exclude: Root-relative POSIX path prefixes (or exact paths) to skip.
            A file is excluded when its path relative to ``root`` equals one of
            these entries, or starts with one of them (so a trailing-slash
            entry like ``".internal/audit-logs/"`` excludes a whole directory,
            while a bare entry like ``"llms-full.txt"`` excludes one file).
    """
    if root.is_file() and root.suffix.lower() in _SUPPORTED_EXTS:
        return [root]
    found: list[Path] = []
    for ext in _SUPPORTED_EXTS:
        found.extend(root.rglob(f"*{ext}"))
    if exclude:
        kept: list[Path] = []
        for f in found:
            rel = f.relative_to(root).as_posix()
            if any(rel == e or rel.startswith(e) for e in exclude):
                continue
            kept.append(f)
        found = kept
    return sorted(set(found))


# Path prefixes written by an ingester that *generates* documents instead of
# reading files under the root being pruned. A generated path can never appear in
# the on-disk set, so pruning a knowledge root would delete every one of them:
# pruning the author's root reported "Would prune 431 stale document(s)" — every
# git-history document in the database — because `git-history/` is relative and
# therefore looked like it came from that root.
GENERATED_PREFIXES: tuple[str, ...] = ("git-history/",)


async def prune_stale(
    backend,
    root: str,
    *,
    dry_run: bool = False,
    include_crawled: bool = False,
    include_generated: bool = False,
    config=None,
) -> dict:
    """Remove DB docs whose source file no longer exists on disk.

    Walks ``root`` to build the set of current file paths, then deletes every
    document from the backend whose ``file_path`` isn't in that set.

    A common failure mode: users re-organize their knowledge folder and old
    chunks linger, polluting search results. This is the explicit cleanup.

    Args:
        backend: A ``DocBackend`` instance (started).
        root: Directory or file that was used for ingest — pruning is scoped to
            paths under this root so crawled URLs, generated git-history
            documents, or unrelated ingests aren't touched.
        dry_run: If True, report what would be pruned without deleting.
        include_crawled: If True, also consider crawl URLs (``http://`` prefixed
            paths) for pruning. Default False — crawl lifecycles are separate.
        include_generated: If True, also consider documents from a generating
            ingester (see ``GENERATED_PREFIXES``). Default False — they have no
            file on disk by construction, so pruning by root would always destroy
            them.
        config: Optional ``GnosisMcpConfig``. When given, ``config.ingest_exclude``
            is applied to the on-disk scan — a file that's on disk but excluded
            from ingest is treated as "not on disk" here too, so it gets pruned
            from the DB if it was ingested before the exclude was configured.
            Pass this whenever ``root`` was (or will be) ingested with the same
            config.

    Returns:
        ``{"pruned": list[str], "kept": int, "dry_run": bool}``
    """
    root_path = Path(root).resolve()
    base = root_path.parent if root_path.is_file() else root_path
    exclude = config.ingest_exclude if config is not None else ()
    on_disk = {str(f.relative_to(base)) for f in scan_files(root_path, exclude=exclude)}

    docs = await backend.list_docs()
    db_paths = [d["file_path"] for d in docs]

    def _looks_like_url(p: str) -> bool:
        return p.startswith(("http://", "https://"))

    # Only consider DB paths that look like they came from this root:
    # either relative (no leading slash) or URLs (if allowed).
    candidates: list[str] = []
    for p in db_paths:
        if _looks_like_url(p):
            if include_crawled:
                candidates.append(p)
            continue
        # Generated documents have no file on disk by construction; only an
        # explicit opt-in may prune them.
        if p.startswith(GENERATED_PREFIXES) and not include_generated:
            continue
        # Keep paths that are absolute and outside our root alone.
        if Path(p).is_absolute():
            continue
        candidates.append(p)

    to_prune = [p for p in candidates if p not in on_disk]

    pruned: list[str] = []
    if not dry_run:
        for p in to_prune:
            try:
                await backend.delete_doc(p)
                pruned.append(p)
                log.info("pruned stale doc: %s", p)
            except Exception:
                log.exception("prune failed for %s", p)
    else:
        pruned = list(to_prune)

    return {
        "pruned": pruned,
        "kept": len(db_paths) - len(pruned),
        "in_scope": len(candidates),
        "dry_run": dry_run,
    }


async def ingest_path(
    config,
    root: str,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> list[IngestResult]:
    """Scan a path for markdown files and load them into the database.

    Args:
        config: GnosisMcpConfig instance.
        root: File or directory path to ingest.
        dry_run: If True, scan and report but don't write.

    Returns:
        List of IngestResult for each file processed.
    """
    root_path = Path(root).resolve()
    if not root_path.exists():
        return [IngestResult(path=root, chunks=0, action="error", detail="Path does not exist")]

    files = scan_files(root_path, exclude=config.ingest_exclude)
    if not files:
        return [
            IngestResult(path=root, chunks=0, action="skipped", detail="No supported files found")
        ]

    # Determine base for relative paths
    base = root_path.parent if root_path.is_file() else root_path

    results: list[IngestResult] = []

    if dry_run:
        for f in files:
            rel = str(f.relative_to(base))
            if f.suffix.lower() == ".pdf":
                raw = f.read_bytes()
                md_text = _convert_pdf(raw, f)
                if not md_text or len(md_text.strip()) < 50:
                    results.append(
                        IngestResult(
                            path=rel, chunks=0, action="skipped", detail="PDF empty or too small"
                        )
                    )
                    continue
            else:
                if _looks_binary(f):
                    results.append(
                        IngestResult(path=rel, chunks=0, action="skipped", detail="Binary content")
                    )
                    continue
                text = f.read_text(encoding="utf-8", errors="replace")
                if len(text.strip()) < 50:
                    results.append(
                        IngestResult(
                            path=rel, chunks=0, action="skipped", detail="Too small (<50 chars)"
                        )
                    )
                    continue
                md_text = _convert_to_markdown(text, f)
                if not md_text or len(md_text.strip()) < 50:
                    results.append(
                        IngestResult(
                            path=rel,
                            chunks=0,
                            action="skipped",
                            detail="Empty after conversion",
                        )
                    )
                    continue
            _, body = parse_frontmatter(md_text)
            chunks = chunk_by_headings(body, rel, max_chunk_size=config.chunk_size)
            results.append(IngestResult(path=rel, chunks=len(chunks), action="dry-run"))
        return results

    from gnosis_mcp.backend import create_backend

    backend = create_backend(config)
    await backend.startup()

    try:
        # Auto-initialize schema if tables don't exist (zero-config experience)
        table_exists = await backend.has_column(config.chunks_tables[0], "file_path")
        if not table_exists:
            await backend.init_schema()

        # Check for optional columns once before the file loop
        table_name = config.chunks_tables[0]
        has_hash = await backend.has_column(table_name, "content_hash")
        has_tags = await backend.has_column(table_name, "tags")

        known_paths = {f.relative_to(base).as_posix() for f in files}
        total_files = len(files)
        for idx, f in enumerate(files, 1):
            rel = str(f.relative_to(base))
            try:
                if f.suffix.lower() == ".pdf":
                    raw = f.read_bytes()
                    digest = _file_digest(f)
                    md_text = _convert_pdf(raw, f)
                    if not md_text or len(md_text.strip()) < 50:
                        results.append(
                            IngestResult(
                                path=rel,
                                chunks=0,
                                action="skipped",
                                detail="PDF empty or too small",
                            )
                        )
                        continue
                else:
                    if _looks_binary(f):
                        results.append(
                            IngestResult(
                                path=rel, chunks=0, action="skipped", detail="Binary content"
                            )
                        )
                        continue
                    text = f.read_text(encoding="utf-8", errors="replace")
                    if len(text.strip()) < 50:
                        results.append(
                            IngestResult(path=rel, chunks=0, action="skipped", detail="Too small")
                        )
                        continue
                    digest = _file_digest(f, text)
                    md_text = _convert_to_markdown(text, f)
                    # Post-convert size check: some converters (empty ipynb,
                    # CSVs with only a header) return tiny/empty output that
                    # would otherwise reach FTS as a single dehydrated chunk.
                    if not md_text or len(md_text.strip()) < 50:
                        results.append(
                            IngestResult(
                                path=rel,
                                chunks=0,
                                action="skipped",
                                detail="Empty after conversion",
                            )
                        )
                        continue
            except OSError as e:
                results.append(IngestResult(path=rel, chunks=0, action="error", detail=str(e)))
                continue

            # Parse frontmatter
            frontmatter, body = parse_frontmatter(md_text)

            # Skip unchanged files (unless force re-ingest)
            if has_hash and not force:
                existing = await backend.get_content_hash(rel)
                if existing == digest:
                    # Count existing chunks — use get_doc for chunk count
                    doc_chunks = await backend.get_doc(rel)
                    results.append(
                        IngestResult(path=rel, chunks=len(doc_chunks), action="unchanged")
                    )
                    continue

            # Extract metadata
            title = extract_title(body) or frontmatter.get("title") or f.stem
            category = frontmatter.get("category") or (
                f.parent.name if f.parent != base else "general"
            )
            audience = frontmatter.get("audience", "all")
            tags_str = frontmatter.get("tags", "")
            tags = _parse_tags_value(tags_str) if tags_str else None

            # Chunk
            chunks = chunk_by_headings(body, rel, max_chunk_size=config.chunk_size)

            # Write via backend
            count = await backend.ingest_file(
                rel,
                chunks,
                title=title,
                category=category,
                audience=audience,
                tags=tags,
                content_hash=digest,
                has_tags_col=has_tags,
                has_hash_col=has_hash,
            )

            # Extract and insert frontmatter links (use md_text for converted formats)
            link_targets = extract_relates_to(md_text)
            if link_targets:
                try:
                    inserted = await backend.insert_links(rel, link_targets)
                    log.info("links: %s -> %d targets", rel, inserted)
                except Exception:
                    log.debug("insert_links failed for %s (links table may not exist)", rel)

            # Extract typed relations from frontmatter (relations: block)
            typed_relations = extract_typed_relations(md_text)
            if typed_relations:
                # Group by relation_type for efficient batch inserts
                by_type: dict[str, list[str]] = {}
                for t_path, t_type in typed_relations:
                    by_type.setdefault(t_type, []).append(t_path)
                for t_type, t_targets in by_type.items():
                    try:
                        t_inserted = await backend.insert_links(
                            rel, t_targets, relation_type=t_type
                        )
                        log.info("typed_relations[%s]: %s -> %d targets", t_type, rel, t_inserted)
                    except Exception:
                        log.debug(
                            "typed_relations insert failed for %s type=%s (links table may not exist)",
                            rel,
                            t_type,
                        )

            # Extract content links from body (markdown links and wikilinks)
            content_links = extract_content_links(
                md_text, source_path=Path(rel).as_posix(), known_paths=known_paths
            )
            if content_links:
                try:
                    cl_inserted = await backend.insert_links(
                        rel,
                        content_links,
                        relation_type="content_link",
                    )
                    log.info("content_links: %s -> %d targets", rel, cl_inserted)
                except Exception:
                    log.debug("content link insert failed for %s", rel)

            results.append(IngestResult(path=rel, chunks=count, action="ingested"))
            log.info("[%d/%d] ingested: %s (%d chunks)", idx, total_files, rel, count)

    finally:
        await backend.shutdown()

    return results


async def diff_path(config, root: str) -> dict[str, list[str]]:
    """Compare filesystem files with database state.

    Returns {"new": [...], "modified": [...], "deleted": [...], "unchanged": [...]}.
    """
    root_path = Path(root).resolve()
    if not root_path.exists():
        return {"new": [], "modified": [], "deleted": [], "unchanged": []}

    files = scan_files(root_path, exclude=config.ingest_exclude)
    base = root_path.parent if root_path.is_file() else root_path

    from gnosis_mcp.backend import create_backend

    backend = create_backend(config)
    await backend.startup()

    try:
        # Check if table exists
        table_name = config.chunks_tables[0]
        has_hash = await backend.has_column(table_name, "content_hash")

        # Get all stored file paths and hashes. Crawled docs (URLs like
        # `http://...`) and git-history pseudo-paths (`git-history/...`) never
        # live on disk under `root` — including them would report every URL
        # as "deleted from disk", which is wrong. `prune` handles the same
        # distinction via --include-crawled; `diff` just always skips them.
        docs = await backend.list_docs()
        db_paths = {
            d["file_path"]
            for d in docs
            if not d["file_path"].startswith(("http://", "https://", "git-history/"))
        }

        # Build hash map from DB
        db_hashes: dict[str, str | None] = {}
        if has_hash:
            for d in docs:
                h = await backend.get_content_hash(d["file_path"])
                db_hashes[d["file_path"]] = h

        # Classify files
        new: list[str] = []
        modified: list[str] = []
        unchanged: list[str] = []

        disk_paths: set[str] = set()
        for f in files:
            rel = str(f.relative_to(base))
            disk_paths.add(rel)

            if rel not in db_paths:
                new.append(rel)
            elif has_hash:
                digest = _file_digest(f)
                if db_hashes.get(rel) != digest:
                    modified.append(rel)
                else:
                    unchanged.append(rel)
            else:
                # No hash column — can't detect modifications, treat as unchanged
                unchanged.append(rel)

        # Files in DB but not on disk
        deleted = sorted(db_paths - disk_paths)

        return {
            "new": sorted(new),
            "modified": sorted(modified),
            "deleted": sorted(deleted),
            "unchanged": sorted(unchanged),
        }
    finally:
        await backend.shutdown()
