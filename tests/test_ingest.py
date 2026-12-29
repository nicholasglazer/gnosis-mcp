"""Tests for gnosis_mcp.ingest — file scanning, frontmatter, chunking."""

from pathlib import Path

import pytest

from gnosis_mcp.ingest import (
    TYPED_RELATION_ALLOWLIST,
    _SUPPORTED_EXTS,
    _convert_csv,
    _convert_ipynb,
    _convert_json,
    _convert_rst,
    _convert_to_markdown,
    _convert_toml,
    _convert_txt,
    _find_protected_ranges,
    _split_paragraphs_safe,
    chunk_by_headings,
    content_hash,
    diff_path,
    extract_content_links,
    extract_relates_to,
    extract_title,
    extract_typed_relations,
    ingest_path,
    parse_frontmatter,
    scan_files,
)
from gnosis_mcp.config import GnosisMcpConfig
from gnosis_mcp.embed import contextual_header


# ---------------------------------------------------------------------------
# content_hash
# ---------------------------------------------------------------------------


class TestContentHash:
    def test_deterministic(self):
        assert content_hash("hello") == content_hash("hello")

    def test_different_content(self):
        assert content_hash("a") != content_hash("b")

    def test_length(self):
        assert len(content_hash("test")) == 16


# ---------------------------------------------------------------------------
# parse_frontmatter
# ---------------------------------------------------------------------------


class TestParseFrontmatter:
    def test_no_frontmatter(self):
        meta, body = parse_frontmatter("# Title\n\nContent")
        assert meta == {}
        assert body == "# Title\n\nContent"

    def test_basic_frontmatter(self):
        md = "---\ntitle: My Doc\ncategory: guides\n---\n# Title\n\nContent"
        meta, body = parse_frontmatter(md)
        assert meta["title"] == "My Doc"
        assert meta["category"] == "guides"
        assert body.startswith("# Title")

    def test_quoted_values(self):
        md = "---\ntitle: \"Quoted Title\"\ncategory: 'single'\n---\nBody"
        meta, body = parse_frontmatter(md)
        assert meta["title"] == "Quoted Title"
        assert meta["category"] == "single"

    def test_incomplete_frontmatter(self):
        md = "---\ntitle: Broken"
        meta, body = parse_frontmatter(md)
        assert meta == {}
        assert body == md

    def test_empty_frontmatter(self):
        md = "---\n---\nBody"
        meta, body = parse_frontmatter(md)
        assert meta == {}
        assert body == "Body"


# ---------------------------------------------------------------------------
# extract_relates_to
# ---------------------------------------------------------------------------


class TestExtractRelatesTo:
    def test_no_frontmatter(self):
        assert extract_relates_to("# Title\n\nContent") == []

    def test_no_relates_to(self):
        md = "---\ntitle: My Doc\ncategory: guides\n---\n# Title"
        assert extract_relates_to(md) == []

    def test_comma_separated(self):
        md = "---\nrelates_to: guides/setup.md, architecture/overview.md\n---\nBody"
        result = extract_relates_to(md)
        assert result == ["guides/setup.md", "architecture/overview.md"]

    def test_single_value(self):
        md = "---\nrelates_to: guides/setup.md\n---\nBody"
        result = extract_relates_to(md)
        assert result == ["guides/setup.md"]

    def test_yaml_list(self):
        md = "---\nrelates_to:\n  - guides/setup.md\n  - architecture/overview.md\n---\nBody"
        result = extract_relates_to(md)
        assert result == ["guides/setup.md", "architecture/overview.md"]

    def test_filters_globs(self):
        md = "---\nrelates_to:\n  - guides/*.md\n  - architecture/overview.md\n  - src/**/*.ts\n---\nBody"
        result = extract_relates_to(md)
        assert result == ["architecture/overview.md"]

    def test_quoted_values(self):
        md = "---\nrelates_to: \"guides/setup.md\", 'architecture/overview.md'\n---\nBody"
        result = extract_relates_to(md)
        assert result == ["guides/setup.md", "architecture/overview.md"]

    def test_yaml_list_with_other_fields(self):
        md = "---\ntitle: Test\nrelates_to:\n  - guides/a.md\n  - guides/b.md\ncategory: guides\n---\nBody"
        result = extract_relates_to(md)
        assert result == ["guides/a.md", "guides/b.md"]

    def test_incomplete_frontmatter(self):
        md = "---\nrelates_to: foo.md"
        assert extract_relates_to(md) == []

    def test_empty_relates_to(self):
        md = "---\nrelates_to:\n---\nBody"
        assert extract_relates_to(md) == []


# ---------------------------------------------------------------------------
# extract_typed_relations
# ---------------------------------------------------------------------------


class TestExtractTypedRelations:
    def test_no_frontmatter(self):
        assert extract_typed_relations("# Title\n\nContent") == []

    def test_no_relations_block(self):
        md = "---\ntitle: My Doc\nrelates_to: other.md\n---\n# Title"
        assert extract_typed_relations(md) == []

    def test_inline_brace_form(self):
        md = (
            "---\n"
            "relations:\n"
            '  - { path: "guides/billing-architecture.md", type: "prerequisite" }\n'
            '  - { path: "audits/billing-audit-2026-03.md", type: "audited_by" }\n'
            "---\nBody"
        )
        result = extract_typed_relations(md)
        assert ("guides/billing-architecture.md", "prerequisite") in result
        assert ("audits/billing-audit-2026-03.md", "audited_by") in result
        assert len(result) == 2

    def test_block_form(self):
        md = "---\nrelations:\n  - path: guides/old-billing.md\n    type: replaces\n---\nBody"
        result = extract_typed_relations(md)
        assert result == [("guides/old-billing.md", "replaces")]

    def test_mixed_forms(self):
        md = (
            "---\n"
            "relations:\n"
            '  - { path: "guides/a.md", type: "prerequisite" }\n'
            "  - path: guides/b.md\n"
            "    type: extends\n"
            "---\nBody"
        )
        result = extract_typed_relations(md)
        assert ("guides/a.md", "prerequisite") in result
        assert ("guides/b.md", "extends") in result
        assert len(result) == 2

    def test_unknown_type_skipped(self):
        md = "---\nrelations:\n  - path: guides/a.md\n    type: invented_type_xyz\n---\nBody"
        result = extract_typed_relations(md)
        assert result == []

    def test_unknown_type_warns(self, caplog):
        import logging

        md = "---\nrelations:\n  - path: guides/a.md\n    type: not_a_valid_type\n---\nBody"
        with caplog.at_level(logging.WARNING, logger="gnosis_mcp"):
            extract_typed_relations(md)
        assert "not_a_valid_type" in caplog.text

    def test_glob_path_skipped(self):
        md = (
            "---\n"
            "relations:\n"
            "  - path: guides/*.md\n"
            "    type: related\n"
            "  - path: guides/real.md\n"
            "    type: related\n"
            "---\nBody"
        )
        result = extract_typed_relations(md)
        assert len(result) == 1
        assert result[0][0] == "guides/real.md"

    def test_incomplete_frontmatter(self):
        md = "---\nrelations:\n  - path: a.md\n    type: related"
        assert extract_typed_relations(md) == []

    def test_ends_on_next_top_level_key(self):
        md = (
            "---\n"
            "relations:\n"
            "  - path: guides/a.md\n"
            "    type: extends\n"
            "category: guides\n"
            "---\nBody"
        )
        result = extract_typed_relations(md)
        assert result == [("guides/a.md", "extends")]

    def test_allowlist_contents(self):
        """Spot-check that key types are in the allowlist."""
        for t in ("related", "prerequisite", "depends_on", "summarizes", "replaces", "audits"):
            assert t in TYPED_RELATION_ALLOWLIST

    def test_coexists_with_relates_to(self):
        """relates_to and relations: blocks are independent."""
        md = (
            "---\n"
            "relates_to: guides/other.md\n"
            "relations:\n"
            "  - path: guides/prereq.md\n"
            "    type: prerequisite\n"
            "---\nBody"
        )
        flat = extract_relates_to(md)
        typed = extract_typed_relations(md)
        assert flat == ["guides/other.md"]
        assert typed == [("guides/prereq.md", "prerequisite")]


# ---------------------------------------------------------------------------
# extract_typed_relations + ingest: async integration
# ---------------------------------------------------------------------------


class TestTypedRelationsIngest:
    async def test_ingest_inserts_typed_and_flat_edges(self, tmp_path):
        """Both relates_to (flat) and relations: (typed) edges are stored correctly."""
        db = str(tmp_path / "test.db")
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()

        (docs_dir / "main.md").write_text(
            "---\n"
            "relates_to: guides/other.md\n"
            "relations:\n"
            "  - path: guides/prereq.md\n"
            "    type: prerequisite\n"
            "  - path: audits/audit-2026.md\n"
            "    type: audited_by\n"
            "---\n"
            "# Main\n\n"
            "This document covers the main concepts needed for setup and configuration of the system.\n"
        )

        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")
        results = await ingest_path(cfg, str(docs_dir))
        assert any(r.action == "ingested" for r in results)

        from gnosis_mcp.backend import create_backend

        backend = create_backend(cfg)
        await backend.startup()
        try:
            rows = await backend._db.execute_fetchall(
                "SELECT source_path, target_path, relation_type FROM documentation_links "
                "WHERE source_path = 'main.md' ORDER BY target_path"
            )
        finally:
            await backend.shutdown()

        link_map = {(r[1], r[2]) for r in rows}
        # relates_to → type stored as "relates_to" (existing default behavior)
        assert ("guides/other.md", "relates_to") in link_map
        # typed relations
        assert ("guides/prereq.md", "prerequisite") in link_map
        assert ("audits/audit-2026.md", "audited_by") in link_map

    async def test_ingest_rejects_unknown_type(self, tmp_path):
        """Unknown type in relations: block is skipped — no edge inserted."""
        db = str(tmp_path / "test.db")
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()

        (docs_dir / "main.md").write_text(
            "---\n"
            "relations:\n"
            "  - path: guides/unknown.md\n"
            "    type: invented_type_xyz\n"
            "  - path: guides/valid.md\n"
            "    type: references\n"
            "---\n"
            "# Main\n\n"
            "This document covers the main concepts needed for setup and configuration of the system.\n"
        )

        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")
        await ingest_path(cfg, str(docs_dir))

        from gnosis_mcp.backend import create_backend

        backend = create_backend(cfg)
        await backend.startup()
        try:
            rows = await backend._db.execute_fetchall(
                "SELECT target_path, relation_type FROM documentation_links "
                "WHERE source_path = 'main.md'"
            )
        finally:
            await backend.shutdown()

        targets = {r[0] for r in rows}
        # Unknown type must not be inserted
        assert "guides/unknown.md" not in targets
        # Valid type must be present
        assert "guides/valid.md" in targets


# ---------------------------------------------------------------------------
# extract_title
# ---------------------------------------------------------------------------


class TestExtractTitle:
    def test_h1(self):
        assert extract_title("# My Title\n\nContent") == "My Title"

    def test_no_h1(self):
        assert extract_title("No heading here") is None

    def test_h2_not_h1(self):
        assert extract_title("## Not H1") is None

    def test_h1_after_content(self):
        assert extract_title("Some text\n\n# Late Title") == "Late Title"


# ---------------------------------------------------------------------------
# chunk_by_headings
# ---------------------------------------------------------------------------


class TestChunkByHeadings:
    def test_no_h2(self):
        md = "# Title\n\nJust some content without H2 headers."
        chunks = chunk_by_headings(md, "test.md")
        assert len(chunks) == 1
        assert chunks[0]["title"] == "Title"

    def test_single_h2(self):
        md = "# Doc\n\nIntro\n\n## Section One\n\nContent of section one."
        chunks = chunk_by_headings(md, "test.md")
        # chunks[0] is the "# Doc" + "Intro" preamble chunk
        assert [c["title"] for c in chunks] == ["Doc", "Section One"]
        assert "Content of section one" in chunks[1]["content"]

    def test_multiple_h2(self):
        md = "# Doc\n\n## First\n\nFirst content.\n\n## Second\n\nSecond content."
        chunks = chunk_by_headings(md, "test.md")
        # The H1 preamble chunk precedes the two H2 sections
        assert [c["title"] for c in chunks] == ["Doc", "First", "Second"]

    def test_section_path(self):
        md = "# My Doc\n\n## Setup\n\nSetup instructions."
        chunks = chunk_by_headings(md, "test.md")
        setup = next(c for c in chunks if c["title"] == "Setup")
        assert setup["section_path"] == "My Doc > Setup"

    def test_no_h1_uses_filename(self):
        md = "## Section\n\nContent here that is long enough."
        chunks = chunk_by_headings(md, "path/to/my-guide.md")
        assert chunks[0]["section_path"] == "my-guide > Section"

    def test_skips_tiny_sections(self):
        md = "# Doc\n\n## Empty\n\n## Real\n\nThis section has real content."
        chunks = chunk_by_headings(md, "test.md")
        # "## Empty" section is <20 chars, should be skipped
        assert all(c["title"] != "Empty" for c in chunks)

    def test_preserves_content(self):
        md = "# Doc\n\n## Code Example\n\n```python\ndef hello():\n    pass\n```\n\nMore text."
        chunks = chunk_by_headings(md, "test.md")
        example = next(c for c in chunks if c["title"] == "Code Example")
        assert "```python" in example["content"]

    def test_oversized_h2_splits_by_h3(self):
        """An oversized H2 section should split at H3 boundaries."""
        h3a = "### Sub A\n\n" + "A " * 100
        h3b = "### Sub B\n\n" + "B " * 100
        md = f"# Doc\n\n## Big Section\n\n{h3a}\n\n{h3b}"
        chunks = chunk_by_headings(md, "test.md", max_chunk_size=300)
        assert len(chunks) >= 2
        assert any("Sub A" in c["title"] for c in chunks)
        assert any("Sub B" in c["title"] for c in chunks)

    def test_oversized_no_headings_splits_paragraphs(self):
        """Large doc with no headings should split at paragraph boundaries."""
        paras = ["Paragraph " + str(i) + " " + "x" * 80 for i in range(10)]
        md = "\n\n".join(paras)
        chunks = chunk_by_headings(md, "test.md", max_chunk_size=200)
        assert len(chunks) > 1
        # All content should be preserved
        rejoined = "\n\n".join(c["content"] for c in chunks)
        for i in range(10):
            assert f"Paragraph {i}" in rejoined

    def test_code_block_not_split(self):
        """Code blocks should never be split across chunks."""
        code = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(30)) + "\n```"
        md = f"# Doc\n\n## Section\n\nBefore code.\n\n{code}\n\nAfter code."
        chunks = chunk_by_headings(md, "test.md", max_chunk_size=200)
        # Find the chunk(s) containing the code block
        code_chunks = [c for c in chunks if "```python" in c["content"]]
        assert len(code_chunks) >= 1
        for cc in code_chunks:
            # Code block must be complete (has opening AND closing)
            if "```python" in cc["content"]:
                assert cc["content"].count("```") >= 2

    def test_table_within_limit_not_split(self):
        """A table that fits in one chunk is never split across chunks."""
        rows = "\n".join(f"| col{i}a | col{i}b |" for i in range(20))
        table = f"| Header A | Header B |\n| --- | --- |\n{rows}"
        md = f"# Doc\n\nBefore table.\n\n{table}\n\nAfter table."
        chunks = chunk_by_headings(md, "test.md", max_chunk_size=500)
        table_chunks = [c for c in chunks if "Header A" in c["content"]]
        assert len(table_chunks) >= 1
        # Table header and last row should be in the same chunk
        for tc in table_chunks:
            if "Header A" in tc["content"]:
                assert "col19a" in tc["content"]

    def test_h4_split_for_deeply_nested(self):
        """H4 should be used as a split point for oversized H3 sections."""
        h4a = "#### Detail A\n\n" + "A " * 100
        h4b = "#### Detail B\n\n" + "B " * 100
        h3 = f"### Subsection\n\n{h4a}\n\n{h4b}"
        md = f"# Doc\n\n## Section\n\n{h3}"
        chunks = chunk_by_headings(md, "test.md", max_chunk_size=250)
        assert len(chunks) >= 2
        assert any("Detail A" in c["title"] for c in chunks)
        assert any("Detail B" in c["title"] for c in chunks)

    def test_cont_suffix_on_paragraph_splits(self):
        """Paragraph-split chunks get (cont.) suffix."""
        md = "# Doc\n\n" + "\n\n".join(f"Para {i} " + "x" * 80 for i in range(10))
        chunks = chunk_by_headings(md, "test.md", max_chunk_size=200)
        if len(chunks) > 1:
            assert any("(cont.)" in c["title"] for c in chunks[1:])

    def test_max_chunk_size_default(self):
        """Default max_chunk_size is 4000."""
        md = "# Doc\n\n## Section\n\n" + "x " * 1500
        chunks = chunk_by_headings(md, "test.md")
        # The 3000-char section stays whole (< 4000 default) and is the only
        # chunk holding the body; the preamble chunk is just the H1.
        body_chunks = [c for c in chunks if "x x" in c["content"]]
        assert len(body_chunks) == 1
        assert body_chunks[0]["title"] == "Section"

    # ------------------------------------------------------------------
    # Preamble (text above the first H2) — regression coverage
    # ------------------------------------------------------------------

    def test_h1_and_intro_before_first_h2_become_preamble_chunk(self):
        """Text above the first H2 is retained, not silently dropped.

        Regression: the H2 loop started at the first H2 match, so an H1 and any
        intro paragraph never became chunks — unsearchable content — and the
        document title (read from the first chunk) came out as the first H2.
        """
        md = (
            "# Alpha Guide\n\n"
            "Intro paragraph with the unique phrase zeta-nine.\n\n"
            "## Installation\n\nInstallation steps for the server."
        )
        chunks = chunk_by_headings(md, "alpha.md")
        assert chunks[0]["title"] == "Alpha Guide"
        assert chunks[0]["section_path"] == "Alpha Guide"
        assert "# Alpha Guide" in chunks[0]["content"]
        assert "unique phrase zeta-nine" in chunks[0]["content"]
        assert chunks[1]["title"] == "Installation"

    def test_preamble_chunk_title_keeps_contextual_header_sensible(self):
        """A preamble chunk has no section, so its header comes from the H1.

        `contextual_header` prepends "Document: <path> | Section: <title>";
        titling the preamble chunk with the document title keeps that context
        instead of leaving the header with only the path.
        """
        md = "# Alpha Guide\n\nIntro prose.\n\n## Installation\n\nInstallation steps."
        preamble = chunk_by_headings(md, "guides/alpha.md")[0]
        header = contextual_header("guides/alpha.md", preamble["title"])
        assert header == "Document: guides/alpha.md | Section: Alpha Guide\n\n"

    def test_h2_head_and_intro_before_first_h3_are_retained(self):
        """An oversized section keeps its heading and intro above the first H3.

        Regression: _split_section_by_subheadings sliced from each H3 match, so
        content[:matches[0].start()] — the parent heading and the prose that
        introduces the sub-sections — became no chunk at all. Mirrors
        test_h1_and_intro_before_first_h2_become_preamble_chunk, one level down.
        """
        h3a = "### Sub A\n\n" + "A " * 100
        h3b = "### Sub B\n\n" + "B " * 100
        md = (
            "# Doc\n\n## Big Section\n\n"
            "Intro with the unique phrase omega-four.\n\n"
            f"{h3a}\n\n{h3b}"
        )
        chunks = chunk_by_headings(md, "test.md", max_chunk_size=300)
        head_chunk = next(c for c in chunks if "omega-four" in c["content"])
        assert head_chunk["title"] == "Big Section"
        assert "## Big Section" in head_chunk["content"]
        # The sub-sections still become their own chunks.
        assert any("Sub A" in c["title"] for c in chunks)

    def test_no_headings_at_all(self):
        """A document with no headings stays one chunk, title from the filename."""
        md = "Plain prose with no headings at all, still fully searchable content."
        chunks = chunk_by_headings(md, "plain-notes.md")
        assert len(chunks) == 1
        assert chunks[0]["content"] == md
        assert chunks[0]["title"] == "plain-notes"

    def test_only_h1(self):
        """A document that is only an H1 yields one chunk titled by that H1."""
        chunks = chunk_by_headings("# Alpha Guide", "alpha.md")
        assert chunks == [
            {"title": "Alpha Guide", "content": "# Alpha Guide", "section_path": "Alpha Guide"}
        ]

    def test_first_heading_is_h3(self):
        """An H3 before any H2 belongs to the preamble; later H2s still split."""
        md = (
            "# Alpha Guide\n\nIntro line.\n\n"
            "### Details\n\nH3 body kept with the intro.\n\n"
            "## Installation\n\nInstallation steps."
        )
        chunks = chunk_by_headings(md, "alpha.md")
        assert chunks[0]["title"] == "Alpha Guide"
        assert "Intro line." in chunks[0]["content"]
        assert "H3 body kept with the intro." in chunks[0]["content"]
        assert chunks[1]["title"] == "Installation"

    def test_oversized_preamble_splits_by_paragraph(self):
        """A preamble larger than max_chunk_size splits instead of staying whole."""
        paras = "\n\n".join(f"Intro paragraph {i} " + "x" * 90 for i in range(12))
        md = f"# Alpha Guide\n\n{paras}\n\n## Section\n\nSection body."
        chunks = chunk_by_headings(md, "alpha.md", max_chunk_size=300)

        section = chunks[-1]
        assert section["title"] == "Section"
        preamble_chunks = chunks[:-1]
        assert len(preamble_chunks) > 1
        assert preamble_chunks[0]["title"] == "Alpha Guide"
        assert all(c["title"] == "Alpha Guide (cont.)" for c in preamble_chunks[1:])

        joined = "\n\n".join(c["content"] for c in preamble_chunks)
        for i in range(12):
            assert f"Intro paragraph {i} " in joined
        # No single chunk swallowed the whole oversized preamble
        assert max(len(c["content"]) for c in chunks) < 2 * 300

    def test_oversized_preamble_keeps_code_fence_intact(self):
        """The preamble split honours protected ranges (no split inside a fence)."""
        code = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(30)) + "\n```"
        md = (
            "# Alpha Guide\n\nIntro prose paragraph.\n\n"
            f"{code}\n\nProse after the code block.\n\n"
            "## Section\n\nSection body."
        )
        chunks = chunk_by_headings(md, "alpha.md", max_chunk_size=200)
        code_chunks = [c for c in chunks if "```python" in c["content"]]
        assert code_chunks
        for c in code_chunks:
            assert c["content"].count("```") >= 2


# ---------------------------------------------------------------------------
# Protected ranges and safe splitting
# ---------------------------------------------------------------------------


class TestProtectedRanges:
    def test_fenced_code_block(self):
        text = "Before\n\n```python\ncode here\n```\n\nAfter"
        ranges = _find_protected_ranges(text)
        assert len(ranges) >= 1
        # The code block range should contain "code here"
        code_range = ranges[0]
        assert "code here" in text[code_range[0] : code_range[1]]

    def test_tilde_fence(self):
        text = "Before\n\n~~~\ncode\n~~~\n\nAfter"
        ranges = _find_protected_ranges(text)
        assert len(ranges) >= 1

    def test_unclosed_fence(self):
        text = "Before\n\n```python\nunclosed code"
        ranges = _find_protected_ranges(text)
        assert len(ranges) == 1
        assert ranges[0][1] == len(text)

    def test_table_detection(self):
        text = "Before\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n\nAfter"
        ranges = _find_protected_ranges(text)
        table_ranges = [r for r in ranges if "| A |" in text[r[0] : r[1]]]
        assert len(table_ranges) == 1

    def test_no_protected(self):
        text = "Just plain text\n\nWith paragraphs"
        assert _find_protected_ranges(text) == []


class TestSplitParagraphsSafe:
    def test_short_text(self):
        assert _split_paragraphs_safe("short", 100) == ["short"]

    def test_splits_at_paragraph(self):
        text = "A" * 50 + "\n\n" + "B" * 50
        result = _split_paragraphs_safe(text, 60)
        assert len(result) == 2

    def test_preserves_code_blocks(self):
        code = "```\n" + "x\n" * 40 + "```"
        text = "Before\n\n" + code + "\n\nAfter"
        result = _split_paragraphs_safe(text, 50)
        # Code block should be in one chunk
        code_chunks = [c for c in result if "```" in c]
        for cc in code_chunks:
            assert cc.count("```") >= 2 or cc.endswith("```")

    def test_no_split_points(self):
        text = "A" * 200
        result = _split_paragraphs_safe(text, 100)
        assert result == [text]

    def test_multiple_splits(self):
        parts = [f"P{i} " + "x" * 30 for i in range(5)]
        text = "\n\n".join(parts)
        result = _split_paragraphs_safe(text, 50)
        assert len(result) >= 3


class TestOversizedTables:
    """A table longer than the chunk limit is split by whole rows, header repeated."""

    HEADER = "| Name | Value |\n| --- | --- |"

    def _table(self, n: int) -> str:
        return self.HEADER + "\n" + "\n".join(f"| row{i:02d} | value {i} |" for i in range(n))

    def test_oversized_table_split_into_valid_tables(self):
        md = f"# Doc\n\nIntro.\n\n## Data\n\n{self._table(40)}\n\nOutro."
        chunks = chunk_by_headings(md, "test.md", max_chunk_size=300)
        with_rows = [c["content"] for c in chunks if "| row" in c["content"]]
        assert len(with_rows) > 1
        seen = []
        for content in with_rows:
            assert len(content) <= 300
            lines = [ln for ln in content.split("\n") if ln.startswith("|")]
            assert lines[:2] == self.HEADER.split("\n")
            seen += [ln.split("|")[1].strip() for ln in lines[2:]]
        assert seen == [f"row{i:02d}" for i in range(40)]

    def test_table_without_blank_lines_around_it(self):
        text = "Lead line\n" + self._table(40)
        parts = _split_paragraphs_safe(text, 300)
        assert len(parts) > 1
        assert parts[0].startswith("Lead line")
        assert all(len(p) <= 300 for p in parts)
        assert sum(p.count("| row") for p in parts) == 40

    def test_row_longer_than_limit_stays_whole(self):
        long_row = "| big | " + "x" * 400 + " |"
        text = self.HEADER + "\n| a | 1 |\n" + long_row + "\n| b | 2 |"
        parts = _split_paragraphs_safe(text, 100)
        assert [p for p in parts if long_row in p] == [self.HEADER + "\n" + long_row]

    def test_table_inside_code_block_not_split(self):
        code = "```\n" + self._table(40) + "\n```"
        parts = _split_paragraphs_safe(code, 300)
        assert parts == [code]


# ---------------------------------------------------------------------------
# scan_files
# ---------------------------------------------------------------------------


class TestScanFiles:
    def test_single_file(self, tmp_path):
        f = tmp_path / "doc.md"
        f.write_text("# Test")
        assert scan_files(f) == [f]

    def test_directory(self, tmp_path):
        (tmp_path / "a.md").write_text("# A")
        (tmp_path / "b.md").write_text("# B")
        (tmp_path / "c.txt").write_text("plain text")
        (tmp_path / "ignore.py").write_text("# not docs")
        results = scan_files(tmp_path)
        assert len(results) == 3  # .md + .txt are supported
        assert {f.suffix for f in results} == {".md", ".txt"}
        assert not any(f.suffix == ".py" for f in results)

    def test_recursive(self, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        (tmp_path / "root.md").write_text("# Root")
        (sub / "nested.md").write_text("# Nested")
        results = scan_files(tmp_path)
        assert len(results) == 2

    def test_sorted(self, tmp_path):
        (tmp_path / "z.md").write_text("Z")
        (tmp_path / "a.md").write_text("A")
        results = scan_files(tmp_path)
        assert results[0].name == "a.md"

    def test_empty_dir(self, tmp_path):
        assert scan_files(tmp_path) == []

    def test_nonexistent(self, tmp_path):
        fake = tmp_path / "nope"
        # scan_files on a nonexistent path returns empty (Path.rglob on nonexistent)
        assert scan_files(fake) == []

    def test_finds_all_supported_extensions(self, tmp_path):
        for ext in (".md", ".txt", ".ipynb", ".toml", ".csv", ".json"):
            (tmp_path / f"doc{ext}").write_text("content")
        (tmp_path / "skip.py").write_text("python")
        (tmp_path / "skip.html").write_text("<p>html</p>")
        results = scan_files(tmp_path)
        exts = {f.suffix for f in results}
        assert exts == {".md", ".txt", ".ipynb", ".toml", ".csv", ".json"}

    def test_exclude_exact_file(self, tmp_path):
        (tmp_path / "keep.md").write_text("# Keep")
        (tmp_path / "llms-full.txt").write_text("generated dump")
        results = scan_files(tmp_path, exclude=("llms-full.txt",))
        assert [f.name for f in results] == ["keep.md"]

    def test_exclude_directory_prefix(self, tmp_path):
        logs = tmp_path / ".internal" / "audit-logs"
        logs.mkdir(parents=True)
        (logs / "2026-01-01-0000.md").write_text("# Log")
        (tmp_path / ".internal" / "keep.md").write_text("# Keep")
        (tmp_path / "top.md").write_text("# Top")
        results = scan_files(tmp_path, exclude=(".internal/audit-logs/",))
        assert {f.name for f in results} == {"keep.md", "top.md"}


# ---------------------------------------------------------------------------
# Converters
# ---------------------------------------------------------------------------


class TestConvertTxt:
    def test_adds_title(self):
        result = _convert_txt("Hello world", Path("my-notes.txt"))
        assert result.startswith("# My Notes\n\n")
        assert "Hello world" in result

    def test_title_from_underscores(self):
        result = _convert_txt("content", Path("api_reference.txt"))
        assert "# Api Reference" in result


class TestConvertIpynb:
    def test_basic_notebook(self):
        import json

        nb = {
            "metadata": {"kernelspec": {"language": "python"}},
            "nbformat": 4,
            "cells": [
                {"cell_type": "markdown", "source": ["# Title\n", "Some text"]},
                {"cell_type": "code", "source": ["print('hello')"], "outputs": []},
                {"cell_type": "markdown", "source": ["## Section 2"]},
            ],
        }
        result = _convert_ipynb(json.dumps(nb), Path("nb.ipynb"))
        assert "# Title" in result
        assert "```python\nprint('hello')\n```" in result
        assert "## Section 2" in result

    def test_empty_cells_skipped(self):
        import json

        nb = {
            "metadata": {},
            "cells": [
                {"cell_type": "code", "source": [], "outputs": []},
                {"cell_type": "markdown", "source": ["# Only this"]},
            ],
        }
        result = _convert_ipynb(json.dumps(nb), Path("nb.ipynb"))
        assert "# Only this" in result
        assert "```" not in result

    def test_invalid_json_passthrough(self):
        result = _convert_ipynb("not json{", Path("bad.ipynb"))
        assert result == "not json{"

    def test_source_as_string(self):
        import json

        nb = {
            "metadata": {},
            "cells": [{"cell_type": "markdown", "source": "# Hello"}],
        }
        result = _convert_ipynb(json.dumps(nb), Path("nb.ipynb"))
        assert "# Hello" in result


class TestConvertToml:
    def test_pyproject(self):
        toml = '[project]\nname = "foo"\nversion = "1.0"\n\n[tool.ruff]\nline-length = 99\n'
        result = _convert_toml(toml, Path("pyproject.toml"))
        assert "# pyproject.toml" in result
        assert "## project" in result
        assert "**name**" in result
        assert "## tool" in result

    def test_invalid_toml_fallback(self):
        result = _convert_toml("not valid [[[toml", Path("bad.toml"))
        assert "```toml" in result

    def test_top_level_scalars(self):
        result = _convert_toml('title = "My Config"\nversion = 2\n', Path("config.toml"))
        assert "**title**" in result
        assert "**version**" in result

    def test_list_values(self):
        toml = '[project]\nkeywords = ["a", "b", "c"]\n'
        result = _convert_toml(toml, Path("p.toml"))
        assert "keywords" in result
        assert '"a"' in result


class TestConvertCsv:
    def test_basic_csv(self):
        csv_text = "name,age,city\nAlice,30,NYC\nBob,25,LA\n"
        result = _convert_csv(csv_text, Path("people.csv"))
        assert "| name | age | city |" in result
        assert "| --- | --- | --- |" in result
        assert "| Alice | 30 | NYC |" in result
        assert "| Bob | 25 | LA |" in result

    def test_single_row_passthrough(self):
        result = _convert_csv("just,a,header\n", Path("empty.csv"))
        assert result == "just,a,header\n"

    def test_short_row_padded(self):
        csv_text = "a,b,c\n1\n"
        result = _convert_csv(csv_text, Path("short.csv"))
        assert "| 1 |  |  |" in result


class TestConvertJson:
    def test_dict_with_sections(self):
        import json

        data = {"name": "foo", "config": {"key": "val"}, "items": [1, 2, 3]}
        result = _convert_json(json.dumps(data), Path("data.json"))
        assert "## config" in result
        assert "## items" in result
        assert "**name**" in result

    def test_array_as_code_block(self):
        import json

        result = _convert_json(json.dumps([1, 2, 3]), Path("arr.json"))
        assert "```json" in result

    def test_invalid_json_passthrough(self):
        result = _convert_json("{bad json", Path("bad.json"))
        assert result == "{bad json"


class TestConvertToMarkdownDispatch:
    def test_md_passthrough(self):
        text = "# Hello\n\nWorld"
        assert _convert_to_markdown(text, Path("doc.md")) == text

    def test_txt_converts(self):
        result = _convert_to_markdown("hello", Path("readme.txt"))
        assert "# Readme" in result

    def test_unknown_ext_passthrough(self):
        text = "some content"
        assert _convert_to_markdown(text, Path("file.xyz")) == text

    def test_empty_ipynb_returns_empty_string(self):
        """Notebook with zero cells must not fall back to indexing raw JSON."""
        nb_json = '{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}'
        result = _convert_to_markdown(nb_json, Path("empty.ipynb"))
        assert result == ""


class TestLooksBinary:
    def test_png_header_detected(self, tmp_path):
        """A PNG masquerading as .txt contains NUL bytes in its header."""
        from gnosis_mcp.ingest import _looks_binary

        f = tmp_path / "fake.txt"
        f.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR padding to fill the sample window")
        assert _looks_binary(f) is True

    def test_utf8_text_not_binary(self, tmp_path):
        from gnosis_mcp.ingest import _looks_binary

        f = tmp_path / "clean.txt"
        f.write_text("Café résumé — 你好 🙂 — plain prose, no null bytes anywhere.")
        assert _looks_binary(f) is False

    def test_missing_file_returns_false(self, tmp_path):
        """Silent-fail on OSError so the ingest loop still produces an IngestResult."""
        from gnosis_mcp.ingest import _looks_binary

        assert _looks_binary(tmp_path / "does-not-exist.txt") is False


class TestParseTagsValue:
    def test_comma_separated(self):
        from gnosis_mcp.ingest import _parse_tags_value

        assert _parse_tags_value("alpha, beta, gamma") == ["alpha", "beta", "gamma"]

    def test_yaml_inline_list(self):
        """Pre-fix this returned ['[alpha', 'beta]'] — brackets leaked through."""
        from gnosis_mcp.ingest import _parse_tags_value

        assert _parse_tags_value("[alpha, beta]") == ["alpha", "beta"]

    def test_quoted_values(self):
        from gnosis_mcp.ingest import _parse_tags_value

        assert _parse_tags_value('"alpha", "beta"') == ["alpha", "beta"]

    def test_single(self):
        from gnosis_mcp.ingest import _parse_tags_value

        assert _parse_tags_value("alpha") == ["alpha"]

    def test_blanks_dropped(self):
        from gnosis_mcp.ingest import _parse_tags_value

        assert _parse_tags_value("alpha, , , beta") == ["alpha", "beta"]


# ---------------------------------------------------------------------------
# chunk_size wiring (config.chunk_size → chunk_by_headings)
# ---------------------------------------------------------------------------


class TestChunkSizeWiring:
    def test_small_chunk_size_produces_more_chunks(self):
        """Tiny chunk_size should produce more chunks than the default."""
        md = "# Big\n\n## A\n\n" + "word " * 200 + "\n\n## B\n\n" + "word " * 200
        default = chunk_by_headings(md, "big.md")
        small = chunk_by_headings(md, "big.md", max_chunk_size=100)
        assert len(small) > len(default)

    def test_large_chunk_size_fewer_chunks(self):
        """Very large chunk_size should keep more content together."""
        md = "# Doc\n\n" + "\n\n".join(f"## S{i}\n\n" + "x " * 50 for i in range(5))
        normal = chunk_by_headings(md, "doc.md", max_chunk_size=200)
        large = chunk_by_headings(md, "doc.md", max_chunk_size=10000)
        assert len(large) <= len(normal)


# ---------------------------------------------------------------------------
# Optional format extras (RST, PDF)
# ---------------------------------------------------------------------------


class TestConvertRst:
    def test_rst_produces_output(self):
        """RST conversion should produce non-empty output regardless of docutils."""
        result = _convert_rst("Title\n=====\n\nParagraph text.", Path("doc.rst"))
        assert "Title" in result or "doc" in result
        assert len(result) > 10

    def test_rst_without_docutils(self):
        """Without docutils, RST treated as plain text with H1 title."""
        import sys

        # Temporarily hide docutils if present
        saved = sys.modules.get("docutils")
        saved_core = sys.modules.get("docutils.core")
        sys.modules["docutils"] = None  # type: ignore
        sys.modules["docutils.core"] = None  # type: ignore
        try:
            result = _convert_rst("Title\n=====\n\nText.", Path("doc.rst"))
            assert "# doc" in result
            assert "Text." in result
        finally:
            if saved is not None:
                sys.modules["docutils"] = saved
            else:
                sys.modules.pop("docutils", None)
            if saved_core is not None:
                sys.modules["docutils.core"] = saved_core
            else:
                sys.modules.pop("docutils.core", None)


class TestConvertRstWithDocutils:
    def test_rst_with_docutils(self):
        """With docutils, RST converted to markdown-like text."""
        pytest.importorskip("docutils")
        result = _convert_rst("Title\n=====\n\nParagraph.", Path("doc.rst"))
        assert "Title" in result
        assert "Paragraph" in result

    def test_rst_include_directive_does_not_crash(self):
        """RST with .. include:: directive should not crash (file_insertion disabled)."""
        pytest.importorskip("docutils")
        rst = "Title\n=====\n\n.. include:: /nonexistent/file.rst\n\nSome text."
        result = _convert_rst(rst, Path("doc.rst"))
        # Should produce output without crashing
        assert len(result) > 0
        assert "Title" in result

    def test_rst_raw_directive_safe(self):
        """RST with .. raw:: directive should not execute (raw_enabled=False)."""
        pytest.importorskip("docutils")
        rst = "Title\n=====\n\n.. raw:: html\n\n   <script>alert('xss')</script>\n\nText."
        result = _convert_rst(rst, Path("doc.rst"))
        assert "<script>" not in result


class TestSupportedExts:
    def test_base_exts_always_present(self):
        """Base extensions are always available."""
        for ext in (".md", ".txt", ".ipynb", ".toml", ".csv", ".json"):
            assert ext in _SUPPORTED_EXTS

    def test_rst_ext_if_docutils(self):
        """RST extension present only if docutils installed."""
        try:
            import docutils  # noqa: F401

            assert ".rst" in _SUPPORTED_EXTS
        except ImportError:
            assert ".rst" not in _SUPPORTED_EXTS

    def test_pdf_ext_if_pypdf(self):
        """PDF extension present only if pypdf installed."""
        try:
            import pypdf  # noqa: F401

            assert ".pdf" in _SUPPORTED_EXTS
        except ImportError:
            assert ".pdf" not in _SUPPORTED_EXTS


# ---------------------------------------------------------------------------
# ingest_path (async integration)
# ---------------------------------------------------------------------------


class TestIngestPath:
    @pytest.fixture
    def tmp_docs(self, tmp_path):
        """Create a temp directory with test docs (>50 chars each to pass min size)."""
        (tmp_path / "guide.md").write_text(
            "# Guide\n\nInstallation instructions for gnosis-mcp documentation server setup and configuration."
        )
        (tmp_path / "billing.md").write_text(
            "# Billing\n\nStripe integration for payment processing, invoices, and subscription management."
        )
        return tmp_path

    async def test_ingest_basic(self, tmp_docs):
        cfg = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        results = await ingest_path(cfg, str(tmp_docs))
        ingested = [r for r in results if r.action == "ingested"]
        assert len(ingested) == 2

    async def test_ingest_skips_excluded(self, tmp_docs):
        logs = tmp_docs / ".internal" / "audit-logs"
        logs.mkdir(parents=True)
        (logs / "2026-01-01-0000.md").write_text(
            "# Audit log\n\nOperational noise that must never reach the index."
        )
        cfg = GnosisMcpConfig(
            database_url=":memory:",
            backend="sqlite",
            ingest_exclude=(".internal/audit-logs/",),
        )
        results = await ingest_path(cfg, str(tmp_docs))
        assert all(".internal/audit-logs" not in r.path for r in results)

    async def test_reingest_unchanged(self, tmp_path):
        """Re-ingest should skip unchanged files."""
        # Must use file-backed DB so state persists across calls
        db = str(tmp_path / "test.db")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "a.md").write_text(
            "# Guide\n\nInstallation instructions for gnosis-mcp documentation server configuration."
        )
        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")

        r1 = await ingest_path(cfg, str(tmp_path / "docs"))
        assert any(r.action == "ingested" for r in r1)

        r2 = await ingest_path(cfg, str(tmp_path / "docs"))
        assert all(r.action == "unchanged" for r in r2)

    async def test_force_reingest(self, tmp_path):
        """--force flag re-ingests even unchanged files."""
        db = str(tmp_path / "test.db")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "a.md").write_text(
            "# Guide\n\nInstallation instructions for gnosis-mcp documentation server configuration."
        )
        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")

        await ingest_path(cfg, str(tmp_path / "docs"))
        r2 = await ingest_path(cfg, str(tmp_path / "docs"), force=True)
        assert any(r.action == "ingested" for r in r2)

    async def test_dry_run(self, tmp_docs):
        cfg = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        results = await ingest_path(cfg, str(tmp_docs), dry_run=True)
        dry = [r for r in results if r.action == "dry-run"]
        assert len(dry) >= 2

    async def test_ingest_keeps_h1_title_and_intro_content(self, tmp_path):
        """End-to-end: the H1 is the doc title and the intro text is stored.

        Regression: `get_doc` reported the first H2 ("Installation") as the
        title of a document titled "Alpha Guide", and the intro paragraph was
        not in the database at all.
        """
        db = str(tmp_path / "test.db")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "alpha.md").write_text(
            "# Alpha Guide\n\n"
            "Intro paragraph with the unique phrase zeta-nine.\n\n"
            "## Installation\n\nInstallation steps for the documentation server."
        )
        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")
        await ingest_path(cfg, str(tmp_path / "docs"))

        from gnosis_mcp.backend import create_backend

        backend = create_backend(cfg)
        await backend.startup()
        try:
            rows = await backend.get_doc("alpha.md")
        finally:
            await backend.shutdown()

        assert rows[0]["title"] == "Alpha Guide"
        assert any("unique phrase zeta-nine" in r["content"] for r in rows)


# ---------------------------------------------------------------------------
# diff_path (async integration)
# ---------------------------------------------------------------------------


def _make_pdf(text: str) -> bytes:
    """Build a minimal one-page PDF whose bytes are not valid UTF-8.

    Real PDFs are binary (the ``%âãÏÓ`` marker, CRLF terminators, compressed
    streams). That matters for change detection: `ingest` used to hash the raw
    bytes while `diff` hashed the UTF-8-decoded text, and those two inputs only
    differ for files like this one.
    """
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length "
        + str(len(stream)).encode()
        + b">>\r\nstream\r\n"
        + stream
        + b"\r\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out = bytearray(b"%PDF-1.4\r\n%\xe2\xe3\xcf\xd3\r\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\r\n" % i + obj + b"\r\nendobj\r\n"
    startxref = len(out)
    out += b"xref\r\n0 %d\r\n0000000000 65535 f \r\n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \r\n" % offset
    out += b"trailer\r\n<</Size %d/Root 1 0 R>>\r\nstartxref\r\n%d\r\n%%%%EOF\r\n" % (
        len(objects) + 1,
        startxref,
    )
    return bytes(out)


class TestDiffPath:
    async def test_diff_all_new(self, tmp_path):
        """diff_path with empty DB (schema initialized) should show all files as new."""
        db = str(tmp_path / "test.db")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "a.md").write_text(
            "# Guide\n\nInstallation instructions for gnosis-mcp documentation server configuration."
        )
        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")
        # Init schema so diff_path has tables to query
        from gnosis_mcp.backend import create_backend

        b = create_backend(cfg)
        await b.startup()
        await b.init_schema()
        await b.shutdown()

        diff = await diff_path(cfg, str(tmp_path / "docs"))
        assert len(diff["new"]) == 1
        assert len(diff["unchanged"]) == 0

    async def test_diff_all_unchanged(self, tmp_path):
        """After ingest, diff should show all unchanged."""
        db = str(tmp_path / "test.db")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "a.md").write_text(
            "# Guide\n\nInstallation instructions for gnosis-mcp documentation server configuration."
        )
        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")

        await ingest_path(cfg, str(tmp_path / "docs"))
        diff = await diff_path(cfg, str(tmp_path / "docs"))
        assert len(diff["unchanged"]) == 1
        assert len(diff["new"]) == 0

    async def test_diff_ignores_crawled_and_git_history(self, tmp_path):
        """Crawled URLs and git-history pseudo-paths must not appear in `deleted`.

        Regression: pre-fix, `diff <local-path>` reported every stored crawled
        URL as "deleted from disk" because the file-existence check ran against
        them too. diff should only reason about local-filesystem docs.
        """
        db = str(tmp_path / "test.db")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "a.md").write_text(
            "# Guide\n\nInstallation instructions for gnosis-mcp documentation server."
        )
        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")
        from gnosis_mcp.backend import create_backend

        backend = create_backend(cfg)
        await backend.startup()
        await backend.init_schema()
        # Seed a crawled URL and a git-history pseudo-path alongside the real file
        await backend.upsert_doc(
            "https://example.com/docs/api", ["Crawled content"], title="API", category="web"
        )
        await backend.upsert_doc(
            "git-history/src/foo.py", ["commit msg"], title="foo.py", category="git-history"
        )
        await backend.shutdown()

        await ingest_path(cfg, str(tmp_path / "docs"))
        diff = await diff_path(cfg, str(tmp_path / "docs"))
        # Local file stays unchanged, neither URL nor git-history leaks into deleted
        assert diff["deleted"] == []
        assert diff["unchanged"] == ["a.md"]

    async def test_diff_modified(self, tmp_path):
        """Modified file detected after content change."""
        db = str(tmp_path / "test.db")
        (tmp_path / "docs").mkdir()
        doc = tmp_path / "docs" / "a.md"
        doc.write_text(
            "# Guide\n\nOriginal installation instructions for gnosis-mcp documentation server."
        )
        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")

        await ingest_path(cfg, str(tmp_path / "docs"))
        doc.write_text(
            "# Guide\n\nModified installation instructions for gnosis-mcp documentation server."
        )
        diff = await diff_path(cfg, str(tmp_path / "docs"))
        assert len(diff["modified"]) == 1

    async def test_diff_and_ingest_agree_on_binary_pdf(self, tmp_path):
        """A non-UTF-8 PDF must not be reported modified forever.

        Regression: `ingest_path` hashed PDFs as raw bytes while `diff_path`
        hashed their decoded text, so the stored digest could never match and
        `gnosis-mcp diff` printed `paper.pdf (modified)` even right after a
        clean re-ingest reported it unchanged.
        """
        pytest.importorskip("pypdf")
        db = str(tmp_path / "test.db")
        docs = tmp_path / "docs"
        docs.mkdir()
        pdf = docs / "paper.pdf"
        pdf_bytes = _make_pdf("Gnosis retrieval verification phrase zeta-nine-unique")
        # The mismatch only exists for bytes that a UTF-8 decode would alter
        roundtripped = pdf_bytes.decode("utf-8", errors="replace").encode(
            "utf-8", errors="replace"
        )
        assert roundtripped != pdf_bytes
        pdf.write_bytes(pdf_bytes)
        (docs / "guide.md").write_text(
            "# Guide\n\nInstallation instructions for gnosis-mcp documentation server."
        )
        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")

        first = await ingest_path(cfg, str(docs))
        assert {r.path: r.action for r in first} == {
            "guide.md": "ingested",
            "paper.pdf": "ingested",
        }

        # Re-ingest and diff agree: neither format looks changed.
        again = await ingest_path(cfg, str(docs))
        assert all(r.action == "unchanged" for r in again)
        diff = await diff_path(cfg, str(docs))
        assert diff["modified"] == []
        assert diff["unchanged"] == ["guide.md", "paper.pdf"]

        # A real change is still detected, by both entry points.
        pdf.write_bytes(_make_pdf("Replacement verification phrase eta-two-different"))
        diff = await diff_path(cfg, str(docs))
        assert diff["modified"] == ["paper.pdf"]
        changed = await ingest_path(cfg, str(docs))
        assert {r.path: r.action for r in changed}["paper.pdf"] == "ingested"
        diff = await diff_path(cfg, str(docs))
        assert diff["modified"] == []


# ---------------------------------------------------------------------------
# extract_content_links
# ---------------------------------------------------------------------------


class TestExtractContentLinks:
    def test_markdown_links(self):
        md = "Check [Setup](guides/setup.md) and [Overview](../overview.md) for details."
        result = extract_content_links(md)
        assert "guides/setup.md" in result
        assert "../overview.md" in result

    def test_wikilinks(self):
        md = "See [[setup.md]] and [[guides/overview.md]] for more."
        result = extract_content_links(md)
        assert "setup.md" in result
        assert "guides/overview.md" in result

    def test_urls_skipped(self):
        md = "Visit [Docs](https://example.com/docs.md) for info."
        result = extract_content_links(md)
        assert result == []

    def test_dedup(self):
        md = "See [A](setup.md) and [B](setup.md) again."
        result = extract_content_links(md)
        assert result == ["setup.md"]

    def test_globs_skipped(self):
        md = "See [all](src/*.md) files."
        result = extract_content_links(md)
        assert result == []

    def test_frontmatter_excluded(self):
        md = "---\ntitle: Test\nrelates_to: other.md\n---\nSee [Guide](guide.md)."
        result = extract_content_links(md)
        assert result == ["guide.md"]
        assert "other.md" not in result

    def test_empty(self):
        md = "No links here."
        result = extract_content_links(md)
        assert result == []

    def test_anchor_and_title_kept(self):
        md = 'See [run](setup.md#run) and [install](install.md "Install guide").'
        result = extract_content_links(md)
        assert result == ["setup.md", "install.md"]

    def test_resolved_against_source_dir(self):
        md = "See [arch](../arch/overview.md), [setup](setup.md) and [[notes/todo.md]]."
        result = extract_content_links(md, source_path="guides/install.md")
        # Markdown links resolve like a renderer would; wikilinks are unchanged.
        assert result == ["arch/overview.md", "guides/setup.md", "notes/todo.md"]

    def test_link_above_root_dropped(self):
        md = "See [outside](../../elsewhere.md)."
        result = extract_content_links(md, source_path="guides/install.md")
        assert result == []


class TestContentLinksIngest:
    async def test_relative_links_stored_as_document_paths(self, tmp_path):
        """Body links are stored as the root-relative paths documents use."""
        db = str(tmp_path / "test.db")
        docs_dir = tmp_path / "docs"
        (docs_dir / "guides").mkdir(parents=True)
        (docs_dir / "arch").mkdir()
        body = "This paragraph is long enough to be kept as a chunk of the document.\n"
        (docs_dir / "guides" / "install.md").write_text(
            "# Install\n\n"
            + body
            + "See [architecture](../arch/overview.md) and [setup](setup.md#run).\n"
        )
        (docs_dir / "guides" / "setup.md").write_text("# Setup\n\n" + body)
        (docs_dir / "arch" / "overview.md").write_text(
            "# Overview\n\n" + body + 'Read [install](../guides/install.md "Install").\n'
        )

        cfg = GnosisMcpConfig(database_url=db, backend="sqlite")
        await ingest_path(cfg, str(docs_dir))

        from gnosis_mcp.backend import create_backend

        backend = create_backend(cfg)
        await backend.startup()
        try:
            rows = await backend._db.execute_fetchall(
                "SELECT source_path, target_path FROM documentation_links "
                "WHERE relation_type = 'content_link'"
            )
            related = await backend.get_related("arch/overview.md")
        finally:
            await backend.shutdown()

        assert {(r[0], r[1]) for r in rows} == {
            ("guides/install.md", "arch/overview.md"),
            ("guides/install.md", "guides/setup.md"),
            ("arch/overview.md", "guides/install.md"),
        }
        assert {(r["related_path"], r["direction"]) for r in related} == {
            ("guides/install.md", "incoming"),
            ("guides/install.md", "outgoing"),
        }


class TestContentLinkEdgeCases:
    def test_root_relative_link_kept_when_only_that_file_exists(self):
        known = {"guides/setup.md", "guides/i.md"}
        md = "[a](guides/setup.md) [b](setup.md)"
        assert extract_content_links(md, "guides/i.md", known) == ["guides/setup.md"]
        assert extract_content_links("[a](guides/new.md)", "guides/i.md", known) == [
            "guides/guides/new.md"
        ]

    def test_self_link_skipped(self):
        assert extract_content_links("[me](i.md#top)", source_path="guides/i.md") == []

    def test_other_url_schemes_skipped(self):
        md = "[a](ftp://h/x.md) [b](mailto:a@b.md) [c](HTTPS://h/x.md)"
        assert extract_content_links(md, source_path="g/i.md") == []

    def test_local_file_named_like_http_kept(self):
        assert extract_content_links("[a](./http-api.md)", source_path="i.md") == ["http-api.md"]

    def test_repeated_openers_are_linear(self):
        import time

        start = time.perf_counter()
        for opener in ("[x](", "[", "](", '[x](.md "'):
            assert extract_content_links(opener * 50_000, source_path="g/i.md") == []
        assert time.perf_counter() - start < 5
