"""Tests for embedding provider abstraction (no API calls required)."""

import json
import urllib.request
from unittest.mock import AsyncMock, MagicMock

import pytest

from gnosis_mcp import __version__
from gnosis_mcp.config import GnosisMcpConfig
from gnosis_mcp.embed import (
    EmbedResult,
    _build_request_ollama,
    _build_request_openai,
    _parse_response_ollama,
    _parse_response_openai,
    contextual_header,
    embed_pending,
    embed_texts,
    get_provider_url,
)


class TestGetProviderUrl:
    def test_openai_default(self):
        assert get_provider_url("openai") == "https://api.openai.com/v1/embeddings"

    def test_ollama_default(self):
        assert get_provider_url("ollama") == "http://localhost:11434/api/embed"

    def test_custom_url_overrides(self):
        url = "https://my-server.com/embed"
        assert get_provider_url("openai", url) == url
        assert get_provider_url("ollama", url) == url
        assert get_provider_url("custom", url) == url

    def test_custom_without_url_raises(self):
        with pytest.raises(ValueError, match="No default URL"):
            get_provider_url("custom")

    def test_unknown_provider_without_url_raises(self):
        with pytest.raises(ValueError, match="No default URL"):
            get_provider_url("unknown")


class TestBuildRequestOpenai:
    def test_payload_format(self):
        req = _build_request_openai(
            ["hello", "world"],
            "text-embedding-3-small",
            "sk-test",
            "https://api.openai.com/v1/embeddings",
        )
        payload = json.loads(req.data)
        assert payload["input"] == ["hello", "world"]
        assert payload["model"] == "text-embedding-3-small"

    def test_auth_header(self):
        req = _build_request_openai(
            ["text"], "model", "sk-abc123", "https://api.openai.com/v1/embeddings"
        )
        assert req.get_header("Authorization") == "Bearer sk-abc123"

    def test_no_auth_header_when_no_key(self):
        req = _build_request_openai(
            ["text"], "model", None, "https://api.openai.com/v1/embeddings"
        )
        assert req.get_header("Authorization") is None

    def test_content_type(self):
        req = _build_request_openai(
            ["text"], "model", None, "https://api.openai.com/v1/embeddings"
        )
        assert req.get_header("Content-type") == "application/json"

    def test_user_agent_identifies_client(self):
        req = _build_request_openai(
            ["text"], "model", None, "https://api.openai.com/v1/embeddings"
        )
        assert req.get_header("User-agent") == f"gnosis-mcp/{__version__}"

    def test_custom_provider_uses_client_user_agent(self):
        req = _build_request_openai(
            ["text"], "model", None, "https://inference.example/v1/embeddings"
        )
        assert req.get_header("User-agent") == f"gnosis-mcp/{__version__}"

    def test_method_is_post(self):
        req = _build_request_openai(
            ["text"], "model", None, "https://api.openai.com/v1/embeddings"
        )
        assert req.method == "POST"


class TestBuildRequestOllama:
    def test_payload_format(self):
        req = _build_request_ollama(
            ["hello", "world"], "nomic-embed-text", "http://localhost:11434/api/embed"
        )
        payload = json.loads(req.data)
        assert payload["model"] == "nomic-embed-text"
        assert payload["input"] == ["hello", "world"]

    def test_no_auth_header(self):
        req = _build_request_ollama(["text"], "model", "http://localhost:11434/api/embed")
        assert req.get_header("Authorization") is None

    def test_content_type(self):
        req = _build_request_ollama(["text"], "model", "http://localhost:11434/api/embed")
        assert req.get_header("Content-type") == "application/json"


class TestParseResponseOpenai:
    def test_standard_format(self):
        data = {
            "data": [
                {"embedding": [0.1, 0.2, 0.3], "index": 0},
                {"embedding": [0.4, 0.5, 0.6], "index": 1},
            ]
        }
        result = _parse_response_openai(data)
        assert len(result) == 2
        assert result[0] == [0.1, 0.2, 0.3]
        assert result[1] == [0.4, 0.5, 0.6]

    def test_single_embedding(self):
        data = {"data": [{"embedding": [1.0, 2.0]}]}
        result = _parse_response_openai(data)
        assert result == [[1.0, 2.0]]

    def test_empty_data(self):
        data = {"data": []}
        result = _parse_response_openai(data)
        assert result == []


class TestParseResponseOllama:
    def test_standard_format(self):
        data = {"embeddings": [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]}
        result = _parse_response_ollama(data)
        assert len(result) == 2
        assert result[0] == [0.1, 0.2, 0.3]
        assert result[1] == [0.4, 0.5, 0.6]

    def test_single_embedding(self):
        data = {"embeddings": [[1.0, 2.0]]}
        result = _parse_response_ollama(data)
        assert result == [[1.0, 2.0]]

    def test_empty_embeddings(self):
        data = {"embeddings": []}
        result = _parse_response_ollama(data)
        assert result == []


class TestEmbedTexts:
    def test_empty_texts_returns_empty(self):
        result = embed_texts([], "openai")
        assert result == []

    def test_openai_request_format(self, monkeypatch):
        """Verify embed_texts sends correct request to OpenAI."""
        captured = {}

        def mock_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["payload"] = json.loads(req.data)
            captured["headers"] = dict(req.headers)

            class MockResponse:
                def read(self):
                    return json.dumps({"data": [{"embedding": [0.1, 0.2], "index": 0}]}).encode()

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

            return MockResponse()

        monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

        result = embed_texts(["test text"], "openai", "text-embedding-3-small", "sk-key")
        assert result == [[0.1, 0.2]]
        assert captured["url"] == "https://api.openai.com/v1/embeddings"
        assert captured["payload"]["input"] == ["test text"]
        assert captured["payload"]["model"] == "text-embedding-3-small"

    def test_ollama_request_format(self, monkeypatch):
        """Verify embed_texts sends correct request to Ollama."""
        captured = {}

        def mock_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["payload"] = json.loads(req.data)

            class MockResponse:
                def read(self):
                    return json.dumps({"embeddings": [[0.3, 0.4]]}).encode()

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

            return MockResponse()

        monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

        result = embed_texts(["test"], "ollama", "nomic-embed-text")
        assert result == [[0.3, 0.4]]
        assert captured["url"] == "http://localhost:11434/api/embed"
        assert captured["payload"]["model"] == "nomic-embed-text"

    def test_custom_provider_uses_openai_format(self, monkeypatch):
        """Custom provider uses OpenAI-compatible request/response format."""
        captured = {}

        def mock_urlopen(req, timeout=None):
            captured["url"] = req.full_url

            class MockResponse:
                def read(self):
                    return json.dumps({"data": [{"embedding": [0.5, 0.6], "index": 0}]}).encode()

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

            return MockResponse()

        monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

        result = embed_texts(["test"], "custom", "my-model", url="https://custom.api/embed")
        assert result == [[0.5, 0.6]]
        assert captured["url"] == "https://custom.api/embed"

    def test_http_error_propagates(self, monkeypatch):
        """HTTP errors from the provider should propagate to the caller."""

        def mock_urlopen(req, timeout=None):
            raise urllib.request.URLError("Connection refused")

        monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

        with pytest.raises(urllib.request.URLError, match="Connection refused"):
            embed_texts(["test"], "openai", "model", "key")

    def test_multiple_texts_batch(self, monkeypatch):
        """Verify multiple texts are sent in a single batch."""

        def mock_urlopen(req, timeout=None):
            payload = json.loads(req.data)
            n = len(payload["input"])

            class MockResponse:
                def read(self):
                    return json.dumps(
                        {"data": [{"embedding": [float(i)], "index": i} for i in range(n)]}
                    ).encode()

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

            return MockResponse()

        monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

        result = embed_texts(["a", "b", "c"], "openai", "model", "key")
        assert len(result) == 3
        assert result[0] == [0.0]
        assert result[1] == [1.0]
        assert result[2] == [2.0]

    def test_local_provider_delegates(self, monkeypatch):
        """local provider delegates to LocalEmbedder via get_embedder."""
        mock_embedder = MagicMock()
        mock_embedder.embed.return_value = [[0.1, 0.2, 0.3]]

        monkeypatch.setattr(
            "gnosis_mcp.local_embed.get_embedder",
            lambda model=None, dim=None: mock_embedder,
        )

        # Clear cached module reference so re-import picks up monkeypatched version
        import gnosis_mcp.local_embed as le_mod

        monkeypatch.setattr(le_mod, "get_embedder", lambda model=None, dim=None: mock_embedder)

        result = embed_texts(["test"], "local", "test-model", dim=384)
        assert result == [[0.1, 0.2, 0.3]]
        mock_embedder.embed.assert_called_once_with(["test"])


class TestEmbedResult:
    def test_fields(self):
        r = EmbedResult(embedded=10, total_null=15, errors=2)
        assert r.embedded == 10
        assert r.total_null == 15
        assert r.errors == 2

    def test_total_failure_when_nothing_embedded(self):
        """Provider unreachable: work to do, none of it done."""
        assert EmbedResult(embedded=0, total_null=30, errors=30).total_failure

    def test_partial_failure_is_not_total(self):
        """Some chunks through: worth a warning, not a failed run."""
        assert not EmbedResult(embedded=17, total_null=41, errors=24).total_failure

    def test_full_success_is_not_failure(self):
        assert not EmbedResult(embedded=41, total_null=41, errors=0).total_failure

    def test_nothing_to_embed_is_not_failure(self):
        """No pending chunks is a no-op, not an error."""
        assert not EmbedResult(embedded=0, total_null=0, errors=0).total_failure


class TestEmbedPending:
    @pytest.mark.asyncio
    async def test_dry_run_counts_pending(self, monkeypatch):
        """dry_run returns count without actually embedding."""
        mock_backend = AsyncMock()
        mock_backend.count_pending_embeddings.return_value = 42
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: mock_backend)

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        result = await embed_pending(config=config, dry_run=True)

        assert result.total_null == 42
        assert result.embedded == 0
        assert result.errors == 0
        mock_backend.get_pending_embeddings.assert_not_called()

    @pytest.mark.asyncio
    async def test_zero_pending_returns_early(self, monkeypatch):
        """When no chunks have NULL embeddings, skip batch loop."""
        mock_backend = AsyncMock()
        mock_backend.count_pending_embeddings.return_value = 0
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: mock_backend)

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        result = await embed_pending(config=config, provider="openai")

        assert result.total_null == 0
        assert result.embedded == 0
        mock_backend.get_pending_embeddings.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_loop_embeds_all(self, monkeypatch):
        """Batch loop processes all pending chunks."""
        mock_backend = AsyncMock()
        mock_backend.count_pending_embeddings.return_value = 2
        mock_backend.get_pending_embeddings.side_effect = [
            [
                {"id": 1, "content": "hello", "title": "Greeting", "file_path": "docs/greet.md"},
                {"id": 2, "content": "world", "title": "Planet", "file_path": "docs/planet.md"},
            ],
            [],  # second call returns empty → loop ends
        ]
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: mock_backend)
        monkeypatch.setattr(
            "gnosis_mcp.embed.embed_texts",
            lambda texts, provider, model, api_key, url, dim=None: [[0.1]] * len(texts),
        )

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        result = await embed_pending(config=config, provider="openai", model="test")

        assert result.embedded == 2
        assert result.total_null == 2
        assert result.errors == 0
        assert mock_backend.set_embedding.await_count == 2

    @pytest.mark.asyncio
    async def test_contextual_header_prepended_to_embed_text(self, monkeypatch):
        """Embedding text includes contextual header (Document + Section)."""
        mock_backend = AsyncMock()
        mock_backend.count_pending_embeddings.return_value = 1
        mock_backend.get_pending_embeddings.side_effect = [
            [
                {
                    "id": 1,
                    "content": "Some content",
                    "title": "Setup",
                    "file_path": "guides/setup.md",
                }
            ],
            [],
        ]
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: mock_backend)

        captured_texts = []

        def capture_embed(texts, provider, model, api_key, url, dim=None):
            captured_texts.extend(texts)
            return [[0.1]] * len(texts)

        monkeypatch.setattr("gnosis_mcp.embed.embed_texts", capture_embed)

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        await embed_pending(config=config, provider="openai", model="test")

        assert len(captured_texts) == 1
        assert captured_texts[0].startswith("Document: guides/setup.md | Section: Setup\n\n")
        assert captured_texts[0].endswith("Some content")

    @pytest.mark.asyncio
    async def test_batch_error_records_errors(self, monkeypatch):
        """When embed_texts raises, errors are counted and loop stops."""
        mock_backend = AsyncMock()
        mock_backend.count_pending_embeddings.return_value = 3
        mock_backend.get_pending_embeddings.return_value = [
            {"id": 1, "content": "a", "title": "T1", "file_path": "f1.md"},
            {"id": 2, "content": "b", "title": "T2", "file_path": "f2.md"},
            {"id": 3, "content": "c", "title": "T3", "file_path": "f3.md"},
        ]
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: mock_backend)

        def failing_embed(*args, **kwargs):
            raise RuntimeError("API error")

        monkeypatch.setattr("gnosis_mcp.embed.embed_texts", failing_embed)

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        result = await embed_pending(config=config, provider="openai", model="test")

        assert result.embedded == 0
        assert result.errors == 3
        mock_backend.set_embedding.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_shutdown_always_called(self, monkeypatch):
        """Backend shutdown is called even if an error occurs."""
        mock_backend = AsyncMock()
        mock_backend.count_pending_embeddings.side_effect = RuntimeError("DB down")
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: mock_backend)

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        with pytest.raises(RuntimeError, match="DB down"):
            await embed_pending(config=config, provider="openai")

        mock_backend.shutdown.assert_awaited_once()


class TestEmbedPendingSkipsBadChunks:
    """One chunk the provider cannot embed must not stop the chunks after it."""

    @staticmethod
    def _backend(pending: dict[int, str]) -> AsyncMock:
        backend = AsyncMock()
        backend.count_pending_embeddings.return_value = len(pending)

        async def get_pending(limit):
            return [
                {"id": i, "content": pending[i], "title": None, "file_path": f"f{i}.md"}
                for i in sorted(pending)[:limit]
            ]

        async def set_embedding(chunk_id, vector):
            pending.pop(chunk_id)

        backend.get_pending_embeddings.side_effect = get_pending
        backend.set_embedding.side_effect = set_embedding
        return backend

    @pytest.mark.asyncio
    async def test_bad_chunk_in_first_batch_is_skipped_and_the_rest_embedded(self, monkeypatch):
        pending = {1: "a", 2: "too long", 3: "c", 4: "d", 5: "e"}
        backend = self._backend(pending)
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: backend)

        def embed(texts, provider, model, api_key, url, dim=None):
            if any("too long" in t for t in texts):
                raise RuntimeError("timed out")
            return [[0.1]] * len(texts)

        monkeypatch.setattr("gnosis_mcp.embed.embed_texts", embed)

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        result = await embed_pending(config=config, provider="openai", model="m", batch_size=3)

        assert result.embedded == 4
        assert result.errors == 1
        assert list(pending) == [2]

    @pytest.mark.asyncio
    async def test_consecutive_failures_stop_the_run(self, monkeypatch):
        pending = {i: f"t{i}" for i in range(1, 11)}
        backend = self._backend(pending)
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: backend)
        calls = []

        def embed(texts, provider, model, api_key, url, dim=None):
            calls.append(len(texts))
            raise RuntimeError("connection refused")

        monkeypatch.setattr("gnosis_mcp.embed.embed_texts", embed)

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        result = await embed_pending(config=config, provider="openai", model="m", batch_size=10)

        # The batch, three chunks alone, then the probe that confirms the outage.
        assert calls == [10, 1, 1, 1, 1]
        assert result.embedded == 0
        assert result.errors == 3

    @pytest.mark.asyncio
    async def test_single_chunk_batch_is_not_sent_twice(self, monkeypatch):
        pending = {1: "too long", 2: "b", 3: "c"}
        backend = self._backend(pending)
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: backend)
        sent = []

        def embed(texts, provider, model, api_key, url, dim=None):
            sent.extend(texts)
            if any("too long" in t for t in texts):
                raise RuntimeError("timed out")
            return [[0.1]] * len(texts)

        monkeypatch.setattr("gnosis_mcp.embed.embed_texts", embed)

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        result = await embed_pending(config=config, provider="openai", model="m", batch_size=1)

        assert sum("too long" in t for t in sent) == 1
        assert result.embedded == 2
        assert result.errors == 1


class TestContextualHeader:
    def test_with_title_and_path(self):
        result = contextual_header("guides/setup.md", "Installation")
        assert result == "Document: guides/setup.md | Section: Installation\n\n"

    def test_with_none_title(self):
        result = contextual_header("README.md", None)
        assert result == "Document: README.md\n\n"

    def test_with_empty_title(self):
        result = contextual_header("docs/api.md", "")
        assert result == "Document: docs/api.md\n\n"

    def test_with_url_path(self):
        result = contextual_header("https://docs.example.com/api", "Authentication")
        assert result == "Document: https://docs.example.com/api | Section: Authentication\n\n"

    def test_with_deep_section_path(self):
        result = contextual_header("arch/overview.md", "Components > Database")
        assert result == "Document: arch/overview.md | Section: Components > Database\n\n"


class TestEmbedDimensions:
    """`dimensions` is forwarded to OpenAI-compatible APIs only when configured."""

    def test_openai_request_sends_dimensions_when_set(self):
        req = _build_request_openai(["a"], "m", None, "https://x/embed", dimensions=1024)
        assert json.loads(req.data)["dimensions"] == 1024

    def test_openai_request_omits_dimensions_by_default(self):
        req = _build_request_openai(["a"], "m", None, "https://x/embed")
        assert "dimensions" not in json.loads(req.data)

    def test_embed_texts_forwards_dimensions(self, monkeypatch):
        captured = {}

        def mock_urlopen(req, timeout=None):
            captured["payload"] = json.loads(req.data)

            class MockResponse:
                def read(self):
                    return json.dumps({"data": [{"embedding": [0.5], "index": 0}]}).encode()

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

            return MockResponse()

        monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)

        embed_texts(["t"], "custom", "m", url="https://custom.api/embed", dimensions=256)
        assert captured["payload"]["dimensions"] == 256

    @pytest.mark.asyncio
    async def test_embed_pending_forwards_dimensions(self, monkeypatch):
        mock_backend = AsyncMock()
        mock_backend.count_pending_embeddings.return_value = 1
        mock_backend.get_pending_embeddings.side_effect = [
            [{"id": 1, "content": "c", "title": "T", "file_path": "a.md"}],
            [],
        ]
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: mock_backend)
        seen = {}

        def capture_embed(texts, provider, model, api_key, url, dim=None, dimensions=None):
            seen["dimensions"] = dimensions
            return [[0.1]] * len(texts)

        monkeypatch.setattr("gnosis_mcp.embed.embed_texts", capture_embed)

        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        await embed_pending(config=config, provider="custom", model="m", dimensions=1024)
        assert seen["dimensions"] == 1024


class TestApiKeyNeverQuoted:
    def test_surrounding_whitespace_trimmed(self):
        req = _build_request_openai(["a"], "m", "sk-test\n", "https://x/embed")
        assert req.get_header("Authorization") == "Bearer sk-test"

    def test_control_character_refused_without_quoting_the_key(self):
        with pytest.raises(ValueError) as exc:
            _build_request_openai(["a"], "m", "sk-\ntest", "https://x/embed")
        assert "sk-" not in str(exc.value)


class TestEmbedPendingBadRuns:
    @staticmethod
    async def _run(monkeypatch, embed, batch_size):
        pending = {i: f"bad{i}" if i in (4, 5, 6, 7) else f"ok{i}" for i in range(1, 13)}
        backend = TestEmbedPendingSkipsBadChunks._backend(pending)
        monkeypatch.setattr("gnosis_mcp.backend.create_backend", lambda cfg: backend)
        monkeypatch.setattr("gnosis_mcp.embed.embed_texts", embed)
        config = GnosisMcpConfig(database_url=":memory:", backend="sqlite")
        result = await embed_pending(
            config=config, provider="openai", model="m", batch_size=batch_size
        )
        return result, list(pending)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("batch_size", [1, 5, 50])
    async def test_adjacent_bad_chunks_do_not_look_like_an_outage(self, monkeypatch, batch_size):
        def embed(texts, provider, model, api_key, url, dim=None):
            if any("bad" in t for t in texts):
                raise RuntimeError("input too long")
            return [[0.1]] * len(texts)

        result, left = await self._run(monkeypatch, embed, batch_size)
        assert left == [4, 5, 6, 7]
        assert (result.embedded, result.errors) == (8, 4)

    @pytest.mark.asyncio
    async def test_empty_answer_counts_as_failure(self, monkeypatch):
        result, left = await self._run(monkeypatch, lambda *a, **k: [], 5)
        assert result.embedded == 0
        assert result.errors == 3
        assert len(left) == 12
