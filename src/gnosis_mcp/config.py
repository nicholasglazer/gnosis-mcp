"""Configuration via GNOSIS_MCP_* environment variables."""
# file-size: justified -- one frozen dataclass (every GNOSIS_MCP_* field, its
# env parsing, and its __post_init__ validation) is one concern; splitting the
# dataclass from its own validation/env-loading would scatter a single
# config contract across files.

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

# Valid SQL identifier: letters, digits, underscores. Qualified names allow dots.
__all__ = ["GnosisMcpConfig"]

_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*(\.[a-zA-Z_][a-zA-Z0-9_]*)*$")

_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_VALID_TRANSPORTS = ("stdio", "sse", "streamable-http")
_VALID_EMBED_PROVIDERS = ("openai", "ollama", "custom", "local")
_VALID_EMBED_POOLING = ("mean", "cls")
_VALID_BACKENDS = ("auto", "sqlite", "postgres")


def _validate_identifier(value: str, name: str) -> str:
    """Validate a SQL identifier to prevent injection via config values."""
    if not _IDENT_RE.match(value):
        raise ValueError(
            f"Invalid SQL identifier for {name}: {value!r}. "
            "Only letters, digits, underscores, and dots (for qualified names) are allowed."
        )
    return value


def _resolve_sqlite_path() -> str:
    """Resolve the default SQLite database path using XDG conventions."""
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        base = Path(xdg)
    else:
        base = Path.home() / ".local" / "share"
    return str(base / "gnosis-mcp" / "docs.db")


@dataclass(frozen=True)
class GnosisMcpConfig:
    """Immutable server configuration loaded from environment variables.

    All identifier fields (schema, table names, column names) are validated
    against SQL injection on construction.
    """

    database_url: str | None = None

    # Backend selection: "auto", "sqlite", "postgres"
    backend: str = "auto"

    schema: str = "public"
    chunks_table: str = "documentation_chunks"
    links_table: str = "documentation_links"
    search_function: str | None = None

    # Column name overrides for connecting to an existing table.
    # These do NOT affect `gnosis-mcp init-db` (which always creates standard column names).
    col_file_path: str = "file_path"
    col_title: str = "title"
    col_content: str = "content"
    col_chunk_index: str = "chunk_index"
    col_category: str = "category"
    col_audience: str = "audience"
    col_tags: str = "tags"
    col_embedding: str = "embedding"
    col_tsv: str = "tsv"

    # Link columns
    col_source_path: str = "source_path"
    col_target_path: str = "target_path"
    col_relation_type: str = "relation_type"

    # Pool settings (PostgreSQL only)
    pool_min: int = 1
    pool_max: int = 3

    # Schema settings — PostgreSQL `vector(N)` column width (pgvector). Match this to your
    # embedding provider's output dimension. Distinct from `embed_dim` which controls
    # runtime Matryoshka truncation for the local ONNX embedder.
    embedding_dim: int = 1536

    # Write mode (disabled by default -- read-only server)
    writable: bool = False

    # Webhook URL for doc change notifications (optional)
    webhook_url: str | None = None

    # Tuning knobs
    content_preview_chars: int = 200
    # Default 2000 chars (~600 tokens) — sits at the peak of the Feb 2026
    # chunking-size sweep on a real 558-doc developer-docs corpus: +3.0 nDCG@10
    # over the old 4000 default, same p95, ~20% slower ingest. Range tested:
    # 1000→0.8557, 1500→0.8529, 1800→0.8702, 2000→0.8702 (peak), 2200→0.8502,
    # 3000→0.8459, 4000→0.8407. See docs/bench-experiments-2026-04-18.md.
    chunk_size: int = 2000
    search_limit_max: int = 20
    webhook_timeout: int = 5

    # Safety caps
    max_doc_bytes: int = 50_000_000  # 50 MB per document
    max_query_chars: int = 10_000
    webhook_allow_private: bool = False  # allow POST to private/loopback addresses
    crawl_extract_timeout_s: int = 30  # per-page trafilatura extract timeout

    # Hybrid search tuning
    # RRF fusion constant (Cormack et al. 2009). 60 is the canonical default;
    # smaller values weight top-ranked items more aggressively.
    rrf_k: int = 60

    # Reranking (opt-in, requires [reranking] extra)
    rerank_enabled: bool = False
    # Must be a *cross-encoder* repo with an ONNX export. The previous default,
    # `onnx-community/ms-marco-MiniLM-L6-v2-ONNX`, does not exist — HuggingFace
    # answers 401 for every path, so enabling reranking could never work.
    # `cross-encoder/ms-marco-MiniLM-L6-v2` is the same MiniLM cross-encoder
    # (6 layers, Apache-2.0) that `rerank._DEFAULT_MODEL` and the benchmarks use.
    rerank_model: str = "cross-encoder/ms-marco-MiniLM-L6-v2"
    rerank_pool: int = 20  # fetch this many before reranking, return `limit` after

    # Search quality knobs.
    # `collapse_by_doc` post-processes top-K to keep at most one chunk per
    # distinct `file_path` (the highest-scoring one), which prevents a single
    # popular document from drowning the rest of the results. Opt-in default-
    # off so result shapes stay stable for existing callers.
    # `fts5_title_weight` / `fts5_content_weight` are the bm25() column weights
    # (SQLite's bm25 second+ args). Defaults preserve the previous hardcoded
    # 10:1 title-vs-content ratio; downstream users who want uniform FTS can
    # set both to 1.0.
    # `mmr_lambda` enables Maximal Marginal Relevance re-ranking on the top-K
    # candidates (Carbonell & Goldstein 1998). `1.0` = disabled (pure
    # relevance, current behaviour). `0.0` = pure diversity. `0.6` is the
    # community-default middle ground for dev-docs. Requires an active
    # embedder — falls back to original order on embedding failure.
    collapse_by_doc: bool = False
    fts5_title_weight: float = 10.0
    fts5_content_weight: float = 1.0
    mmr_lambda: float = 1.0

    # Paths (or path prefixes, root-relative, POSIX-separated) that `ingest`
    # skips entirely — for files that exist on disk but shouldn't be searchable
    # documentation (e.g. raw audit logs, generated full-text dumps). Applies
    # to `ingest_path`, `diff_path` and `prune_stale`'s notion of "on disk", so
    # an excluded file that was ingested before this was set gets pruned on the
    # next `prune` run. Empty tuple (default) excludes nothing.
    ingest_exclude: tuple[str, ...] = ()

    # Root-relative prefixes `search_docs` drops from its results when no
    # `category` is given, so the curated corpus is not buried under commit
    # messages. Read-time, not ingest-time, and deliberately so: the index of a
    # working repo already holds thousands of git-history pseudo-docs, and
    # `ingest_exclude` cannot retroactively remove what is there — it only stops
    # the next run adding more (and prunes on the next `prune`). This filter
    # works on the index as it stands today.
    #
    # `search_git_history` and an explicit `category=` both still reach commits,
    # so nothing becomes unreachable; only the default does.
    #
    # Distinct from `ingest_exclude` on purpose — the two answer different
    # questions ("what should be indexed" vs "what should a search show") and a
    # repo may legitimately want the commits indexed but not ranked.
    search_exclude_prefixes: tuple[str, ...] = ("git-history/",)

    # Embedding provider (Tier 2 sidecar)
    embed_provider: str | None = None  # "openai", "ollama", "custom", "local"
    embed_model: str = "text-embedding-3-small"
    embed_dim: int = (
        384  # Matryoshka truncation dim for local provider, sqlite-vec vec0 column width
    )
    embed_api_key: str | None = None
    embed_url: str | None = None  # custom endpoint or ollama override
    embed_batch_size: int = 50
    # Local provider only: how token vectors become one sentence vector.
    # "mean" (masked mean, the default; e5 / MiniLM / leaf) or "cls" (first
    # token; bge-m3 and the other BGE dense models are trained for it and lose
    # ranking quality under mean pooling).
    embed_pooling: str = "mean"
    # Max seconds a query-embedding call (local inference or a remote request)
    # may run off-loop before search_docs/get_context give up on it and degrade to
    # keyword-only search. Guards against onnxruntime stalling indefinitely
    # under host memory pressure (cgroup memory.high reclaim can block a
    # thread forever when the host is out of swap) instead of hanging every
    # concurrent MCP session behind it.
    embed_timeout: int = 15
    # OpenAI-compatible providers only: when set, sent as the request's
    # `dimensions` field, so a Matryoshka model (text-embedding-3-*,
    # Qwen3-Embedding) returns vectors that fit `embedding_dim`. Unset sends
    # nothing, as before.
    embed_dimensions: int | None = None
    # Prepended to search queries (never to stored chunks) before they are
    # embedded. Instruction-tuned embedders such as Qwen3-Embedding expect one.
    embed_query_prefix: str = ""

    # REST API (disabled by default)
    rest: bool = False

    # Access logging (tracks search_docs and get_doc usage for get_context)
    access_log: bool = True
    cors_origins: str | None = None  # comma-separated origins, or "*"
    api_key: str | None = None  # optional Bearer token auth

    # Server defaults
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        """Validate all SQL identifiers and tuning parameters after construction."""
        # Resolve backend from "auto"
        if self.backend == "auto":
            resolved = self._detect_backend()
            object.__setattr__(self, "backend", resolved)

        if self.backend not in ("sqlite", "postgres"):
            raise ValueError(
                f"GNOSIS_MCP_BACKEND must resolve to 'sqlite' or 'postgres', got {self.backend!r}"
            )

        # For sqlite, set default path if database_url is None
        if self.backend == "sqlite" and self.database_url is None:
            object.__setattr__(self, "database_url", _resolve_sqlite_path())

        # For postgres, database_url is required
        if self.backend == "postgres" and not self.database_url:
            raise ValueError("PostgreSQL backend requires GNOSIS_MCP_DATABASE_URL or DATABASE_URL")

        # MMR lambda must be in [0.0, 1.0]. Out-of-range values almost always
        # indicate a typo in the env var; fail loudly rather than silently
        # clamping, which would mask the mistake.
        if not (0.0 <= self.mmr_lambda <= 1.0):
            raise ValueError(f"GNOSIS_MCP_MMR_LAMBDA must be in [0.0, 1.0], got {self.mmr_lambda}")

        # Swap the OpenAI default embed model for the local one when provider=local
        # was set but no model was explicitly chosen. Without this, the server's
        # auto-embed path feeds "text-embedding-3-small" (an OpenAI name) into
        # LocalEmbedder, which tries to pull it from HuggingFace and 401s — the
        # exact failure every first-time user hits after wiring
        # GNOSIS_MCP_EMBED_PROVIDER=local.
        if self.embed_provider == "local" and self.embed_model == "text-embedding-3-small":
            object.__setattr__(self, "embed_model", "MongoDB/mdbr-leaf-ir")

        # Validate identifiers (relevant for both backends, harmless for SQLite)
        for table_name in self.chunks_tables:
            _validate_identifier(table_name, "chunks_table")

        identifiers = {
            "schema": self.schema,
            "links_table": self.links_table,
            "col_file_path": self.col_file_path,
            "col_title": self.col_title,
            "col_content": self.col_content,
            "col_chunk_index": self.col_chunk_index,
            "col_category": self.col_category,
            "col_audience": self.col_audience,
            "col_tags": self.col_tags,
            "col_embedding": self.col_embedding,
            "col_tsv": self.col_tsv,
            "col_source_path": self.col_source_path,
            "col_target_path": self.col_target_path,
            "col_relation_type": self.col_relation_type,
        }
        for name, value in identifiers.items():
            _validate_identifier(value, name)

        if self.search_function is not None:
            _validate_identifier(self.search_function, "search_function")

        # Validate tuning knobs
        if self.content_preview_chars < 50:
            raise ValueError(
                f"GNOSIS_MCP_CONTENT_PREVIEW_CHARS must be >= 50, got {self.content_preview_chars}"
            )
        if self.chunk_size < 500:
            raise ValueError(f"GNOSIS_MCP_CHUNK_SIZE must be >= 500, got {self.chunk_size}")
        if self.search_limit_max < 1:
            raise ValueError(
                f"GNOSIS_MCP_SEARCH_LIMIT_MAX must be >= 1, got {self.search_limit_max}"
            )
        if self.webhook_timeout < 1:
            raise ValueError(
                f"GNOSIS_MCP_WEBHOOK_TIMEOUT must be >= 1, got {self.webhook_timeout}"
            )
        if self.embed_timeout < 1:
            raise ValueError(f"GNOSIS_MCP_EMBED_TIMEOUT must be >= 1, got {self.embed_timeout}")
        if self.transport not in _VALID_TRANSPORTS:
            raise ValueError(
                f"GNOSIS_MCP_TRANSPORT must be one of {_VALID_TRANSPORTS}, got {self.transport!r}"
            )
        if self.log_level not in _VALID_LOG_LEVELS:
            raise ValueError(
                f"GNOSIS_MCP_LOG_LEVEL must be one of {_VALID_LOG_LEVELS}, got {self.log_level!r}"
            )
        if self.embed_pooling not in _VALID_EMBED_POOLING:
            raise ValueError(
                f"GNOSIS_MCP_EMBED_POOLING must be one of {_VALID_EMBED_POOLING}, "
                f"got {self.embed_pooling!r}"
            )
        if self.embed_provider is not None and self.embed_provider not in _VALID_EMBED_PROVIDERS:
            raise ValueError(
                f"GNOSIS_MCP_EMBED_PROVIDER must be one of {_VALID_EMBED_PROVIDERS}, "
                f"got {self.embed_provider!r}"
            )
        if self.embed_dimensions is not None and self.embed_dimensions < 1:
            raise ValueError(
                f"GNOSIS_MCP_EMBED_DIMENSIONS must be >= 1, got {self.embed_dimensions}"
            )
        if self.embed_batch_size < 1:
            raise ValueError(
                f"GNOSIS_MCP_EMBED_BATCH_SIZE must be >= 1, got {self.embed_batch_size}"
            )

    def _detect_backend(self) -> str:
        """Auto-detect backend from database_url."""
        url = self.database_url
        if url is None:
            return "sqlite"
        if url.startswith("postgresql://") or url.startswith("postgres://"):
            return "postgres"
        # Treat any other URL as a SQLite file path
        return "sqlite"

    @property
    def chunks_tables(self) -> list[str]:
        """Split comma-separated chunks_table into a list."""
        return [t.strip() for t in self.chunks_table.split(",") if t.strip()]

    @property
    def qualified_chunks_table(self) -> str:
        """Primary chunks table (first in the list)."""
        return f"{self.schema}.{self.chunks_tables[0]}"

    @property
    def qualified_chunks_tables(self) -> list[str]:
        """All qualified chunks table names."""
        return [f"{self.schema}.{t}" for t in self.chunks_tables]

    @property
    def multi_table(self) -> bool:
        """True if configured with multiple chunks tables."""
        return len(self.chunks_tables) > 1

    @property
    def qualified_links_table(self) -> str:
        return f"{self.schema}.{self.links_table}"

    @classmethod
    def from_env(cls) -> GnosisMcpConfig:
        """Build config from GNOSIS_MCP_* environment variables.

        Falls back to DATABASE_URL if GNOSIS_MCP_DATABASE_URL is not set.
        When neither is set, defaults to SQLite at ~/.local/share/gnosis-mcp/docs.db.
        """
        database_url = os.environ.get("GNOSIS_MCP_DATABASE_URL") or os.environ.get("DATABASE_URL")
        # database_url can be None — that means SQLite default

        def env(key: str, default: str | None = None) -> str | None:
            return os.environ.get(f"GNOSIS_MCP_{key}", default)

        def env_int(key: str, default: int) -> int:
            val = os.environ.get(f"GNOSIS_MCP_{key}")
            if not val:
                return default
            try:
                return int(val)
            except ValueError:
                raise ValueError(f"GNOSIS_MCP_{key} must be an integer, got: {val!r}") from None

        def env_float(key: str, default: float) -> float:
            val = os.environ.get(f"GNOSIS_MCP_{key}")
            if not val:
                return default
            try:
                return float(val)
            except ValueError:
                raise ValueError(f"GNOSIS_MCP_{key} must be a float, got: {val!r}") from None

        def env_tuple(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
            # Distinct from env_int/env_float: an *explicitly set* empty string
            # means "empty tuple", not "fall back to default".
            val = os.environ.get(f"GNOSIS_MCP_{key}")
            if val is None:
                return default
            return tuple(v.strip() for v in val.split(",") if v.strip())

        backend_raw = env("BACKEND", "auto")

        return cls(
            database_url=database_url if database_url else None,
            backend=backend_raw,
            schema=env("SCHEMA", "public"),
            chunks_table=env("CHUNKS_TABLE", "documentation_chunks"),
            links_table=env("LINKS_TABLE", "documentation_links"),
            search_function=env("SEARCH_FUNCTION"),
            col_file_path=env("COL_FILE_PATH", "file_path"),
            col_title=env("COL_TITLE", "title"),
            col_content=env("COL_CONTENT", "content"),
            col_chunk_index=env("COL_CHUNK_INDEX", "chunk_index"),
            col_category=env("COL_CATEGORY", "category"),
            col_audience=env("COL_AUDIENCE", "audience"),
            col_tags=env("COL_TAGS", "tags"),
            col_embedding=env("COL_EMBEDDING", "embedding"),
            col_tsv=env("COL_TSV", "tsv"),
            col_source_path=env("COL_SOURCE_PATH", "source_path"),
            col_target_path=env("COL_TARGET_PATH", "target_path"),
            col_relation_type=env("COL_RELATION_TYPE", "relation_type"),
            pool_min=env_int("POOL_MIN", 1),
            pool_max=env_int("POOL_MAX", 3),
            embedding_dim=env_int("EMBEDDING_DIM", 1536),
            writable=env("WRITABLE", "").lower() in ("1", "true", "yes"),
            webhook_url=env("WEBHOOK_URL"),
            content_preview_chars=env_int("CONTENT_PREVIEW_CHARS", 200),
            chunk_size=env_int("CHUNK_SIZE", 2000),
            search_limit_max=env_int("SEARCH_LIMIT_MAX", 20),
            webhook_timeout=env_int("WEBHOOK_TIMEOUT", 5),
            max_doc_bytes=env_int("MAX_DOC_BYTES", 50_000_000),
            max_query_chars=env_int("MAX_QUERY_CHARS", 10_000),
            webhook_allow_private=env("WEBHOOK_ALLOW_PRIVATE", "").lower() in ("1", "true", "yes"),
            crawl_extract_timeout_s=env_int("CRAWL_EXTRACT_TIMEOUT_S", 30),
            rrf_k=env_int("RRF_K", 60),
            rerank_enabled=env("RERANK_ENABLED", "").lower() in ("1", "true", "yes"),
            rerank_model=env("RERANK_MODEL", "cross-encoder/ms-marco-MiniLM-L6-v2"),
            rerank_pool=env_int("RERANK_POOL", 20),
            collapse_by_doc=env("COLLAPSE_BY_DOC", "").lower() in ("1", "true", "yes"),
            fts5_title_weight=env_float("FTS5_TITLE_WEIGHT", 10.0),
            fts5_content_weight=env_float("FTS5_CONTENT_WEIGHT", 1.0),
            mmr_lambda=env_float("MMR_LAMBDA", 1.0),
            ingest_exclude=env_tuple("INGEST_EXCLUDE", ()),
            # An explicitly empty GNOSIS_MCP_SEARCH_EXCLUDE_PREFIXES means
            # "exclude nothing" — `env_tuple` treats a set-but-empty value as an
            # empty tuple rather than falling back to the default, which is
            # exactly the escape hatch a caller wanting the old behaviour needs.
            search_exclude_prefixes=env_tuple("SEARCH_EXCLUDE_PREFIXES", ("git-history/",)),
            embed_provider=env("EMBED_PROVIDER"),
            embed_model=env("EMBED_MODEL", "text-embedding-3-small"),
            embed_dim=env_int("EMBED_DIM", 384),
            embed_api_key=env("EMBED_API_KEY"),
            embed_url=env("EMBED_URL"),
            embed_batch_size=env_int("EMBED_BATCH_SIZE", 50),
            embed_pooling=env("EMBED_POOLING", "mean"),
            embed_timeout=env_int("EMBED_TIMEOUT", 15),
            embed_dimensions=(env_int("EMBED_DIMENSIONS", 0) if env("EMBED_DIMENSIONS") else None),
            embed_query_prefix=env("EMBED_QUERY_PREFIX", ""),
            rest=env("REST", "").lower() in ("1", "true", "yes"),
            access_log=env("ACCESS_LOG", "true").lower() in ("1", "true", "yes"),
            cors_origins=env("CORS_ORIGINS"),
            api_key=env("API_KEY"),
            transport=env("TRANSPORT", "stdio"),
            host=env("HOST", "127.0.0.1"),
            port=env_int("PORT", 8000),
            log_level=env("LOG_LEVEL", "INFO").upper(),
        )
