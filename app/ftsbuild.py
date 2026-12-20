"""Build the prebuilt FTS asset shipped to Railway (FTS_URL).

The asset is a single fts.db containing:
- chunks_fts (contentless FTS5) + fts_ids + fts_meta(chunk_count,
  library_version) — so boot warm-up validates and uses it instead
  of rebuilding the index for 456,910 chunks on every start
  (135.8s locally; ~17 min + restart loop on Railway, 2026-12-19).
- phrase_df(phrase, df): exact document frequencies (capped at
  500, matching runtime _phrase_df semantics) for every bigram and
  trigram whose tokens are pure-letter and occur in >= MIN_DF
  chunks. Values are counted in one token-stream pass over the
  same normalized texts the FTS index holds, then verified equal
  to direct FTS phrase queries on a 3,200-phrase sample (build
  fails on any mismatch), so the table is an exact cache:
  display cleaning's n-gram/seam scoring turns 60k+ posting-list
  scans per heavy question into indexed seeks. Phrases not in
  the table (rare or digit-bearing tokens, 4-grams) fall back to
  the FTS query at runtime, unchanged.

Usage: python -m app.ftsbuild [out_path]   (default: data/fts.db)
"""
import os
import sqlite3
import sys
import time

MIN_DF = 50
CAP = 500


def build(out_path: str, fresh: bool = False) -> None:
    os.environ["FTS_DB_PATH"] = out_path
    if fresh and os.path.exists(out_path):
        os.remove(out_path)
    from . import retrieval as R
    from .normalize import normalize
    from .store import chunk_count, iter_id_text, library_version

    t0 = time.perf_counter()
    conn = R._fts_ensure()  # no-op when a matching index already exists
    assert conn is not None, "FTS build failed"
    # build-time only: the asset is rebuildable, skip fsync costs
    conn.execute("PRAGMA journal_mode=MEMORY")
    conn.execute("PRAGMA synchronous=OFF")
    total = chunk_count()
    print(f"FTS index built: {total} chunks in "
          f"{time.perf_counter() - t0:.1f}s", flush=True)

    # common-token set from the FTS vocabulary
    common = {t for t, d in conn.execute(
        "SELECT term, doc FROM chunks_fts_vocab WHERE doc >= ?",
        (MIN_DF,))}
    print(f"common tokens (df>={MIN_DF}): {len(common)}", flush=True)

    # Count phrase DFs in one token-stream pass. Per-phrase FTS
    # queries measured 438/s (17.8M phrases -> 11h); stream
    # counting is minutes. The stream tokenizes normalize(text)
    # the way FTS5 unicode61 does (alphanumeric runs), and only
    # pure-letter phrases are stored — for those, stream DF is
    # verified below to equal FTS phrase DF exactly on a large
    # sample. Phrases with digits/marks are not stored; the
    # runtime falls back to its FTS query for them, unchanged.
    import re as _re
    _tok_re = _re.compile(r"[^\W_]+", _re.UNICODE)
    # Stored phrases must tokenize identically in the stream and in
    # FTS5 unicode61. Verification caught the exceptions: FTS folds
    # Latin diacritics (remove_diacritics) and mark-bearing or
    # mixed-script tokens split differently ('j nz w', 'ی هaا').
    # Restrict to Persian/Arabic letters and plain ASCII words —
    # the fa/ar scoring phrases — everything else falls back to
    # the runtime FTS query, unchanged.
    # single-letter ASCII tokens still mismatch (FTS folds
    # diacritic-bearing variants like 'ź' to 'z'; the stream does
    # not) — ASCII tokens need length >= 2; Arabic letters are
    # not folded by unicode61
    _pure_re = _re.compile(
        r"^(?:[ؠ-يٮ-ۓۺ-ۼۿ]+|[a-z]{2,})$")
    pure_common = {t for t in common if _pure_re.match(t)}
    print(f"pure-letter common tokens: {len(pure_common)}", flush=True)
    conn.execute("DROP TABLE IF EXISTS cand")
    t0 = time.perf_counter()
    counts: dict[str, int] = {}
    n_chunks = 0
    for _cid, text in iter_id_text():
        n_chunks += 1
        toks = _tok_re.findall(normalize(text))
        seen: set[str] = set()
        for i in range(len(toks) - 1):
            a, b = toks[i], toks[i + 1]
            if a in pure_common and b in pure_common:
                seen.add(a + " " + b)
                if i + 2 < len(toks) and toks[i + 2] in pure_common:
                    seen.add(a + " " + b + " " + toks[i + 2])
        for p in seen:
            counts[p] = counts.get(p, 0) + 1
        if n_chunks % 100000 == 0:
            print(f"counted {n_chunks} chunks, {len(counts)} phrases, "
                  f"{time.perf_counter() - t0:.0f}s", flush=True)
    print(f"stream counting done: {len(counts)} phrases from "
          f"{n_chunks} chunks in {time.perf_counter() - t0:.1f}s",
          flush=True)

    conn.execute("DROP TABLE IF EXISTS phrase_df")
    conn.execute("CREATE TABLE phrase_df(phrase TEXT PRIMARY KEY,"
                 " df INTEGER NOT NULL)")
    # df<3 phrases are not stored: they are most of the table's
    # bulk, and the runtime FTS fallback answers them exactly.
    rows = sorted((p, min(c, CAP)) for p, c in counts.items() if c >= 3)
    del counts
    done = len(rows)
    for i in range(0, done, 50000):
        conn.executemany("INSERT INTO phrase_df VALUES (?,?)",
                         rows[i:i + 50000])
    conn.commit()
    print(f"phrase_df stored: {done} phrases", flush=True)
    meta = {
        "chunk_count": str(total),
        "library_version": library_version(),
        "phrase_min_df": str(MIN_DF),
        "phrase_cap": str(CAP),
        "phrase_count": str(done),
    }
    for k, v in meta.items():
        conn.execute("INSERT OR REPLACE INTO fts_meta(key,value)"
                     " VALUES (?,?)", (k, v))
    conn.commit()

    # verify: sampled table values must equal direct FTS queries
    sample = [r[0] for r in conn.execute(
        "SELECT phrase FROM phrase_df ORDER BY RANDOM() LIMIT 3000")]
    sample += [r[0] for r in conn.execute(
        "SELECT phrase FROM phrase_df ORDER BY df DESC LIMIT 200")]
    bad = 0
    for phrase in sample:
        direct = conn.execute(
            "SELECT count(*) FROM (SELECT 1 FROM chunks_fts"
            " WHERE chunks_fts MATCH ? LIMIT ?)",
            ('"%s"' % phrase.replace('"', " "), CAP)).fetchone()[0]
        table = conn.execute(
            "SELECT df FROM phrase_df WHERE phrase=?",
            (phrase,)).fetchone()[0]
        if int(direct) != int(table):
            bad += 1
            print(f"MISMATCH {phrase!r}: table={table} direct={direct}",
                  flush=True)
    print(f"verification: {len(sample) - bad}/{len(sample)} exact",
          flush=True)
    assert bad == 0, "phrase table verification failed"

    conn.execute("VACUUM")
    conn.commit()
    conn.close()
    size = os.path.getsize(out_path) / 1e6
    print(f"asset ready: {out_path} ({size:.0f} MB), "
          f"library_version={meta['library_version']}", flush=True)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--fresh"]
    out = args[0] if args else os.path.join(
        os.path.dirname(__file__), "..", "data", "fts.db")
    build(os.path.abspath(out), fresh="--fresh" in sys.argv)
