"""Tests for server helpers, MCP tools, resources, and webhook."""

import json
import urllib.request

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from gnosis_mcp import __version__
from gnosis_mcp.config import GnosisMcpConfig
from gnosis_mcp.db import AppContext
from gnosis_mcp.pg_backend import _row_count, _to_or_query
import gnosis_mcp.server as server_mod
from gnosis_mcp.server import (
    _apply_mmr,
    _collapse_by_doc,
    _notify_webhook,
    _split_chunks,
    delete_doc,
    get_context,
    get_doc,
    get_graph_stats,
    get_related,
    list_categories,
    list_docs,
    read_doc_resource,
    search_docs,
    search_git_history,
    update_metadata,
    upsert_doc,
)
from gnosis_mcp.sqlite_backend import SqliteBackend


class TestSplitChunks:
    def test_short_content_single_chunk(self):
        result = _split_chunks("Hello world", max_size=100)
        assert result == ["Hello world"]

    def test_splits_at_paragraph_boundary(self):
        content = "A" * 50 + "\n\n" + "B" * 50
        result = _split_chunks(content, max_size=60)
        assert len(result) == 2
        assert result[0] == "A" * 50
        assert result[1] == "B" * 50

    def test_multiple_chunks(self):
        paragraphs = ["Para " + str(i) + " " + "x" * 40 for i in range(10)]
        content = "\n\n".join(paragraphs)
        result = _split_chunks(content, max_size=100)
        assert len(result) > 1
        for chunk in result:
            assert len(chunk) <= 120  # some tolerance for boundary

    def test_empty_content(self):
        result = _split_chunks("", max_size=100)
        assert result == [""]

    def test_exact_boundary(self):
        content = "A" * 4000
        result = _split_chunks(content, max_size=4000)
        assert result == [content]

    def test_no_paragraph_breaks(self):
        content = "A" * 5000
        result = _split_chunks(content, max_size=4000)
        # No paragraph breaks means it falls through to single chunk
        assert len(result) == 1
        assert result[0] == content


class TestToOrQuery:
    def test_single_word_unchanged(self):
        assert _to_or_query("payment") == "payment"

    def test_multi_word_or_joined(self):
        assert _to_or_query("payment docker") == "payment or docker"

    def test_three_words(self):
        assert _to_or_query("a b c") == "a or b or c"

    def test_empty_string(self):
        assert _to_or_query("") == ""

    def test_whitespace_only(self):
        assert _to_or_query("   ") == "   "


class TestApplyMmr:
    """Pure-logic tests for the MMR helper — no DB, no embedder, controlled vectors."""

    def _build(self, n: int, aligned_axis: int = 0):
        """Make n unit vectors that point mostly along `aligned_axis`."""
        import numpy as np

        vecs = []
        for i in range(n):
            v = np.zeros(4, dtype=np.float32)
            v[aligned_axis] = 1.0
            # Jitter on a distinct axis per doc so they're not identical
            v[i % 4 + 1 if i % 4 + 1 < 4 else 0] = 0.1
            v = v / np.linalg.norm(v)
            vecs.append(v.tolist())
        return vecs

    def test_lambda_one_is_identity(self):
        """λ=1.0 → pure relevance → MMR returns the input order unchanged."""
        results = [{"id": 0, "content": "a"}, {"id": 1, "content": "b"}]
        q = [1.0, 0, 0, 0]
        docs = [[1.0, 0, 0, 0], [0.9, 0.1, 0, 0]]
        assert _apply_mmr(results, q, docs, 1.0) == results

    def test_lambda_zero_is_identity_also(self):
        """Our guard returns input when λ is at either extreme — documented behaviour."""
        results = [{"id": 0}, {"id": 1}]
        q = [1.0, 0, 0, 0]
        docs = [[1.0, 0, 0, 0], [0.5, 0.5, 0, 0]]
        assert _apply_mmr(results, q, docs, 0.0) == results

    def test_empty_and_singleton_passthrough(self):
        assert _apply_mmr([], [1.0, 0], [], 0.5) == []
        assert _apply_mmr([{"id": 0}], [1.0, 0], [[1.0, 0]], 0.5) == [{"id": 0}]

    def test_dimension_mismatch_passes_through(self):
        """Defensive: if doc_embeddings count != results count, MMR bails out."""
        results = [{"id": 0}, {"id": 1}, {"id": 2}]
        q = [1.0, 0]
        docs = [[1.0, 0], [0.5, 0.5]]  # 2 vecs, 3 results
        assert _apply_mmr(results, q, docs, 0.5) == results

    def test_diversity_promotes_differently_oriented_doc(self):
        """With λ=0.3 (diversity-heavy), a less-relevant but orthogonal doc
        should be picked before a near-duplicate of the top hit."""
        results = [
            {"id": 0, "content": "very-relevant"},
            {"id": 1, "content": "relevant-duplicate"},
            {"id": 2, "content": "orthogonal-but-still-relevant"},
        ]
        q = [1.0, 0, 0, 0]
        docs = [
            [1.0, 0, 0, 0],  # top relevance
            [0.99, 0.01, 0, 0],  # near-duplicate of doc 0
            [0.6, 0, 0.8, 0],  # less relevant but diverse
        ]
        import numpy as np

        docs = [(np.array(v) / np.linalg.norm(v)).tolist() for v in docs]
        ordered = _apply_mmr(results, q, docs, lambda_=0.3)
        ids = [r["id"] for r in ordered]
        assert ids[0] == 0  # first pick always max relevance
        # Orthogonal (id=2) should come before near-duplicate (id=1) with low λ
        assert ids.index(2) < ids.index(1)

    def test_zero_query_vector_passes_through(self):
        """Degenerate all-zero query vector — bail out rather than divide by zero."""
        results = [{"id": 0}, {"id": 1}]
        q = [0.0, 0.0, 0.0, 0.0]
        docs = [[1.0, 0, 0, 0], [0.0, 1.0, 0, 0]]
        assert _apply_mmr(results, q, docs, 0.5) == results


class TestCollapseByDoc:
    def test_preserves_highest_scoring_per_doc(self):
        """First occurrence (highest score in incoming order) wins per file_path."""
        rows = [
            {"file_path": "a.md", "score": 10, "content": "first-a"},
            {"file_path": "b.md", "score": 9, "content": "first-b"},
            {"file_path": "a.md", "score": 8, "content": "second-a"},
            {"file_path": "c.md", "score": 7, "content": "first-c"},
            {"file_path": "b.md", "score": 6, "content": "second-b"},
        ]
        collapsed = _collapse_by_doc(rows)
        assert [r["file_path"] for r in collapsed] == ["a.md", "b.md", "c.md"]
        assert collapsed[0]["content"] == "first-a"

    def test_stable_on_empty(self):
        assert _collapse_by_doc([]) == []

    def test_missing_file_path_is_dropped(self):
        """Rows without a file_path key are filtered — defensive, shouldn't happen in practice."""
        rows = [{"file_path": "a.md"}, {"file_path": None}, {"no_path": True}]
        assert _collapse_by_doc(rows) == [{"file_path": "a.md"}]


class TestRowCount:
    def test_delete_status(self):
        assert _row_count("DELETE 5") == 5

    def test_update_status(self):
        assert _row_count("UPDATE 0") == 0

    def test_insert_status(self):
        assert _row_count("INSERT 0 3") == 3

    def test_empty_string(self):
        assert _row_count("") == 0

    def test_unexpected_format(self):
        assert _row_count("UNEXPECTED") == 0


# ---------------------------------------------------------------------------
# Fixtures for MCP tool/resource tests
# ---------------------------------------------------------------------------


@pytest.fixture
async def writable_ctx(tmp_path, monkeypatch):
    """Writable SQLite backend + patched _get_ctx for server tool tests."""
    config = GnosisMcpConfig(
        database_url=str(tmp_path / "server_test.db"),
        backend="sqlite",
        writable=True,
    )
    backend = SqliteBackend(config)
    await backend.startup()
    await backend.init_schema()
    ctx = AppContext(backend=backend, config=config)

    async def _mock_get_ctx():
        return ctx

    monkeypatch.setattr(server_mod, "_get_ctx", _mock_get_ctx)
    yield ctx
    await backend.shutdown()


@pytest.fixture
async def readonly_ctx(tmp_path, monkeypatch):
    """Read-only SQLite backend + patched _get_ctx for write-gate tests."""
    config = GnosisMcpConfig(
        database_url=str(tmp_path / "server_test.db"),
        backend="sqlite",
        writable=False,
    )
    backend = SqliteBackend(config)
    await backend.startup()
    await backend.init_schema()
    ctx = AppContext(backend=backend, config=config)

    async def _mock_get_ctx():
        return ctx

    monkeypatch.setattr(server_mod, "_get_ctx", _mock_get_ctx)
    yield ctx
    await backend.shutdown()


# ---------------------------------------------------------------------------
# MCP Tool tests — search_docs
# ---------------------------------------------------------------------------


class TestSearchDocsTool:
    @pytest.mark.asyncio
    async def test_no_results(self, writable_ctx):
        result = await search_docs("nonexistent query xyz")
        data = json.loads(result)
        assert data == []

    @pytest.mark.asyncio
    async def test_with_results(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "test.md",
            ["Gnosis documentation server for searching knowledge bases"],
            title="Test",
            category="guides",
        )
        result = await search_docs("gnosis documentation")
        data = json.loads(result)
        assert len(data) >= 1
        assert data[0]["file_path"] == "test.md"
        assert "score" in data[0]
        assert "content_preview" in data[0]

    @pytest.mark.asyncio
    async def test_search_stats_tracked(self, writable_ctx):
        """Search stats counters should track total/misses/mode."""
        server_mod._search_stats["total"] = 0
        server_mod._search_stats["misses"] = 0
        server_mod._search_stats["keyword"] = 0

        await search_docs("nonexistent xyz")
        assert server_mod._search_stats["total"] == 1
        assert server_mod._search_stats["misses"] == 1
        assert server_mod._search_stats["keyword"] == 1

        await writable_ctx.backend.upsert_doc(
            "stats-test.md",
            ["Content about search stats tracking"],
            title="Stats",
            category="test",
        )
        await search_docs("search stats")
        assert server_mod._search_stats["total"] == 2
        assert server_mod._search_stats["misses"] == 1  # only first was a miss

    @pytest.mark.asyncio
    async def test_miss_is_logged_with_empty_path(self, writable_ctx):
        """A search that matched nothing still writes an access-log row.

        It is the only row that records demand the corpus could not satisfy:
        the query is kept with an empty `file_path`, which `usage` ranks as a
        miss and top-accessed skips.
        """
        await search_docs("nonexistent query xyz")

        rows = await writable_ctx.backend._db.execute_fetchall(
            "SELECT file_path, tool, query, tokens_returned FROM search_access_log"
        )
        assert [tuple(r) for r in rows] == [("", "search_docs", "nonexistent query xyz", 0)]

    @pytest.mark.asyncio
    async def test_limit_respected(self, writable_ctx):
        for i in range(6):
            await writable_ctx.backend.upsert_doc(
                f"doc{i}.md",
                [f"Content about testing topic number {i}"],
                title=f"Doc {i}",
                category="test",
            )
        result = await search_docs("testing", limit=3)
        data = json.loads(result)
        assert len(data) <= 3

    @pytest.mark.asyncio
    async def test_rerank_without_extra_returns_unranked(self, writable_ctx, monkeypatch):
        """If rerank=True but [reranking] missing, search still succeeds."""
        await writable_ctx.backend.upsert_doc(
            "a.md", ["Alpha content about search"], title="A", category="g"
        )
        await writable_ctx.backend.upsert_doc(
            "b.md", ["Beta content about search"], title="B", category="g"
        )

        def _raise_import(*_a, **_kw):
            raise ImportError("reranker not installed")

        monkeypatch.setattr("gnosis_mcp.rerank.get_reranker", _raise_import, raising=False)
        result = await search_docs("search", limit=2, rerank=True)
        data = json.loads(result)
        # Results come back regardless; no crash.
        assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_local_embed_does_not_block_event_loop(self, writable_ctx, monkeypatch):
        """A slow local embed call must not stall other concurrent coroutines.

        Regression for a hang where `embed_texts(provider="local", ...)` ran
        synchronously on the event loop: one slow/stuck embed blocked every
        other in-flight MCP request (even a bare `initialize` from another
        session) behind it. `_embed_local` now offloads the call via
        `asyncio.to_thread`, so a coroutine scheduled concurrently must be
        able to finish its own short sleep well before the slow embed call
        returns, instead of being starved until the blocking call is done.
        """
        import asyncio
        import time

        import gnosis_mcp.embed as embed_mod

        object.__setattr__(writable_ctx.config, "embed_provider", "local")

        def _slow_embed(texts, **_kwargs):
            time.sleep(0.3)  # simulates a stuck/slow onnxruntime call
            return [[0.1] * 384 for _ in texts]

        monkeypatch.setattr(embed_mod, "embed_texts", _slow_embed)

        loop = asyncio.get_event_loop()
        other_done_at = None

        async def _other_work():
            nonlocal other_done_at
            await asyncio.sleep(0.05)
            other_done_at = loop.time()

        other = asyncio.create_task(_other_work())
        await search_docs("anything", limit=1)
        search_done_at = loop.time()
        await other

        assert other_done_at is not None
        assert other_done_at < search_done_at - 0.1, (
            "a concurrent coroutine was starved while the local embed ran — "
            "the embed call is blocking the event loop again"
        )

    @pytest.mark.asyncio
    async def test_local_embed_timeout_degrades_to_keyword_search(self, writable_ctx, monkeypatch):
        """A stuck local embed times out and search_docs still returns results."""
        import time

        import gnosis_mcp.embed as embed_mod

        object.__setattr__(writable_ctx.config, "embed_provider", "local")
        object.__setattr__(writable_ctx.config, "embed_timeout", 1)
        await writable_ctx.backend.upsert_doc(
            "a.md", ["Alpha content about search"], title="A", category="g"
        )

        def _stuck_embed(texts, **_kwargs):
            time.sleep(1.5)  # longer than embed_timeout, short enough to keep the test fast
            return [[0.1, 0.2, 0.3] for _ in texts]

        monkeypatch.setattr(embed_mod, "embed_texts", _stuck_embed)

        result = await search_docs("search", limit=2)
        data = json.loads(result)
        assert isinstance(data, list)
        assert any("a.md" in r.get("file_path", "") for r in data)


class TestSearchDocsNoiseExclusion:
    """`search_docs` drops git-history/ by default (GNOSIS_MCP_SEARCH_EXCLUDE_PREFIXES)
    so commit messages cannot bury the curated corpus — while leaving them
    reachable by the two routes that exist to ask for them."""

    @pytest.mark.asyncio
    async def test_excludes_git_history_by_default(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "git-history/abc.md",
            ["Widget frobnication commit message about the frobnicator"],
            title="Git history for abc",
            category="git-history",
        )
        await writable_ctx.backend.upsert_doc(
            "curated/guide.md",
            ["Widget frobnication guide explaining the frobnicator"],
            title="Frobnicator guide",
            category="guides",
        )

        result = await search_docs("frobnication")
        paths = {d["file_path"] for d in json.loads(result)}
        assert "curated/guide.md" in paths
        assert "git-history/abc.md" not in paths

    @pytest.mark.asyncio
    async def test_explicit_category_still_reaches_git_history(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "git-history/abc.md",
            ["Widget frobnication commit message about the frobnicator"],
            title="Git history for abc",
            category="git-history",
        )

        result = await search_docs("frobnication", category="git-history")
        paths = {d["file_path"] for d in json.loads(result)}
        assert "git-history/abc.md" in paths

    @pytest.mark.asyncio
    async def test_search_git_history_tool_still_finds_it(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "git-history/abc.md",
            ["Widget frobnication commit message about the frobnicator"],
            title="Git history for abc",
            category="git-history",
        )

        data = json.loads(await search_git_history("frobnication"))
        assert len(data) >= 1
        assert data[0]["file_path"] == "git-history/abc.md"

    @pytest.mark.asyncio
    async def test_empty_prefixes_restore_the_old_behaviour(self, tmp_path, monkeypatch):
        # The filter is config-driven, so emptying it must return the unfiltered
        # list — that is the escape hatch's whole purpose. The config is a frozen
        # dataclass, so this builds its own rather than editing the fixture's.
        config = GnosisMcpConfig(
            database_url=str(tmp_path / "no_exclude.db"),
            backend="sqlite",
            writable=True,
            search_exclude_prefixes=(),
        )
        backend = SqliteBackend(config)
        await backend.startup()
        await backend.init_schema()
        ctx = AppContext(backend=backend, config=config)

        async def _mock_get_ctx():
            return ctx

        monkeypatch.setattr(server_mod, "_get_ctx", _mock_get_ctx)
        try:
            await backend.upsert_doc(
                "git-history/abc.md",
                ["Widget frobnication commit message about the frobnicator"],
                title="Git history for abc",
                category="git-history",
            )

            result = await search_docs("frobnication")
            paths = {d["file_path"] for d in json.loads(result)}
            assert "git-history/abc.md" in paths
        finally:
            await backend.shutdown()


# ---------------------------------------------------------------------------
# MCP Tool tests — get_doc
# ---------------------------------------------------------------------------


class TestGetDocTool:
    @pytest.mark.asyncio
    async def test_not_found(self, writable_ctx):
        with pytest.raises(ToolError) as excinfo:
            await get_doc("nonexistent.md")
        data = json.loads(str(excinfo.value))
        assert "error" in data

    @pytest.mark.asyncio
    async def test_returns_content(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "hello.md", ["Hello world content"], title="Hello", category="test"
        )
        result = await get_doc("hello.md")
        data = json.loads(result)
        assert data["title"] == "Hello"
        assert "Hello world content" in data["content"]

    @pytest.mark.asyncio
    async def test_max_length_truncates(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "long.md", ["A" * 500], title="Long", category="test"
        )
        result = await get_doc("long.md", max_length=50)
        data = json.loads(result)
        assert data["truncated"] is True
        assert len(data["content"]) <= 60  # 50 + "..."


# ---------------------------------------------------------------------------
# MCP Tool tests — get_related
# ---------------------------------------------------------------------------


class TestGetRelatedTool:
    @pytest.mark.asyncio
    async def test_no_links(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "solo.md", ["Solo document"], title="Solo", category="test"
        )
        result = await get_related("solo.md")
        data = json.loads(result)
        assert isinstance(data, list)
        assert data == []

    @pytest.mark.asyncio
    async def test_depth_never_returns_fewer_rows(self, writable_ctx):
        """Through the tool, depth=2 is a superset of depth=1."""
        backend = writable_ctx.backend
        for path in ("a.md", "b.md", "c.md"):
            await backend.upsert_doc(path, [f"{path} body"], title=path, category="test")
        # a <-> b, then b -> c: hop 2 adds a document while hop 1 already returns
        # two rows for the same neighbour (one per direction).
        await backend.insert_links("a.md", ["b.md"], relation_type="relates_to")
        await backend.insert_links("b.md", ["a.md"], relation_type="relates_to")
        await backend.insert_links("b.md", ["c.md"], relation_type="content_link")

        d1 = json.loads(await get_related("a.md", depth=1))
        d2 = json.loads(await get_related("a.md", depth=2))

        def edges(rows):
            return {(r["related_path"], r["relation_type"], r["direction"]) for r in rows}

        assert len(d2) >= len(d1)
        assert edges(d1) <= edges(d2)
        assert "c.md" in {r["related_path"] for r in d2}


# ---------------------------------------------------------------------------
# MCP Tool tests — get_context
# ---------------------------------------------------------------------------


class TestGetContextTool:
    @pytest.mark.asyncio
    async def test_empty_no_access(self, writable_ctx):
        result = await get_context()
        data = json.loads(result)
        assert data["docs"] == []
        assert "stats" in data
        assert "total_docs" in data["stats"]

    @pytest.mark.asyncio
    async def test_with_topic(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "test.md",
            ["Getting started with gnosis documentation system"],
            title="Getting Started",
            category="guides",
        )
        result = await get_context(topic="gnosis documentation")
        data = json.loads(result)
        assert len(data["docs"]) >= 1
        assert "summary" in data["docs"][0]
        assert "file_path" in data["docs"][0]

    @pytest.mark.asyncio
    async def test_topic_auto_embeds(self, writable_ctx, monkeypatch):
        """A topic is embedded and passed through, exactly as search_docs does.

        Keyword-only search returned [] for natural-language topics — the way
        the argument is documented and used.
        """
        import gnosis_mcp.embed as embed_mod

        calls = {}

        async def _spy_search(query, **kwargs):
            calls["query"] = query
            calls.update(kwargs)
            return []

        def _fake_embed(texts, **kwargs):
            calls["embedded"] = texts
            return [[0.1, 0.2, 0.3]]

        monkeypatch.setattr(writable_ctx.backend, "search", _spy_search)
        monkeypatch.setattr(embed_mod, "embed_texts", _fake_embed)
        object.__setattr__(writable_ctx.config, "embed_provider", "local")

        topic = "how does the file watcher re-ingest changed files"
        await get_context(topic=topic)

        assert calls["embedded"] == [topic]
        assert calls["query_embedding"] == [0.1, 0.2, 0.3]

    @pytest.mark.asyncio
    async def test_without_topic_uses_access_log(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "popular.md",
            ["Popular document content about billing"],
            title="Popular",
            category="guides",
        )
        await writable_ctx.backend.log_access("popular.md", tool="get_doc")
        await writable_ctx.backend.log_access("popular.md", tool="get_doc")
        result = await get_context()
        data = json.loads(result)
        assert len(data["docs"]) >= 1
        assert data["docs"][0]["file_path"] == "popular.md"
        assert data["docs"][0]["access_count"] >= 2

    @pytest.mark.asyncio
    async def test_stats_included(self, writable_ctx):
        result = await get_context()
        data = json.loads(result)
        assert "stats" in data
        assert "total_docs" in data["stats"]
        assert "total_chunks" in data["stats"]
        assert "categories" in data["stats"]


# ---------------------------------------------------------------------------
# MCP Tool tests — write gate
# ---------------------------------------------------------------------------


class TestWriteGate:
    @pytest.mark.asyncio
    async def test_upsert_blocked(self, readonly_ctx):
        with pytest.raises(ToolError) as excinfo:
            await upsert_doc("test.md", "content")
        data = json.loads(str(excinfo.value))
        assert "error" in data
        assert "GNOSIS_MCP_WRITABLE" in data["error"]

    @pytest.mark.asyncio
    async def test_delete_blocked(self, readonly_ctx):
        with pytest.raises(ToolError) as excinfo:
            await delete_doc("test.md")
        data = json.loads(str(excinfo.value))
        assert "error" in data
        assert "GNOSIS_MCP_WRITABLE" in data["error"]

    @pytest.mark.asyncio
    async def test_update_metadata_blocked(self, readonly_ctx):
        with pytest.raises(ToolError) as excinfo:
            await update_metadata("test.md", title="New")
        data = json.loads(str(excinfo.value))
        assert "error" in data
        assert "GNOSIS_MCP_WRITABLE" in data["error"]


# ---------------------------------------------------------------------------
# MCP Tool tests — upsert_doc
# ---------------------------------------------------------------------------


class TestUpsertDocTool:
    @pytest.mark.asyncio
    async def test_upsert_creates_doc(self, writable_ctx):
        result = await upsert_doc("new.md", "# Title\n\nContent here")
        data = json.loads(result)
        assert data["action"] == "upserted"
        assert data["path"] == "new.md"
        assert data["chunks"] >= 1

    @pytest.mark.asyncio
    async def test_auto_extracts_title(self, writable_ctx):
        await upsert_doc("titled.md", "# My Title\n\nBody text")
        result = await get_doc("titled.md")
        data = json.loads(result)
        assert data["title"] == "My Title"

    @pytest.mark.asyncio
    async def test_embeddings_count_mismatch(self, writable_ctx):
        with pytest.raises(ToolError) as excinfo:
            await upsert_doc(
                "bad.md",
                "Short content",
                embeddings=[[0.1, 0.2], [0.3, 0.4]],  # 2 embeddings for 1 chunk
            )
        data = json.loads(str(excinfo.value))
        assert "error" in data
        assert "Embeddings count" in data["error"]


# ---------------------------------------------------------------------------
# MCP Tool tests — delete_doc
# ---------------------------------------------------------------------------


class TestDeleteDocTool:
    @pytest.mark.asyncio
    async def test_delete_existing(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "to_delete.md", ["Content"], title="Del", category="test"
        )
        result = await delete_doc("to_delete.md")
        data = json.loads(result)
        assert data["action"] == "deleted"
        assert data["chunks_deleted"] >= 1

    @pytest.mark.asyncio
    async def test_delete_nonexistent(self, writable_ctx):
        with pytest.raises(ToolError) as excinfo:
            await delete_doc("nope.md")
        data = json.loads(str(excinfo.value))
        assert "error" in data


# ---------------------------------------------------------------------------
# MCP Tool tests — update_metadata
# ---------------------------------------------------------------------------


class TestUpdateMetadataTool:
    @pytest.mark.asyncio
    async def test_update_title(self, writable_ctx):
        await writable_ctx.backend.upsert_doc("meta.md", ["Content"], title="Old", category="test")
        result = await update_metadata("meta.md", title="New Title")
        data = json.loads(result)
        assert data["action"] == "metadata_updated"
        assert data["chunks_updated"] >= 1

    @pytest.mark.asyncio
    async def test_no_fields_error(self, writable_ctx):
        with pytest.raises(ToolError) as excinfo:
            await update_metadata("meta.md")
        data = json.loads(str(excinfo.value))
        assert "error" in data
        assert "No fields to update" in data["error"]

    @pytest.mark.asyncio
    async def test_nonexistent_path(self, writable_ctx):
        with pytest.raises(ToolError) as excinfo:
            await update_metadata("missing.md", title="X")
        data = json.loads(str(excinfo.value))
        assert "error" in data


# ---------------------------------------------------------------------------
# MCP Resources
# ---------------------------------------------------------------------------


class TestListDocsResource:
    @pytest.mark.asyncio
    async def test_empty(self, writable_ctx):
        result = await list_docs()
        data = json.loads(result)
        assert data == []

    @pytest.mark.asyncio
    async def test_with_doc(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "res.md", ["Resource content"], title="Res", category="test"
        )
        result = await list_docs()
        data = json.loads(result)
        assert len(data) >= 1


class TestReadDocResource:
    @pytest.mark.asyncio
    async def test_not_found(self, writable_ctx):
        with pytest.raises(ToolError) as excinfo:
            await read_doc_resource("nope.md")
        data = json.loads(str(excinfo.value))
        assert "error" in data

    @pytest.mark.asyncio
    async def test_returns_content(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "readable.md", ["Readable content"], title="R", category="test"
        )
        result = await read_doc_resource("readable.md")
        assert "Readable content" in result


class TestListCategoriesResource:
    @pytest.mark.asyncio
    async def test_empty(self, writable_ctx):
        result = await list_categories()
        data = json.loads(result)
        assert data == []

    @pytest.mark.asyncio
    async def test_with_categories(self, writable_ctx):
        await writable_ctx.backend.upsert_doc("a.md", ["Alpha"], title="A", category="guides")
        await writable_ctx.backend.upsert_doc("b.md", ["Beta"], title="B", category="reference")
        result = await list_categories()
        data = json.loads(result)
        categories = {r["category"] for r in data}
        assert "guides" in categories
        assert "reference" in categories


# ---------------------------------------------------------------------------
# MCP Tool tests — search_git_history
# ---------------------------------------------------------------------------


class TestSearchGitHistoryTool:
    @pytest.mark.asyncio
    async def test_empty_query_error(self, writable_ctx):
        with pytest.raises(ToolError) as excinfo:
            await search_git_history("")
        data = json.loads(str(excinfo.value))
        assert "error" in data
        assert "Empty query" in data["error"]

    @pytest.mark.asyncio
    async def test_no_results(self, writable_ctx):
        result = await search_git_history("nonexistent commit xyz")
        data = json.loads(result)
        assert data == []

    @pytest.mark.asyncio
    async def test_searches_git_history_category(self, writable_ctx):
        # Insert a doc in git-history category
        await writable_ctx.backend.upsert_doc(
            "git-history/src/main.py",
            ["## 2026-02-20\n\nAuthor: Alice <alice@test.com>\n\nRefactored main module"],
            title="Git history for src/main.py",
            category="git-history",
        )
        # Insert a doc in a different category — should NOT appear
        await writable_ctx.backend.upsert_doc(
            "guides/main.md",
            ["Refactored main module guide"],
            title="Main guide",
            category="guides",
        )
        result = await search_git_history("refactored main")
        data = json.loads(result)
        assert len(data) >= 1
        assert all("git-history" in d["file_path"] for d in data)

    @pytest.mark.asyncio
    async def test_author_filter(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "git-history/a.py",
            ["## 2026-02-20\n\nAuthor: Alice <alice@test.com>\n\nFixed bug in a.py"],
            title="Git history for a.py",
            category="git-history",
        )
        await writable_ctx.backend.upsert_doc(
            "git-history/b.py",
            ["## 2026-02-20\n\nAuthor: Bob <bob@test.com>\n\nFixed bug in b.py"],
            title="Git history for b.py",
            category="git-history",
        )
        result = await search_git_history("fixed bug", author="Alice")
        data = json.loads(result)
        # Only Alice's result should appear
        for item in data:
            assert item["file_path"] == "git-history/a.py"

    @pytest.mark.asyncio
    async def test_file_path_filter(self, writable_ctx):
        await writable_ctx.backend.upsert_doc(
            "git-history/src/app.py",
            ["## 2026-02-20\n\nAdded feature to app"],
            title="Git history for src/app.py",
            category="git-history",
        )
        await writable_ctx.backend.upsert_doc(
            "git-history/src/util.py",
            ["## 2026-02-20\n\nAdded feature to util"],
            title="Git history for src/util.py",
            category="git-history",
        )
        result = await search_git_history("added feature", file_path="app.py")
        data = json.loads(result)
        for item in data:
            assert "app.py" in item["file_path"]


# ---------------------------------------------------------------------------
# Webhook notification
# ---------------------------------------------------------------------------


class TestNotifyWebhook:
    @pytest.mark.asyncio
    async def test_no_url_is_noop(self):
        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        backend = SqliteBackend(config)
        ctx = AppContext(backend=backend, config=config)
        # Should not raise
        await _notify_webhook(ctx, "upsert", "test.md")

    @pytest.mark.asyncio
    async def test_posts_payload(self, monkeypatch):
        config = GnosisMcpConfig(
            database_url=":memory:",
            backend="sqlite",
            webhook_url="http://localhost:9999/hook",
            webhook_allow_private=True,
        )
        backend = SqliteBackend(config)
        ctx = AppContext(backend=backend, config=config)

        captured = {}

        def mock_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["data"] = json.loads(req.data)

            class Resp:
                def read(self):
                    return b""

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

            return Resp()

        monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)
        await _notify_webhook(ctx, "upsert", "doc.md")

        assert captured["url"] == "http://localhost:9999/hook"
        assert captured["data"]["action"] == "upsert"
        assert captured["data"]["path"] == "doc.md"
        assert "timestamp" in captured["data"]

    @pytest.mark.asyncio
    async def test_error_swallowed(self, monkeypatch):
        config = GnosisMcpConfig(
            database_url=":memory:",
            backend="sqlite",
            webhook_url="http://localhost:9999/hook",
            webhook_allow_private=True,
        )
        backend = SqliteBackend(config)
        ctx = AppContext(backend=backend, config=config)

        def mock_urlopen(req, timeout=None):
            raise ConnectionError("refused")

        monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)
        # Should not raise
        await _notify_webhook(ctx, "delete", "doc.md")

    @pytest.mark.asyncio
    async def test_refuses_private_address_by_default(self, monkeypatch):
        config = GnosisMcpConfig(
            database_url=":memory:",
            backend="sqlite",
            webhook_url="http://127.0.0.1:9999/hook",
        )
        backend = SqliteBackend(config)
        ctx = AppContext(backend=backend, config=config)

        called = {"n": 0}

        def mock_urlopen(req, timeout=None):
            called["n"] += 1

            class Resp:
                def read(self):
                    return b""

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

            return Resp()

        monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)
        await _notify_webhook(ctx, "upsert", "doc.md")
        assert called["n"] == 0, "Expected webhook POST to be refused for private address"


# ---------------------------------------------------------------------------
# MCP Tool tests — get_graph_stats
# ---------------------------------------------------------------------------


class TestGetGraphStatsTool:
    @pytest.mark.asyncio
    async def test_empty_graph_stats(self, writable_ctx):
        result = await get_graph_stats()
        data = json.loads(result)
        assert data["total_docs"] == 0
        assert data["total_edges"] == 0
        assert data["orphans"] == []
        assert data["hubs"] == []

    @pytest.mark.asyncio
    async def test_graph_stats_with_data(self, writable_ctx):
        await writable_ctx.backend.upsert_doc("a.md", ["A"], title="A", category="test")
        await writable_ctx.backend.upsert_doc("b.md", ["B"], title="B", category="test")
        await writable_ctx.backend.insert_links("a.md", ["b.md"])
        result = await get_graph_stats()
        data = json.loads(result)
        assert data["total_edges"] == 1
        assert len(data["hubs"]) > 0


class TestClientNeutralProtocolSurface:
    """What any MCP client sees — not just Claude Code.

    These pin the four things a second client cannot be expected to work around:
    the version we advertise, the initialize instructions, a failure that reports
    itself as a failure, and a tool list that matches what can actually succeed.
    """

    def test_server_info_reports_our_version(self):
        """FastMCP never forwards a version, so the low-level server fell back to
        the installed `mcp` SDK's version and every client saw `1.27.0`."""
        options = server_mod.mcp._mcp_server.create_initialization_options()
        assert options.server_version == __version__

    def test_initialize_carries_instructions(self):
        options = server_mod.mcp._mcp_server.create_initialization_options()
        assert options.instructions
        assert "search_docs" in options.instructions

    def test_fail_raises_tool_error_carrying_the_payload(self):
        with pytest.raises(ToolError) as excinfo:
            server_mod._fail(error="boom", hint="try again")
        assert json.loads(str(excinfo.value)) == {"error": "boom", "hint": "try again"}

    def test_write_tools_are_the_three_documented_ones(self):
        assert server_mod._WRITE_TOOLS == ("upsert_doc", "delete_doc", "update_metadata")

    def test_lifespan_wrapper_is_the_mounted_one(self):
        """Write-tool gating rides the lifespan, so the wrapper must be installed."""
        assert server_mod.mcp.settings.lifespan is server_mod._lifespan

    def test_client_name_is_none_without_a_session(self):
        """In-process callers have no session; the helper must degrade, not raise."""
        assert server_mod._client_name() is None


# ---------------------------------------------------------------------------
# Query embedding through a remote (OpenAI-compatible / Ollama) provider
# ---------------------------------------------------------------------------


def _use_remote_provider(ctx, **overrides):
    values = {
        "embed_provider": "custom",
        "embed_model": "remote-model",
        "embed_url": "http://embedder.local/v1/embeddings",
        "embed_api_key": "k",
        "embed_dimensions": 1024,
        "embed_query_prefix": "Instruct: find docs\nQuery:",
    }
    values.update(overrides)
    for key, value in values.items():
        object.__setattr__(ctx.config, key, value)


class TestRemoteQueryEmbedding:
    @pytest.mark.asyncio
    async def test_search_docs_embeds_query_with_remote_provider(self, writable_ctx, monkeypatch):
        """A remote provider embeds the query too, not only the stored chunks.

        Before, only `local` auto-embedded queries; with a remote provider the
        documents had vectors but every search silently ran keyword-only.
        """
        import gnosis_mcp.embed as embed_mod

        calls = {}

        async def _spy_search(query, **kwargs):
            calls.update(kwargs)
            return []

        def _fake_embed(texts, **kwargs):
            calls["embedded"] = texts
            calls["embed_kwargs"] = kwargs
            return [[0.1, 0.2, 0.3]]

        monkeypatch.setattr(writable_ctx.backend, "search", _spy_search)
        monkeypatch.setattr(embed_mod, "embed_texts", _fake_embed)
        _use_remote_provider(writable_ctx)

        await search_docs("where is the retry queue documented")

        assert calls["embedded"] == [
            "Instruct: find docs\nQuery:where is the retry queue documented"
        ]
        assert calls["embed_kwargs"]["provider"] == "custom"
        assert calls["embed_kwargs"]["model"] == "remote-model"
        assert calls["embed_kwargs"]["url"] == "http://embedder.local/v1/embeddings"
        assert calls["embed_kwargs"]["api_key"] == "k"
        assert calls["embed_kwargs"]["dimensions"] == 1024
        assert calls["query_embedding"] == [0.1, 0.2, 0.3]

    @pytest.mark.asyncio
    async def test_remote_failure_degrades_to_keyword_search(self, writable_ctx, monkeypatch):
        import urllib.error

        import gnosis_mcp.embed as embed_mod

        calls = {}

        async def _spy_search(query, **kwargs):
            calls.update(kwargs)
            return []

        def _boom(texts, **kwargs):
            raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(writable_ctx.backend, "search", _spy_search)
        monkeypatch.setattr(embed_mod, "embed_texts", _boom)
        _use_remote_provider(writable_ctx)

        assert json.loads(await search_docs("anything")) == []
        assert calls["query_embedding"] is None

    @pytest.mark.asyncio
    async def test_caller_supplied_embedding_wins(self, writable_ctx, monkeypatch):
        import gnosis_mcp.embed as embed_mod

        calls = {}

        async def _spy_search(query, **kwargs):
            calls.update(kwargs)
            return []

        def _fail(texts, **kwargs):
            raise AssertionError("must not embed when the caller passed a vector")

        monkeypatch.setattr(writable_ctx.backend, "search", _spy_search)
        monkeypatch.setattr(embed_mod, "embed_texts", _fail)
        _use_remote_provider(writable_ctx)

        await search_docs("anything", query_embedding=[0.9, 0.8])
        assert calls["query_embedding"] == [0.9, 0.8]

    @pytest.mark.asyncio
    async def test_get_context_topic_embeds_with_remote_provider(self, writable_ctx, monkeypatch):
        import gnosis_mcp.embed as embed_mod

        calls = {}

        async def _spy_search(query, **kwargs):
            calls.update(kwargs)
            return []

        def _fake_embed(texts, **kwargs):
            calls["embedded"] = texts
            return [[0.4, 0.5]]

        monkeypatch.setattr(writable_ctx.backend, "search", _spy_search)
        monkeypatch.setattr(embed_mod, "embed_texts", _fake_embed)
        _use_remote_provider(writable_ctx, embed_query_prefix="")

        await get_context(topic="how does the cache expire")

        assert calls["embedded"] == ["how does the cache expire"]
        assert calls["query_embedding"] == [0.4, 0.5]

    @pytest.mark.asyncio
    async def test_vector_of_the_wrong_size_degrades_to_keyword_search(
        self, writable_ctx, monkeypatch
    ):
        """A provider whose vectors do not fit the index must not break every search."""
        import gnosis_mcp.embed as embed_mod

        seen = []

        async def _strict_search(query, *, query_embedding=None, **kwargs):
            seen.append(query_embedding)
            if query_embedding is not None:
                raise RuntimeError("Dimension mismatch: expected 384, got 1536")
            return []

        monkeypatch.setattr(writable_ctx.backend, "search", _strict_search)
        monkeypatch.setattr(embed_mod, "embed_texts", lambda texts, **kw: [[0.1] * 1536])
        _use_remote_provider(writable_ctx)

        assert json.loads(await search_docs("anything")) == []
        assert seen[0] is not None and seen[1] is None
        await get_context(topic="anything")
        assert seen[2] is not None and seen[3] is None
