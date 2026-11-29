"""Vector search. SQLite uses sqlite-vec (vec0), PostgreSQL uses pgvector.

Dual-write: embed_missing writes the legacy embeddings table AND the vector
table when the extension is present. semantic_search prefers the vector index
and falls back to brute-force cosine. Other dims than the index (768) skip the
vector write and use the fallback.
"""
# Muse Ember as co-author: Muse Ember (Meta's model), 2026-11-28. Main author: Apex Studio.
import json

DIMS = 768


def available(c) -> str | None:
    """'vec0' on SQLite with sqlite-vec loaded, 'pgvector' on PG, else None."""
    if c is None:
        return None
    if c.pg:
        try:
            r = c.execute("SELECT 1 FROM pg_extension WHERE extname='vector'").fetchone()
            return "pgvector" if r else None
        except Exception:
            return None
    try:
        c.execute("SELECT vec_version()")
        return "vec0"
    except Exception:
        return None


def _json_vec(vec) -> str:
    return json.dumps([float(x) for x in vec])


def _literal(vec) -> str:
    return "[" + ",".join(f"{float(x):.8f}" for x in vec) + "]"


def upsert(c, entry_id: int, model: str, dims: int, vec, vec_blob) -> None:
    if int(dims or 0) != DIMS:
        return
    mode = available(c)
    if mode == "vec0":
        try:
            c.execute("INSERT OR REPLACE INTO embeddings_vec(entry_id, vec) VALUES(?, ?)",
                      (int(entry_id), _json_vec(vec)))
        except Exception:
            pass
    elif mode == "pgvector":
        try:
            c.execute("UPDATE embeddings SET vec_v=%s WHERE entry_id=?", (f"[{','.join(map(str, vec))}]", int(entry_id)))
        except Exception:
            pass


def search(c, qvec, model: str, limit: int = 20) -> list[tuple[int, float]]:
    """[(entry_id, score)] best-first, or [] when the index is unavailable."""
    if len(qvec) != DIMS:
        return []
    mode = available(c)
    if mode == "vec0":
        try:
            rows = c.execute(
                "SELECT entry_id, vec_distance_cosine(vec, ?) AS d FROM embeddings_vec "
                "ORDER BY d LIMIT ?", ( _json_vec(qvec), int(limit * 3)))
            return [(r["entry_id"], 1.0 - float(r["d"])) for r in rows]
        except Exception:
            return []
    if mode == "pgvector":
        try:
            rows = c.execute(
                "SELECT entry_id, 1 - (vec_v <=> %s) AS score FROM embeddings WHERE vec_v IS NOT NULL "
                "AND model=? ORDER BY vec_v <=> %s LIMIT ?", ( _literal(qvec), model, _literal(qvec), int(limit * 3)))
            return [(r["entry_id"], float(r["score"])) for r in rows]
        except Exception:
            return []
    return []
