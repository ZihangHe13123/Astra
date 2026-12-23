"""M1 vector storage + brute-force cosine search for the Context Index.

Design: docs/context-index-platforms.md.
The store lives in Astra-owned state (``.astra/context-vectors.db``), never inside
the externally-synced read-only activity DB, and is fully rebuildable from summaries.
numpy is imported lazily so the missing ``[embedding]`` extra can never break the
base package import chain.
"""
from __future__ import annotations

from agent.runtime.paths import state_path

import math
import hashlib
import os
import sqlite3
import struct
from pathlib import Path
from typing import Sequence
from urllib.parse import quote

ENV_DB_PATH = "ASTRA_CONTEXT_INDEX_VECTORS_DB"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHANGES = {"INSERT": "NEW.source", "DELETE": "OLD.source", "UPDATE": "OLD.source, NEW.source"}


def _tracks_changes(connection: sqlite3.Connection, table: str) -> bool:
    # A table rebuild can leave an old generation behind without its triggers.
    names = {name for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE (type='table' AND name='vector_generations') "
        "OR (type='trigger' AND tbl_name=?)", (table,),
    )}
    return "vector_generations" in names and all(f"{table}_{action}" in names for action in _CHANGES)


def default_vectors_db_path() -> Path:
    configured = os.getenv(ENV_DB_PATH, "").strip()
    if configured:
        return Path(configured)
    from .embedder import backend_name, embedding_identity

    suffix = "" if backend_name() == "mlx" else "-" + hashlib.sha256(
        embedding_identity().encode()
    ).hexdigest()[:12]
    return state_path(f"context-vectors{suffix}.db", root=_REPO_ROOT)


class VectorStore:
    def __init__(self, path: str | Path) -> None:
        self._connection = sqlite3.connect(str(path))
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS context_index_vectors (
                   summary_id   TEXT PRIMARY KEY,
                   content_hash TEXT NOT NULL,
                   dim          INTEGER NOT NULL,
                   vec          BLOB NOT NULL,
                   encoded_at   TEXT NOT NULL DEFAULT ''
               )"""
        )
        self._connection.commit()
        self._connection.execute("CREATE TABLE IF NOT EXISTS vector_revision (revision INTEGER NOT NULL)")
        if self._connection.execute("SELECT 1 FROM vector_revision LIMIT 1").fetchone() is None:
            self._connection.execute("INSERT INTO vector_revision VALUES (0)")
        self._connection.commit()
        from .embedder import embedding_identity

        self._connection.execute("CREATE TABLE IF NOT EXISTS embedding_metadata (identity TEXT NOT NULL)")
        row = self._connection.execute("SELECT identity FROM embedding_metadata LIMIT 1").fetchone()
        if row is not None and row[0] != embedding_identity():
            self._connection.close()
            raise ValueError("Embedding model changed; build a separate vector index")
        if row is None:
            if self._connection.execute("SELECT 1 FROM context_index_vectors LIMIT 1").fetchone():
                if not embedding_identity().startswith("mlx:"):
                    self._connection.close()
                    raise ValueError("Legacy vectors belong to MLX; build a separate vector index")
            self._connection.execute("INSERT INTO embedding_metadata VALUES (?)", (embedding_identity(),))
            self._connection.commit()

        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS vector_generations (source TEXT PRIMARY KEY, token BLOB NOT NULL)"
        )
        self._track_changes("context_index_vectors")

    def _track_changes(self, table: str) -> None:
        # Other processes (including older writers) may commit to this file.
        # Invalidate only the sources they change, in the same transaction.
        activity = table == "context_index_vectors"
        sources = ("activity",) if activity else ("session", "memory")
        # Even INSERT OR IGNORE would take a writer lock on every reopen.
        existing = {row[0] for row in self._connection.execute("SELECT source FROM vector_generations")}
        if existing.issuperset(sources) and _tracks_changes(self._connection, table):
            return
        with self._connection:
            self._connection.executemany(
                "INSERT OR REPLACE INTO vector_generations VALUES (?, randomblob(16))",
                [(source,) for source in sources],
            )
            for action, affected in _CHANGES.items():
                targets = "'activity'" if activity else affected
                self._connection.execute(
                    f"CREATE TRIGGER IF NOT EXISTS {table}_{action} AFTER {action} ON {table} "
                    f"BEGIN UPDATE vector_generations SET token=randomblob(16) WHERE source IN ({targets}); END"
                )

    def close(self) -> None:
        self._connection.close()

    def _bump_revision(self) -> None:
        """Run in the writer's transaction: a same-size commit can leave every file stat equal."""
        self._connection.execute("UPDATE vector_revision SET revision = revision + 1")

    def upsert(self, summary_id: str, content_hash: str, vec: Sequence[float]) -> None:
        blob = struct.pack(f"<{len(vec)}f", *vec)
        self._connection.execute(
            """INSERT INTO context_index_vectors(summary_id, content_hash, dim, vec)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(summary_id) DO UPDATE SET
                   content_hash = excluded.content_hash,
                   dim = excluded.dim,
                   vec = excluded.vec""",
            (summary_id, content_hash, len(vec), blob),
        )
        self._bump_revision()
        self._connection.commit()

    def hashes(self) -> dict[str, str]:
        return dict(
            self._connection.execute(
                "SELECT summary_id, content_hash FROM context_index_vectors"
            )
        )

    def load_matrix(self) -> tuple[list[str], "object"]:
        rows = self._connection.execute(
            "SELECT summary_id, vec FROM context_index_vectors ORDER BY summary_id"
        ).fetchall()
        matrix = matrix_from_blobs([blob for _sid, blob in rows])
        return [row[0] for row in rows], matrix


def matrix_from_blobs(blobs: Sequence[bytes]):
    """Decode immutable float32 storage without allocating Python float objects.

    Expanding millions of floats holds the GIL long enough to starve concurrent
    archive readers and exhaust their deadlines. One binary buffer also bounds
    the transient memory to the stored payload instead of a Python object graph.
    """
    import numpy as np

    if not blobs:
        return np.zeros((0, 0), dtype=np.float32)
    dimensions = {len(blob) for blob in blobs}
    if len(dimensions) != 1 or any(size == 0 or size % 4 for size in dimensions):
        raise ValueError("Invalid vector dimensions")
    matrix = np.frombuffer(b"".join(blobs), dtype="<f4").reshape(len(blobs), -1)
    if not np.all(np.isfinite(matrix)):
        raise ValueError("Nonfinite vector snapshot")
    return matrix


def file_version(path: Path) -> tuple:
    def stat(candidate: Path) -> tuple:
        try:
            info = candidate.stat()
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        except OSError:
            return ()
    return stat(path), stat(Path(str(path) + "-wal"))


def snapshot_version(path: Path, source: str) -> tuple:
    stats = file_version(path)
    if not stats[0]:
        return (), None
    revision = read_vector_revision(path, source=source)
    # A source token covers writes, including WAL and same-size updates. Still
    # distinguish file replacement. Older indexes need the full stat signature.
    return (stats[0][:2] if isinstance(revision, bytes) else stats), revision


def read_vector_revision(path: Path, *, source: str = "") -> int | bytes | None:
    """Read a source generation when present, otherwise the shared legacy revision."""
    uri = f"file:{quote(str(path.resolve()), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=0.05)
    try:
        table = "context_index_vectors" if source == "activity" else "context_memory_vectors"
        if source and _tracks_changes(connection, table):
            from .embedder import embedding_identity

            row = connection.execute(
                "SELECT token FROM vector_generations, embedding_metadata WHERE source=? AND identity=? LIMIT 1",
                (source, embedding_identity()),
            ).fetchone()
            if row:
                return row[0]
        present = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='vector_revision'").fetchone()
        row = connection.execute("SELECT revision FROM vector_revision LIMIT 1").fetchone() if present else None
        return int(row[0]) if row else None
    finally:
        connection.close()


def read_vector_snapshot(path: Path) -> tuple[list[str], object, dict[str, str]]:
    """Read vectors and their content revisions together, without opening a writer."""
    uri = f"file:{quote(str(path.resolve()), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=0.05)
    try:
        from .embedder import embedding_identity

        metadata = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embedding_metadata'"
        ).fetchone()
        identity = connection.execute("SELECT identity FROM embedding_metadata LIMIT 1").fetchone() if metadata else None
        if (identity and identity[0] != embedding_identity()) or (
            identity is None and not embedding_identity().startswith("mlx:")
        ):
            raise ValueError("Vector index belongs to a different embedding model")
        rows = connection.execute(
            "SELECT summary_id, content_hash, vec FROM context_index_vectors ORDER BY summary_id"
        ).fetchall()
    finally:
        connection.close()
    matrix = matrix_from_blobs([blob for _, _, blob in rows])
    return [sid for sid, _, _ in rows], matrix, {sid: revision for sid, revision, _ in rows}


def truncate_mrl(vec: Sequence[float], dim: int) -> list[float]:
    """Matryoshka slice + L2 renormalize (Qwen3-Embedding supports prefix dims)."""
    head = [float(x) for x in vec[:dim]]
    norm = math.sqrt(sum(value * value for value in head))
    return [value / norm for value in head] if norm else head


def row_norms(matrix):
    """Cosine denominators in row order, reusable for an immutable snapshot."""
    import numpy as np

    # Accumulate float32 storage in float64: a wide row with mixed scales can
    # otherwise cross the similarity cutoff through reduction error. This
    # still avoids a full matrix of squares or a full float64 conversion.
    norms = (np.sqrt(np.einsum("ij,ij->i", matrix, matrix, dtype=np.float64))
             if matrix.ndim == 2 and matrix.dtype == np.float32
             else np.linalg.norm(matrix, axis=1))
    norms = np.where(norms == 0, 1.0, norms)
    norms.flags.writeable = False
    return norms


def vector_search(
    query_vec: Sequence[float],
    matrix: "object",
    ids: Sequence[str],
    *,
    k: int,
    include_nonpositive: bool = False,
    norms: object | None = None,
) -> list[tuple[str, float]]:
    """Cosine top-k, descending."""
    import numpy as np

    if not isinstance(matrix, np.ndarray):
        raise TypeError("vector search requires a NumPy matrix")
    if matrix.size == 0 or not ids or k <= 0:
        return []
    query = np.asarray(query_vec, dtype=np.float32)
    query_norm = float(np.linalg.norm(query)) or 1.0
    if norms is None:
        norms = row_norms(matrix)
    elif not isinstance(norms, np.ndarray) or norms.shape != (matrix.shape[0],):
        raise ValueError("Vector norms must match the selected rows")
    scores = (matrix @ query) / (norms * query_norm)
    order = np.argsort(-scores)[:k]
    return [
        (ids[int(index)], float(scores[int(index)]))
        for index in order
        if include_nonpositive or scores[int(index)] > 0.0
    ]
