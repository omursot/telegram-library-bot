"""Multilingual semantic search (Persian question -> Arabic source and back).

Uses paraphrase-multilingual-MiniLM-L12-v2 (fa/ar/en) through ONNX Runtime
(int8-quantized export, ~113MB), so no torch is needed anywhere. Chunk
embeddings are precomputed once and stored int8-quantized; at query time
only the question is embedded. Search runs in row blocks, which fits
Railway Free's 0.5GB RAM. The model dir is EMBED_ONNX_DIR or
data/models/minilm next to the library DB.

Index storage: the int8 matrix lives in a memory-mapped .npy file
(embeddings.q.npy + embeddings.scales.npy + embeddings.ids.json) so the
156MB matrix is paged from disk instead of held in RAM; embeddings.npz is
still written by the builder and read as a fallback when the memmap trio
is absent. Ship ONE of the two on the Railway volume (trio preferred).
"""
import os

import numpy as np

from .store import Chunk, db_path

_session = None
_tokenizer = None
_index = None  # (ids: list[str], matrix_int8: np.ndarray, scales: np.ndarray)

def _npz_path() -> str:
    return os.getenv("EMBEDDINGS_PATH") or os.path.join(os.path.dirname(db_path()), "embeddings.npz")

def _trio_paths() -> tuple[str, str, str]:
    base = _npz_path()
    if base.endswith(".npz"):
        base = base[:-4]
    return base + ".q.npy", base + ".scales.npy", base + ".ids.json"

def _model_dir() -> str:
    return os.getenv("EMBED_ONNX_DIR") or os.path.join(os.path.dirname(db_path()), "models", "minilm")

def _get_session():
    global _session, _tokenizer
    if _session is None:
        import onnxruntime as ort
        from tokenizers import Tokenizer
        d = _model_dir()
        opts = ort.SessionOptions()
        # Railway Free is 1 vCPU / 512MB: many ORT threads only add stack
        # and arena memory. Cap threads and disable the memory arena /
        # pattern caching, which otherwise retain hundreds of MB.
        opts.intra_op_num_threads = max(1, min(2, os.cpu_count() or 2))
        opts.inter_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        _session = ort.InferenceSession(os.path.join(d, "onnx", "model_quantized.onnx"),
                                        sess_options=opts, providers=["CPUExecutionProvider"])
        # tokenizer-pruned.json: same id space/scores as tokenizer.json but
        # pieces from scripts this library never uses (CJK, Devanagari...)
        # replaced by placeholders; tokenization of fa/ar/en text is
        # identical and load memory drops by ~120MB.
        tok_path = os.path.join(d, "tokenizer-pruned.json")
        if not os.path.exists(tok_path):
            tok_path = os.path.join(d, "tokenizer.json")
        _tokenizer = Tokenizer.from_file(tok_path)
        _tokenizer.enable_truncation(max_length=256)
        _tokenizer.enable_padding(pad_id=1, pad_token="[PAD]")
    return _session, _tokenizer

def embed_texts(texts: list[str]) -> np.ndarray:
    session, tok = _get_session()
    out = []
    # small batches: ORT activations scale with batch x seq_len; the query
    # path must stay well inside the 512MB cap (index builds use
    # _embed_block with larger batches on the build machine)
    batch = 8
    for s in range(0, len(texts), batch):
        encs = tok.encode_batch(texts[s:s + batch])
        ids = np.array([e.ids for e in encs], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
        types = np.array([e.type_ids for e in encs], dtype=np.int64)
        hidden = session.run(None, {"input_ids": ids, "attention_mask": mask,
                                    "token_type_ids": types})[0]
        m = mask[:, :, None].astype(np.float32)
        pooled = (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
        pooled /= np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-9, None)
        out.append(pooled.astype(np.float32))
    return np.vstack(out) if out else np.zeros((0, 384), dtype=np.float32)

def _embed_block(texts: list[str], batch: int = 64) -> np.ndarray:
    session, tok = _get_session()
    out = []
    for s in range(0, len(texts), batch):
        encs = tok.encode_batch(texts[s:s + batch])
        ids = np.array([e.ids for e in encs], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
        types = np.array([e.type_ids for e in encs], dtype=np.int64)
        hidden = session.run(None, {"input_ids": ids, "attention_mask": mask,
                                    "token_type_ids": types})[0]
        m = mask[:, :, None].astype(np.float32)
        pooled = (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
        pooled /= np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-9, None)
        out.append(pooled.astype(np.float32))
    return np.vstack(out) if out else np.zeros((0, 384), dtype=np.float32)


def _existing_ids() -> list[str] | None:
    """Ids of a complete existing index (memmap trio preferred), if any."""
    import json as _json
    q_path, _, ids_path = _trio_paths()
    if os.path.exists(q_path) and os.path.exists(ids_path):
        try:
            return _json.load(open(ids_path, encoding="utf-8"))
        except Exception:
            pass
    path = _npz_path()
    if os.path.exists(path):
        try:
            d = np.load(path, allow_pickle=False)
            return [str(x) for x in d["ids"]]
        except Exception:
            pass
    return None

def _write_index_files(ids: list[str], vecs_path: str, done_ids: list[str]) -> str:
    """Quantize the checkpoint float vectors (block-wise, bounded memory)
    into the memmap trio + embeddings.npz, in `ids` order."""
    import json as _json
    pos = {cid: i for i, cid in enumerate(done_ids)}
    vecs = np.lib.format.open_memmap(vecs_path, mode="r")
    q_path, scales_path, ids_path = _trio_paths()
    q = np.lib.format.open_memmap(q_path + ".tmp", mode="w+", dtype=np.int8,
                                  shape=(len(ids), 384))
    scales = np.empty(len(ids), dtype=np.float32)
    block = 8192
    for s in range(0, len(ids), block):
        part_ids = ids[s:s + block]
        rows = np.stack([vecs[pos[cid]] for cid in part_ids]).astype(np.float32)
        sc = np.max(np.abs(rows), axis=1) / 127.0
        sc[sc == 0] = 1.0
        scales[s:s + len(part_ids)] = sc
        q[s:s + len(part_ids)] = np.round(rows / sc[:, None]).astype(np.int8)
    q.flush()
    del q, vecs
    os.replace(q_path + ".tmp", q_path)
    np.save(scales_path + ".tmp.npy", scales)
    os.replace(scales_path + ".tmp.npy", scales_path)
    tmp = ids_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        _json.dump(ids, f)
    os.replace(tmp, ids_path)
    q_arr = np.load(q_path)  # int8 matrix (~156MB) - build machine only
    np.savez_compressed(_npz_path(), ids=np.array(ids), q=q_arr, scales=scales)
    del q_arr
    global _index
    _index = None
    print(f"index written: {_npz_path()} + memmap trio ({len(ids)} chunks)", flush=True)
    return _npz_path()

def _build(ids: list[str], text_blocks) -> str:
    """Checkpointed index build. `text_blocks(todo_set)` yields lists of
    (chunk_id, text) for ids still needing vectors."""
    import json as _json

    id_set = set(ids)
    existing = _existing_ids()
    if existing is not None and len(existing) == len(ids) and set(existing) == id_set:
        print(f"index already complete: {len(ids)} chunks", flush=True)
        return _npz_path()

    path = _npz_path()
    ckpt = path + ".build"
    os.makedirs(ckpt, exist_ok=True)
    vecs_path = os.path.join(ckpt, "vecs.npy")
    ids_path = os.path.join(ckpt, "ids.json")
    done_ids: list[str] = []
    if os.path.exists(ids_path) and os.path.exists(vecs_path):
        try:
            done_ids = _json.load(open(ids_path, encoding="utf-8"))
        except Exception:
            done_ids = []
    # Checkpoint may hold ids that dedupe later removed from the library,
    # so the memmap must fit every cached row PLUS every new row.
    capacity = len(done_ids) + len(id_set - set(done_ids))
    if os.path.exists(vecs_path) and done_ids:
        vecs = np.lib.format.open_memmap(vecs_path, mode="r+")
        if vecs.shape[0] < capacity:
            grown = np.lib.format.open_memmap(
                vecs_path + ".tmp", mode="w+", dtype=np.float32,
                shape=(capacity, 384))
            grown[:vecs.shape[0]] = vecs[:]
            grown.flush()
            del vecs, grown
            os.replace(vecs_path + ".tmp", vecs_path)
            vecs = np.lib.format.open_memmap(vecs_path, mode="r+")
    else:
        done_ids = []
        vecs = np.lib.format.open_memmap(vecs_path, mode="w+",
                                         dtype=np.float32,
                                         shape=(capacity, 384))
    done_set = set(done_ids)
    todo_set = id_set - done_set
    print(f"build_index: {len(done_ids)} cached, {len(todo_set)} to embed, "
          f"{len(ids)} total", flush=True)
    for part in text_blocks(todo_set):
        if not part:
            continue
        v = _embed_block([t for _, t in part])
        vecs[len(done_ids):len(done_ids) + len(part)] = v
        vecs.flush()
        done_ids.extend(cid for cid, _ in part)
        tmp = ids_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(done_ids, f)
        os.replace(tmp, ids_path)
        print(f"embedded {len(done_ids)}/{len(ids)}", flush=True)
    del vecs
    return _write_index_files(ids, vecs_path, done_ids)

def build_index(chunks: list[Chunk]) -> str:
    """Build embeddings.npz, checkpointing progress so an interrupted
    build resumes instead of restarting. Embedding the full library
    takes hours on this CPU, longer than a single watchdog run, so
    progress is saved per block under <npz>.build/ (vecs.npy memmap +
    ids.json). If a complete index for exactly these chunk ids already
    exists, it is kept and returned without recomputing."""
    ids = [c.id for c in chunks]
    by_id = {c.id: c.text for c in chunks}

    def blocks(todo_set):
        todo = [cid for cid in ids if cid in todo_set]
        for s in range(0, len(todo), 4096):
            yield [(cid, by_id[cid]) for cid in todo[s:s + 4096]]

    return _build(ids, blocks)

def build_index_streaming() -> str:
    """Same checkpointed build as build_index, but chunk texts stream from
    the database cursor in blocks — the whole library never sits in RAM.
    Use this for the post-download rebuild."""
    from .store import iter_id_text

    ids = [cid for cid, _ in iter_id_text()]

    def blocks(todo_set):
        buf = []
        for cid, text in iter_id_text():
            if cid in todo_set:
                buf.append((cid, text))
                if len(buf) >= 4096:
                    yield buf
                    buf = []
        if buf:
            yield buf

    return _build(ids, blocks)

def _ids_array(ids: list[str]) -> np.ndarray:
    # fixed-width bytes array: ~7MB for 400k ids vs ~30MB for a str list
    width = max((len(x) for x in ids), default=16)
    return np.array([x.encode() for x in ids], dtype=f"S{width}")

def _load_index():
    global _index
    if _index is not None:
        return _index
    import json as _json
    q_path, scales_path, ids_path = _trio_paths()
    if os.path.exists(q_path) and os.path.exists(scales_path) and os.path.exists(ids_path):
        try:
            ids = _json.load(open(ids_path, encoding="utf-8"))
            q = np.load(q_path, mmap_mode="r")
            scales = np.load(scales_path)
            if len(ids) == q.shape[0] == len(scales):
                _index = (_ids_array(ids), q, scales)
                return _index
        except Exception:
            pass  # fall back to npz
    path = _npz_path()
    if not os.path.exists(path):
        return None
    d = np.load(path, allow_pickle=False)
    _index = (_ids_array([str(x) for x in d["ids"]]), d["q"], d["scales"])
    return _index

def _ranked_ids(query: str) -> list[tuple[str, float]]:
    """All index ids scored >= 0.35 against the query, best first."""
    if os.getenv("SEMANTIC", "1") == "0":
        return []
    idx = _load_index()
    if idx is None:
        return []
    ids, q, scales = idx
    try:
        qv = embed_texts([query])[0].astype(np.float32)
    except Exception:
        return []
    scores = np.empty(len(ids), dtype=np.float32)
    block = 5000
    for s in range(0, len(ids), block):
        part = np.asarray(q[s:s + block]).astype(np.float32) * scales[s:s + block][:, None]
        scores[s:s + block] = part @ qv
    order = np.argsort(-scores)
    out = []
    for i in order:
        sc = float(scores[int(i)])
        if sc < 0.35:
            break
        out.append((ids[int(i)].decode(), sc))
    return out

def _degenerate(text: str) -> bool:
    # near-empty or extraction-damaged chunks can score spuriously high;
    # they are never usable evidence
    from .ingest import garble_score
    return len([c for c in text if c.isalpha()]) < 30 or garble_score(text) > 0.05

def scores_for_ids(query: str, want_ids: list[str]) -> dict[str, float]:
    """Cosine of the query against specific chunk ids from the stored
    index (title-guided retrieval: score one book's chunks without a
    global ranking). Positions are found with a vectorized isin over
    the ids array — no 454k-entry dict (that alone cost ~60MB)."""
    if os.getenv("SEMANTIC", "1") == "0" or not want_ids:
        return {}
    idx = _load_index()
    if idx is None:
        return {}
    ids, q, scales = idx
    try:
        qv = embed_texts([query])[0].astype(np.float32)
    except Exception:
        return {}
    want = np.array([w.encode() for w in want_ids], dtype=ids.dtype)
    poss = np.where(np.isin(ids, want))[0]
    if len(poss) == 0:
        return {}
    part = np.asarray(q[poss]).astype(np.float32) * scales[poss][:, None]
    sc = part @ qv
    return {ids[int(p)].decode(): float(s) for p, s in zip(poss, sc)}

def semantic_search_ids(query: str, top_k: int = 50) -> list[tuple[str, float]]:
    """Top semantic hit ids (degenerate chunks filtered by fetching their
    texts by id and walking down the ranking)."""
    from .store import get_chunks_by_ids

    ranked = _ranked_ids(query)
    out: list[tuple[str, float]] = []
    pos = 0
    while len(out) < top_k and pos < len(ranked):
        window = ranked[pos:pos + 40]
        pos += len(window)
        texts = {c.id: c.text for c in get_chunks_by_ids([cid for cid, _ in window])}
        for cid, sc in window:
            if len(out) >= top_k:
                break
            text = texts.get(cid)
            if text is None or _degenerate(text):
                continue
            out.append((cid, sc))
    return out

def semantic_search(query: str, chunks: list[Chunk], top_k: int = 12) -> list[tuple[Chunk, float]]:
    by_id = {c.id: c for c in chunks}
    out = []
    for cid, sc in _ranked_ids(query):
        if len(out) >= top_k:
            break
        ch = by_id.get(cid)
        if ch is None or _degenerate(ch.text):
            continue
        ch._sem = sc
        out.append((ch, sc))
    return out

def _malloc_trim():
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass

def sentence_scores(query: str, sentences: list[str]) -> list[float]:
    """Cosine of each sentence to the query (for cross-lingual sentence picking)."""
    if not sentences:
        return []
    try:
        vecs = embed_texts(sentences)
        qv = embed_texts([query])[0]
        out = [float(v @ qv) for v in vecs]
        _malloc_trim()  # ORT batch activations otherwise linger in arenas
        return out
    except Exception:
        return [0.0] * len(sentences)
