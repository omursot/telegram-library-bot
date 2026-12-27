"""Build the compact phrase-DF asset (phrase_hash.bin, v113 speed).

Exact document frequencies (capped at 500, matching runtime
_phrase_df semantics, df 1 and 2 included) for every bigram and
trigram whose tokens are pure-letter (Persian/Arabic letters or
plain ASCII words >= 2 chars) and occur in >= MIN_DF chunks.
Counts come from one token-stream pass over the same normalized
texts the FTS index holds, then a sampled verification against
direct FTS phrase queries (including df 1/2 phrases and definitive
misses) must pass or the build fails.

Runtime (app/retrieval.py) mmaps the sorted token-id keys, so a
lookup is a binary search and a miss for common-token phrases is a
definitive 0 — display cleaning no longer falls back to full FTS
MATCH count scans for garbled common-word bigrams, which was the
dominant display-stage cost. This replaces the ~270MB phrase_df
SQLite table that used to ride inside the FTS asset (that table
stored only df>=3, so its misses were not definitive).

Usage: python -m app.phrasebuild [out_path]
       (default: phrase_hash.bin beside the FTS index)
Ship the result as a GitHub release asset; bot.ensure_phrase_asset
downloads it at boot. The header carries the library chunk_count
and the runtime ignores an asset built for another library.
"""
import os
import re
import sqlite3
import struct
import sys
import time
from array import array

MIN_DF = 50
CAP = 500
_PURE_RE = re.compile(r"^(?:[ؠ-يٮ-ۓۺ-ۼۿ]+|[a-z]{2,})$")
_TOK_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _common_tokens(conn) -> list[str]:
    return sorted(
        t for t, _d in conn.execute(
            "SELECT term, doc FROM chunks_fts_vocab WHERE doc >= ?",
            (MIN_DF,))
        if _PURE_RE.match(t))


def _count_occurrences(tokens: list[str], occ_path: str) -> tuple[int, int]:
    """Stream the library once, writing one u64 key per distinct
    phrase per chunk (bigram: a<<16|b; trigram: 1<<63|a<<32|b<<16|c).
    Token ids fit u16 because the pure common vocabulary is ~44k;
    the build asserts that rather than silently truncating."""
    assert len(tokens) < 65536, f"vocabulary {len(tokens)} exceeds u16 ids"
    from .normalize import normalize
    from .store import iter_id_text
    tid = {t: i for i, t in enumerate(tokens)}
    buf = array("Q")
    occ = 0
    n = 0
    with open(occ_path, "wb") as fh:
        for _cid, text in iter_id_text():
            ids = [tid.get(t, -1) for t in _TOK_RE.findall(normalize(text))]
            seen = set()
            for i in range(len(ids) - 1):
                a, b = ids[i], ids[i + 1]
                if a >= 0 and b >= 0:
                    seen.add((a << 16) | b)
                    if i + 2 < len(ids) and ids[i + 2] >= 0:
                        seen.add((1 << 63) | (a << 32) | (b << 16)
                                 | ids[i + 2])
            buf.extend(seen)
            occ += len(seen)
            n += 1
            if len(buf) >= 4_000_000:
                buf.tofile(fh)
                buf = array("Q")
            if n % 100000 == 0:
                print(f"counted {n} chunks, {occ} occurrences",
                      flush=True)
        buf.tofile(fh)
    return n, occ


def _token_df_entries(conn):
    """All vocabulary terms with exact DF, as sorted packed u64
    entries (hash44<<20 | df). Token-DF seeks into fts5vocab cost
    ~1.9ms each and display cleaning asks for tens of thousands
    (2026-12-27 profile: _token_df + _vocab_df_many were ~30% of
    cleaning thread-time); the asset makes them binary searches
    with definitive 0 misses. 44-bit hash collisions among 1.9M
    terms are checked at build time (expected <0.2)."""
    import hashlib
    import numpy as np
    entries = []
    for term, doc in conn.execute(
            "SELECT term, doc FROM chunks_fts_vocab"):
        h = int.from_bytes(
            hashlib.blake2b(term.encode("utf-8"),
                            digest_size=8).digest(), "little") >> 20
        entries.append((h << 20) | min(int(doc), (1 << 20) - 1))
    arr = np.array(entries, dtype=np.uint64)
    arr.sort()
    # merge hash collisions keeping the larger DF (entries sort by
    # hash then df, so the last of each hash group wins)
    if len(arr):
        hashes = arr >> np.uint64(20)
        keep = np.ones(len(arr), dtype=bool)
        keep[:-1] = hashes[:-1] != hashes[1:]
        dropped = int(len(arr) - int(keep.sum()))
        if dropped:
            print(f"token-df hash collisions merged: {dropped}",
                  flush=True)
        arr = arr[keep]
    print(f"token-df entries: {len(arr)}", flush=True)
    return arr


def _write_asset(tokens: list[str], occ_path: str, out_path: str,
                 chunk_total: int, tokdf=None) -> dict:
    """Sort occurrence keys in place (memmap, so RAM stays bounded)
    and run-length encode them into the asset layout."""
    import numpy as np
    occ = np.memmap(occ_path, dtype="<u8", mode="r+")
    print(f"sorting {len(occ)} occurrence keys...", flush=True)
    occ.sort()
    occ.flush()
    # distinct keys + counts, chunked boundary detection over the
    # sorted memmap (numpy per block; a Python loop over ~79M keys
    # or a whole-array unique would blow the build host's RAM)
    uniq_path = occ_path + ".uniq"
    cnt_path = occ_path + ".cnt"
    n_bi = n_tri = 0
    df_hist: dict[int, int] = {}
    prev_key = None
    prev_run = 0
    with open(uniq_path, "wb") as fu, open(cnt_path, "wb") as fc:
        def _emit(keys_arr, cnts_arr):
            nonlocal n_bi, n_tri
            if len(keys_arr) == 0:
                return
            fu.write(np.asarray(keys_arr, dtype="<u8").tobytes())
            fc.write(np.asarray(cnts_arr, dtype="<u4").tobytes())
            n_tri += int(np.count_nonzero(
                np.asarray(keys_arr) >> np.uint64(63)))
            n_bi += len(keys_arr) - int(np.count_nonzero(
                np.asarray(keys_arr) >> np.uint64(63)))
            capped = np.minimum(np.asarray(cnts_arr), CAP)
            vals, freq = np.unique(capped, return_counts=True)
            for v, f in zip(vals.tolist(), freq.tolist()):
                df_hist[int(v)] = df_hist.get(int(v), 0) + int(f)
        block = 8_000_000
        for start in range(0, len(occ), block):
            arr = np.asarray(occ[start:start + block])
            if len(arr) == 0:
                continue
            bounds = np.flatnonzero(arr[1:] != arr[:-1]) + 1
            starts = np.concatenate(([0], bounds))
            ends = np.concatenate((bounds, [len(arr)]))
            keys = arr[starts]
            cnts = (ends - starts).astype(np.uint64)
            if prev_key is not None and len(keys) and \
                    int(keys[0]) == prev_key:
                cnts[0] += prev_run
                prev_key, prev_run = None, 0
            elif prev_key is not None:
                _emit(np.array([prev_key], dtype=np.uint64),
                      np.array([prev_run], dtype=np.uint64))
                prev_key, prev_run = None, 0
            if len(keys):
                # hold back the last run: it may continue next block
                prev_key, prev_run = int(keys[-1]), int(cnts[-1])
                _emit(keys[:-1], cnts[:-1])
        if prev_key is not None:
            _emit(np.array([prev_key], dtype=np.uint64),
                  np.array([prev_run], dtype=np.uint64))
    del occ
    print(f"distinct: {n_bi} bigrams, {n_tri} trigrams; "
          f"df1={df_hist.get(1, 0)} df2={df_hist.get(2, 0)} "
          f"df>=3={sum(v for k, v in df_hist.items() if k >= 3)}",
          flush=True)
    # bigrams sort before trigrams (high bit), so the uniq stream is
    # already [bigrams..., trigrams...] in key order
    uniq = np.memmap(uniq_path, dtype="<u8", mode="r")
    cnts = np.memmap(cnt_path, dtype="<u4", mode="r")
    assert len(uniq) == n_bi + n_tri
    dict_blob = b"".join(
        struct.pack("<H", len(t.encode("utf-8"))) + t.encode("utf-8")
        for t in tokens)
    off = (64 + len(dict_blob) + 7) & ~7
    # v2 bucketed layout: entries grouped by first token with a
    # small RAM-resident directory, so a lookup touches 1-2 mmap
    # pages instead of ~24 scattered pages of a global binary
    # search over 145MB (measured 2.3ms/lookup cold, 2026-12-27).
    # Bigram entry u32 = (b<<16)|df (19.7MB, loaded into RAM);
    # trigram entry u64 = ((b<<16|c)<<16)|df (mmap, bucket-local).
    bi_keys = np.asarray(uniq[:n_bi], dtype=np.uint64)
    bi_cnts = np.asarray(cnts[:n_bi], dtype=np.uint64)
    tri_keys = np.asarray(uniq[n_bi:], dtype=np.uint64)
    tri_cnts = np.asarray(cnts[n_bi:], dtype=np.uint64)
    def _offsets(first_ids):
        counts = np.bincount(first_ids, minlength=len(tokens))
        return np.concatenate(([0], np.cumsum(counts))).astype("<u4")
    bi_off = _offsets((bi_keys >> 16).astype(np.int64))
    tri_off = _offsets(((tri_keys >> 32) & 0xFFFF).astype(np.int64))
    bi_entries = (((bi_keys & 0xFFFF) << 16) | bi_cnts).astype("<u4")
    tri_entries = ((((tri_keys & 0xFFFFFFFF) << 16)
                    | tri_cnts)).astype("<u8")
    import numpy as _np
    if tokdf is None:
        tokdf = _np.zeros(0, dtype=_np.uint64)
    tokdf_off = _np.concatenate(
        ([0], _np.cumsum(_np.bincount(
            (tokdf >> _np.uint64(48)).astype(_np.int64),
            minlength=65536)))).astype("<u4") if len(tokdf) else \
        _np.zeros(65537, dtype="<u4")
    with open(out_path, "wb") as fh:
        fh.write(b"YPH1" + struct.pack(
            "<IIQQQIIQ", 3, len(tokens), n_bi, n_tri, chunk_total,
            MIN_DF, CAP, len(tokdf)))
        fh.write(b"\0" * (64 - 4 - struct.calcsize("<IIQQQIIQ")))
        fh.write(dict_blob)
        fh.write(b"\0" * (off - 64 - len(dict_blob)))
        fh.write(bi_off.tobytes())
        fh.write(tri_off.tobytes())
        fh.write(bi_entries.tobytes())
        fh.write(tri_entries.tobytes())
        fh.write(tokdf_off.tobytes())
        fh.write(_np.asarray(tokdf, dtype="<u8").tobytes())
    size = os.path.getsize(out_path)
    print(f"asset ready: {out_path} ({size / 1e6:.1f} MB)",
          flush=True)
    return {"tokens": len(tokens), "bigrams": n_bi,
            "trigrams": n_tri, "size": size, "df_hist": df_hist}


def _verify(out_path: str, conn, tokens: list[str],
            occ_path: str) -> None:
    """Sampled exactness check against direct FTS phrase queries:
    stored phrases across the df range (1 and 2 included) and
    random common-token pairs that must be definitive misses."""
    import random
    os.environ["PHRASE_HASH_PATH"] = os.path.abspath(out_path)
    from . import retrieval as R
    R._phrase_asset = None
    R._phrase_asset_sig = None
    R._phrase_asset_checked = 0.0
    asset = R._load_phrase_asset()
    assert asset is not None, "built asset does not load"
    rng = random.Random(20261227)
    checks: list[tuple[str, int | None]] = []
    import numpy as _np
    uniq = _np.memmap(occ_path + ".uniq", dtype="<u8", mode="r")
    cnts = _np.memmap(occ_path + ".cnt", dtype="<u4", mode="r")
    for want_df in (1, 2, 3, 10, 100, 500):
        got = 0
        for _try in range(4000):
            if got >= 25:
                break
            i = rng.randrange(len(uniq))
            if int(cnts[i]) != want_df:
                continue
            key = int(uniq[i])
            if key >> 63:
                phrase = " ".join(tokens[(key >> sh) & 0xFFFF]
                                  for sh in (32, 16, 0))
            else:
                phrase = " ".join(tokens[(key >> sh) & 0xFFFF]
                                  for sh in (16, 0))
            checks.append((phrase, want_df))
            got += 1
    misses = 0
    while misses < 60:
        phrase = " ".join(rng.choice(tokens) for _ in range(2))
        if R._asset_phrase_df(asset, phrase) == 0:
            checks.append((phrase, 0))
            misses += 1
    bad = 0
    for phrase, want in checks:
        direct = conn.execute(
            "SELECT count(*) FROM (SELECT 1 FROM chunks_fts "
            "WHERE chunks_fts MATCH ? LIMIT ?)",
            ('"%s"' % phrase.replace('"', " "), CAP)).fetchone()[0]
        got = R._asset_phrase_df(asset, phrase)
        if int(direct) != want or got != want:
            bad += 1
            print(f"MISMATCH {phrase!r}: asset={got} want={want} "
                  f"direct={direct}", flush=True)
    print(f"verification: {len(checks) - bad}/{len(checks)} exact",
          flush=True)
    assert bad == 0, "phrase asset verification failed"


def build(out_path: str, occ_path: str | None = None,
          tokens: list[str] | None = None) -> dict:
    from . import retrieval as R
    from .store import chunk_count
    t0 = time.perf_counter()
    conn = R._fts_ensure()
    assert conn is not None, "FTS index unavailable"
    if tokens is None:
        tokens = _common_tokens(conn)
    print(f"pure common tokens: {len(tokens)}", flush=True)
    tmp_occ = occ_path or (out_path + ".occ")
    if occ_path is None or not os.path.exists(occ_path):
        n, occ = _count_occurrences(tokens, tmp_occ)
        print(f"stream counting done: {occ} occurrences from {n} "
              f"chunks in {time.perf_counter() - t0:.1f}s", flush=True)
    stats = _write_asset(tokens, tmp_occ, out_path, chunk_count(),
                         tokdf=_token_df_entries(conn))
    _verify(out_path, conn, tokens, tmp_occ)
    if occ_path is None:
        for stale in (tmp_occ, tmp_occ + ".uniq", tmp_occ + ".cnt"):
            try:
                os.remove(stale)
            except Exception:
                pass
    print(f"build done in {time.perf_counter() - t0:.1f}s", flush=True)
    return stats


if __name__ == "__main__":
    from .retrieval import _fts_path
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(_fts_path())), "phrase_hash.bin")
    build(os.path.abspath(out))
