"""Chunk items and store their embeddings in a sqlite-vec table."""

from __future__ import annotations

import hashlib
import sqlite3
from functools import lru_cache
from typing import Callable, Iterable

from . import db

# Changing MODEL makes the next `bm embed` rebuild every vector; until it finishes,
# search runs keyword-only rather than compare vectors from two different models.
# QUERY_PREFIX / DOC_PREFIX are the instructions some models expect (e5: "query: ").
MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
QUERY_PREFIX = ""
DOC_PREFIX = ""
LEGACY_MODEL = "BAAI/bge-small-en-v1.5"  # what databases without an embed_model setting hold
DIM = 384
# The model reads at most 128 tokens (including two special tokens) and ignores the rest,
# so chunks are cut by its own tokenizer, with a little slack.
CHUNK_TOKENS = 120
OVERLAP_TOKENS = 20
MAX_CHUNKS = 16
CONTENT_CHARS = 6000
BATCH = 32
CHUNKER = "3"  # bump when chunking or document cleanup changes, to re-embed everything


def load_vec(conn: sqlite3.Connection) -> None:
    """Load sqlite-vec into this connection and create the vector table."""
    import sqlite_vec

    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)
    conn.execute(
        f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(embedding float[{DIM}])"
    )


@lru_cache(maxsize=1)
def model():
    """The embedding model, loaded once per process (first run downloads it)."""
    from fastembed import TextEmbedding

    cache = db.home() / "models"
    cache.mkdir(exist_ok=True)
    _register(TextEmbedding)
    return TextEmbedding(MODEL, cache_dir=str(cache))


@lru_cache(maxsize=1)
def tokenizer():
    """The model's tokenizer without truncation or padding, for measuring chunks."""
    from tokenizers import Tokenizer

    tok = Tokenizer.from_str(model().model.tokenizer.to_str())
    tok.no_truncation()
    tok.no_padding()
    return tok


def _register(TextEmbedding) -> None:
    """Models fastembed doesn't ship with are registered from an ONNX export on Hugging Face."""
    custom = CUSTOM_MODELS.get(MODEL)
    if not custom or MODEL in {m["model"] for m in TextEmbedding.list_supported_models()}:
        return
    from fastembed.common.model_description import ModelSource, PoolingType

    TextEmbedding.add_custom_model(
        model=MODEL, pooling=PoolingType.MEAN, normalization=True,
        sources=ModelSource(hf=custom["hf"]), dim=DIM, model_file=custom["file"],
    )


CUSTOM_MODELS = {
    "intfloat/multilingual-e5-small": {"hf": "Xenova/multilingual-e5-small", "file": "onnx/model.onnx"},
}


def to_blob(vec) -> bytes:
    import numpy as np

    return np.asarray(vec, dtype=np.float32).tobytes()


def query_vector(q: str) -> bytes:
    return to_blob(next(iter(model().embed([QUERY_PREFIX + q]))))


def document(conn: sqlite3.Connection, item_id: int) -> str:
    """Text to embed: title, author, text, link titles, start of the linked pages."""
    doc = db.item_document(conn, item_id)
    rows = conn.execute(
        "SELECT l.title, l.content FROM links l JOIN item_links il ON il.link_id = l.id "
        "WHERE il.item_id = ? ORDER BY l.id",
        (item_id,),
    ).fetchall()
    titles = [r["title"] for r in rows if r["title"]]
    content, budget = [], CONTENT_CHARS
    for r in rows:
        if budget <= 0:
            break
        text = db.clean_page_text(r["content"])
        if text:
            content.append(text[:budget])
            budget -= len(content[-1])
    parts = [doc["title"], doc["author"] and f"by {doc['author']}", doc["text"], *titles, *content]
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def junk(text: str) -> bool:
    """A chunk that is mostly numbers or table cells (benchmark tables, line-number runs)."""
    n = len(text) or 1
    letters = sum(ch.isalpha() for ch in text) / n
    return letters < 0.35 or (text.count("|") / n > 0.04 and letters < 0.6)


def _word_start(text: str, offset: int) -> bool:
    return offset == 0 or text[offset - 1].isspace()


def chunk(text: str, tok=None) -> list[str]:
    """Chunks of at most CHUNK_TOKENS model tokens, overlapping by OVERLAP_TOKENS, max 16.

    Cuts fall between words where one is near. Junk chunks (see `junk`) are dropped,
    except the first, which holds the post itself.
    """
    text = text.strip()
    if not text:
        return []
    spans = (tok or tokenizer()).encode(text, add_special_tokens=False).offsets
    if len(spans) <= CHUNK_TOKENS:
        return [text]
    out, i = [], 0
    while i < len(spans) and len(out) < MAX_CHUNKS:
        j = min(i + CHUNK_TOKENS, len(spans))
        if j < len(spans):
            # end before the nearest token that starts a word (none in unspaced CJK text)
            j = next((k for k in range(j, j - OVERLAP_TOKENS, -1)
                      if _word_start(text, spans[k][0])), j)
        out.append(text[spans[i][0]:spans[j - 1][1]].strip())
        if j >= len(spans):
            break
        i = max(j - OVERLAP_TOKENS, i + 1)
        i = next((k for k in range(i, min(i + 10, j)) if _word_start(text, spans[k][0])), i)
    return [c for k, c in enumerate(out) if c and (k == 0 or not junk(c))]


def _hash(doc: str) -> str:
    return hashlib.sha256(f"{MODEL}\n{DOC_PREFIX}\n{CHUNK_TOKENS}/{OVERLAP_TOKENS}/{MAX_CHUNKS}/{CHUNKER}\n{doc}".encode()).hexdigest()


def _batched(seq: list, n: int) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def embed_all(conn: sqlite3.Connection, log: Callable[[str], None] = print) -> dict:
    """(Re)embed every item whose document changed since its last embedding.

    After a model change, all old vectors are dropped first: two models' vectors can't
    be compared. An interrupted rebuild resumes where it stopped.
    """
    load_vec(conn)
    if stored_model(conn) != MODEL and has_vectors(conn):
        model()  # load the replacement before clearing the existing index
        log(f"embed: model changed ({stored_model(conn)} -> {MODEL}); rebuilding all vectors")
        conn.execute("DELETE FROM vec_chunks")
        conn.execute("DELETE FROM chunks")
        conn.execute("DELETE FROM item_embed")
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('embed_rebuilding', '1')")
        db.set_setting(conn, "embed_model", MODEL)  # commits
    known = dict(conn.execute("SELECT item_id, hash FROM item_embed").fetchall())
    changed = []  # (item_id, hash, document)
    for (item_id,) in conn.execute("SELECT id FROM items ORDER BY id").fetchall():
        doc = document(conn, item_id)
        h = _hash(doc)
        if known.get(item_id) != h:
            changed.append((item_id, h, doc))
    if not changed:
        conn.execute("DELETE FROM settings WHERE key = 'embed_rebuilding'")
        db.set_setting(conn, "embed_model", MODEL)
        log("embed: up to date")
        return {"items": 0, "chunks": 0}

    m = model()
    todo = [(item_id, h, chunk(doc)) for item_id, h, doc in changed]  # (item_id, hash, chunks)
    stats = {"items": len(todo), "chunks": sum(len(c) for _, _, c in todo)}
    log(f"embed: {stats['items']} items, {stats['chunks']} chunks ({MODEL})")
    done = 0
    for group in _batched(todo, BATCH):
        texts = [c for _, _, chunks in group for c in chunks]
        vectors = list(m.embed([DOC_PREFIX + t for t in texts], batch_size=BATCH)) if texts else []
        vi = 0
        for item_id, h, chunks in group:
            old = [r[0] for r in conn.execute("SELECT id FROM chunks WHERE item_id = ?", (item_id,))]
            if old:
                marks = ",".join("?" * len(old))
                conn.execute(f"DELETE FROM vec_chunks WHERE rowid IN ({marks})", old)
                conn.execute(f"DELETE FROM chunks WHERE id IN ({marks})", old)
            for text in chunks:
                cid = conn.execute(
                    "INSERT INTO chunks (item_id, text) VALUES (?, ?)", (item_id, text)
                ).lastrowid
                conn.execute(
                    "INSERT INTO vec_chunks (rowid, embedding) VALUES (?, ?)",
                    (cid, to_blob(vectors[vi])),
                )
                vi += 1
            conn.execute(
                "INSERT INTO item_embed (item_id, hash) VALUES (?, ?) "
                "ON CONFLICT (item_id) DO UPDATE SET hash = excluded.hash",
                (item_id, h),
            )
        conn.commit()
        done += len(group)
        if len(todo) > BATCH:
            log(f"  {done}/{len(todo)}")
    conn.execute("DELETE FROM settings WHERE key = 'embed_rebuilding'")
    db.set_setting(conn, "embed_model", MODEL)
    log(f"embed: {stats['items']} items embedded")
    return stats


def has_vectors(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT EXISTS (SELECT 1 FROM chunks)").fetchone()[0] == 1



def stored_model(conn: sqlite3.Connection) -> str | None:
    """The model the stored vectors came from (None when there are none)."""
    if not has_vectors(conn):
        return db.get_setting(conn, "embed_model")
    return db.get_setting(conn, "embed_model") or LEGACY_MODEL


def not_ready(conn: sqlite3.Connection) -> str | None:
    """Why semantic search can't run right now, or None if it can."""
    if not has_vectors(conn):
        return "no embeddings yet (run: bm embed)"
    indexed_model = stored_model(conn)
    if indexed_model != MODEL:
        return f"embeddings were built with {indexed_model}, not {MODEL} (run: bm embed)"
    if db.get_setting(conn, "embed_rebuilding"):
        return "embeddings are being rebuilt (run: bm embed to resume if interrupted)"
    return None
