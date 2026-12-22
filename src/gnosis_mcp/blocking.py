"""Run CPU-bound local ONNX inference off the event loop.

`embed_texts(provider="local", ...)` and `Reranker.score()` both run
onnxruntime CPU inference. Called directly, that runs wherever the caller
runs — including on an asyncio event loop, where it blocks every other
in-flight request for its full duration. This module centralises the
offload: a shared semaphore bounds how many inference runs execute
concurrently (each ONNX session already fans out across intra-op threads —
see `rerank.py`), and an optional timeout turns a stuck call into a clean
failure instead of an indefinite hang.

Extracted from `server.py` (2026-09-23) so the fix for a hung embed call
didn't grow an already-oversized file further.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable, TypeVar

__all__ = ["run_bounded", "embed_local", "embed_query", "search_auto_embedded"]

log = logging.getLogger("gnosis_mcp")

T = TypeVar("T")

# Bounds concurrent CPU-bound local ONNX inference (embedding + reranking).
_LOCAL_INFERENCE_SEMAPHORE = asyncio.Semaphore(2)


async def run_bounded(fn: Callable[..., T], *args, timeout: float | None = None, **kwargs) -> T:
    """Run a blocking callable in a thread, bounded by the shared semaphore.

    `timeout` (seconds) wraps the call in `asyncio.wait_for` and raises
    `TimeoutError` on expiry; omit it to wait indefinitely.
    """
    async with _LOCAL_INFERENCE_SEMAPHORE:
        coro = asyncio.to_thread(fn, *args, **kwargs)
        if timeout is None:
            return await coro
        return await asyncio.wait_for(coro, timeout=timeout)


async def embed_local(texts: list[str], cfg) -> list[list[float]]:
    """Run local ONNX embedding off the event loop, bounded and time-boxed.

    Used by `search_docs` (query auto-embed, MMR doc re-embed) and
    `get_context` (topic auto-embed) — all three used to call
    `embed_texts(provider="local", ...)` directly on the event loop, which
    blocked every other in-flight MCP request (including a bare
    `initialize` from a different session) for the duration of the call.
    """
    from gnosis_mcp.embed import embed_texts

    return await run_bounded(
        embed_texts,
        texts,
        provider="local",
        model=cfg.embed_model,
        dim=cfg.embed_dim,
        pooling=cfg.embed_pooling,
        timeout=cfg.embed_timeout,
    )


async def embed_query(text: str, cfg) -> list[float] | None:
    """Embed one search query with the configured provider, or return None.

    Shared by `search_docs`, `get_context` and the REST search and context
    endpoints. `local` runs through `embed_local`; a remote provider runs its
    blocking HTTP request in a thread, time-boxed by `embed_timeout`.
    `embed_query_prefix` is prepended to the query only, never to stored
    chunks. Any failure (missing extra, network error, wrong model name)
    returns None, so the caller degrades to keyword-only search instead of
    failing the request.
    """
    provider = cfg.embed_provider
    if not provider:
        return None
    text = cfg.embed_query_prefix + text
    try:
        if provider == "local":
            vectors = await embed_local([text], cfg)
        else:
            from gnosis_mcp.embed import embed_texts

            vectors = await asyncio.wait_for(
                asyncio.to_thread(
                    embed_texts,
                    [text],
                    provider=provider,
                    model=cfg.embed_model,
                    api_key=cfg.embed_api_key,
                    url=cfg.embed_url,
                    dimensions=cfg.embed_dimensions,
                    timeout=cfg.embed_timeout,
                ),
                timeout=cfg.embed_timeout,
            )
    except ImportError:
        return None  # [embeddings] not installed
    except Exception as exc:
        log.warning("Query embedding failed (%s); falling back to keyword search", exc)
        return None
    return vectors[0] if vectors else None


async def search_auto_embedded(
    backend, query: str, cfg, **kwargs
) -> tuple[list[dict], list[float] | None]:
    """Run `backend.search` with a query vector embedded here, not by the caller.

    A vector whose size differs from the stored column makes the backend raise
    (the default SQLite index is 384-dim, `text-embedding-3-small` returns
    1536). The caller never asked for that vector, so the search is repeated
    by keyword instead of failing.

    Returns the results and the vector that ranked them, None for keyword-only.
    """
    vector = await embed_query(query, cfg)
    if vector is not None:
        try:
            return await backend.search(query, query_embedding=vector, **kwargs), vector
        except Exception as exc:
            log.warning(
                "Hybrid search with a %d-dim query vector failed (%s); falling back to keyword "
                "search. Check that the embedding size matches the index.",
                len(vector),
                exc,
            )
    return await backend.search(query, query_embedding=None, **kwargs), None
