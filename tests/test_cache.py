"""Answer-cache regression tests.

The cache key used to include the DB file's mtime; every WAL
checkpoint (auto-checkpoint, container restarts) bumped it and
silently invalidated the whole cache, so identical repeat questions
re-ran the full pipeline (105-125s fast runs). The key now derives
from store.library_version() (content hash), which must stay stable
across checkpoints and runtime writes.
"""
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("LIBRARY_DB", os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "data", "library.db")))

from app.answer import _cache_key, _from_cache, _to_cache
from app.store import db_path, library_version

Q = "سؤال آزمایشی کش ۹۸۷۶۵۴۳۲۱؟"

# library_version is memoized and content-derived
v1 = library_version()
assert v1 and v1 != "?", v1
assert library_version() == v1

k1 = _cache_key(Q, "fast")
_to_cache(Q, "fast", {"answer": "cache-test", "hits": [], "related": [],
                      "found": False})
# a WAL checkpoint must not change the key
c = sqlite3.connect(db_path())
c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
c.close()
time.sleep(1.05)
k2 = _cache_key(Q, "fast")
assert k1 == k2, (k1, k2)
hit = _from_cache(Q, "fast")
assert hit is not None and hit["answer"] == "cache-test", hit

# cleanup the test row
c = sqlite3.connect(db_path())
c.execute("DELETE FROM qa_cache WHERE cache_key=?", (k1,))
c.commit()
c.close()
assert _from_cache(Q, "fast") is None

print("CACHE TESTS PASSED")
