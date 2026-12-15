import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["LIBRARY_DB"] = os.path.join(os.path.dirname(__file__), "test_cold.db")
os.environ["FTS_DB_PATH"] = os.path.join(os.path.dirname(__file__), "test_cold_fts.db")

from app.ingest import ingest_file
from app import retrieval as R
from app.store import chunk_count

def main():
    for p in (os.environ["LIBRARY_DB"], os.environ["FTS_DB_PATH"]):
        if os.path.exists(p):
            os.remove(p)
    sample = os.path.join(os.path.dirname(__file__), "..", "data", "sources", "sample-fa.md")
    sid, n = ingest_file(sample, title="نمونه منبع تست", author="تست")
    assert n >= 2, n

    # Regression: on a FRESH FTS file the very first connection used to
    # fail (invalid "DROP TABLE IF NOT EXISTS" SQL swallowed by a bare
    # except), so boot warm-up silently skipped the index build and
    # the first user search paid the full rebuild (~84s on Railway).
    conn = R._fts_conn()
    assert conn is not None, "first FTS connection on a fresh file failed"

    t0 = time.perf_counter()
    conn = R._fts_ensure()
    assert conn is not None
    assert R._fts_ready_count == chunk_count(), (R._fts_ready_count, chunk_count())
    build_s = time.perf_counter() - t0

    # Second ensure must be a no-op (no rebuild).
    t0 = time.perf_counter()
    assert R._fts_ensure() is not None
    assert time.perf_counter() - t0 < 1.0, "second _fts_ensure rebuilt the index"

    # Warm-up runs real searches and marks retrieval warm.
    R.warm_retrieval()
    assert R._warmed is True
    hits = R.search("بدن انسان چند درصد آب دارد؟", 6)
    assert hits, "no hits after warm-up"
    print(f"FTS build on test db: {build_s:.2f}s; hits={len(hits)}")
    print("COLD TESTS PASSED")

if __name__ == "__main__":
    main()
