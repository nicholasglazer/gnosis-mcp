"""Embedding provider abstraction and NULL backfill for documentation chunks.

Supports: openai, ollama, custom OpenAI-compatible endpoints, and local ONNX.
Remote providers use stdlib (urllib.request). Local provider uses onnxruntime.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from dataclasses import dataclass

from gnosis_mcp import __version__

__all__ = ["embed_texts", "embed_pending", "get_provider_url", "contextual_header"]

log = logging.getLogger("gnosis_mcp")
_USER_AGENT = f"gnosis-mcp/{__version__}"
# After this many chunks in a row fail on their own, embed_pending asks the provider for a
# trivial embedding to tell an outage from a run of bad chunks.
_MAX_CONSECUTIVE_FAILURES = 3

# Default URLs per provider
_PROVIDER_URLS = {
    "openai": "https://api.openai.com/v1/embeddings",
    "ollama": "http://localhost:11434/api/embed",
}


@dataclass
class EmbedResult:
    """Result of an embed_pending run."""

    embedded: int
    total_null: int
    errors: int

    @property
    def total_failure(self) -> bool:
        """True when there were chunks to embed and none of them succeeded.

        Distinguished from a partial failure on purpose: some chunks failing is
        worth a warning, but zero out of N means the provider is unreachable or
        misconfigured, and the resulting index has no vectors at all.
        """
        return self.total_null > 0 and self.embedded == 0


def contextual_header(file_path: str, title: str | None) -> str:
    """Build a contextual header to prepend to chunk content before embedding.

    Embeds document path and section title into the text so the embedding
    captures hierarchical context, improving retrieval accuracy.
    """
    parts = [f"Document: {file_path}"]
    if title:
        parts.append(f"Section: {title}")
    return " | ".join(parts) + "\n\n"


def get_provider_url(provider: str, custom_url: str | None = None) -> str:
    """Get the API URL for a given provider."""
    if custom_url:
        return custom_url
    url = _PROVIDER_URLS.get(provider)
    if url is None:
        raise ValueError(f"No default URL for provider {provider!r}. Set GNOSIS_MCP_EMBED_URL.")
    return url


def _build_request_openai(
    texts: list[str],
    model: str,
    api_key: str | None,
    url: str,
    dimensions: int | None = None,
) -> urllib.request.Request:
    """Build an HTTP request for OpenAI-compatible embedding APIs."""
    body: dict = {"input": texts, "model": model}
    if dimensions:
        body["dimensions"] = dimensions
    payload = json.dumps(body).encode()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": _USER_AGENT,
    }
    if api_key:
        api_key = api_key.strip()
        # http.client rejects such a header with an error that quotes it in full,
        # which would put the key in the log.
        if not api_key.isprintable():
            raise ValueError("embedding API key contains control characters")
        headers["Authorization"] = f"Bearer {api_key}"
    return urllib.request.Request(url, data=payload, headers=headers, method="POST")


def _build_request_ollama(texts: list[str], model: str, url: str) -> urllib.request.Request:
    """Build an HTTP request for Ollama embedding API."""
    payload = json.dumps({"model": model, "input": texts}).encode()
    headers = {"Content-Type": "application/json"}
    return urllib.request.Request(url, data=payload, headers=headers, method="POST")


def _parse_response_openai(data: dict) -> list[list[float]]:
    """Parse embeddings from OpenAI-compatible response format.

    Expected: {"data": [{"embedding": [0.1, 0.2, ...]}, ...]}
    """
    return [item["embedding"] for item in data["data"]]


def _parse_response_ollama(data: dict) -> list[list[float]]:
    """Parse embeddings from Ollama response format.

    Expected: {"embeddings": [[0.1, 0.2, ...], ...]}
    """
    return data["embeddings"]


def embed_texts(
    texts: list[str],
    provider: str,
    model: str = "text-embedding-3-small",
    api_key: str | None = None,
    url: str | None = None,
    dim: int | None = None,
    pooling: str | None = None,
    dimensions: int | None = None,
    timeout: float = 120,
) -> list[list[float]]:
    """Embed a batch of texts using the specified provider.

    Args:
        texts: List of text strings to embed.
        provider: One of "openai", "ollama", "custom", "local".
        model: Model name for the embedding API.
        api_key: API key (required for openai, optional for others).
        url: Custom endpoint URL (overrides provider default).
        dim: Embedding dimension (used by local provider for Matryoshka truncation).
        pooling: Local provider only: "mean" (default) or "cls".
        dimensions: OpenAI-compatible providers only: requested output size,
            sent as the `dimensions` field. None sends nothing.
        timeout: Remote providers only: socket timeout in seconds.

    Returns:
        List of embedding vectors, one per input text.
    """
    if not texts:
        return []

    if provider == "local":
        from gnosis_mcp.local_embed import get_embedder

        embedder = get_embedder(model=model, dim=dim, **({"pooling": pooling} if pooling else {}))
        return embedder.embed(texts)

    endpoint = get_provider_url(provider, url)

    if provider == "ollama":
        req = _build_request_ollama(texts, model, endpoint)
    else:
        # openai and custom both use OpenAI-compatible format
        req = _build_request_openai(texts, model, api_key, endpoint, dimensions)

    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())

    if provider == "ollama":
        return _parse_response_ollama(data)
    else:
        return _parse_response_openai(data)


async def embed_pending(
    config,
    provider: str = "openai",
    model: str = "text-embedding-3-small",
    api_key: str | None = None,
    url: str | None = None,
    batch_size: int = 50,
    dry_run: bool = False,
    dim: int | None = None,
    pooling: str | None = None,
    dimensions: int | None = None,
) -> EmbedResult:
    """Find chunks with NULL embeddings and backfill them.

    Args:
        config: GnosisMcpConfig instance.
        provider: Embedding provider ("openai", "ollama", "custom").
        model: Model name for the embedding API.
        api_key: API key for the provider.
        url: Custom endpoint URL.
        batch_size: Number of chunks to embed per batch.
        dry_run: If True, count NULL embeddings without embedding them.

    Returns:
        EmbedResult with counts of embedded, total null, and errors.
    """
    from gnosis_mcp.backend import create_backend

    backend = create_backend(config)
    await backend.startup()
    try:
        total_null = await backend.count_pending_embeddings()

        if dry_run:
            return EmbedResult(embedded=0, total_null=total_null, errors=0)

        if total_null == 0:
            return EmbedResult(embedded=0, total_null=0, errors=0)

        def embed(texts: list[str]) -> list[list[float]]:
            vectors = embed_texts(
                texts,
                provider,
                model,
                api_key,
                url,
                dim=dim,
                **({"pooling": pooling} if pooling else {}),
                **({"dimensions": dimensions} if dimensions else {}),
            )
            if len(vectors) != len(texts):
                raise ValueError(
                    f"provider returned {len(vectors)} vectors for {len(texts)} texts"
                )
            return vectors

        def provider_answers() -> bool:
            try:
                embed(["ping"])
            except Exception:
                return False
            return True

        embedded = 0
        errors = 0
        # Chunks the provider refused or timed out on, alone. They keep a NULL embedding and
        # are left out for the rest of this run; the pending query returns them first every
        # time, so without this one bad chunk would stop every chunk after it.
        failed: set[int] = set()
        consecutive_failures = 0

        while True:
            rows = await backend.get_pending_embeddings(batch_size + len(failed))
            rows = [r for r in rows if r["id"] not in failed][:batch_size]
            if not rows:
                break

            ids = [r["id"] for r in rows]
            texts = [
                contextual_header(r["file_path"], r.get("title")) + r["content"] for r in rows
            ]

            try:
                vectors = embed(texts)
            except Exception:
                log.exception("Embedding batch failed (ids %d-%d)", ids[0], ids[-1])
            else:
                for row_id, vector in zip(ids, vectors):
                    await backend.set_embedding(row_id, vector)
                    embedded += 1
                consecutive_failures = 0
                continue

            # Retry the failed batch one chunk at a time. A one-chunk batch has just failed
            # alone, so it is not sent again.
            for row_id, text in zip(ids, texts):
                try:
                    if len(ids) == 1:
                        raise RuntimeError("single-chunk batch failed")
                    vector = embed([text])[0]
                except Exception as exc:
                    log.warning(
                        "Embedding chunk %d failed, skipping it in this run: %s", row_id, exc
                    )
                    failed.add(row_id)
                    errors += 1
                    consecutive_failures += 1
                    if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                        # Oversized chunks sit next to each other when they come from one
                        # document, so a run of failures alone does not mean an outage.
                        if not provider_answers():
                            log.error("The embedding provider does not answer, stopping")
                            return EmbedResult(
                                embedded=embedded, total_null=total_null, errors=errors
                            )
                        consecutive_failures = 0
                    continue
                await backend.set_embedding(row_id, vector)
                embedded += 1
                consecutive_failures = 0

        return EmbedResult(embedded=embedded, total_null=total_null, errors=errors)
    finally:
        await backend.shutdown()
