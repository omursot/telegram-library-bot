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

class _UnigramEncoder:
    """Pure-Python SentencePiece-unigram encoder (Viterbi) over a
    compact vocab asset (app/unigram_vocab.tsv: id, score, piece for
    the fa/ar/en-relevant pieces of the XLM-R vocab, original ids).

    The HF tokenizers Unigram held ~150MB of anon memory for its
    250k-piece trie (measured 2026-12-20: session+tokenizer anon
    292MB of the 512MB Railway cap; two concurrent fresh answers
    peaked at 881MB anon and the process kept restarting). This
    encoder holds ~30MB and reproduces HF ids exactly on 111/112
    sampled library sentences (the one diff is a garbled TOC line);
    normalization mirrors SentencePiece: per-char NFKC (no canonical
    reordering of combining marks), ZWNJ/ZWJ -> space, whitespace
    collapse, metaspace prefix. embed_texts consumes .ids only."""

    def __init__(self, path: str):
        self.vocab: dict[str, tuple[int, float]] = {}
        self.min_score = -20.3647518157959
        self.maxlen = 0
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.startswith("#"):
                    if "min_score=" in line:
                        try:
                            self.min_score = float(
                                line.split("min_score=")[1].strip())
                        except Exception:
                            pass
                    continue
                i, s, p = line.rstrip("\n").split("\t")
                self.vocab[p] = (int(i), float(s))
                if len(p) > self.maxlen:
                    self.maxlen = len(p)
        self.unk_id = 3
        self.unk_score = self.min_score - 10.0

    def _normalize(self, text: str) -> str:
        import re as _re
        import unicodedata as _ud
        text = "".join(_ud.normalize("NFKC", c) for c in (text or ""))
        text = text.replace("‌", " ").replace("‍", " ")
        return _re.sub(r"\s+", " ", text).strip()

    def encode_ids(self, text: str) -> list[int]:
        text = self._normalize(text)
        if not text:
            return [0, 2]
        s = "▁" + text.replace(" ", "▁")
        n = len(s)
        NEG = float("-inf")
        best_score = [NEG] * (n + 1)
        best_prev = [-1] * (n + 1)
        best_pid = [-1] * (n + 1)
        best_score[0] = 0.0
        vocab = self.vocab
        maxlen = self.maxlen
        for i in range(n):
            bs = best_score[i]
            if bs == NEG:
                continue
            upper = min(maxlen, n - i)
            for L in range(1, upper + 1):
                hit = vocab.get(s[i:i + L])
                if hit is not None:
                    ns = bs + hit[1]
                    if ns > best_score[i + L]:
                        best_score[i + L] = ns
                        best_prev[i + L] = i
                        best_pid[i + L] = hit[0]
            ns = bs + self.unk_score
            if ns > best_score[i + 1]:
                best_score[i + 1] = ns
                best_prev[i + 1] = i
                best_pid[i + 1] = self.unk_id
        ids = []
        pos = n
        while pos > 0:
            pid = best_pid[pos]
            if pid < 0:
                break
            ids.append(pid)
            pos = best_prev[pos]
        ids.reverse()
        merged = []
        for x in ids:
            if x == self.unk_id and merged and merged[-1] == self.unk_id:
                continue
            merged.append(x)
        return [0] + merged[:254] + [2]

    def encode_batch(self, texts: list[str]):
        # encode_texts-compatible shim: returns objects with .ids,
        # .attention_mask, .type_ids like HF encodings
        class _Enc:
            __slots__ = ("ids", "attention_mask", "type_ids")
        all_ids = [self.encode_ids(t) for t in texts]
        width = max((len(x) for x in all_ids), default=0)
        out = []
        for ids in all_ids:
            e = _Enc()
            e.ids = ids + [1] * (width - len(ids))
            e.attention_mask = [1] * len(ids) + [0] * (width - len(ids))
            e.type_ids = [0] * width
            out.append(e)
        return out

def _get_session():
    global _session, _tokenizer
    if _session is None:
        import onnxruntime as ort
        d = _model_dir()
        opts = ort.SessionOptions()
        # Railway Free is 1 vCPU / 512MB: many ORT threads only add stack
        # and arena memory. Cap threads and disable the memory arena /
        # pattern caching, which otherwise retain hundreds of MB.
        # BASIC graph optimization + no weight prepacking measured
        # ~11MB lighter with outputs identical to 1e-6 (2026-12-20).
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        opts.graph_optimization_level = \
            ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        opts.add_session_config_entry("session.disable_prepacking", "1")
        _session = ort.InferenceSession(os.path.join(d, "onnx", "model_quantized.onnx"),
                                        sess_options=opts, providers=["CPUExecutionProvider"])
        _vocab_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "unigram_vocab.tsv")
        if os.path.exists(_vocab_path):
            _tokenizer = _UnigramEncoder(_vocab_path)
        else:
            # Fallback (asset missing): HF tokenizers, ~150MB anon —
            # correct but heavy; the asset ships beside this module.
            from tokenizers import Tokenizer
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
    ids = [str(x) for x in d["ids"]]
    # Live hosts download only embeddings.npz (no trio), and the
    # npz fallback held the 156MB int8 matrix in anon RAM —
    # baseline anon 507MB on the 512MB host, restarts mid-answer
    # (2026-12-27). Materialize the memmap trio beside the npz
    # once, then page the matrix from disk like local runs do.
    try:
        np.save(q_path + ".tmp.npy", d["q"])
        os.replace(q_path + ".tmp.npy", q_path)
        np.save(scales_path + ".tmp.npy", d["scales"])
        os.replace(scales_path + ".tmp.npy", scales_path)
        with open(ids_path + ".tmp", "w", encoding="utf-8") as _f:
            _json.dump(ids, _f)
        os.replace(ids_path + ".tmp", ids_path)
        q = np.load(q_path, mmap_mode="r")
        scales = np.load(scales_path)
        if len(ids) == q.shape[0] == len(scales):
            _index = (_ids_array(ids), q, scales)
            print("embeddings: trio materialized, matrix mmap'd",
                  flush=True)
            return _index
    except Exception as e:
        print(f"embeddings trio materialize failed: {e}", flush=True)
    _index = (_ids_array(ids), d["q"], d["scales"])
    return _index

_query_vec_cache: dict[str, np.ndarray] = {}

def _embed_query(query: str) -> np.ndarray:
    """Query embedding with a small LRU cache (repeat questions and the
    watchdog's identical probes skip the ONNX call)."""
    v = _query_vec_cache.get(query)
    if v is not None:
        return v
    v = embed_texts([query])[0].astype(np.float32)
    if len(_query_vec_cache) >= 128:
        _query_vec_cache.clear()
    _query_vec_cache[query] = v
    return v

def _scan_scores(qvs: np.ndarray) -> np.ndarray | None:
    """Cosine of every index row against each query vector in ONE pass
    over the int8 matrix. The fused int8@float32 matmul upcasts inside
    numpy and beats an explicit float32 dequantization copy (measured
    0.55s vs 0.82s for one query, 0.79s for three queries in one pass
    vs 2.46s for three separate passes). Returns (n_queries, n_rows)."""
    idx = _load_index()
    if idx is None:
        return None
    ids, q, scales = idx
    out = np.empty((len(qvs), len(ids)), dtype=np.float32)
    block = 8192
    qt = np.ascontiguousarray(qvs.T)
    for s in range(0, len(ids), block):
        out[:, s:s + block] = (np.asarray(q[s:s + block]) @ qt).T * scales[s:s + block]
    return out

def _top_ids(scores: np.ndarray, ids, k: int = 800,
             thresh: float = 0.35) -> list[tuple[str, float]]:
    """Top-k ids at/above thresh, best first. argpartition avoids a
    full argsort and materializing every above-threshold id (the olive
    question has 215k of those; callers only walk the first ~200)."""
    n = len(scores)
    if n == 0:
        return []
    k = min(k, n)
    part = np.argpartition(-scores, k - 1)[:k] if k < n else np.arange(n)
    part = part[np.argsort(-scores[part])]
    out = []
    for i in part:
        sc = float(scores[int(i)])
        if sc < thresh:
            break
        out.append((ids[int(i)].decode(), sc))
    return out

def _ranked_ids(query: str) -> list[tuple[str, float]]:
    """Top index ids scored >= 0.35 against the query, best first."""
    if os.getenv("SEMANTIC", "1") == "0":
        return []
    idx = _load_index()
    if idx is None:
        return []
    ids = idx[0]
    try:
        qv = _embed_query(query)
    except Exception:
        return []
    scores = _scan_scores(qv[None, :])
    if scores is None:
        return []
    return _top_ids(scores[0], ids)

def _degenerate(text: str) -> bool:
    # near-empty or extraction-damaged chunks can score spuriously high;
    # they are never usable evidence. The garble bound matches the
    # retrieval gate (0.08): at 0.05 this filter silently dropped
    # bilingual chapter chunks (Arabic section + Persian body, garble
    # 0.05-0.07) from semantic candidates — the نماز مسافر chapter's
    # شرط چهارم chunk (semantic rank 35) never reached the gate.
    from .ingest import garble_score
    return len([c for c in text if c.isalpha()]) < 30 or garble_score(text) > 0.08

_degenerate_memo: dict[str, bool] = {}

def _degenerate_cid(cid: str, text: str) -> bool:
    hit = _degenerate_memo.get(cid)
    if hit is None:
        hit = _degenerate(text)
        if len(_degenerate_memo) >= 8192:
            _degenerate_memo.clear()
        _degenerate_memo[cid] = hit
    return hit

_ids_sorted_cache = None

def _positions_of(ids, want_ids: list[str]) -> np.ndarray:
    """Row positions of want_ids in the ids array via a cached sorted
    order + binary search (np.isin re-sorted the whole 457k id array
    on every call)."""
    global _ids_sorted_cache
    if _ids_sorted_cache is None or _ids_sorted_cache[0] is not ids:
        order = np.argsort(ids)
        _ids_sorted_cache = (ids, order, ids[order])
    _, order, sorted_ids = _ids_sorted_cache
    want = np.array([w.encode() for w in want_ids], dtype=ids.dtype)
    pos = np.searchsorted(sorted_ids, want)
    pos = np.clip(pos, 0, len(sorted_ids) - 1)
    found = sorted_ids[pos] == want
    return order[pos[found]]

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
        qv = _embed_query(query)
    except Exception:
        return {}
    poss = _positions_of(ids, want_ids)
    if len(poss) == 0:
        return {}
    sc = (np.asarray(q[poss]) @ qv) * scales[poss]
    return {ids[int(p)].decode(): float(s) for p, s in zip(poss, sc)}

def semantic_search_ids(query: str, top_k: int = 50) -> list[tuple[str, float]]:
    """Top semantic hit ids (degenerate chunks filtered by fetching their
    texts by id and walking down the ranking)."""
    return semantic_search_ids_multi([query], top_k=top_k)[0]

def semantic_search_ids_multi(queries: list[str],
                              top_k: int = 50) -> list[list[tuple[str, float]]]:
    """semantic_search_ids for several queries with ONE pass over the
    embedding matrix and one batched text fetch for the degenerate
    filter — the per-query scans used to repeat the full 457k-row
    dequantization for every expansion phrasing."""
    from .store import get_chunks_by_ids

    if os.getenv("SEMANTIC", "1") == "0" or not queries:
        return [[] for _ in queries]
    idx = _load_index()
    if idx is None:
        return [[] for _ in queries]
    ids = idx[0]
    try:
        qvs = np.vstack([_embed_query(q) for q in queries])
    except Exception:
        return [[] for _ in queries]
    scores = _scan_scores(qvs)
    if scores is None:
        return [[] for _ in queries]
    ranked_all = [_top_ids(scores[i], ids) for i in range(len(queries))]
    # Fetch candidate texts lazily in windows, shared across queries:
    # the degenerate filter only walks until top_k survivors, so
    # fetching every ranked head up front wasted most of the fetch.
    texts: dict[str, str] = {}

    def _ensure(cids: list[str]):
        missing = [c for c in cids if c not in texts]
        for s in range(0, len(missing), 200):
            texts.update({c.id: c.text for c in get_chunks_by_ids(missing[s:s + 200])})

    out_all = []
    for ranked in ranked_all:
        out: list[tuple[str, float]] = []
        pos = 0
        while len(out) < top_k and pos < len(ranked):
            window = ranked[pos:pos + 120]
            pos += len(window)
            _ensure([cid for cid, _ in window])
            for cid, sc in window:
                if len(out) >= top_k:
                    break
                text = texts.get(cid)
                if text is None or _degenerate_cid(cid, text):
                    continue
                out.append((cid, sc))
        out_all.append(out)
    return out_all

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

_SENT_VEC_CACHE: dict[str, object] = {}

def sentence_scores(query: str, sentences: list[str]) -> list[float]:
    """Cosine of each sentence to the query (for cross-lingual sentence picking).
    Sentence vectors are cached (bounded): grounding/extractive
    stages re-score the same sentences across a question, and each
    ONNX batch was a measurable slice of fresh-answer time
    (2026-12-27 profile)."""
    if not sentences:
        return []
    try:
        import hashlib as _hl
        keys = [_hl.blake2b(s.encode("utf-8"), digest_size=12).hexdigest()
                for s in sentences]
        miss = [i for i, k in enumerate(keys)
                if k not in _SENT_VEC_CACHE]
        if miss:
            fresh = embed_texts([sentences[i] for i in miss])
            if len(_SENT_VEC_CACHE) > 4096:
                # evict oldest half, never clear-all: one question
                # scores >1024 sentences and clear-all thrashed the
                # cache, re-embedding the same sentences in every
                # rescue stage (v153 speed)
                for _k in list(_SENT_VEC_CACHE)[:2048]:
                    del _SENT_VEC_CACHE[_k]
            for i, v in zip(miss, fresh):
                _SENT_VEC_CACHE[keys[i]] = v
        vecs = [_SENT_VEC_CACHE[k] for k in keys]
        qv = _embed_query(query)  # cached: was re-embedded per call
        out = [float(v @ qv) for v in vecs]
        # malloc_trim on every call was a measurable slice of
        # extract time (per-hit + per-candidate calls, v158
        # profile); trim only when new vectors were embedded
        if miss:
            _malloc_trim()
        return out
    except Exception:
        return [0.0] * len(sentences)
