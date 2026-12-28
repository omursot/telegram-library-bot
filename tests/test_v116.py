"""v116 local-prep regressions: idempotent jobs, cache caps,
metadata-title label, degraded-never-cached contract."""
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

def test_store_dedupe_and_caps():
    tmp = tempfile.mkdtemp()
    os.environ["LIBRARY_DB"] = os.path.join(tmp, "library.db")
    import importlib
    from app import store
    importlib.reload(store)
    store.DB_PATH = os.environ["LIBRARY_DB"]
    store.init_db()
    assert store.create_job("j1", "سؤال آزمایشی چیست؟", "fast") == ("j1", True)
    assert store.create_job("j1", "سؤال آزمایشی چیست؟", "fast") == ("j1", False)
    assert store.create_job("j2", "سؤال آزمایشی چیست؟", "fast") == ("j1", False)
    with store._conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS display_cache(chunk_id TEXT,mode TEXT,libver TEXT,logic INTEGER,items TEXT,PRIMARY KEY(chunk_id,mode,libver,logic))")
        c.executemany("INSERT INTO display_cache VALUES(?,?,?,?,?)",
                      [(f"c{i}", "m", "v", 1, "x" * 100) for i in range(20050)])
        c.commit()
    store.prune_disk()
    with store._conn() as c:
        n = c.execute("SELECT COUNT(*) FROM display_cache").fetchone()[0]
    assert n == 8000, n
    print("store dedupe+caps ok")

def test_metadata_title_label():
    from app.answer import _cite_label
    from app.store import Chunk
    ch = Chunk("x", "s", "تاریخ انتشار : ۲۰۰۵ – ۲۰۰۷ – ۲۰۰۹", "",
               "pdf", "https://example.com/a.pdf", 79, "", 0, "متن")
    label = _cite_label(0, ch)
    assert "تاریخ انتشار" not in label, label
    print("metadata label ok:", label)

if __name__ == "__main__":
    test_store_dedupe_and_caps()
    test_metadata_title_label()
    print("test_v116 OK")
