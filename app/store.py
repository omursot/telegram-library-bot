import hashlib
import json
import os
import sqlite3
import zlib
from dataclasses import dataclass, asdict

DB_PATH = os.getenv("LIBRARY_DB", os.path.join(os.path.dirname(__file__), "..", "data", "library.db"))

@dataclass
class Chunk:
    chunk_id: str
    source_id: str
    title: str
    author: str
    source_type: str  # pdf / docx / txt / md / url
    uri: str
    page: int | None
    section: str
    chunk_index: int
    text: str

    @property
    def id(self) -> str:
        return self.chunk_id

def db_path() -> str:
    return DB_PATH

_WAL_DONE = [False]

def _conn():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    if not _WAL_DONE[0]:
        # WAL: heavy jobs write display/passage/translation caches
        # constantly; in rollback-journal mode every write blocked
        # poll reads and connections dropped live (2026-12-27)
        try:
            c.execute("PRAGMA journal_mode=WAL")
        except Exception:
            pass
        _WAL_DONE[0] = True
    # v120: synchronous/autocheckpoint are per-connection; set on
    # every connection (later conns ran FULL fsync per commit)
    try:
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA wal_autocheckpoint=256")
    except Exception:
        pass
    c.row_factory = sqlite3.Row
    # 20s, not 120s: a locked DB must degrade a question, not wedge
    # a worker for two minutes (2026-12-19 queue lock)
    c.execute("PRAGMA busy_timeout=20000")
    # Read-heavy workload: a modest page cache + mmap (file-backed,
    # evictable under the memory cap) makes scattered chunk fetches
    # much cheaper on slow volume storage.
    # v109: smaller page cache/mmap — several connections at the
    # old sizes held tens of MB of the 512MB budget (2026-12-20
    # restart loop); the OS page cache still serves hot pages.
    c.execute("PRAGMA cache_size=-2000")
    c.execute("PRAGMA mmap_size=8388608")
    return c

def _db_sig() -> tuple:
    """Cheap change signature of the DB files (main + WAL)."""
    sig = []
    for p in (DB_PATH, DB_PATH + "-wal"):
        try:
            st = os.stat(p)
            sig.append((st.st_ino, st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append(None)
    return tuple(sig)

# --- schema handling -------------------------------------------------------
# Slim schema (post deploy-fit migration): chunks(chunk_id, source_id, page,
# section, chunk_index, text_z) with title/author/source_type/uri only in
# sources. Legacy schema additionally has denormalized title/author/
# source_type/uri and a plain `text` column. All reads work on both: text
# comes from text_z when present (zlib-compressed UTF-8), else from `text`;
# metadata always comes from sources via JOIN (sources is the truth, so
# retitle_source only updates sources).
_COLS_CACHE: dict[str, frozenset] = {}

def _chunks_columns() -> frozenset:
    cols = _COLS_CACHE.get(DB_PATH)
    if cols is None:
        with _conn() as c:
            cols = frozenset(r[1] for r in c.execute("PRAGMA table_info(chunks)"))
        _COLS_CACHE[DB_PATH] = cols
    return cols

_INIT_SIG: tuple | None = None

def init_db():
    # Schema DDL used to run on every read call (chunk_count,
    # get_chunks_by_ids, ...): hundreds of lock-taking executes per
    # question. Run it once per DB-file incarnation instead.
    global _INIT_SIG
    sig = _db_sig()
    if sig == _INIT_SIG and sig[0] is not None:
        return
    with _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS sources(
            source_id TEXT PRIMARY KEY, title TEXT, author TEXT, source_type TEXT,
            uri TEXT, meta TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        c.execute("""CREATE TABLE IF NOT EXISTS chunks(
            chunk_id TEXT PRIMARY KEY, source_id TEXT, page INTEGER, section TEXT,
            chunk_index INTEGER, text_z BLOB)""")
        cols = {r[1] for r in c.execute("PRAGMA table_info(chunks)")}
        if "text_z" not in cols:  # idempotent migration for legacy DBs
            c.execute("ALTER TABLE chunks ADD COLUMN text_z BLOB")
        c.execute("CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_id)")
        c.execute("""CREATE TABLE IF NOT EXISTS qa_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, question TEXT,
            answer TEXT, chunk_ids TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    _COLS_CACHE.pop(DB_PATH, None)
    _INIT_SIG = _db_sig()

def _compress(text: str) -> bytes:
    return zlib.compress(text.encode("utf-8"), 6)

def _row_text(row: sqlite3.Row) -> str:
    z = row["text_z"]
    if z:
        try:
            return zlib.decompress(z).decode("utf-8")
        except Exception:
            pass  # fall through to legacy plain text
    keys = row.keys()
    if "text" in keys and row["text"]:
        return row["text"]
    return ""

def _select_sql(where: str = "", order: str = "") -> str:
    cols = _chunks_columns()
    text_expr = "c.text_z, c.text" if "text" in cols else "c.text_z"
    if "title" in cols:  # legacy denormalized columns: fall back if source row missing
        meta = ("COALESCE(s.title, c.title) AS title, COALESCE(s.author, c.author) AS author, "
                "COALESCE(s.source_type, c.source_type) AS source_type, COALESCE(s.uri, c.uri) AS uri")
    else:
        meta = "s.title AS title, s.author AS author, s.source_type AS source_type, s.uri AS uri"
    return (f"SELECT c.chunk_id, c.source_id, {meta}, c.page, c.section, c.chunk_index, {text_expr} "
            f"FROM chunks c LEFT JOIN sources s ON s.source_id = c.source_id {where} {order}")

def _to_chunk(row: sqlite3.Row) -> Chunk:
    return Chunk(
        chunk_id=row["chunk_id"], source_id=row["source_id"],
        title=row["title"] or "", author=row["author"] or "",
        source_type=row["source_type"] or "", uri=row["uri"] or "",
        page=row["page"], section=row["section"] or "",
        chunk_index=row["chunk_index"], text=_row_text(row),
    )

def get_translation(chunk_id: str) -> str | None:
    return get_translation_by_key(chunk_id)

def save_translation(chunk_id: str, fa_text: str):
    save_translation_by_key(chunk_id, fa_text)

def get_translation_by_key(key: str) -> str | None:
    """Translation cache by arbitrary key: a chunk_id for single-chunk
    translations, or a synthetic "passage:..." key for merged
    multi-chunk passages (the table's key column is TEXT, so both
    live side by side)."""
    try:
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS translations (chunk_id TEXT PRIMARY KEY, fa_text TEXT)")
            row = c.execute("SELECT fa_text FROM translations WHERE chunk_id=?", (key,)).fetchone()
            return row[0] if row else None
    except Exception:
        return None

def save_translation_by_key(key: str, fa_text: str):
    try:
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS translations (chunk_id TEXT PRIMARY KEY, fa_text TEXT)")
            c.execute("INSERT OR REPLACE INTO translations (chunk_id, fa_text) VALUES (?,?)",
                      (key, fa_text))
    except Exception:
        pass

def get_cached_answer(cache_key: str) -> dict | None:
    """Whole-answer cache: a repeated question (same wording, same
    mode, same library version) replays its stored answer instead of
    re-running retrieval + judging + generation."""
    try:
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS qa_cache (cache_key TEXT PRIMARY KEY, payload TEXT)")
            row = c.execute("SELECT payload FROM qa_cache WHERE cache_key=?", (cache_key,)).fetchone()
            return json.loads(row[0]) if row else None
    except Exception:
        return None

def put_cached_answer(cache_key: str, payload: dict):
    try:
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS qa_cache (cache_key TEXT PRIMARY KEY, payload TEXT)")
            c.execute("INSERT OR REPLACE INTO qa_cache (cache_key, payload) VALUES (?,?)",
                      (cache_key, json.dumps(payload, ensure_ascii=False)))
            c.execute("DELETE FROM qa_cache WHERE rowid NOT IN"
                      " (SELECT rowid FROM qa_cache ORDER BY rowid"
                      "  DESC LIMIT 200)")
            c.commit()
    except Exception as e:
        print(f"qa_cache put failed: {type(e).__name__}: {e}", flush=True)

def get_web_result(cache_key: str) -> dict | None:
    """Rendered web payload cache (answer+sources+related+
    translations): a repeat question replays instantly instead
    of queueing behind a heavy fresh build (live repeat waited
    207s behind the queue for a 1.9s cache hit, 2026-12-27)."""
    try:
        with _conn() as c:
            row = c.execute(
                "SELECT payload FROM web_result_cache WHERE cache_key=?",
                (cache_key,)).fetchone()
            return json.loads(row[0]) if row else None
    except Exception:
        return None

def put_web_result(cache_key: str, payload: dict) -> None:
    try:
        body = json.dumps(payload, ensure_ascii=False)
        if len(body) > 262144:
            return
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS web_result_cache("
                      "cache_key TEXT PRIMARY KEY, payload TEXT)")
            c.execute("INSERT OR REPLACE INTO web_result_cache"
                      "(cache_key, payload) VALUES (?,?)",
                      (cache_key, body))
            c.execute("DELETE FROM web_result_cache WHERE rowid"
                      " NOT IN (SELECT rowid FROM web_result_cache"
                      " ORDER BY rowid DESC LIMIT 100)")
            c.commit()
    except Exception as e:
        print(f"web_result_cache put failed: {type(e).__name__}: {e}",
              flush=True)

RECOVER_RESULT = {}

def recover_disk_space() -> dict:
    """Emergency reclaim when the volume is full: dropping cache
    rows only frees pages inside the file, and VACUUM needs temp
    space the volume does not have. Vacuum into /tmp (container
    overlay), verify, then swap the compact file back. A /tmp
    backup is restored first if a previous swap died midway."""
    import shutil as _sh
    out = {"steps": []}
    tmp = "/tmp/library-vacuum.db"
    try:
        if not os.path.exists(DB_PATH) and os.path.exists(tmp):
            _sh.copyfile(tmp, DB_PATH)
            out["restored"] = True
        free = _sh.disk_usage(
            os.path.dirname(os.path.abspath(DB_PATH))).free
        out["free_mb"] = round(free / 1048576)
        out["tmp_free_mb"] = round(
            _sh.disk_usage("/tmp").free / 1048576)
        # v116: 90MB, not 40MB. Boot at 44MB free skipped reclaim
        # and the day's cache growth then reached 14-17MB free
        # with disconnects on every fresh POST/poll/fulltext
        # (2026-12-28). Reclaim while there is still headroom;
        # the vacuum runs in /tmp, so volume space is not needed.
        if free > 55 * 1048576:
            RECOVER_RESULT.update(out)
            return out
        # No source writes at all (disk is full): VACUUM INTO
        # copies live pages only, so the freelist left by prune
        # is reclaimed in the /tmp copy.
        raw = sqlite3.connect(f"file:{DB_PATH}?mode=ro",
                              uri=True, timeout=30)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
            raw.execute("VACUUM INTO ?", (tmp,))
            out["steps"].append("vacuumed")
        finally:
            raw.close()
        # Caches are live data, not freelist: drop the rebuildable
        # ones in the /tmp copy and vacuum again there.
        tmp2 = "/tmp/library-vacuum2.db"
        rw = sqlite3.connect(tmp, timeout=30)
        try:
            for tbl in ("web_result_cache", "qa_cache",
                        "passage_cache", "display_cache",
                        "web_jobs"):
                try:
                    rw.execute(f"DROP TABLE IF EXISTS {tbl}")
                    out["steps"].append(f"dropped {tbl}")
                except Exception as e:
                    out["steps"].append(f"drop {tbl}: {e}")
            rw.commit()
            if os.path.exists(tmp2):
                os.remove(tmp2)
            rw.execute("VACUUM INTO ?", (tmp2,))
            out["steps"].append("vacuumed2")
        finally:
            rw.close()
        os.replace(tmp2, tmp)
        chk = sqlite3.connect(tmp).execute(
            "PRAGMA integrity_check").fetchone()[0]
        out["integrity"] = chk
        out["new_mb"] = round(os.path.getsize(tmp) / 1048576)
        if chk != "ok":
            RECOVER_RESULT.update(out)
            return out
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                os.remove(DB_PATH + suffix)
            except FileNotFoundError:
                pass
        _sh.copyfile(tmp, DB_PATH)
        os.remove(tmp)
        out["swapped"] = True
        out["free_mb_after"] = round(_sh.disk_usage(
            os.path.dirname(os.path.abspath(DB_PATH))).free
            / 1048576)
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    RECOVER_RESULT.update(out)
    print(f"recover_disk_space {out}", flush=True)
    return out

# Row caps for every rebuildable/runtime table (v116). passage_cache
# and display_cache had NO cap and prune_disk never touched them:
# locally they held ~183MB (display 88.6MB/139,826 rows + passage
# 85.1MB/16,042 rows + indexes) and live they grew the DB to
# 406-408MB with 14-17MB free (2026-12-28). Deleting rows frees
# pages for reuse, so the file stops growing even without VACUUM.
_CACHE_CAPS = {"web_result_cache": 100, "qa_cache": 200,
               "passage_cache": 8000, "display_cache": 8000,
               "translations": 3000, "qa_log": 1000}
_CACHE_CAPS_LOW = {"web_result_cache": 50, "qa_cache": 100,
                   "passage_cache": 3000, "display_cache": 3000,
                   "translations": 1500, "qa_log": 500}

def disk_free_mb() -> float:
    import shutil as _sh
    try:
        return _sh.disk_usage(
            os.path.dirname(os.path.abspath(DB_PATH))).free / 1048576
    except Exception:
        return 9999.0

def _cap_table(c, tbl: str, keep: int) -> int:
    try:
        return c.execute(
            f"DELETE FROM {tbl} WHERE rowid NOT IN"
            f" (SELECT rowid FROM {tbl} ORDER BY rowid"
            f"  DESC LIMIT {int(keep)})").rowcount
    except Exception:
        return -1

def prune_disk() -> dict:
    """Bound every cache/runtime table and truncate the WAL.
    Aggressive caps when free space is already low (<70MB), so
    reclaim triggers long before the 14-17MB danger zone."""
    out = {}
    try:
        import time as _t
        free = disk_free_mb()
        out["free_mb"] = round(free)
        caps = _CACHE_CAPS_LOW if free < 80 else _CACHE_CAPS
        out["aggressive"] = free < 80
        with _conn() as c:
            c.execute(_JOBS_DDL)
            out["jobs"] = c.execute(
                "DELETE FROM web_jobs WHERE finished IS NOT NULL"
                " AND finished < ?", (_t.time() - 86400,)).rowcount
            out["jobs_old"] = c.execute(
                "DELETE FROM web_jobs WHERE job_id NOT IN"
                " (SELECT job_id FROM web_jobs ORDER BY created"
                "  DESC LIMIT 300)").rowcount
            for tbl, keep in caps.items():
                out[tbl] = _cap_table(c, tbl, keep)
            c.commit()
            out["wal"] = c.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        out["free_mb_after"] = round(disk_free_mb())
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    print(f"prune_disk {out}", flush=True)
    return out

def qa_cache_logic_purge(version: int) -> bool:
    """Drop every cached answer when the answer-logic version
    changes (deploy-time invalidation, v110). Returns True
    when a purge happened; a same-version restart keeps the
    cache."""
    try:
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS qa_cache (cache_key TEXT PRIMARY KEY, payload TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS qa_cache_meta (k TEXT PRIMARY KEY, v TEXT)")
            row = c.execute("SELECT v FROM qa_cache_meta WHERE k='logic'").fetchone()
            if row is not None and row[0] == str(version):
                return False
            c.execute("DELETE FROM qa_cache")
            c.execute("INSERT OR REPLACE INTO qa_cache_meta (k, v) VALUES ('logic', ?)",
                      (str(version),))
            return True
    except Exception:
        return False

def log_qa(user_id: int, question: str, answer: str, chunk_ids: list[str]):
    init_db()
    with _conn() as c:
        c.execute("INSERT INTO qa_log(user_id,question,answer,chunk_ids) VALUES(?,?,?,?)",
                  (user_id, question, answer, json.dumps(chunk_ids)))

def recent_qa(user_id: int, limit: int = 5):
    init_db()
    with _conn() as c:
        rows = c.execute("SELECT question, answer, created_at FROM qa_log WHERE user_id=? ORDER BY id DESC LIMIT ?",
                         (user_id, limit)).fetchall()
    return [dict(r) for r in rows]

def get_mode(user_id: int) -> str:
    """Per-user answer mode: 'fast' (default) or 'deep'."""
    init_db()
    with _conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS user_modes(user_id INTEGER PRIMARY KEY, mode TEXT NOT NULL)")
        row = c.execute("SELECT mode FROM user_modes WHERE user_id=?", (user_id,)).fetchone()
    return row[0] if row and row[0] in ("fast", "deep") else "fast"

def set_mode(user_id: int, mode: str):
    init_db()
    with _conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS user_modes(user_id INTEGER PRIMARY KEY, mode TEXT NOT NULL)")
        c.execute("INSERT INTO user_modes(user_id,mode) VALUES(?,?) "
                  "ON CONFLICT(user_id) DO UPDATE SET mode=excluded.mode",
                  (user_id, "deep" if mode == "deep" else "fast"))

def source_id_for(uri: str, title: str) -> str:
    return hashlib.sha256(f"{uri}|{title}".encode()).hexdigest()[:16]

def add_source(title: str, author: str, source_type: str, uri: str, pages: list[tuple[int | None, str, str]]):
    """pages: list of (page_number_or_None, section, text)"""
    from .chunking import chunk_text
    init_db()
    sid = source_id_for(uri, title)
    chunks: list[Chunk] = []
    idx = 0
    for page, section, text in pages:
        for piece in chunk_text(text):
            piece = piece.encode("utf-8", "ignore").decode("utf-8")  # drop lone surrogates from broken PDF fonts
            if len([c for c in piece if c.isalpha()]) < 30:
                continue  # junk fragment (cover marks, stray glyphs) - not evidence
            cid = hashlib.sha256(f"{sid}|{idx}|{piece[:80]}".encode()).hexdigest()[:16]
            chunks.append(Chunk(cid, sid, title, author, source_type, uri, page, section or "", idx, piece))
            idx += 1
    cols = _chunks_columns()
    names = ["chunk_id", "source_id", "page", "section", "chunk_index", "text_z"]
    if "text" in cols:
        names.append("text")  # legacy column kept empty; text_z is authoritative
    for legacy in ("title", "author", "source_type", "uri"):
        if legacy in cols:  # legacy DB: keep denormalized copies in sync until migration drops them
            names.append(legacy)
    sql = f"INSERT OR REPLACE INTO chunks({','.join(names)}) VALUES({','.join('?' * len(names))})"
    def _row(ch: Chunk):
        vals = {"chunk_id": ch.chunk_id, "source_id": ch.source_id, "page": ch.page,
                "section": ch.section, "chunk_index": ch.chunk_index,
                "text_z": _compress(ch.text), "text": "",
                "title": ch.title, "author": ch.author,
                "source_type": ch.source_type, "uri": ch.uri}
        return tuple(vals[n] for n in names)
    with _conn() as c:
        existing = c.execute("SELECT COUNT(*) FROM chunks WHERE source_id=?", (sid,)).fetchone()[0]
        if existing >= 20 and len(chunks) < existing * 0.4:
            # A broken download (challenge page, truncated file) must
            # never wipe a book's stored text.
            raise ValueError(f"refusing to shrink source {sid}: {existing} -> {len(chunks)} chunks")
        c.execute("DELETE FROM chunks WHERE source_id=?", (sid,))
        c.execute("INSERT OR REPLACE INTO sources(source_id,title,author,source_type,uri,meta) VALUES(?,?,?,?,?,?)",
                  (sid, title, author, source_type, uri, json.dumps({"chunks": len(chunks)}, ensure_ascii=False)))
        c.executemany(sql, [_row(ch) for ch in chunks])
    return sid, len(chunks)

def list_sources():
    init_db()
    with _conn() as c:
        rows = c.execute("SELECT s.*, COUNT(ch.chunk_id) AS n FROM sources s LEFT JOIN chunks ch ON ch.source_id=s.source_id GROUP BY s.source_id ORDER BY s.created_at").fetchall()
    return [dict(r) for r in rows]

def retitle_source(source_id: str, title: str, author: str | None = None) -> bool:
    init_db()
    with _conn() as c:
        if author is None:
            cur = c.execute("UPDATE sources SET title=? WHERE source_id=?", (title, source_id))
        else:
            cur = c.execute("UPDATE sources SET title=?, author=? WHERE source_id=?", (title, author, source_id))
    return cur.rowcount > 0

def delete_source(source_id: str) -> bool:
    init_db()
    with _conn() as c:
        cur = c.execute("DELETE FROM sources WHERE source_id=?", (source_id,))
        c.execute("DELETE FROM chunks WHERE source_id=?", (source_id,))
    return cur.rowcount > 0

def delete_chunks(chunk_ids: list[str]) -> int:
    init_db()
    n = 0
    with _conn() as c:
        for i in range(0, len(chunk_ids), 900):
            part = chunk_ids[i:i + 900]
            cur = c.execute(f"DELETE FROM chunks WHERE chunk_id IN ({','.join('?' * len(part))})", part)
            n += cur.rowcount
    return n

_COUNT_CACHE: tuple[tuple, int] | None = None

def chunk_count() -> int:
    global _COUNT_CACHE
    sig = _db_sig()
    if _COUNT_CACHE is not None and _COUNT_CACHE[0] == sig:
        return _COUNT_CACHE[1]
    init_db()
    with _conn() as c:
        n = c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    _COUNT_CACHE = (_db_sig(), n)
    return n

_LIB_VERSION: str | None = None

def _lib_fingerprint(c) -> str:
    """Cheap library-change fingerprint (chunk count + 1-in-997
    stored-length sample + sources shape). Validates the persisted
    library_version in milliseconds instead of rescanning 456k
    chunk ids on every boot (~18s locally, minutes on Railway,
    2026-12-19 warm-up)."""
    expr = "length(text_z)" if "text_z" in _chunks_columns() else "length(text)"
    n = c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    sample = c.execute(
        f"SELECT COALESCE(SUM({expr}),0) FROM chunks WHERE rowid % 997 = 0"
    ).fetchone()[0]
    ns, tl = c.execute(
        "SELECT COUNT(*), COALESCE(SUM(length(title)),0) FROM sources").fetchone()
    return f"{n}|{sample}|{ns}|{tl}"

def library_version() -> str:
    """Content-derived library identity, stable across runtime writes.

    The answer cache used to key on the DB file's mtime; every WAL
    checkpoint (auto-checkpoint after ~4MB of qa_log/translation/cache
    writes, and around container restarts) bumps that mtime and
    silently invalidated the whole cache. This version hashes chunk
    ids + stored-text lengths instead: runtime tables never touch
    chunks, so the value only changes when the library itself does.
    Memoized per process — the library changes only via redeploy,
    which starts a new process.

    The computed value is persisted in lib_meta inside the DB and
    revalidated by a cheap fingerprint on later boots, so a restart
    no longer pays the full 456k-id scan during warm-up."""
    global _LIB_VERSION
    if _LIB_VERSION is not None:
        return _LIB_VERSION
    try:
        init_db()
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS lib_meta"
                      "(key TEXT PRIMARY KEY, value TEXT)")
            fp = _lib_fingerprint(c)
            row = c.execute(
                "SELECT value FROM lib_meta WHERE key='library_version'"
            ).fetchone()
            row_fp = c.execute(
                "SELECT value FROM lib_meta WHERE key='lib_fingerprint'"
            ).fetchone()
            if row and row_fp and row_fp[0] == fp:
                _LIB_VERSION = row[0]
                return _LIB_VERSION
            h = hashlib.sha256()
            n = 0
            # Index-only scan over chunk ids (chunk_id hashes source +
            # index + the text's first 80 chars, so text repairs move
            # ids); reading length(text_z) for every row instead cost
            # 456k random row lookups (~3 min cold). A 1-in-997 length
            # sample plus the sources table (titles feed citation
            # labels) covers the remaining change shapes.
            for (cid,) in c.execute("SELECT chunk_id FROM chunks"):  # rowid order: deterministic for a given DB file, no 456k sort
                h.update(cid.encode())
                n += 1
            expr = "length(text_z)" if "text_z" in _chunks_columns() else "length(text)"
            for cid, ln in c.execute(
                    f"SELECT chunk_id, {expr} FROM chunks WHERE rowid % 997 = 0"):
                h.update(f"{cid}:{ln}\n".encode())
            for sid, title in c.execute(
                    "SELECT source_id, title FROM sources ORDER BY source_id"):
                h.update(f"{sid}|{title}\n".encode())
            _LIB_VERSION = f"{n}:{h.hexdigest()[:16]}"
            c.execute("INSERT OR REPLACE INTO lib_meta(key,value)"
                      " VALUES('library_version',?)", (_LIB_VERSION,))
            c.execute("INSERT OR REPLACE INTO lib_meta(key,value)"
                      " VALUES('lib_fingerprint',?)", (fp,))
            c.commit()
    except Exception:
        _LIB_VERSION = "?"
    return _LIB_VERSION

# --- persistent display cache ----------------------------------------------
# Display cleaning is a pure function of (chunk text, library version,
# answer logic, clean mode), but it is the pipeline's dominant CPU cost
# (FTS phrase scoring per sentence; a fresh رجعت question cleaned ~80
# chunks for ~70s locally and >15 min on Railway, 2026-12-19). Caching
# cleaned items in the library DB (volume-backed on Railway) makes each
# chunk clean once per library/logic version, across questions and
# restarts. Rows for other versions are ignored (keyed lookup).

def get_display_items(chunk_id: str, mode: str, libver: str,
                      logic: int) -> list | None:
    try:
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS display_cache("
                      "chunk_id TEXT, mode TEXT, libver TEXT, logic INTEGER,"
                      " items TEXT, PRIMARY KEY(chunk_id, mode, libver, logic))")
            row = c.execute(
                "SELECT items FROM display_cache WHERE chunk_id=? AND mode=?"
                " AND libver=? AND logic=?",
                (chunk_id, mode, libver, int(logic))).fetchone()
            if not row:
                return None
            return [(s, bool(g)) for s, g in json.loads(row[0])]
    except Exception:
        return None

def get_passage(chunk_id: str, mode: str, libver: str,
                logic: int) -> dict | None:
    """Persisted _merged_sentences assembly (see put_passage)."""
    try:
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS passage_cache("
                      "chunk_id TEXT, mode TEXT, libver TEXT, logic INTEGER,"
                      " payload TEXT, PRIMARY KEY(chunk_id, mode, libver, logic))")
            row = c.execute(
                "SELECT payload FROM passage_cache WHERE chunk_id=? AND mode=?"
                " AND libver=? AND logic=?",
                (chunk_id, mode, libver, int(logic))).fetchone()
            if not row:
                return None
            out = json.loads(row[0])
            out["cited"] = tuple(out["cited"])
            out["pages"] = tuple(out["pages"]) if out["pages"] else None
            out["gaps"] = [bool(g) for g in out["gaps"]]
            out["cited_flags"] = [bool(g) for g in out["cited_flags"]]
            return out
    except Exception:
        return None

def put_passage(chunk_id: str, mode: str, libver: str,
                logic: int, out: dict) -> None:
    try:
        payload = json.dumps(out, ensure_ascii=False)
        if len(payload) > 524288:
            return
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS passage_cache("
                      "chunk_id TEXT, mode TEXT, libver TEXT, logic INTEGER,"
                      " payload TEXT, PRIMARY KEY(chunk_id, mode, libver, logic))")
            c.execute("INSERT OR REPLACE INTO passage_cache"
                      "(chunk_id, mode, libver, logic, payload)"
                      " VALUES (?,?,?,?,?)",
                      (chunk_id, mode, libver, int(logic), payload))
            c.commit()
    except Exception:
        pass

def put_display_items(chunk_id: str, mode: str, libver: str,
                      logic: int, items: list) -> None:
    try:
        payload = json.dumps([[s, 1 if g else 0] for s, g in items],
                             ensure_ascii=False)
        if len(payload) > 262144:
            return
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS display_cache("
                      "chunk_id TEXT, mode TEXT, libver TEXT, logic INTEGER,"
                      " items TEXT, PRIMARY KEY(chunk_id, mode, libver, logic))")
            c.execute("INSERT OR REPLACE INTO display_cache"
                      "(chunk_id, mode, libver, logic, items)"
                      " VALUES (?,?,?,?,?)",
                      (chunk_id, mode, libver, int(logic), payload))
            c.commit()
    except Exception:
        pass

# --- web jobs (persisted so a process restart cannot lose a question) ---
# v109 (2026-12-20): jobs used to live in an in-memory dict; every
# Railway restart mid-build turned the visitor's question into
# «برنامه از نو راه افتاده و این سؤال گم شده». Jobs now persist in
# SQLite: on startup, unfinished jobs are requeued (attempts capped)
# and finished results keep polling from the DB.
_JOBS_DDL = ("CREATE TABLE IF NOT EXISTS web_jobs("
             "job_id TEXT PRIMARY KEY, question TEXT, mode TEXT,"
             " status TEXT, result TEXT, error TEXT,"
             " created REAL, started REAL, finished REAL,"
             " attempts INTEGER)")

_JOBS_DDL_DONE = [False]

def _jobs_conn():
    c = _conn()
    if not _JOBS_DDL_DONE[0]:
        c.execute(_JOBS_DDL)
        _JOBS_DDL_DONE[0] = True
    return c

_JOB_COUNT = [0]
_LAST_PRUNE = [0.0]

def _safe_prune():
    try:
        prune_disk()
    except Exception:
        pass

def find_active_job(question: str, mode: str) -> str | None:
    """A queued/running job for the same question+mode, if any.
    A retry after a disconnected POST joins that job instead of
    queueing a second heavy build behind the single worker."""
    import time as _t
    try:
        with _jobs_conn() as c:
            row = c.execute(
                "SELECT job_id FROM web_jobs WHERE question=?"
                " AND mode=? AND status IN ('queued','running')"
                " AND created > ? ORDER BY created DESC LIMIT 1",
                (question, mode, _t.time() - 1800)).fetchone()
            return row[0] if row else None
    except Exception:
        return None

def create_job(job_id: str, question: str, mode: str) -> tuple[str, bool]:
    """Idempotent job creation. Returns (job_id, created).
    Same job_id (client request_id retry) or same active
    question+mode -> the existing job, created=False."""
    import time as _t
    _JOB_COUNT[0] += 1
    # v120: prune never synchronously in the ask request (disk
    # free 57MB meant every POST paid cap-DELETEs + checkpoint);
    # background single-flight, at most every 10 minutes
    import time as _pt
    if _pt.time() - _LAST_PRUNE[0] > 600:
        _LAST_PRUNE[0] = _pt.time()
        import threading as _th
        _th.Thread(target=lambda: _safe_prune(), daemon=True).start()
    existing = find_active_job(question, mode)
    if existing and existing != job_id:
        return existing, False
    with _jobs_conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO web_jobs(job_id, question,"
            " mode, status, result, error, created, started,"
            " finished, attempts) VALUES (?,?,?,'queued',"
            " NULL, NULL, ?, NULL, NULL, 0)",
            (job_id, question, mode, _t.time()))
        c.commit()
        return job_id, cur.rowcount > 0

def job_start(job_id: str) -> None:
    import time as _t
    with _jobs_conn() as c:
        c.execute("UPDATE web_jobs SET status='running', started=?,"
                  " attempts=attempts+1 WHERE job_id=?",
                  (_t.time(), job_id))
        c.commit()

def job_finish(job_id: str, result: dict | None = None,
               error: str | None = None) -> None:
    import time as _t
    with _jobs_conn() as c:
        if error is not None:
            c.execute("UPDATE web_jobs SET status='error', error=?,"
                      " finished=? WHERE job_id=?",
                      (error, _t.time(), job_id))
        else:
            c.execute("UPDATE web_jobs SET status='done', result=?,"
                      " error=NULL, finished=? WHERE job_id=?",
                      (json.dumps(result or {}, ensure_ascii=False),
                       _t.time(), job_id))
        c.commit()

def get_job(job_id: str) -> dict | None:
    try:
        with _jobs_conn() as c:
            row = c.execute("SELECT * FROM web_jobs WHERE job_id=?",
                            (job_id,)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    out = {"status": row["status"], "mode": row["mode"],
           "created": row["created"], "started": row["started"],
           "finished": row["finished"], "attempts": row["attempts"]}
    if row["status"] == "done" and row["result"]:
        try:
            out.update(json.loads(row["result"]))
        except Exception:
            pass
    if row["error"]:
        out["error"] = row["error"]
    return out

def requeue_unfinished_jobs(max_attempts: int = 3) -> list[tuple]:
    """Jobs left queued/running by a dead process: requeue them
    (returned as (job_id, question, mode)); jobs that already used
    their attempts are failed with a re-ask message. Also prunes
    finished jobs older than 7 days."""
    import time as _t
    out = []
    try:
        with _jobs_conn() as c:
            rows = c.execute(
                "SELECT job_id, question, mode, attempts FROM web_jobs"
                " WHERE status IN ('queued','running')"
                " ORDER BY created").fetchall()
            for r in rows:
                if (r["attempts"] or 0) >= max_attempts:
                    c.execute(
                        "UPDATE web_jobs SET status='error', error=?,"
                        " finished=? WHERE job_id=?",
                        ("پاسخ این سؤال چند بار نیمه‌کاره ماند؛ دوباره بپرس.",
                         _t.time(), r["job_id"]))
                else:
                    c.execute(
                        "UPDATE web_jobs SET status='queued',"
                        " started=NULL WHERE job_id=?", (r["job_id"],))
                    out.append((r["job_id"], r["question"], r["mode"]))
            c.execute("DELETE FROM web_jobs WHERE finished IS NOT NULL"
                      " AND finished < ?", (_t.time() - 7 * 86400,))
            c.commit()
    except Exception as e:
        print(f"job requeue failed: {e}", flush=True)
    return out

def get_chunks_by_ids(ids: list[str]) -> list[Chunk]:
    """Fetch chunks by id, preserving the order of `ids`; missing ids skipped."""
    if not ids:
        return []
    init_db()
    by_id: dict[str, Chunk] = {}
    with _conn() as c:
        for i in range(0, len(ids), 900):
            part = ids[i:i + 900]
            sql = _select_sql(f"WHERE c.chunk_id IN ({','.join('?' * len(part))})")
            for r in c.execute(sql, part):
                by_id[r["chunk_id"]] = _to_chunk(r)
    return [by_id[cid] for cid in ids if cid in by_id]

def get_chunk(chunk_id: str) -> Chunk | None:
    got = get_chunks_by_ids([chunk_id])
    return got[0] if got else None

def iter_chunks(batch: int = 1000):
    """Stream all chunks (ordered like the old all_chunks) without loading
    the whole library into memory."""
    init_db()
    conn = _conn()
    try:
        cur = conn.execute(_select_sql(order="ORDER BY c.source_id, c.chunk_index"))
        while True:
            rows = cur.fetchmany(batch)
            if not rows:
                break
            for r in rows:
                yield _to_chunk(r)
    finally:
        conn.close()

def iter_id_text(batch: int = 2000):
    """Stream (chunk_id, text) pairs — lean path for FTS/index rebuilds."""
    init_db()
    cols = _chunks_columns()
    text_expr = "text_z, text" if "text" in cols else "text_z"
    conn = _conn()
    try:
        cur = conn.execute(f"SELECT chunk_id, {text_expr} FROM chunks ORDER BY source_id, chunk_index")
        while True:
            rows = cur.fetchmany(batch)
            if not rows:
                break
            for r in rows:
                yield r["chunk_id"], _row_text(r)
    finally:
        conn.close()

def source_chunks(source_id: str, limit: int | None = None) -> list[Chunk]:
    init_db()
    order = "ORDER BY c.chunk_index" + (f" LIMIT {int(limit)}" if limit else "")
    with _conn() as c:
        rows = c.execute(_select_sql("WHERE c.source_id=?", order), (source_id,)).fetchall()
    return [_to_chunk(r) for r in rows]

def get_chunks_range(source_id: str, lo_idx: int, hi_idx: int) -> list[Chunk]:
    """Chunks of one source with lo_idx <= chunk_index <= hi_idx, in
    reading order — the neighbor window a merged source passage is
    built from."""
    init_db()
    with _conn() as c:
        rows = c.execute(
            _select_sql("WHERE c.source_id=? AND c.chunk_index BETWEEN ? AND ?",
                        "ORDER BY c.chunk_index"),
            (source_id, int(lo_idx), int(hi_idx))).fetchall()
    return [_to_chunk(r) for r in rows]

def source_chunk_meta(source_id: str) -> list[tuple[int, str, int | None]]:
    """(chunk_index, section, page) for one source without
    decompressing any text — reading-unit bounds for full text."""
    init_db()
    with _conn() as c:
        rows = c.execute(
            "SELECT chunk_index, section, page FROM chunks "
            "WHERE source_id=? ORDER BY chunk_index",
            (source_id,)).fetchall()
    return [(r[0], r[1] or "", r[2]) for r in rows]

def iter_source_chunks(source_id: str, batch: int = 500):
    """Stream one source's chunks without materializing them all."""
    init_db()
    conn = _conn()
    try:
        cur = conn.execute(_select_sql("WHERE c.source_id=?", "ORDER BY c.chunk_index"), (source_id,))
        while True:
            rows = cur.fetchmany(batch)
            if not rows:
                break
            for r in rows:
                yield _to_chunk(r)
    finally:
        conn.close()

def source_chunk_ids(source_id: str, limit: int = 2500) -> list[str]:
    """Chunk ids of one source without decompressing any text."""
    init_db()
    with _conn() as c:
        rows = c.execute(
            "SELECT chunk_id FROM chunks WHERE source_id=? ORDER BY chunk_index LIMIT ?",
            (source_id, limit)).fetchall()
    return [r[0] for r in rows]

def source_titles() -> list[tuple[str, str]]:
    """(source_id, title) for every source — light alternative to list_sources."""
    init_db()
    with _conn() as c:
        rows = c.execute("SELECT source_id, title FROM sources").fetchall()
    return [(r["source_id"], r["title"] or "") for r in rows]

def source_rows() -> list[tuple[str, str, str]]:
    """(source_id, title, uri) for every source (citation book mapping)."""
    init_db()
    with _conn() as c:
        rows = c.execute("SELECT source_id, title, uri FROM sources").fetchall()
    return [(r["source_id"], r["title"] or "", r["uri"] or "") for r in rows]

def question_sections() -> list[tuple[str, str]]:
    """(book title, section) for پرسش sections of the متشابهات and
    پاسخ‌های روشنگرانه book editions — used to map bare «پرسش N»
    chapter sources back to their book."""
    init_db()
    with _conn() as c:
        rows = c.execute(
            "SELECT DISTINCT s.title AS bt, c.section AS sec FROM chunks c "
            "JOIN sources s ON s.source_id = c.source_id "
            "WHERE (c.section LIKE 'پرسش%' OR c.section LIKE 'السؤال%') "
            "AND (s.title LIKE '%متشابهات%' OR s.title LIKE '%پاسخ‌های روشنگرانه%' "
            "OR s.title LIKE '%الجواب المنير%' OR s.title LIKE '%المتشابهات%')"
        ).fetchall()
    return [(r["bt"] or "", r["sec"] or "") for r in rows]

def all_chunks() -> list[Chunk]:
    return list(iter_chunks())
