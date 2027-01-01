import math
import os
import sqlite3
from collections import Counter, defaultdict

from .normalize import content_tokens, normalize, tokenize
from .store import Chunk, chunk_count, db_path, get_chunks_by_ids, iter_id_text


def _is_nav_chunk(text: str) -> bool:
    """Site-navigation header chunks (page title + menu, no body) match
    queries by their title/menu words alone and poison the ranking.
    The Persian marker is «پرش به محتوا»; ahmedalhasan.org English
    pages carry the same header as "Skip to content ... Home Quran
    Library Topics ..." — 230 such chunks (all chunk 0, title+menu
    only) slipped past the Persian-only check and one was cited as
    evidence on 2026-12-16. The English marker sits right after the
    page title, so only the head of the chunk is checked: a body
    chunk that merely mentions the phrase later stays eligible."""
    if "پرش به محتوا" in text:
        return True
    if "skip to content" in text[:250].lower():
        return True
    # ahmedalhasan.com chapter/Q&A pages open with an audio-player and
    # site-menu header chunk («پرونده ای برای پخش موجود نیست. 00:00
    # <title> | جوانان احمد الحسن ... خانه سخنرانی ها ...»), followed
    # by a download-links chunk («دانلود PDF دانلود صوتی فهرست مطالب
    # ...»). 3,432 such header chunks (all chunk 0/1, no body) ranked
    # first for «حکم نماز مسافر» on 2026-12-16 because their title
    # words match the query; the real text sits in later chunks of
    # the same source. The markers sit at the very head, so only the
    # head is checked and body chunks stay eligible.
    head = text[:250]
    if "انتقل إلى المحتوى" in head or "انتقل الى المحتوى" in head:
        return True  # Arabic "skip to content" header (171 chunks)
    if "پرونده ای برای پخش" in head or "پرونده‌ای برای پخش" in head:
        return True
    if "دانلود" in head and "فهرست مطالب" in head:
        return True
    if len(text) < 300 and "جوانان احمد الحسن" in text \
            and "خانه" in text and "سخنرانی" in text:
        return True
    # breadcrumb chunks («درباره دعوت مبارک یمانی تماس با ما خانه »
    # گالری چند رسانه‌ای » مهدی اول، یمانی موعود کیست؟ گالری عکس و
    # تصویر») are menu + title only, no body (2026-12-17 sweep)
    if len(text) < 400 and text.count(" » ") >= 2:
        _menu = {"خانه", "گالری", "تماس", "جستجو", "درباره", "محتوا",
                 "سخنرانی", "دانلود", "صفحه", "اصلی"}
        _toks = [x.strip("،.:؛؟|«»()") for x in text.split()]
        if _toks and sum(1 for x in _toks if x in _menu) / len(_toks) >= 0.12:
            return True
    if "دقیقه بخوانید" in text[:300]:
        return True  # read-time header meta («مارس 17, 2022 2,478 در 1 دقیقه بخوانید»)
    return False

_TOC_DIGITS = None
_TOC_HEADING = None
_TOC_SENT_END = None
_TOC_QMARK = None
_TOC_NMARK = None

def _toc_features(t: str) -> tuple[int, int, int, int, int, int, int]:
    """Listing-shape features of a chunk text: bare page-number
    tokens, colons, heading markers, sentence ends, dash segments,
    numbered-question markers, numbered-item markers («3- …»,
    «-5- …», «2. …»). A table of contents is a dense run
    of short title segments — many colons/headings/page numbers,
    almost no sentences — while prose (even مسئلہ listings and
    پرسش/پاسخ pairs) carries sentence punctuation throughout."""
    global _TOC_DIGITS, _TOC_HEADING, _TOC_SENT_END, _TOC_QMARK, _TOC_NMARK
    if _TOC_DIGITS is None:
        import re as _re
        _TOC_DIGITS = _re.compile(r"^[0-9۰-۹٠-٩]{2,4}$")
        _TOC_HEADING = _re.compile(
            r"(بخش|فصل|مقدمه|مقدمۀ|جهت|اول|اوّل|دوم|سوم|چهارم|پنجم|ششم|هفتم|هشتم|نهم|دهم"
            r"|الفصل|الباب|القسم|الأول|الثاني|الثالث|الرابع|الخامس|السادس|السابع|الثامن|التاسع|العاشر)\s*[:：\-]")
        _TOC_SENT_END = _re.compile(r"[.؟!…](?!\d)")
        _TOC_QMARK = _re.compile(r"(پرسش|بشارة|بشارت)\s*[0-9۰-۹٠-٩]+")
        # numbered listing items («3- نماز خواندن…», «-5- مکان…»,
        # «2. نماز عیدین…»); bracketed footnote refs («[18] - …»)
        # do not match: the digits must be followed directly by the
        # marker punctuation, not by «]»
        _TOC_NMARK = _re.compile(
            r"(?:(?<=\s)|^)[-–]?[0-9۰-۹٠-٩]{1,3}\s*[-–.)]")
    import re as _re
    toks = t.split()
    # bare digit tokens only: bracketed footnote refs («[95]», «( [150] )»)
    # are content furniture, not TOC page numbers
    pn = sum(1 for tok in toks if _TOC_DIGITS.match(tok.strip(".,:؛«»")))
    co = t.count(":") + t.count("：")
    hd = len(_TOC_HEADING.findall(t))
    # sentence ends excluding the dots of numbered-item markers
    # («5. جبیره و مانع 6. متولی وضو 7. لمس نوشتار…» — the marker
    # dots are listing furniture, not sentences; counting them
    # let a dash-numbered topic index pass as prose,
    # احکام وضو 2026-12-17)
    se = len(_TOC_SENT_END.findall(
        _re.sub(r"\.{3,}", " ", _TOC_NMARK.sub(" ", t))))
    ds = t.count(" -") + t.count("\n-")
    qm = len(_TOC_QMARK.findall(t))
    nm = len(_TOC_NMARK.findall(t))
    return pn, co, hd, se, ds, qm, nm

def _is_title_toc_chunk(ch) -> bool:
    """Book title/imprint and table-of-contents chunks.

    Title pages («إصدارات أنصار… شرائع الإسلام الجزء الأول») and TOC
    listings (dot-leader lines, «كتاب الطهارة • كتاب الصلاة • …»)
    match content questions by the book's title words alone, carry
    the title boost, and were even judged as answering «حکم نماز
    مسافر» on 2026-12-16 — the answer then quoted reversed TOC
    text. They are not evidence for content questions. Detection is
    feature-based (imprint markers on early pages, dot-leader
    density, bullet listings), not page-number-only: end-of-book
    indexes are caught by the dot-leader features too. Measured on
    the library: ~6.5k of 284k paged chunks.

    Web-ingested books (ahmedalhasan.org BookContent) carry TOC
    chunks with no page number at all, in running-text form:
    number-dense («51 مکروهات نماز: 152 بخش سوم: سایر نمازها 154
    [این بخش چند فصل دارد:] 154 اول: سبب نماز آیات 168…») or
    dash-separated («-بخش سوم: سایر نمازها -[این بخش چند فصل
    دارد:] -اول: سبب نماز آیات…»). One such chunk was the sole
    kept hit for «نماز شب چگونه است؟» on 2026-12-17 and was quoted
    verbatim as the answer. The listing-shape rules below run on
    every chunk regardless of page: page-number density, dash
    segments, colon/heading density with almost no sentences, and
    numbered-question indexes (پرسش N listings whose entries end
    in «؟», which sentence counting alone would miss). Validated
    on the library: ~20k chunks flagged, prose (ruling chapters,
    پرسش/پاسخ pairs, footnote-heavy content) unflagged — sentence
    punctuation is the guard.

    A further web-TOC shape is the dash-numbered topic index
    («ته است 3- نماز خواندن در پوستین 4- نماز خواندن در ابریشم
    5- لباس غصبی … -5- مکان نمازگزار -6- آنچه بر آن سجده
    می‌شود…»): single-digit item markers, no colons, no page
    numbers, no sentences — every rule above missed it, and on
    2026-12-17 it headed the «موضوع‌های نزدیک» list for the نماز
    شب question, opening mid-word. The numbered-item rule below
    catches it: many «N-» markers, short segments between them,
    almost no sentence punctuation. Genuine numbered ruling
    lists carry full sentences per item (sentence punctuation
    throughout, long segments), so they stay unflagged —
    validated on the library: 232 additional chunks flagged,
    the most prose-like of them the same repeated topic index;
    نماز مسافر p.177, نماز شب and footnote-heavy prose unflagged."""
    # Fold presentation-form glyphs first: Arabic PDF books store
    # TOC text as presentation forms («ﺍﻟﻔﻬﺮﺱ 161 175 177…»), which
    # evaded every word/heading feature on the raw text and let a
    # presentation-form index render as a related topic
    # (2026-12-17 text-quality sweep).
    import unicodedata as _ud
    t = _ud.normalize("NFKC", ch.text or "").replace("ـ", "")
    pn, co, hd, se, ds, qm, nm = _toc_features(t)
    if pn >= 6 and co >= 6 and se <= 3:
        return True  # number-dense running TOC
    if pn >= 15 and co >= 15 and se <= 5:
        return True  # same, URL dots inflating sentence count
        # («www.almahdyoon.co … فهرست … 12 … 15 …», 2026-12-26)
    if ds >= 8 and co >= 8 and se <= 3:
        return True  # dash-separated TOC
    if co >= 10 and se <= 2 and hd >= 4 and len(t) / max(co, 1) <= 65:
        return True  # heading-dense listing without page numbers
    if qm >= 4 and pn >= 3:
        return True  # numbered-question index (پرسش/بشارة listings)
    if nm >= 8 and se <= 4 and len(t) / nm <= 60:
        return True  # dash-numbered topic index («3- … 4- … -5- …»)
    if pn >= 7 and se <= 2 and len(t) / max(pn, 1) <= 70:
        return True  # page-number soup index («الفهرس 161 175 177 187…»)
    if pn >= 5 and co >= 3 and se <= 3:
        return True  # bare-numbered index entries («05 عنوان: شرح…
        # 06 عنوان:…»): each entry carries a colon heading and
        # almost no sentence punctuation; prose with bare numbers
        # (پرسش/پاسخ pairs, rulings) ends its sentences throughout
    _title = getattr(ch, "title", "") or ""
    if ("فهرست" in _title or "فهرس" in _title
            or "المحتويات" in _title) and pn >= 3 and se <= 3:
        return True  # self-labelled contents page (title says
        # فهرست) whose entries run as numbered headings
    _idxpos = min([t.find(w) for w in ("فهرس", "فهرست", "المحتويات",
                                       "محتويات") if t.find(w) >= 0]
                  or [10 ** 9])
    if pn >= 3 and se <= 3 and _idxpos < 250 and (pn >= 5 or _idxpos < 80):
        return True  # self-labelled index with page numbers, no prose
    if _idxpos < 80 and pn >= 10:
        return True  # فهرست at the head + page-number entries;
        # «؟» in entry titles inflates the sentence count
        # (رجعت TOC as source hit, 2026-12-26)
    page = getattr(ch, "page", None)
    if page is None:
        return False
    alpha = len([c for c in t if c.isalpha()])
    imprint = ("إصدارات" in t or "انتشارات" in t or "الطبعة" in t
               or "www." in t or "almahdyoon" in t)
    if page <= 3 and alpha < 300 and imprint:
        return True
    # a near-empty opening page is title material («فهرست 1 دستور ما
    # قرآن … گردآوری: حسین طاهر», 49 alpha chars); content chunks
    # run to ~1000 chars. A short but complete prose sentence on an
    # opening page is still content, not a title page.
    prose_sentence = (
        se >= 1 and alpha >= 80 and len(t.split()) >= 12 and not imprint
        and "فهرست" not in t and "المحتويات" not in t
        and "محتويات" not in t and t.count("•") < 2)
    if page <= 2 and alpha < 120 and not prose_sentence:
        return True
    if page <= 3 and alpha < 260 and ("فهرست" in t or "المحتويات" in t
                                      or "محتويات" in t):
        return True
    dot_ratio = t.count(".") / max(len(t), 1)
    if dot_ratio > 0.28:
        return True
    lines = [l for l in t.splitlines() if l.strip()]
    dot_lines = sum(1 for l in lines if "...." in l)
    if dot_lines >= 2 and dot_lines / max(len(lines), 1) >= 0.5:
        return True
    if page <= 8 and alpha < 220 and t.count("•") >= 2:
        return True
    if page <= 6 and alpha < 170 and ("الجزء" in t or "جلد" in t) \
            and ("كتاب" in t or "کتاب" in t):
        return True
    return False

# --- FTS5 keyword search (primary; fast and light enough for Railway Free) ---
# The FTS index lives in its own file (FTS_DB_PATH). On Railway set it to
# /tmp/fts.db so the 0.5GB volume only holds library.db + embeddings; the
# index rebuilds itself from library.db at startup when missing or stale.
# The table is contentless (content=''): the duplicated normalized text
# (521MB of the old 813MB index) is gone. detail stays 'full' because
# bm25() returns 0.0 for every row with detail=column/none on SQLite
# 3.45 — ranking would degenerate to insertion order. Contentless tables
# return NULL for column values, so chunk ids are mapped through the FTS
# rowid via a small side table (fts_ids). Rebuild streams chunk texts
# from a DB cursor in batches — the library never sits in RAM.
_FTS_DDL = "CREATE VIRTUAL TABLE chunks_fts USING fts5(norm_text, content='', detail=full)"

def _fts_path() -> str:
    return os.getenv("FTS_DB_PATH") or os.path.join(os.path.dirname(db_path()), "fts.db")

import threading as _threading
_fts_local = _threading.local()
_fts_generation = 0
_fts_ready_count = -1
_fts_schema_gen = -1  # generation whose on-disk schema was verified
_fts_build_lock = _threading.Lock()

def _fts_conn() -> sqlite3.Connection | None:
    """Per-thread cached FTS connection. Opening a fresh connection
    (plus schema-check DDL and a commit) on every search cost several
    milliseconds each and dominated pointer-followup time."""
    gen = getattr(_fts_local, "gen", -1)
    if gen == _fts_generation and getattr(_fts_local, "conn", None) is not None:
        return _fts_local.conn
    try:
        conn = sqlite3.connect(_fts_path())
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA cache_size=-2000")
        # 16MB mmap window (v109, was 64MB): touched mmap pages
        # count toward RSS on the 512MB host; the OS page cache
        # still serves hot pages without the large mapping
        conn.execute("PRAGMA mmap_size=16777216")
        if _fts_schema_gen != _fts_generation:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='chunks_fts'").fetchone()
            sql = row[0] or "" if row else ""
            if row is None or "content=''" not in sql or "chunk_id" in sql or "detail=column" in sql:
                # missing, legacy (content-storing) or interim schema -> start fresh
                conn.execute("DROP TABLE IF EXISTS chunks_fts")
                conn.execute(_FTS_DDL)
                conn.execute("DROP TABLE IF EXISTS fts_meta")
                conn.execute("DROP TABLE IF EXISTS fts_ids")
                conn.commit()
            conn.execute("CREATE TABLE IF NOT EXISTS fts_meta(key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS fts_ids(rowid INTEGER PRIMARY KEY, chunk_id TEXT)")
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts_vocab USING fts5vocab(chunks_fts, 'row')")
            conn.commit()
            globals()["_fts_schema_gen"] = _fts_generation
        _fts_local.conn = conn
        _fts_local.gen = _fts_generation
        return conn
    except Exception as e:
        # Never fail silently: a swallowed error here once made boot
        # warm-up report success while the first user search paid the
        # full index rebuild.
        print(f"FTS connection failed: {type(e).__name__}: {e}", flush=True)
        return None

def fts_conn_ready() -> sqlite3.Connection | None:
    """The per-thread FTS connection when the index is already
    built, without _fts_ensure's chunk_count() recount (which
    stats the DB files on every call — the text-quality gates
    call this per token, 2026-12-17). The library is immutable
    within a process; a rebuild bumps _fts_generation and
    _fts_conn reopens against it."""
    if _fts_ready_count:
        return _fts_conn()
    return _fts_ensure()


def _fts_ensure() -> sqlite3.Connection | None:
    global _fts_generation, _fts_ready_count
    total = chunk_count()
    if _fts_ready_count == total:
        return _fts_conn()
    with _fts_build_lock:
        if _fts_ready_count == total:  # another thread built it
            return _fts_conn()
        conn = _fts_conn()
        if conn is None:
            return None
        try:
            row = conn.execute("SELECT value FROM fts_meta WHERE key='chunk_count'").fetchone()
            indexed = int(row[0]) if row else -1
            if indexed == total:
                # A prebuilt asset also carries the library version it
                # was built from; a same-count library swap must not
                # silently reuse a stale index.
                vrow = conn.execute(
                    "SELECT value FROM fts_meta WHERE key='library_version'"
                ).fetchone()
                if vrow and vrow[0]:
                    from .store import library_version as _lv
                    if vrow[0] != _lv():
                        indexed = -1
            if indexed != total:
                import time as _time
                _tb = _time.perf_counter()
                # The FTS file is disposable (rebuildable from library.db),
                # so build it in one transaction without fsyncs.
                conn.execute("PRAGMA journal_mode=MEMORY")
                conn.execute("PRAGMA synchronous=OFF")
                conn.execute("DROP TABLE IF EXISTS chunks_fts")
                conn.execute(_FTS_DDL)
                conn.execute("DELETE FROM fts_ids")
                batch: list[tuple[int, str]] = []
                ids_batch: list[tuple[int, str]] = []
                rowid = 0
                for cid, text in iter_id_text():
                    rowid += 1
                    batch.append((rowid, normalize(text)))
                    ids_batch.append((rowid, cid))
                    if len(batch) >= 2000:
                        conn.executemany("INSERT INTO chunks_fts(rowid, norm_text) VALUES (?, ?)", batch)
                        conn.executemany("INSERT INTO fts_ids(rowid, chunk_id) VALUES (?, ?)", ids_batch)
                        batch, ids_batch = [], []
                if batch:
                    conn.executemany("INSERT INTO chunks_fts(rowid, norm_text) VALUES (?, ?)", batch)
                    conn.executemany("INSERT INTO fts_ids(rowid, chunk_id) VALUES (?, ?)", ids_batch)
                conn.execute("INSERT OR REPLACE INTO fts_meta(key, value) VALUES ('chunk_count', ?)", (str(total),))
                try:
                    from .store import library_version as _lv2
                    conn.execute("INSERT OR REPLACE INTO fts_meta(key, value) VALUES ('library_version', ?)", (_lv2(),))
                except Exception:
                    pass
                conn.commit()
                conn.execute("PRAGMA synchronous=NORMAL")
                _fts_generation += 1  # other threads reopen against the new index
                _fts_local.gen = _fts_generation
                globals()["_fts_schema_gen"] = _fts_generation
                print(f"FTS index built: {total} chunks in "
                      f"{_time.perf_counter() - _tb:.1f}s", flush=True)
            _fts_ready_count = total
            return conn
        except Exception as e:
            print(f"FTS ensure failed: {type(e).__name__}: {e}", flush=True)
            return None

_df_cache: dict[tuple[int, str], int] = {}
_fts_result_cache: dict[tuple, list] = {}

_phrase_table_gen = -2  # generation whose phrase_df table presence is known
_phrase_table_ok = False

# --- compact phrase-DF asset (v113 speed) ---------------------------
# phrase_hash.bin: exact DF (capped at 500, df 1 and 2 included) for
# every bigram/trigram whose tokens are pure-letter with token DF
# >= 50, as sorted token-id keys + u16 DFs, mmap'd. It replaces the
# 270MB phrase_df SQLite table inside the FTS asset: a lookup is a
# binary search over file-backed pages, and — unlike the table,
# which stored only df>=3 — a miss for common-token phrases is a
# definitive 0, so display cleaning no longer falls back to a full
# FTS MATCH count scan for garbled/seam bigrams of common words
# (the dominant display-stage cost: قبله 50.8s -> 0.7s in the
# 2026-12-26 prototype). Phrases with a rare/digit-bearing token
# are not in the asset and keep the exact FTS fallback (their
# posting lists are small). Built by app/phrasebuild.py; shipped as
# a GitHub release asset downloaded at boot (bot.ensure_phrase_asset).
# Format: 64B header (magic YPH1, version, token/bigram/trigram/
# chunk counts, min token df, cap), token dictionary (u16 len +
# utf8 per token, id = position), bigram u32 keys, bigram u16 dfs,
# trigram u64 keys (a<<32|b<<16|c), trigram u16 dfs.
_phrase_asset = None       # dict when loaded
_phrase_asset_sig = None   # (path, size, mtime) the state belongs to
_phrase_asset_checked = 0.0

def _phrase_asset_path() -> str:
    env = os.getenv("PHRASE_HASH_PATH")
    if env:
        return env
    return os.path.join(os.path.dirname(os.path.abspath(_fts_path())),
                        "phrase_hash.bin")

def _load_phrase_asset():
    """The mmap'd phrase asset, or None when absent/stale/corrupt
    (callers then use the SQLite phrase_df table / FTS fallback,
    exactly as before). Re-checked at most every 60s so a boot-time
    download that lands after the first probe is still picked up."""
    global _phrase_asset, _phrase_asset_sig, _phrase_asset_checked
    import time as _time
    now = _time.monotonic()
    if _phrase_asset is not None:
        return _phrase_asset
    if now - _phrase_asset_checked < 60 and _phrase_asset_sig is not None:
        return None
    _phrase_asset_checked = now
    path = _phrase_asset_path()
    try:
        st = os.stat(path)
        sig = (path, st.st_size, int(st.st_mtime))
        if sig == _phrase_asset_sig:
            return None  # same file already judged unusable
        _phrase_asset_sig = sig
        import struct
        import numpy as _np
        with open(path, "rb") as fh:
            header = fh.read(64)
            if len(header) < 64 or header[:4] != b"YPH1":
                print("phrase asset: bad magic, ignoring", flush=True)
                return None
            (_ver, ntok, nbi, ntri, nchunks, _mindf, _cap,
             ntokdf) = struct.unpack_from("<IIQQQIIQ", header, 4)
            # stale asset for another library must never answer:
            # DFs would be silently wrong for every phrase
            try:
                from .store import chunk_count as _cc
                if nchunks and _cc() != nchunks:
                    print(f"phrase asset: chunk_count {nchunks} != "
                          f"library {_cc()}, ignoring", flush=True)
                    return None
            except Exception:
                pass
            tokens = {}
            for i in range(ntok):
                ln = struct.unpack("<H", fh.read(2))[0]
                tokens[fh.read(ln).decode("utf-8")] = i
            dict_end = fh.tell()
        off = (dict_end + 7) & ~7
        # v2 bucketed layout (see app/phrasebuild.py): RAM directory
        # + RAM bigram entries + mmap trigram entries grouped by
        # first token, so lookups touch 1-2 pages, not ~24 scattered
        # pages of a global binary search over the whole file.
        dir_bytes = (ntok + 1) * 4 * 2
        need = off + dir_bytes + nbi * 4 + ntri * 8 \
            + 65537 * 4 + ntokdf * 8
        if _ver != 3 or st.st_size < need:
            print("phrase asset: unsupported/truncated, ignoring",
                  flush=True)
            return None
        import numpy as _np
        from array import array as _array
        # array('I'/'Q') + bisect instead of numpy searchsorted:
        # a lookup is one binary search over ~30-300 entries and
        # numpy's per-call overhead dominated it (9.2us -> 3.4us
        # per phrase, profile 2027-01-01); same bytes, same values
        def _u32(off_, n_):
            a_ = _array("I")
            a_.frombytes(_np.memmap(
                path, dtype="<u4", mode="r", offset=off_,
                shape=(n_,)).tobytes())
            return a_
        def _u64(off_, n_):
            a_ = _array("Q")
            a_.frombytes(_np.memmap(
                path, dtype="<u8", mode="r", offset=off_,
                shape=(n_,)).tobytes())
            return a_
        bi_off = _u32(off, ntok + 1)
        tri_off = _u32(off + (ntok + 1) * 4, ntok + 1)
        # RAM: mmap page faults on the live disk made fresh
        # questions minutes-slow (2026-12-27 live رجعت 378s)
        bi_entries = _u32(off + dir_bytes, nbi)
        tri_entries = memoryview(_np.memmap(
            path, dtype="<u8", mode="r",
            offset=off + dir_bytes + nbi * 4,
            shape=(ntri,))).cast("B").cast("Q")
        _tokdf_base = off + dir_bytes + nbi * 4 + ntri * 8
        tokdf_off = _u32(_tokdf_base, 65537)
        tokdf_entries = _u64(_tokdf_base + 65537 * 4, ntokdf)
        _phrase_asset = {"tokens": tokens, "bi_off": bi_off,
                         "tri_off": tri_off, "bi": bi_entries,
                         "tri": tri_entries, "tokdf_off": tokdf_off,
                         "tokdf": tokdf_entries}
        print(f"phrase asset loaded: {ntok} tokens, {nbi} bigrams, "
              f"{ntri} trigrams, {ntokdf} token-dfs, "
              f"{st.st_size // 1048576}MB "
              f"(bigrams+tokdf in RAM, trigrams mmap)", flush=True)
        return _phrase_asset
    except Exception as e:
        if os.path.exists(path):
            print(f"phrase asset load failed: {type(e).__name__}: {e}",
                  flush=True)
        return None

def _asset_phrase_df(asset, phrase_norm: str) -> int | None:
    """Exact DF from the compact asset, 0 for a definitive miss
    (all tokens common+pure, phrase never occurs), or None when the
    asset cannot judge this phrase (rare/digit token, not 2-3
    tokens) and the caller must use the exact FTS fallback."""
    toks = phrase_norm.split()
    tokens = asset["tokens"]
    if len(toks) == 2:
        a = tokens.get(toks[0]); b = tokens.get(toks[1])
        if a is None or b is None:
            return None
        from bisect import bisect_left as _bisect
        lo = asset["bi_off"][a]; hi = asset["bi_off"][a + 1]
        bi = asset["bi"]
        pos = _bisect(bi, b << 16, lo, hi)
        if pos < hi and bi[pos] >> 16 == b:
            return bi[pos] & 0xFFFF
        return 0
    if len(toks) == 3:
        ids = [tokens.get(t) for t in toks]
        if any(i is None for i in ids):
            return None
        from bisect import bisect_left as _bisect
        a, b, c = ids
        lo = asset["tri_off"][a]; hi = asset["tri_off"][a + 1]
        tri = asset["tri"]
        key = ((b << 16) | c) << 16
        pos = _bisect(tri, key, lo, hi)
        if pos < hi and tri[pos] >> 16 == (b << 16) | c:
            return tri[pos] & 0xFFFF
        return 0
    return None

def token_df_lookup(term_norm: str) -> int | None:
    """Exact vocabulary DF from the phrase asset's token section
    (definitive 0 for terms absent from the library), or None when
    the asset is absent and the caller must seek fts5vocab."""
    asset = _load_phrase_asset()
    if asset is None or not len(asset.get("tokdf", [])):
        return None
    import hashlib
    from bisect import bisect_left as _bisect
    h = int.from_bytes(
        hashlib.blake2b(term_norm.encode("utf-8"),
                        digest_size=8).digest(), "little") >> 20
    bucket_id = h >> 28
    lo = asset["tokdf_off"][bucket_id]
    hi = asset["tokdf_off"][bucket_id + 1]
    tokdf = asset["tokdf"]
    pos = _bisect(tokdf, h << 20, lo, hi)
    if pos < hi and tokdf[pos] >> 20 == h:
        return tokdf[pos] & 0xFFFFF
    return 0

def _sqlite_phrase_table_ok(conn) -> bool:
    global _phrase_table_gen, _phrase_table_ok
    if _phrase_table_gen != _fts_generation:
        try:
            _phrase_table_ok = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name='phrase_df'").fetchone() is not None
        except Exception:
            _phrase_table_ok = False
        _phrase_table_gen = _fts_generation
    return _phrase_table_ok

_TOKEN_EXACT_RE = None

def _token_absent_exact(tok: str) -> bool:
    """True when tok is certainly absent from the vocabulary.
    Restricted to token shapes FTS5 unicode61 indexes verbatim
    (fa/ar letters, plain ASCII, digits): a token with underscore
    or Latin diacritics tokenizes/folds differently in FTS, so
    its absence from the vocab table proves nothing."""
    global _TOKEN_EXACT_RE
    if _TOKEN_EXACT_RE is None:
        import re as _re
        _TOKEN_EXACT_RE = _re.compile(
            r"^[\u0600-\u06FFa-z0-9]+$")
    return bool(_TOKEN_EXACT_RE.match(tok)) \
        and token_df_lookup(tok) == 0

def phrase_df_lookup(phrase_norm: str) -> int | None:
    """Exact phrase DF (capped at 500, matching _phrase_df semantics)
    from the compact phrase asset when present, else the prebuilt
    phrase_df table inside the FTS asset (app/ftsbuild.py), or None
    when neither can judge the phrase. Values are exact FTS-derived
    counts — a cache, never an approximation. One binary search /
    indexed seek replaces a posting-list scan (61.7k scans cost
    ~39s locally and >10 min on Railway for one رجعت question,
    2026-12-19)."""
    asset = _load_phrase_asset()
    if asset is not None:
        val = _asset_phrase_df(asset, phrase_norm)
        if val is not None:
            return val
        # a phrase containing a token absent from the whole
        # vocabulary occurs nowhere: definitive 0 without an FTS
        # count scan (garble/repair-variant phrases, 2026-12-27)
        toks = phrase_norm.split()
        if len(toks) >= 2 and any(
                _token_absent_exact(t) for t in toks):
            return 0
        if len(toks) > 3:
            # a longer phrase occurs only where every constituent
            # trigram occurs: a definitive-0 trigram settles the
            # whole phrase exactly, without a multi-common-token
            # FTS count scan («رسول الله به شکل» 5.3ms, 2027-01-01)
            for _i in range(len(toks) - 2):
                if _asset_phrase_df(
                        asset, " ".join(toks[_i:_i + 3])) == 0:
                    return 0
    conn = fts_conn_ready()
    if conn is None or not _sqlite_phrase_table_ok(conn):
        return None
    try:
        row = conn.execute(
            "SELECT df FROM phrase_df WHERE phrase=?",
            (phrase_norm,)).fetchone()
        return int(row[0]) if row else None
    except Exception:
        return None

def phrase_df_many(phrases: list[str]) -> dict[str, int]:
    """Batch phrase_df_lookup (display cleaning asks for every
    bigram of a chunk). Asset-judged phrases come back including
    definitive 0s, so the caller caches them and never pays the
    FTS fallback scan for garbled common-word bigrams; phrases the
    asset cannot judge fall through to the SQLite table batch."""
    out: dict[str, int] = {}
    todo = [p for p in dict.fromkeys(phrases) if p]
    asset = _load_phrase_asset()
    if asset is not None and todo:
        rest = []
        for ph in todo:
            val = _asset_phrase_df(asset, ph)
            if val is None:
                toks = ph.split()
                if 2 <= len(toks) <= 3 and any(
                        _token_absent_exact(t) for t in toks):
                    out[ph] = 0
                else:
                    rest.append(ph)
            else:
                out[ph] = val
        todo = rest
    if not todo:
        return out
    conn = fts_conn_ready()
    if conn is None or not _sqlite_phrase_table_ok(conn):
        return out
    try:
        for i in range(0, len(todo), 400):
            part = todo[i:i + 400]
            q = ",".join("?" * len(part))
            for ph, df in conn.execute(
                    f"SELECT phrase, df FROM phrase_df "
                    f"WHERE phrase IN ({q})", part):
                out[ph] = int(df)
    except Exception:
        return out
    return out

def _token_df(conn, token: str, total: int) -> int:
    key = (total, token)
    df = _df_cache.get(key)
    if df is None:
        _av = token_df_lookup(token)
        if _av is not None:
            if len(_df_cache) >= 4096:
                _df_cache.clear()
            _df_cache[key] = _av
            return _av
        row = conn.execute("SELECT doc FROM chunks_fts_vocab WHERE term=?", (token,)).fetchone()
        df = int(row[0]) if row else 0
        if len(_df_cache) >= 4096:
            _df_cache.clear()
        _df_cache[key] = df
    return df

def phrase_chunks(phrase: str, top_k: int = 6):
    """v225 exact-phrase FTS lane: token/RRF search drops the
    clean short identity chunk («سفیانی از فرزندان عتبه…»
    AND-rank 52, phrase-rank 2); shape phrases keep word
    order and function words."""
    conn = _fts_ensure()
    if conn is None:
        return []
    toks = [x.strip('«»"()،.:؛؟') for x in normalize(phrase).split()]
    toks = [x for x in toks if x]
    if len(toks) < 2:
        return []
    match = '"' + " ".join(toks).replace('"', "") + '"'
    try:
        rows = conn.execute(
            "SELECT rowid, bm25(chunks_fts) AS rank FROM chunks_fts "
            "WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
            (match, top_k)).fetchall()
        if not rows:
            return []
        rids = [r[0] for r in rows]
        idmap = dict(conn.execute(
            f"SELECT rowid, chunk_id FROM fts_ids WHERE rowid IN ({','.join('?' * len(rids))})",
            rids).fetchall())
        ids = [idmap[r[0]] for r in rows if r[0] in idmap]
        by_id = {c.id: c for c in get_chunks_by_ids(ids)}
        return [(by_id[i], 0.0) for i in ids if i in by_id]
    except Exception:
        return []


def _fts_search_ids(query: str, top_k: int = 50,
                    and_only: bool = False) -> list[tuple[str, float]] | None:
    """FTS hit ids with scores (higher is better), or None if FTS is
    unavailable. Chunks containing ALL distinctive query words get a rank
    boost, but the bm25 order inside each group stays as FTS ranked it.
    and_only: topical-AND matches only (pointer book scan), falling
    back to the full search when the AND is empty."""
    total = chunk_count()
    cache_key = (query, top_k, and_only, total)
    hit = _fts_result_cache.get(cache_key)
    if hit is not None:
        return list(hit)
    conn = _fts_ensure()
    if conn is None:
        return None
    q_tokens = content_tokens(query) or tokenize(query)
    if not q_tokens:
        return []
    from .normalize import topical_tokens
    uniq = list(dict.fromkeys(q_tokens))
    def _run(match: str, limit: int):
        rows = conn.execute(
            "SELECT rowid, bm25(chunks_fts) AS rank FROM chunks_fts "
            "WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
            (match, limit),
        ).fetchall()
        if not rows:
            return []
        rids = [r[0] for r in rows]
        idmap = dict(conn.execute(
            f"SELECT rowid, chunk_id FROM fts_ids WHERE rowid IN ({','.join('?' * len(rids))})",
            rids).fetchall())
        return [(idmap[r[0]], r[1]) for r in rows if r[0] in idmap]
    # Drop ultra-common tokens from the broad OR: bm25 must score every
    # matching row, and a token like علی (28% of the library) or الله
    # (18%) costs ~0.7s per query while discriminating almost nothing
    # (the topical AND/OR below carries the precision). Keep at least
    # the rarest token.
    try:
        dfs = {t: _token_df(conn, t, total) for t in uniq}
        kept = [t for t in uniq if dfs[t] <= total * 0.08]
        if kept:
            uniq = kept
        elif uniq:
            uniq = [min(uniq, key=lambda t: dfs[t])]
    except Exception:
        pass
    try:
        rows = [] if and_only else _run(" OR ".join(f'"{t}"' for t in uniq), top_k)
        topical = [t for t in dict.fromkeys(topical_tokens(query)) if len(t) >= 3]
        if topical:
            # Topical-token matches first: question-form tokens (معنای،
            # چیست) otherwise flood the OR ranking with definition-style
            # chunks and crowd out the chunks that actually discuss the
            # topic (measured: «معنای قبله چیست؟» lost every قبله chunk).
            # Arabic sources carry the definite article, so each topical
            # token also matches its ال-prefixed form (شبهات -> الشبهات).
            def _variants(t: str) -> str:
                return f'("{t}" OR "ال{t}")' if not t.startswith("ال") else f'"{t}"'
            if len(topical) >= 2:
                trows = _run(" AND ".join(_variants(t) for t in topical), top_k)
                # AND of every topical token is too strict when the
                # question names a book («حکم نماز مسافر در شرائع
                # الإسلام»): the chapter's own chunks contain نماز+مسافر
                # but not شرائع/الاسلام, so the full AND is empty and
                # the OR ranking floods with chunks merely citing the
                # book. Pair the rarest topical token with each other
                # topical token (مسافر+نماز surfaces the chapter) and
                # merge those pair-AND hits right after the full AND.
                try:
                    _dfs = {t: _token_df(conn, t, total) for t in topical}
                    _rarest = min(topical, key=lambda t: _dfs[t])
                    _pairs = sorted(
                        (t for t in topical if t != _rarest),
                        key=lambda t: _dfs[_rarest] + _dfs[t])
                    _seen = {r[0] for r in trows}
                    for _pt in _pairs:
                        for r in _run(
                                f"{_variants(_rarest)} AND {_variants(_pt)}",
                                top_k):
                            if r[0] not in _seen:
                                _seen.add(r[0])
                                trows.append(r)
                except Exception:
                    pass
                if not and_only:
                    # AND of every topical token is often empty cross-lingual
                    # (a Persian question's Arabic source shares الشبهات but
                    # not شیعه/مهدوی); fall back to topical-OR so Arabic
                    # chunks matching one topical variant still enter.
                    orows = _run(" OR ".join(_variants(t) for t in topical), top_k)
                    tids = {r[0] for r in trows}
                    trows = trows + [r for r in orows if r[0] not in tids]
            else:
                trows = _run(_variants(topical[0]), top_k)
            tids = {r[0] for r in trows}
            rows = trows + [r for r in rows if r[0] not in tids]
    except Exception:
        return None
    if and_only and not rows:
        return _fts_search_ids(query, top_k=top_k)
    result = [(cid, float(-rank)) for cid, rank in rows]  # FTS5 bm25: lower (more negative) is better
    if len(_fts_result_cache) >= 256:
        _fts_result_cache.clear()
    _fts_result_cache[cache_key] = result
    return list(result)

# --- BM25 (pure python fallback for small libraries / no FTS5) ---
class BM25:
    def __init__(self, docs: list[list[str]], k1=1.5, b=0.75):
        self.docs = docs; self.k1 = k1; self.b = b
        self.N = len(docs)
        self.avgdl = sum(len(d) for d in docs) / max(self.N, 1)
        df = Counter()
        for d in docs:
            for t in set(d):
                df[t] += 1
        self.idf = {t: math.log(1 + (self.N - n + 0.5) / (n + 0.5)) for t, n in df.items()}
        self.tf = [Counter(d) for d in docs]

    def scores(self, query_tokens: list[str]) -> list[float]:
        out = [0.0] * self.N
        for i in range(self.N):
            dl = len(self.docs[i]) or 1
            s = 0.0
            for t in query_tokens:
                if t not in self.tf[i]:
                    continue
                f = self.tf[i][t]
                s += self.idf.get(t, 0.0) * (f * (self.k1 + 1)) / (f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
            out[i] = s
        return out

# --- Multilingual semantic search (fa question <-> ar source) ---
def _semantic_hit_ids(query: str, top_k: int) -> list[tuple[str, float]]:
    try:
        from .embeddings import semantic_search_ids
        return semantic_search_ids(query, top_k=top_k)
    except Exception:
        return []  # keyword search still works; never crash the bot

def _rrf(rankings: list[list[str]], k: int = 60) -> dict[str, float]:
    fused = defaultdict(float)
    for ranking in rankings:
        for rank, cid in enumerate(ranking):
            fused[cid] += 1.0 / (k + rank + 1)
    return fused

_chunk_memo: dict[str, tuple] = {}

def chunk_facts(ch) -> tuple[frozenset, frozenset, float, str]:
    """Per-chunk derived facts (content tokens incl. ال-stripped forms,
    raw normalized tokens, garble score, normalized text), memoized by
    chunk id. Chunk ids are content hashes, so a chunk's facts never
    change; the same chunk used to be re-normalized and re-scored for
    every phrasing of every question. Bounded: the memo clears when
    full (facts are cheap to recompute, just not free)."""
    hit = _chunk_memo.get(ch.id)
    if hit is not None:
        return hit
    from .ingest import garble_score
    norm = normalize(ch.text)
    ctoks = set(content_tokens(ch.text))
    ctoks |= {t[2:] for t in ctoks if t.startswith("ال") and len(t) > 4}
    facts = (frozenset(ctoks), frozenset(norm.split()), garble_score(ch.text), norm)
    if len(_chunk_memo) >= 2048:
        _chunk_memo.clear()
    _chunk_memo[ch.id] = facts
    return facts

_title_tokens_cache: tuple[int, list] | None = None

def _title_tokens() -> list[tuple[str, str, frozenset, int]]:
    """(source_id, title, title token set incl. ال-stripped forms, is_ar)
    for every source, built once per library version. Title-guided
    injection used to re-tokenize all ~8k titles on every search."""
    global _title_tokens_cache
    total = chunk_count()
    if _title_tokens_cache is not None and _title_tokens_cache[0] == total:
        return _title_tokens_cache[1]
    from .store import source_titles
    rows = []
    for sid, title in source_titles():
        ttoks = set(content_tokens(title or ""))
        ttoks |= {t[2:] for t in ttoks if t.startswith("ال") and len(t) > 4}
        is_ar = 0 if any(c in (title or "") for c in "پچگژیک") else 1
        rows.append((sid, title or "", frozenset(ttoks), is_ar))
    _title_tokens_cache = (total, rows)
    globals()["_title_toks_cache"] = (total, {sid: tt for sid, _, tt, _ in rows})
    return rows


_title_toks_cache = None


def _title_toks_map() -> dict:
    _title_tokens()
    return _title_toks_cache[1] if _title_toks_cache else {}

def search(query: str, top_k: int = 6) -> list[tuple[Chunk, float]]:
    return search_many([(query, top_k)])[0]

def search_many(specs: list[tuple[str, int]]) -> list[list[tuple[Chunk, float]]]:
    """search() for several phrasings at once: FTS runs in parallel
    threads and the semantic scan makes a single pass over the
    embedding matrix for all phrasings (it used to repeat the full
    457k-row scan per phrasing)."""
    if not specs:
        return []
    # v120 per-question memo: wide rescue / facet supplement /
    # related refill re-searched identical phrasings (26-56s)
    # v228 reuse across top_k: _gate sorts the full gated list
    # then slices [:top_k] (no k-dependent walk), so a stored
    # larger-k result serves any smaller k by slicing; the
    # same phrasing at k=12/14/16/24/36 (thin/facet/wide/base)
    # was re-searched from scratch each time (diag v187-speed)
    _memo = _SEARCH_MEMO
    _out: list = [None] * len(specs)
    _todo = []
    for _i, (_q, _k) in enumerate(specs):
        _hit = _memo.get(_q)
        if _hit is not None and _hit[0] >= _k:
            _rows = _hit[1][:_k]
            _out[_i] = [(c, sc) for c, sc, _sm in _rows]
            for c, _sc, _sm in _rows:
                c._sem = _sm
        else:
            _todo.append(_i)
    if not _todo:
        return _out
    _res = _search_many_fresh([specs[i] for i in _todo])
    for _i, _r in zip(_todo, _res):
        _out[_i] = _r
        if len(_memo) > 256:
            _memo.clear()
        _q_i, _k_i = specs[_i]
        _prev = _memo.get(_q_i)
        if _prev is None or _k_i >= _prev[0]:
            _memo[_q_i] = (_k_i, [(c, sc,
                                   getattr(c, "_sem", 0.0))
                                  for c, sc in _r])
    return _out

_SEARCH_MEMO: dict = {}

def _search_many_fresh(specs):
    total = chunk_count()
    if not total:
        return [[] for _ in specs]
    queries = [q for q, _ in specs]
    from concurrent.futures import ThreadPoolExecutor
    # 2 workers: Railway is 1 vCPU; more FTS threads only contend
    with ThreadPoolExecutor(max_workers=min(2, len(queries))) as ex:
        fts_list = list(ex.map(lambda q: _fts_search_ids(q, top_k=80), queries))
    try:
        from .embeddings import semantic_search_ids_multi
        sem_list = semantic_search_ids_multi(queries, top_k=150)
    except Exception:
        sem_list = [[] for _ in queries]
    cand = [_candidate_ids(q, fts, sem, total)
            for (q, _), fts, sem in zip(specs, fts_list, sem_list)]
    # Fetch the union of all phrasings' candidates once: the same
    # chunks recur across phrasings and used to be fetched (and
    # decompressed) once per phrasing. The fetch window must cover
    # chunks whose FTS rank is mid-list but whose anchor/phrase
    # boosts would lift them into the gate («وقت نماز شب از
    # نیمه‌شب…» sat at FTS rank 106 and fused rank 211 — outside
    # the old 150 window it was never even fetched, 2026-12-17).
    want: list[str] = []
    seen: set[str] = set()
    for candidate_ids, _ in cand:
        for cid in candidate_ids[:250]:
            if cid not in seen:
                seen.add(cid)
                want.append(cid)
    fetched_all = {c.id: c for c in get_chunks_by_ids(want)} if want else {}
    # title-guided injection only for the first phrasings: it scans
    # every source title and scores whole books, and repeating it
    # per expansion phrasing dominated the expansions stage live;
    # the base + first expansions already surface title books
    return [_gate(q, candidate_ids, cand_scores, dict(sem), fetched_all,
                  top_k, total, title_inject=(i < 1))  # v120
            for i, ((q, top_k), sem, (candidate_ids, cand_scores))
            in enumerate(zip(specs, sem_list, cand))]

def _candidate_ids(query: str, fts, sem_hits,
                   total: int) -> tuple[list[str], dict[str, float]]:
    q_tokens = content_tokens(query) or tokenize(query)

    candidate_ids: list[str] = []
    cand_scores: dict[str, float] = {}
    if fts is not None:
        if sem_hits:
            # The FTS slice must reach past the bm25 mid-list: for
            # common-token questions (نماز+شب) the answering chunk
            # can sit at FTS rank ~106 while denser passing mentions
            # fill the top 80; truncating there erased it from the
            # fusion entirely (نماز شب, 2026-12-17).
            fts_rank = [cid for cid, _ in fts[:160]]
            # strong semantic matches (cross-lingual) outrank loose keyword hits
            sem_rank = [cid for cid, sc in sem_hits[:150] if sc >= 0.6] + \
                       [cid for cid, sc in sem_hits[:150] if sc < 0.6]
            fused = _rrf([fts_rank, sem_rank])
            candidate_ids = sorted(fused, key=lambda cid: fused[cid], reverse=True)
            cand_scores = dict(fused)
        else:
            candidate_ids = [cid for cid, _ in fts]
            cand_scores = dict(fts)
    elif sem_hits:
        candidate_ids = [cid for cid, _ in sem_hits]
        cand_scores = dict(sem_hits)
    elif total < 20000:
        # BM25 fallback only for small libraries: tokenizing 400k chunks in
        # RAM is exactly what the slimming removed. Larger libraries rely
        # on FTS/semantic; if both are unavailable there is no safe answer.
        docs, doc_ids = [], []
        for cid, text in iter_id_text():
            docs.append(content_tokens(text) or tokenize(text))
            doc_ids.append(cid)
        bm = BM25(docs)
        bm_scores = bm.scores(q_tokens)
        order = sorted(range(len(docs)), key=lambda i: bm_scores[i], reverse=True)
        candidate_ids = [doc_ids[i] for i in order if bm_scores[i] > 0][:50]
        cand_scores = {doc_ids[i]: float(bm_scores[i]) for i in order if bm_scores[i] > 0}
    return candidate_ids, cand_scores

def _gate(query: str, candidate_ids: list[str], cand_scores: dict,
          sem_scores: dict, fetched_all: dict, top_k: int,
          total: int, title_inject: bool = True) -> list[tuple[Chunk, float]]:
    if not candidate_ids:
        return []
    fetched = {cid: fetched_all[cid] for cid in candidate_ids[:250]
               if cid in fetched_all}
    for cid, sc in sem_scores.items():
        if cid in fetched:
            fetched[cid]._sem = sc

    # Title boost: a book whose title names the topic (شبهات وردود for a
    # شبهات question) is likelier to hold the answer than a passing
    # mention; lift its chunks in the candidate order.
    from .normalize import topical_tokens as _tt
    _qset_boost = set(_tt(query))
    # Phrase boost: a chunk containing the question's own phrasing
    # («معنای قبله» in the متشابهات question text and in the تفسیر
    # pointer sentence) outranks chunks that merely mention the topic
    # word (fiqh chunks about قبله direction).
    _qtoks = content_tokens(query)
    _bigrams = {" ".join(_qtoks[i:i + 2]) for i in range(len(_qtoks) - 1)}
    if _qset_boost or _bigrams:
        _title_toks = _title_toks_map()
        def _boosted(cid: str) -> float:
            ch = fetched.get(cid)
            base = cand_scores.get(cid, 0.0)
            if ch is None:
                return base
            if _qset_boost & _title_toks.get(ch.source_id, frozenset()):
                base = base * 1.6 + 0.01
            if _bigrams and any(bg in chunk_facts(ch)[3] for bg in _bigrams):
                base = base * 2.5 + 0.02
            return base
        candidate_ids = sorted(candidate_ids, key=_boosted, reverse=True)

    # Relevance gate: require real topical overlap so unrelated questions
    # get "not found". Question words (چقدر، چیست...) never count as
    # evidence. Extraction-damaged chunks (garble > 0.08) are dropped on
    # every path. Semantic (cross-lingual) hits pass on cosine instead of
    # overlap — a Persian question may share few tokens with its Arabic
    # source — but a mid-range cosine alone is not evidence: measured on
    # the real library, the Bitcoin question's best semantic hit scored
    # 0.451 with overlap 1 (a gold-trading fiqh chunk), so mid cosines
    # must also share at least one topical token, and only strong
    # cosines (>= 0.65) pass on their own.
    #
    # Two guards against false-friend token matches (measured leak: the
    # Bitcoin question matched «قیمت غذا را به مسئول بیت‌المال بدهد» via
    # قیمت+بیت):
    #  - ZWNJ compounds count only when ALL their parts match
    #    (بیت‌کوین != بیت‌المال).
    #  - If a topical query token occurs nowhere in the library (df=0,
    #    e.g. کوین), keyword overlap alone cannot pass a chunk; only a
    #    strong semantic match can.
    from .ingest import garble_score
    from .normalize import compound_parts, effective_overlap, topical_tokens
    qset = set(topical_tokens(query))
    compounds = compound_parts(query)
    need = 2 if len(qset) >= 2 else 1
    df0_tokens: set[str] = set()
    df_map: dict[str, int] = {}
    conn = _fts_ensure()
    if conn is not None and qset:
        try:
            for t in qset:
                df_map[t] = _token_df(conn, t, total)
                if df_map[t] == 0:
                    df0_tokens.add(t)
        except Exception:
            df0_tokens = set()
            df_map = {}
    rare_cap = max(50, int(total * 0.01))
    # Anchor tokens: the rare topical words the question is really about
    # (زیتون in «زیتون در قرآن یعنی چی؟»). Semantic hits about the common
    # words alone (قرآن) must not outrank chunks that actually discuss
    # the anchor — measured leak: قرآن-general articles filled the top
    # ranks while پرسش ۱۵۵ (تین و زیتون) sat at rank 15.
    _QUESTION_WORDS = {"یعنی", "چی", "چیست", "چرا", "چگونه", "چطور", "کی", "کجا",
                       "معنای", "معنی", "چه", "آیا", "مگر", "چقدر", "چند", "کدام",
                       "نحوه", "چگونگی", "طریقه"}
    anchors = {t for t in qset
               if t not in _QUESTION_WORDS and 0 < df_map.get(t, 0) <= rare_cap}
    gated: list[tuple[Chunk, float]] = []
    gated_anchor: dict[str, int] = {}
    gated_overlap: dict[str, int] = {}
    toc_fallback: list[tuple[Chunk, float]] = []
    for cid in candidate_ids:
        # v222: no top_k*4 break — it cut the candidate walk
        # before the full-overlap sort below, so an AND hit
        # with no title/bigram boost («شامل مورد است اول خمس»,
        # FTS rank 0, boosted rank 129, gated_index 76) never
        # reached the pool at expansion/thin top_k 12-14 and
        # the seven-item خمس list was unreachable. Fetched
        # candidates are capped at 250 and chunk_facts is
        # memoized, so walking all of them is bounded.
        ch = fetched.get(cid)
        if ch is None:
            continue
        # Title/TOC pages are not evidence for content questions
        # (they match by the book's title words and once outranked
        # the نماز مسافر chapter itself). Hold them aside; they are
        # used only when nothing else passes the gate (a question
        # about the book itself may legitimately need them).
        if _is_title_toc_chunk(ch):
            toc_fallback.append((ch, float(cand_scores.get(cid, 0.0))))
            continue
        # Memoized per chunk id: garble + token sets (the token set
        # includes ال-stripped forms — Arabic sources carry the
        # definite article: الشبهات must count as matching شبهات for
        # overlap purposes, the cross-lingual gate).
        doc_tokens, _raw, _garble, _norm = chunk_facts(ch)
        if _garble > 0.08:
            continue
        # Site-navigation header chunks (varesin article heads repeat
        # the whole menu: «پرش به محتوا درباره سید احمد الحسن...») match
        # many queries by menu words alone and poison the ranking.
        if _is_nav_chunk(ch.text):
            continue
        overlap = effective_overlap(qset, compounds, doc_tokens)
        sem = getattr(ch, "_sem", 0)
        # A mid cosine plus a *rare* topical token is real evidence
        # (قبله at 0.444 in متشابهات); a mid cosine plus a common token
        # is not (Bitcoin's 0.451 gold-fiqh hit matched only قیمت, and
        # کوین is df=0 so the keyword path stays blocked there anyway).
        rare_hit = any(
            df_map.get(t, 0) and df_map[t] <= rare_cap
            for t in (qset & doc_tokens)
        )
        # A topical token absent from the whole library (df=0, e.g.
        # کوین) means the question is about something outside the
        # sources: only a strong semantic match may pass then. Mid
        # cosines must not sneak through on a common-token overlap
        # (Bitcoin's gold-fiqh hit: sem 0.451, overlap via قیمت).
        # Same for ZWNJ compounds: a question about بیت‌کوین is not
        # answered by a chunk that never contains the compound, unless
        # the semantic match is strong.
        compound_ok = not compounds or any(parts <= doc_tokens for parts in compounds)
        # catalog ruling exception (خرگوش, 2026-12-28): the
        # direct ruling entry («اسم فارسی: خرگوش سانان …
        # مکروه») shares only the rare anchor with a حکم
        # question — حکم/خوردن/گوشت sit in the book title and
        # section head, not the chunk — so overlap=1 and the
        # gate dropped the only answering chunk. A rare anchor
        # with a ruling word within ~40 tokens in the chunk is
        # direct evidence; the window keeps passing mentions
        # with a ruling elsewhere out.
        _catalog_ruling = False
        if overlap >= 1 and rare_hit and qset & {
                "حکم", "خوردن", "حلال", "حرام"}:
            _rare_q = {t for t in (qset & doc_tokens)
                       if 0 < df_map.get(t, 0) <= 300}
            if _rare_q:
                _toks = _norm.split()
                _ruling = {"حلال", "حرام", "مکروه", "مستحب",
                           "واجب", "جایز", "مباح"}
                _pos = [i for i, t in enumerate(_toks)
                        if t in _rare_q]
                _catalog_ruling = any(
                    t in _ruling
                    for i in _pos
                    for t in _toks[max(0, i - 40):i + 41])
        if sem >= 0.65 or (not df0_tokens and compound_ok and (
                (sem >= 0.5 and overlap >= 1)
                or (sem >= 0.45 and overlap >= 1 and rare_hit)
                or _catalog_ruling
                or overlap >= need)):
            # Store the boosted score, not the raw fusion score:
            # downstream pool diversification re-sorts by score, and
            # raw RRF buried the answering chunk («وقت نماز شب از
            # نیمه‌شب…», fused rank 211) below the pool cut while
            # denser passing mentions filled it (2026-12-17). The
            # title/phrase boosts and a full-topic-pair bonus (all
            # topical tokens present — the discriminating signal
            # when every topical token is individually common, as
            # نماز+شب are) must survive into the stored score.
            _score = _boosted(cid) if (_qset_boost or _bigrams) \
                else float(cand_scores.get(cid, 0.0))
            if len(qset) >= 2 and qset <= doc_tokens:
                _score = _score * 2.0 + 0.01
            gated.append((ch, float(_score)))
            gated_anchor[cid] = len(anchors & doc_tokens) if anchors else 0
            gated_overlap[cid] = overlap
    def _pair_first(x):
        # Chunks carrying every topical token (the نماز+شب pair)
        # outrank single-token mentions: when all topical tokens are
        # individually common there are no rare anchors to sort by,
        # and denser passing mentions otherwise fill the pool while
        # the answering chunk sits below the cut (2026-12-17).
        full = 1 if (len(qset) >= 2
                     and gated_overlap.get(x[0].id, 0) >= len(qset)) else 0
        return (-full, -gated_anchor.get(x[0].id, 0), -x[1])
    gated.sort(key=_pair_first)
    if not gated and toc_fallback:
        gated = toc_fallback
    gated = gated[:top_k]
    # Title-guided injection: a book whose title names the topic
    # (شبهات وردود for a شبهات question) can hold the answer even when
    # none of its chunks rank globally — its chunks discuss specific
    # cases in different vocabulary (measured: no شبهات وردود chunk in
    # the semantic top 3000 for the generic شبهات question). Score the
    # title-matching books' chunks against the query and inject their
    # best clean chunks. Bounded: up to 3 books, 4000 chunks each.
    try:
        from .embeddings import scores_for_ids
        from .store import source_chunk_ids, source_titles
        have_sources = {ch.source_id for ch, _ in gated}
        title_q = {t for t in qset if len(t) >= 3}
        # Same guards as the gate: a df=0 topical token or an unmatched
        # ZWNJ compound means the question is outside the sources —
        # title matches must not resurrect it (Bitcoin via قیمت).
        compound_blocked = bool(compounds) and not any(
            parts <= set(content_tokens(ch.text)) for ch, _ in gated for parts in compounds)
        if title_inject and title_q and not df0_tokens and not compound_blocked:
            # Rank title matches by rarity-weighted overlap (a chapter
            # titled «فصل پنجم: نماز مسافر» must beat books that merely
            # share the common token نماز), then Arabic-titled sources
            # before Persian ones for a Persian question — the
            # cross-lingual requirement wants Arabic books searched,
            # and Persian articles already dominate keyword ranking.
            import math as _math
            matches = []
            for sid, title, ttoks, is_ar in _title_tokens():
                if sid in have_sources:
                    continue
                ov = title_q & ttoks
                if ov:
                    w = sum(_math.log(total / max(df_map.get(t, total), 1))
                            for t in ov)
                    matches.append((w, is_ar, len(ov), sid))
            matches.sort(reverse=True)
            injected: list[tuple[Chunk, float]] = []
            for _, _, _, sid in matches[:4]:
                ids = source_chunk_ids(sid, limit=2500)
                if not ids:
                    continue
                sc = scores_for_ids(query, ids)
                ranked = [(cid, s) for cid, s in sorted(
                    sc.items(), key=lambda kv: kv[1], reverse=True)
                    if s >= 0.45][:12]
                if not ranked:
                    continue
                by_id = {c.id: c for c in get_chunks_by_ids(
                    [cid for cid, _ in ranked])}
                picked_here = 0
                for cid, s in ranked:
                    if picked_here >= 3:
                        break
                    ch = by_id.get(cid)
                    if ch is None:
                        continue
                    # never inject title/TOC pages as a book's best
                    # evidence (بيان الأحكام's title page once rode in
                    # this way); the book's content chunks follow in
                    # the same ranking when the title page is skipped
                    if chunk_facts(ch)[2] > 0.08 or _is_nav_chunk(ch.text) \
                            or _is_title_toc_chunk(ch):
                        continue
                    ch._sem = s
                    injected.append((ch, float(s)))
                    picked_here += 1
            if injected:
                gated = gated[:1] + injected + gated[1:]
                gated = gated[:top_k + len(injected)]
    except Exception:
        pass
    # Final order: full topical pair first, then rare anchors, then
    # boosted score. Injected chunks (semantic-scale scores) are
    # folded into the same ordering via their overlap/anchor counts
    # so the pool diversification downstream — which re-sorts by
    # score — cannot resurrect single-token mentions above the
    # answering chunk.
    def _final_key(x):
        ch = x[0]
        if ch.id in gated_overlap:
            ov = gated_overlap[ch.id]
            ac = gated_anchor.get(ch.id, 0)
        else:
            toks = chunk_facts(ch)[0]
            ov = effective_overlap(qset, compounds, toks)
            ac = len(anchors & toks) if anchors else 0
        full = 1 if (len(qset) >= 2 and ov >= len(qset)) else 0
        return (-full, -ac, -x[1])
    gated.sort(key=_final_key)
    # Rank-based scores: gated chunks carry fusion-scale scores and
    # injected chunks semantic-scale scores; downstream score sorts
    # must preserve this gate order, not the mixed scales.
    gated = [(ch, 1.0 / (i + 1)) for i, (ch, _) in enumerate(gated)]
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass
    return gated

# --- boot warm-up -----------------------------------------------------------
# The first real search after a fresh boot used to pay every one-time
# cost (FTS build, memmap page faults, id-argsort, cold page caches)
# because warm-up only opened things without exercising them — and a
# swallowed SQL error once made it skip the FTS build entirely while
# still logging success. warm_retrieval() runs real dummy searches
# through the same paths user questions take; wait_warm() makes the
# first cache-miss question block on it instead of paying the costs
# mid-answer.
_warm_lock = _threading.Lock()
_warmed = False

def warm_retrieval() -> None:
    global _warmed
    if _warmed:
        return
    with _warm_lock:
        if _warmed:
            return
        import time as _time
        _t0 = _time.perf_counter()
        try:
            _fts_ensure()
            hits = search("زیتون در قرآن یعنی چی؟", 24)
            search("ستاره قطبی چیه؟", 24)
            if hits:
                from .embeddings import scores_for_ids
                scores_for_ids("زیتون", [ch.id for ch, _ in hits[:20]])
            _title_tokens()
            # library version is persisted in lib_meta (fingerprint-
            # validated), so this is milliseconds after the first
            # boot; the 1.9M-term vocab DF table is no longer loaded
            # into RAM at all (token DF uses indexed seeks + LRU —
            # the dict cost ~200MB and fed the 512MB restart loop,
            # 2026-12-19)
            try:
                from .store import library_version
                library_version()
                phrase_df_lookup("نماز شب")  # probe phrase table
                # answer-pipeline one-time loads (suffix vocabulary
                # ~3s, citation book indexes) belong to warm-up,
                # not the first question
                from .answer import (_chapter_book_index,
                                     _question_book_index,
                                     _suffix_candidates)
                _suffix_candidates("نماز")
                _question_book_index()
                _chapter_book_index()
            except Exception:
                pass
            print(f"retrieval warm-up done in {_time.perf_counter() - _t0:.1f}s "
                  f"(fts_ready={_fts_ready_count})", flush=True)
        except Exception as e:
            print(f"retrieval warm-up failed: {type(e).__name__}: {e}", flush=True)
        _warmed = True

def wait_warm() -> None:
    """Block until boot warm-up has run (running it inline if the
    background thread has not). Cache hits never call this."""
    if not _warmed:
        warm_retrieval()
