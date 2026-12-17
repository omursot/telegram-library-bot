import os
import re
from urllib.parse import unquote as _unquote

from .chunking import split_sentences
from .normalize import content_tokens
from .retrieval import _is_nav_chunk, _is_title_toc_chunk, search, search_many
from .store import Chunk

NOT_FOUND = "در منابع موجود پاسخی برای این سؤال پیدا نشد. اگر منبع دیگری داری، آن را اضافه کن تا از روی همان جواب بدهم."

def _malloc_trim():
    """Return freed heap arenas to the OS; keeps the long-lived bot's
    resident memory near its working set under the 512MB cap."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass

# Website navigation/menu boilerplate that slipped into some crawled pages
# (e.g. varesin.org menu text) must never be quoted as evidence.
_MENU_WORDS = {"پرش", "محتوا", "جستجو", "جستجوی", "تماس", "خانه", "گالری",
               "صفحه", "اصلی", "اخبار", "منو", "ورود", "ثبت", "نام",
               "درباره", "ما", "پیام‌های", "فهرست", "موضوعی"}

def _is_nav_junk(s: str) -> bool:
    if s.count("#") >= 3 or "کلمات کلیدی" in s:
        return True  # hashtag/keyword tag blocks from lesson pages
    if "تماس با ما" in s or "پرش به محتوا" in s or s.count("»") >= 2:
        return True  # breadcrumb/menu lines («خانه » دلایل دعوت یمانی » ...»)
    if "skip to content" in s.lower():
        return True  # English nav header (ahmedalhasan.org/en pages)
    if "انتقل إلى المحتوى" in s or "انتقل الى المحتوى" in s:
        return True  # Arabic "skip to content" header (ahmedalhasan.org/ar)
    if "پرونده ای برای پخش" in s or "پرونده‌ای برای پخش" in s:
        return True  # ahmedalhasan.com audio-player/site-menu header
    if "دانلود" in s and "فهرست مطالب" in s:
        return True  # ahmedalhasan.com download-links line
    if "جوانان احمد الحسن" in s and "خانه" in s and "سخنرانی" in s:
        return True  # ahmedalhasan.com site-menu line
    pipes = s.count("|")
    if pipes >= 3:
        return True
    toks = s.split()
    if len(toks) < 8:
        return False
    menu_ratio = sum(1 for t in toks if t.strip("،.:؛؟|«»()") in _MENU_WORDS) / len(toks)
    if pipes >= 1 and menu_ratio >= 0.2:
        return True
    if len(s) > 500 and menu_ratio >= 0.15:
        return True
    # menu blobs repeat the same words (جستجو جستجو ...); real prose rarely
    # drops below half unique tokens over a long span
    if len(toks) >= 25 and len(set(toks)) / len(toks) < 0.45:
        return True
    return False

def _clean_title(title: str) -> str:
    """Display cleanup for book titles extracted from PDFs (stretched
    tatweel letters, stray leading separators); stored titles untouched."""
    t = re.sub(r"ـ{2,}", "", title or "")
    t = t.replace("ـ", "")
    # skip-to-content link text that leaked into two crawled page titles
    t = t.replace("پرش به محتوا", "")
    t = re.sub(r"\s+", " ", t).strip(" |")
    return t

def _is_book(ch: Chunk) -> bool:
    # PDF books, plus web book editions: ahmedalhasan.org library books
    # (page-numbered) and ahmedalhasan.com ledger items (book chapters
    # such as شرائع الإسلام) — all cite as books.
    if ch.source_type == "pdf" or ch.page is not None:
        return True
    uri = ch.uri or ""
    return "/Library/" in uri or "/d/ledger/" in uri

# --- پرسش chapter sources -> their book -----------------------------------
# Thousands of sources are single chapters of two Q&A books and carry
# only «پرسش N: ...» titles, so citations showed a bare «پرسش N» with
# no book name. Owner rule: every citation must name the book. The
# volume ranges below come from the books' own texts in the library
# (متشابهات ج۱–۴ and پاسخ‌های روشنگرانه / الجواب المنير عبر الأثير ج۱–۷).
_MOT_RANGES = [(1, 24, 1), (25, 68, 2), (69, 121, 3), (122, 182, 4)]
_CLR_RANGES = [(1, 51, 1), (52, 214, 2), (215, 303, 3), (304, 402, 4),
               (403, 521, 5), (522, 648, 6), (649, 853, 7)]
_VOL_FA = {1: "اول", 2: "دوم", 3: "سوم", 4: "چهارم", 5: "پنجم",
           6: "ششم", 7: "هفتم"}
_Q_TITLE_RE = re.compile(
    r"^\s*(?:پرسش|السؤال|سؤال|سوال)\s*[:：]?\s*([0-9۰-۹٠-٩]+)\s*[:：]?\s*(.*)$")
_FA_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
_AR_DIGITS = "٠١٢٣٤٥٦٧٨٩"

def _to_int(s: str) -> int:
    for i, d in enumerate(_FA_DIGITS):
        s = s.replace(d, str(i))
    for i, d in enumerate(_AR_DIGITS):
        s = s.replace(d, str(i))
    return int(s)

def _fa_num(n: int) -> str:
    return "".join(_FA_DIGITS[int(d)] for d in str(n))

def _vol_of(ranges, n: int):
    for a, b, v in ranges:
        if a <= n <= b:
            return v
    return None

def _book_label(book: str, vol) -> str:
    if book == "MOT":
        return f"متشابهات (جلد {_VOL_FA[vol]})" if vol else "متشابهات"
    return f"پاسخ‌های روشنگرانه (جلد {_VOL_FA[vol]})" if vol else "پاسخ‌های روشنگرانه"

def _classify_question_uri(uri: str):
    """(book, volume, qnum) from URL patterns, or None."""
    u = uri or ""
    m = re.search(r"clear[-_]answers[-_](\d+)[-_](\d+)", u)
    if m and int(m.group(1)) <= 7:
        return ("CLR", int(m.group(1)), int(m.group(2)))
    m = re.search(r"/d/season/question-(\d+)-jm", u)
    if m:
        n = int(m.group(1))
        return ("CLR", _vol_of(_CLR_RANGES, n), n)
    m = re.search(r"/d/question/question-(\d+)", u)
    if m:
        n = int(m.group(1))
        return ("CLR", _vol_of(_CLR_RANGES, n), n)
    m = re.search(r"/d/season/question-(\d+)", u)
    if m:
        n = int(m.group(1))
        if n <= 182:
            return ("MOT", _vol_of(_MOT_RANGES, n), n)
    return None

def _q_tokens(s: str) -> frozenset:
    return frozenset(re.findall(r"[\w\u0600-\u06FF]+", (s or "").lower()))

_qbook_cache: dict | None = None

def _question_book_index() -> dict:
    """source_id -> (book, volume, qnum) for پرسش chapter sources.

    Built once from the sources table: URL patterns first, then title
    rules, then question-text matching against classified sources and
    the پرسش section titles of the two books' editions."""
    global _qbook_cache
    if _qbook_cache is not None:
        return _qbook_cache
    from .store import question_sections, source_rows
    rows = source_rows()
    index: dict[int, list] = {}
    out: dict[str, tuple] = {}

    def add_index(book, vol, qnum, text):
        index.setdefault(qnum, []).append((book, vol, _q_tokens(text)))

    for sid, title, uri in rows:
        c = _classify_question_uri(uri)
        if c:
            out[sid] = c
            m = _Q_TITLE_RE.match(title)
            add_index(c[0], c[1], c[2], m.group(2) if m else title)
    for sid, title, uri in rows:
        if sid in out:
            continue
        m = re.search(r"سوال\s*(\d+)\s*متشابهات", title)
        if m:
            n = int(m.group(1))
            out[sid] = ("MOT", _vol_of(_MOT_RANGES, n), n)
            add_index("MOT", out[sid][1], n, title)
            continue
        m = _Q_TITLE_RE.match(title)
        if not m:
            continue
        n = _to_int(m.group(1))
        if "پاسخ‌های روشنگرانه" in title or "پاسخ هاي روشنگرانه" in title \
                or "الجواب المنير" in title or "الجواب المنیر" in title:
            out[sid] = ("CLR", _vol_of(_CLR_RANGES, n), n)
        elif "متشابهات" in title or "المتشابهات" in title:
            out[sid] = ("MOT", _vol_of(_MOT_RANGES, n), n)
        elif "/d/season/" in uri:
            out[sid] = ("MOT", _vol_of(_MOT_RANGES, n), n) if n <= 182 \
                else ("CLR", _vol_of(_CLR_RANGES, n), n)
        if sid in out:
            add_index(out[sid][0], out[sid][1], n, m.group(2))
    # پرسش section titles from the books' own editions
    for book_title, sec in question_sections():
        m = _Q_TITLE_RE.match(sec)
        if not m:
            continue
        n = _to_int(m.group(1))
        if "متشابهات" in book_title or "المتشابهات" in book_title:
            add_index("MOT", _vol_of(_MOT_RANGES, n), n, m.group(2))
        else:
            add_index("CLR", _vol_of(_CLR_RANGES, n), n, m.group(2))
    for sid, title, uri in rows:
        if sid in out:
            continue
        m = _Q_TITLE_RE.match(title)
        if not m:
            continue
        n = _to_int(m.group(1))
        qt = _q_tokens(m.group(2))
        best = None
        for book, vol, tk in index.get(n, []):
            if not qt or not tk:
                continue
            j = len(qt & tk) / len(qt | tk)
            if best is None or j > best[0]:
                best = (j, book, vol)
        if best and best[0] >= 0.35:
            out[sid] = (best[1], best[2], n)
        elif n > 182:
            out[sid] = ("CLR", _vol_of(_CLR_RANGES, n), n)
        else:
            out[sid] = ("MOT", _vol_of(_MOT_RANGES, n), n)
    _qbook_cache = out
    return out

def _question_book(ch: Chunk):
    """(book label, qnum, question text) if ch is a پرسش chapter."""
    info = _question_book_index().get(ch.source_id)
    if not info:
        return None
    book, vol, n = info
    m = _Q_TITLE_RE.match(_clean_title(ch.title))
    qtext = (m.group(2).strip() if m else "")
    if not qtext:
        # web Q&A items carry the question itself as the title
        qtext = _clean_title(ch.title)
        qtext = re.sub(r"\|\s*سوال\s*\d+\s*متشابهات\s*$", "", qtext).strip()
    if len(qtext) > 110:
        qtext = qtext[:110].rstrip() + "…"
    return (_book_label(book, vol), n, qtext)

# --- chapter (season) sources -> their book -------------------------------
# Non-پرسش chapters (e.g. «مقدمۀ سوم: قبله») also cited by chapter title
# alone. app/season_books.json maps every ahmedalhasan.com season slug
# to its book, harvested 2026-12-15 from the site's own book/ledger
# pages and each season page's embedded _seasonsOfBook data. The file
# lives beside this module (NOT under data/): on Railway /app/data is
# the volume mount holding library.db, which shadows the image's data/
# directory — a mapping file there silently vanishes at runtime.
_VOL_WORDS = {"اول": 1, "دوم": 2, "سوّم": 3, "سوم": 3, "چهارم": 4, "پنجم": 5,
              "ششم": 6, "هفتم": 7, "الأول": 1, "الثاني": 2, "الثالث": 3,
              "الرابع": 4, "الخامس": 5, "السادس": 6, "السابع": 7}
_VOL_RE = re.compile(
    r"(?:جلد|الجزء|جزء)\s*\(?\s*(اول|دوم|سوّم|سوم|چهارم|پنجم|ششم|هفتم|"
    r"الأول|الثاني|الثالث|الرابع|الخامس|السادس|السابع|[0-9۰-۹٠-٩]+)\s*\)?")

def _fa_part(s: str) -> str:
    """Bilingual site titles join Arabic | Persian (or with ،);
    citations show the Persian part when there is one."""
    parts = [p.strip() for p in re.split(r"[|،]", s or "") if p.strip()]
    if not parts:
        return ""
    def _fa_score(p: str) -> int:
        return (3 * len(re.findall(r"[پچگژ]", p))
                + len(re.findall(r"[یک]", p))
                - len(re.findall(r"[يك]", p))
                + (2 if "جلد" in p else 0))
    return max(parts, key=_fa_score)

def _book_display(raw: str) -> tuple[str, str]:
    """(book label, part label) from a site book title: extracts the
    volume («شرائع الإسلام جلد اول کتاب نماز» -> book «شرائع الإسلام
    (جلد اول)», part «کتاب نماز»)."""
    t = _fa_part(_clean_title(raw))
    m = _VOL_RE.search(t)
    if not m:
        return t, ""
    vol = _VOL_WORDS.get(m.group(1))
    if vol is None:
        try:
            vol = _to_int(m.group(1))
        except Exception:
            vol = None
    name = re.sub(r"\s+", " ", t[:m.start()]).strip(" ،()")
    part = re.sub(r"\s+", " ", t[m.end():]).strip(" ،()")
    if not name:
        return t, ""
    if part and _VOL_RE.search(part) and re.search(r"[پچگژیک]", part) \
            and not re.search(r"[پچگژ]", name):
        # «الرسالة الجزء الأول رسالت جلد اول»: the Persian rendering
        # follows the Arabic volume phrase; prefer it as the name
        return _book_display(part)
    label = f"{name} (جلد {_VOL_FA[vol]})" if vol in _VOL_FA else name
    return label, part

def _chapter_display(title: str) -> str:
    t = _fa_part(_clean_title(title))
    return t[:110].rstrip() + "…" if len(t) > 110 else t

_chapter_cache: dict | None = None

def _chapter_book_index() -> dict:
    """source_id -> (book label, part label) for chapter sources that
    are not پرسش chapters. Layers: season slug -> harvested book map;
    title match (PDF duplicates of season chapters); a few manual
    entries proven from the sources' own text."""
    global _chapter_cache
    if _chapter_cache is not None:
        return _chapter_cache
    import json as _json
    from .store import source_rows
    _here = os.path.dirname(os.path.abspath(__file__))
    _candidates = [
        os.path.join(_here, "season_books.json"),            # shipped
        os.path.join(_here, "..", "data", "season_books.json"),  # legacy
    ]
    seasons = {}
    harvested_titles = {}
    for path in _candidates:
        try:
            with open(path, encoding="utf-8") as f:
                _data = _json.load(f)
            seasons = _data.get("seasons", {})
            harvested_titles = _data.get("chapter_titles", {})
            break
        except Exception:
            continue
    if not seasons:
        # Visible in Railway logs: without the mapping, chapter
        # citations lose their book names (owner rule violation).
        print("WARNING: season_books.json not loaded (tried "
              + ", ".join(_candidates)
              + "); chapter citations will lack book names",
              flush=True)
    rows = source_rows()
    qindex = _question_book_index()
    out: dict[str, tuple] = {}
    # title-part -> book, from season sources (unique mappings only)
    def _tkey(s: str) -> str:
        return re.sub(r"\s+", " ", (s or "").replace("‌", " ")).strip().lower()
    title_book: dict[str, set] = {}
    for sid, title, uri in rows:
        m = re.search(r"/d/season/([^/?#]+)", uri or "")
        if not m or m.group(1) not in seasons:
            continue
        book = _book_display(seasons[m.group(1)]["book"])
        if sid not in qindex:
            out[sid] = book
        for part in re.split(r"[|]", title or ""):
            k = _tkey(part)
            if len(k.split()) >= 2:
                title_book.setdefault(k, set()).add(book)
    # chapter titles harvested from the books' own season lists
    # (covers chapter PDFs whose season page was never ingested)
    for _lt, _info in harvested_titles.items():
        book = _book_display(_info.get("book", ""))
        for part in re.split(r"[|]", _info.get("title", "")):
            k = _tkey(part)
            if len(k.split()) >= 2:
                title_book.setdefault(k, set()).add(book)
    for sid, title, uri in rows:
        if sid in out or sid in qindex:
            continue
        for part in re.split(r"[|]", title or ""):
            books = title_book.get(_tkey(part))
            if books and len(books) == 1:
                out[sid] = next(iter(books))
                break
    # fuzzy title match for PDF chapter duplicates whose titles differ
    # slightly from the season title (ء/ی spellings, punctuation)
    def _ttoks(s: str) -> frozenset:
        return frozenset(re.findall(r"[\w\u0600-\u06FF]+", _tkey(s)))
    part_toks = [(k, _ttoks(k), next(iter(v)))
                 for k, v in title_book.items() if len(v) == 1]
    for sid, title, uri in rows:
        if sid in out or sid in qindex:
            continue
        t = _ttoks(title)
        if len(t) < 3:
            continue
        scored = sorted(
            ((len(t & p) / len(t | p), book) for _, p, book in part_toks
             if p), reverse=True)
        if scored and scored[0][0] >= 0.6:
            second = next((s for s, b in scored[1:]
                           if b != scored[0][1]), 0.0)
            if scored[0][0] - second >= 0.15:
                out[sid] = scored[0][1]
    # manual, from the sources' own text (ahmedalhasan.org library):
    # BookContent/485 is the introduction to the «روز حسین» set;
    # BookContent/333 «متن کتاب» is پژوهشی در شخصیت یمانی موعود ج۲
    # (title page inside the text). BookContent/230 and /50 were
    # ingested with the page-navigation title «پرش به محتوا …» instead
    # of the book title; their title pages (checked on the site
    # 2026-12-15) name them عقاید اسلام و از تو درباره روح می‌پرسند
    # (عدد ۲۰۴) and پیک صفحه، مجموعه منتشرشده در صفحه رسمی فیسبوک
    # سید احمد الحسن (العدد ۲۱۳).
    for sid, title, uri in rows:
        u = uri or ""
        if "/Library/BookContent/485" in u:
            out[sid] = ("روز حسین", "")
        elif "/Library/BookContent/333" in u:
            out[sid] = ("پژوهشی در شخصیت یمانی موعود (قسمت دوم)", "")
        elif "/Library/BookContent/230" in u:
            out[sid] = ("عقاید اسلام و از تو درباره روح می‌پرسند", "")
        elif "/Library/BookContent/50" in u:
            out[sid] = ("پیک صفحه (مجموعه منتشرشده در صفحه رسمی "
                        "فیسبوک سید احمد الحسن)", "")
        elif sid not in out and ("يوم الحسين" in title
                                 or "يوم الحسین" in title) \
                and "مقدمه" in title:
            out[sid] = ("یوم الحسین (روز حسین)", "")
    _chapter_cache = out
    return out

def _chapter_book(ch: Chunk):
    """(book label, chapter label) if ch is a mapped chapter source."""
    info = _chapter_book_index().get(ch.source_id)
    if not info:
        return None
    book, part = info
    chapter = _chapter_display(ch.title)
    # check the raw title too: _clean_title already stripped the
    # «پرش به محتوا» marker, leaving a nav fragment behind
    if chapter in ("متن کتاب", "نص الكتاب") or _is_nav_junk(chapter) \
            or _is_nav_junk(ch.title or "") or "صفحه اصلی" in chapter:
        chapter = ""  # the book name replaces generic/nav page titles
    label = " — ".join(x for x in (part, chapter) if x)
    return book, label

def _section_display(section: str, qb) -> str:
    """Sections are shown only when they look like headings; some
    crawled pages stored whole sentences as the section."""
    s = re.sub(r"\s+", " ", (section or "")).strip()
    if not s:
        return ""
    m = _Q_TITLE_RE.match(s)
    if m:
        if qb:
            return ""  # already in the label as «پرسش N: ...»
        n = _to_int(m.group(1))
        text = m.group(2).strip()
        if len(text) > 60:
            text = text[:60].rstrip() + "…"
        return f"پرسش {_fa_num(n)}: {text}" if text else f"پرسش {_fa_num(n)}"
    if len(s) > 90:
        return ""
    return s

def _cite_label(i: int, ch: Chunk, pages: tuple[int, int] | None = None) -> str:
    # `pages` = (first, last) page covered by a merged multi-chunk
    # passage; the citation then names the whole range so it stays
    # exact for the fuller text actually shown.
    qb = _question_book(ch)
    cb = None if qb else _chapter_book(ch)
    if qb:
        book_label, qnum, qtext = qb
        bits = [f"کتاب «{book_label}» — پرسش {_fa_num(qnum)}"]
        if qtext:
            bits[0] += f": {qtext}"
    elif cb:
        book_label, chapter_label = cb
        bits = [f"کتاب «{book_label}»"]
        if chapter_label:
            bits[0] += f" — {chapter_label}"
    elif "از-انکار-تا-تکفیر" in _unquote(ch.uri or ""):
        # varesin article series about توهم بی‌خدایی: name the series
        bits = [f"مقالۀ «از انکار تا تکفیر» — {_clean_title(ch.title)}"]
    else:
        title = _clean_title(ch.title)
        bits = [f"کتاب «{title}»" if _is_book(ch) else title]
    if ch.author:
        bits.append(ch.author)
    loc = []
    if pages and pages[0] and pages[1] and pages[1] > pages[0]:
        loc.append(f"صفحه {_fa_num(pages[0])} تا {_fa_num(pages[1])}")
    elif ch.page:
        loc.append(f"صفحه {_fa_num(ch.page)}")
    sec = _section_display(ch.section, qb)
    if sec and cb and sec in cb[1]:
        sec = ""  # already shown as the chapter label
    if sec:
        loc.append(sec)
    label = " — ".join(bits)
    if loc:
        label += "، " + "، ".join(loc)
    if ch.source_type == "url":
        label += f"\n{ch.uri}"
    # One numbering style everywhere (owner rule): Persian digits, shown
    # once. i=0 (related topics) carries no number at all.
    return f"[{_fa_num(i)}] {label}" if i > 0 else label

# Visual-order PDF extraction reverses word-internal letter order in
# Arabic («الإسلام» -> «اإلسالم», «المسافر» -> «املسافر», «الله» ->
# «هللا»); garble_score does not catch it (the شرائع TOC page scored
# 0.05). Two or more reversed markers mark a sentence as unreadable.
_REVERSED_STEMS = ("املسا", "املسج", "املهد", "املنك", "املؤم",
                   "امللك", "املاء", "املعر", "املصل", "املسل",
                   "املشر", "املق", "املح", "املد", "املو")

def _is_reversed_text(s: str) -> bool:
    import unicodedata as _ud
    marks = 0
    for raw in (s or "").split():
        t = _ud.normalize("NFKC", raw).strip("،.:؛؟()«»•|").replace("ـ", "")
        if not t:
            continue
        if t == "هللا" or t.startswith(("اإ", "اأ")):
            marks += 1
        elif t.startswith(_REVERSED_STEMS) or (
                len(t) > 1 and t[1:].startswith(_REVERSED_STEMS)):
            marks += 1
        if marks >= 2:
            return True
    return False

def _evidence_quote(query: str, ch: Chunk, max_chars: int = 280) -> str:
    from .ingest import garble_score
    # A table-of-contents or nav chunk is never evidence, however
    # topical its headings look: quoted verbatim it once became the
    # whole answer to «نماز شب چگونه است؟» (2026-12-17).
    if _is_nav_chunk(ch.text) or _is_title_toc_chunk(ch):
        return ""
    q = set(content_tokens(query))

    def _frag_ratio(s: str) -> float:
        toks = s.split()
        if not toks:
            return 0.0
        frag = sum(1 for t in toks
                   if len(t) <= 4 and re.search(r"[ً-ْٰ]", t))
        return frag / len(toks)

    best, best_score = "", -1
    fallback, fallback_score = "", -1
    for s in split_sentences(ch.text):
        if _is_nav_junk(s):
            continue  # site-menu boilerplate is never evidence
        if _is_reversed_text(s):
            continue  # word-reversed extraction is never evidence
        if _is_fragment_head(s):
            continue  # a sentence tail («ته است…») is not a quote
        sc = len(q & set(content_tokens(s)))
        if sc > fallback_score:
            fallback, fallback_score = s, sc
        # the quoted evidence must be readable: skip extraction-damaged
        # sentences (visual-order fragments, heavy garble) when possible
        if _frag_ratio(s) > 0.10 or garble_score(s) > 0.08:
            continue
        if sc > best_score:
            best, best_score = s, sc
    # never fall back to raw nav boilerplate or garbled/reversed text
    # as "evidence": a chunk with no readable sentence quotes as
    # empty instead (the شرائع TOC page once quoted its reversed
    # listing verbatim through this fallback)
    if best:
        q_text = best
    elif fallback and garble_score(fallback) <= 0.08:
        q_text = fallback
    elif _is_nav_junk(ch.text) or _is_reversed_text(ch.text) \
            or garble_score(ch.text) > 0.08:
        q_text = ""
    else:
        # start at the first complete sentence, never mid-sentence
        _sents = [s for s in split_sentences(ch.text)
                  if not _is_fragment_head(s)]
        q_text = _sents[0] if _sents else ch.text[:max_chars]
    # Fold presentation-form glyphs to standard letters for display
    # (faithful text, readable script).
    import unicodedata as _ud
    return _ud.normalize("NFKC", q_text[:max_chars]).strip()

def format_sources(query: str, hits: list[tuple[Chunk, float]]) -> str:
    lines = ["", "منابع:"]
    for i, (ch, _) in enumerate(hits, start=1):
        lines.append(_cite_label(i, ch))
        lines.append(f"«{_evidence_quote(query, ch)}»")
    return "\n".join(lines)

def _sent_lang(s: str) -> str:
    import re as _re
    if len(_re.findall(r"[\u0600-\u06FF]", s)) <= 10:
        return "other"
    if len(_re.findall(r"[پچگژ]", s)) >= 2:
        return "fa"
    toks = set(_re.findall(r"[\u0600-\u06FF]+", s))
    fa_words = {"است", "می", "که", "را", "این", "آن", "شود", "بود", "برای", "با", "از", "در", "به", "نیز", "هم", "خواهد", "شد", "کرد", "گفت", "چیست", "چرا"}
    ar_words = {"فی", "من", "الی", "علی", "قال", "كان", "هو", "هي", "ما", "لا", "لم", "لن", "ان", "أن", "إن", "الله", "الذی", "التي", "عليه", "بهذا"}
    fa_score = len(toks & fa_words) + (2 if "ی" in s or "ک" in s else 0)
    ar_score = len(toks & ar_words) + (2 if "ي" in s or "ك" in s else 0)
    return "fa" if fa_score >= ar_score else "ar"

def _extractive_answer(query: str, hits: list[tuple[Chunk, float]], max_sentences: int = 5,
                       judged: bool = False) -> tuple[str, list[tuple[Chunk, float]]]:
    """No-LLM mode: answer = the most relevant sentences, each cited.
    Nothing is invented; every sentence comes verbatim from a source.
    Cross-lingual hits (fa question, ar source) pick sentences by semantic
    similarity and are marked; fluent translation needs the LLM key."""
    from .normalize import compound_parts, effective_overlap, topical_tokens
    q = set(topical_tokens(query))
    compounds = compound_parts(query)
    # sentence picking stays lenient (an answer sentence may use only one
    # query word, e.g. «قبله جهت و مقصدی است...»); refusal is enforced by
    # the stricter gate in retrieval.search()
    need = 2 if len(q) >= 3 else 1
    q_lang = _sent_lang(query)
    picked: list[tuple[str, int]] = []  # (sentence, hit_index)
    from .ingest import garble_score
    def _frag_ratio(s: str) -> float:
        # share of short diacritic-bearing fragments: visual-order PDF
        # extraction breaks vocalised Arabic into pieces like «تَ قَ لُ بَ»
        toks = s.split()
        if not toks:
            return 0.0
        frag = sum(1 for t in toks
                   if len(t) <= 4 and re.search(r"[ً-ْٰ]", t))
        return frag / len(toks)

    _vocab_cache: dict[str, int] = {}

    def _unknown_share(tokens: list[str], df_cap: int = 0) -> float:
        try:
            from .retrieval import _fts_ensure
            conn = _fts_ensure()
            if conn is None:
                return 0.0
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts_vocab USING fts5vocab(chunks_fts, 'row')")
            from .normalize import normalize as _norm
            unknown = 0
            for t in tokens:
                nt = _norm(t)
                dfv = _vocab_cache.get(nt)
                if dfv is None:
                    if len(_vocab_cache) > 8000:
                        _vocab_cache.clear()
                    row = conn.execute(
                        "SELECT doc FROM chunks_fts_vocab WHERE term=?", (nt,)).fetchone()
                    dfv = int(row[0]) if row else 0
                    _vocab_cache[nt] = dfv
                if dfv <= df_cap:
                    unknown += 1
            return unknown / max(len(tokens), 1)
        except Exception:
            return 0.0

    def _dtoks(s: str) -> set:
        # Arabic evidence carries the definite article (الشبهات);
        # count its de-ال form as matching the Persian query token.
        t = set(content_tokens(s))
        return t | {x[2:] for x in t if x.startswith("ال") and len(x) > 4}

    _PREP_END_S = {"و", "که", "در", "به", "از", "با", "را", "برای", "تا", "یا", "هم", "نیز", "بر",
                   "بلکه", "چون", "زیرا", "لذا", "اما", "اگر", "ولی", "پس",
                   "في", "من", "إلى", "على", "ما", "لا", "لم", "لن", "أن", "إن", "لأن", "لكن", "بل", "ثم", "حتى"}
    _VERB_START_S = {"است", "بود", "شد", "می‌شود", "شود", "کند", "دارد", "باشد", "نیست", "خواهد"}

    def _usable(s: str, mode: str = "strict") -> bool:
        if len(re.findall(r"[^\W\d_]", s, flags=re.UNICODE)) < 20:
            return False
        if _is_nav_junk(s):
            return False
        if _is_reversed_text(s):
            return False  # word-reversed extraction (اإلسالم، املسافر…)
        # visual-order (word-reversed) sentences: end with a
        # preposition/conjunction or start with a finite verb
        import unicodedata as _ud2
        _st = [_ud2.normalize("NFKC", t).strip("،.:؛؟()«»").replace("\u0640", "") for t in s.split()]
        if len(_st) >= 8 and (_st[-1] in _PREP_END_S or _st[0] in _VERB_START_S
                              or _st[0].startswith(("می‌", "نمی‌"))):
            return False
        # char-reversed common words (دهاوخ=خواهد، بنوج=جنوب) mark
        # visual-order extraction even when word order looks plausible
        _REV_COMMON = {w[::-1] for w in (
            "است", "که", "در", "به", "از", "را", "با", "این", "آن", "شود", "بود", "شد",
            "برای", "بر", "تا", "نیز", "هم", "اگر", "اما", "خواهد", "باشد", "دارد", "کند",
            "گفت", "نیست", "هر", "خود", "پس", "پیش", "بین", "روی", "جنوب", "شمال", "مشرق",
            "مغرب", "قبله", "نماز", "خدا", "الله", "فی", "من", "الی", "علی", "قال", "كان",
            "هو", "هي", "ما", "لا", "لم", "لن", "أن", "إن", "عند", "بعد", "قبل", "بين")}
        if sum(1 for t in _st if t in _REV_COMMON) >= 2:
            return False
        # visual-order extraction shatters words into single-letter
        # fragments; clean prose has almost none (only و)
        _alpha = [t for t in _st if t.isalpha()]
        if len(_alpha) >= 10:
            if sum(1 for t in _alpha if len(t) == 1 and t != "و") / len(_alpha) > 0.06:
                return False
            # Char-reversed soup is full of tokens that exist nowhere
            # in the library's vocabulary; clean sentences are not.
            if _unknown_share(_alpha) > 0.35:
                return False
            # Mixed chunks merge a reversed opening with clean text;
            # the opening window still betrays it via rare tokens.
            # (Only meaningful on a large library: on a tiny one every
            # token is "rare".)
            from .store import chunk_count as _cc
            if _cc() > 5000 and _unknown_share(_alpha[:12], df_cap=100) > 0.25:
                return False
        if re.search(r"\.{4,}|(?:\.\s*){4,}|https?://|www\.", s):
            return False
        if _frag_ratio(s) > 0.10:
            return False
        g = garble_score(s)
        if g <= 0.03:
            return True
        overlap = effective_overlap(q, compounds, _dtoks(s))
        if mode == "book":
            # pointer-followup chunks already passed a topic-cosine test;
            # their answer sentences may carry only the anchor word plus
            # mild extraction noise (footnote glyphs, garble ~0.10)
            return g <= 0.12 and overlap >= 1
        if mode == "sem":
            # semantic relevance is established; one topical word suffices
            return g <= 0.08 and overlap >= 1
        # a long, mostly-clean sentence can score ~0.05 from a few odd
        # glyphs; keep it when it clearly matches the question's topic
        # (e.g. the «چهل سال» sentence of کتاب سرگردانی, garble 0.0497)
        return g <= 0.08 and overlap >= 2

    for i, (ch, _) in enumerate(hits):
        # TOC/nav chunks never contribute answer sentences, even
        # when a judge kept them: their "sentences" are listings
        # («51 مکروهات نماز: 152 بخش سوم: سایر نمازها 154…» was
        # quoted as the answer to «نماز شب چگونه است؟», 2026-12-17).
        if _is_nav_chunk(ch.text) or _is_title_toc_chunk(ch):
            continue
        if getattr(ch, "_book", False):
            mode = "book"
        elif getattr(ch, "_sem", 0) >= 0.45:
            mode = "sem"
        elif judged:
            # The judge already read this chunk and scored it as
            # answering the question; its ruling sentences may carry
            # only one query word («در سفر، نماز را تمام بخواند» for
            # «حکم نماز مسافر»), so the strict two-word gate must not
            # silence a judged hit (2026-12-16 نماز مسافر refusal).
            mode = "judged"
        else:
            mode = "strict"
        # never quote extraction-damaged sentences when cleaner ones exist
        sents = [s for s in split_sentences(ch.text)
                 if _usable(s, "sem" if mode == "judged" else mode)]
        if not sents:
            continue
        if mode in ("book", "sem", "judged"):
            from .embeddings import sentence_scores
            sims = sentence_scores(query, sents)
            order = sorted(range(len(sents)), key=lambda j: sims[j], reverse=True)
            picked_here = 0
            for j in order:
                if picked_here >= 2:
                    break
                if mode == "book":
                    # book chunks hold the pointed-to answer; accept a
                    # lower similarity when the sentence carries a
                    # question topic word (e.g. قبله)
                    ok = sims[j] >= 0.25 and effective_overlap(
                        q, compounds, set(content_tokens(sents[j]))) >= 1
                elif mode == "judged":
                    ov = effective_overlap(q, compounds, _dtoks(sents[j]))
                    ok = ov >= 2 or (ov >= 1 and sims[j] >= 0.30)
                else:
                    ok = sims[j] >= 0.35
                if ok:
                    picked.append((sents[j], i))
                    picked_here += 1
        else:
            scored = sorted(sents, key=lambda s: effective_overlap(q, compounds, _dtoks(s)), reverse=True)
            for s in scored[:2]:
                if effective_overlap(q, compounds, _dtoks(s)) >= need:
                    picked.append((s, i))
    if not picked:
        return NOT_FOUND, []
    # de-duplicate, keep order, cap the sentence count (deep mode keeps more)
    seen, uniq = set(), []
    for s, i in picked:
        if s not in seen:
            seen.add(s); uniq.append((s, i))
    uniq = uniq[:max_sentences]
    # renumber citations so the source list contains only sources actually used
    used_order = []
    for _, i in uniq:
        if i not in used_order:
            used_order.append(i)
    renum = {old: n + 1 for n, old in enumerate(used_order)}
    out = []
    has_cross = False
    import unicodedata as _ud
    for s, i in uniq:
        s = _ud.normalize("NFKC", s)  # presentation-form glyphs -> standard letters
        s_lang = _sent_lang(s)
        if q_lang == "fa" and s_lang == "ar":
            out.append(f"«{s}» (از منبع عربی) [{_fa_num(renum[i])}]")
            has_cross = True
        elif q_lang == "ar" and s_lang == "fa":
            out.append(f"«{s}» (من المصدر الفارسي) [{_fa_num(renum[i])}]")
            has_cross = True
        else:
            out.append(f"{s} [{_fa_num(renum[i])}]")
    used_hits = [hits[i] for i in used_order]
    note = ""
    if has_cross:
        note = "\n(بخشی از پاسخ از منبع عربی آمده است؛ با فعال شدن ترجمه هوشمند، همین بخش به فارسی برگردانده می‌شود.)" if q_lang == "fa" else ""
    return "بر اساس منابع:\n" + "\n".join(out) + note, used_hits

_llm_client_cache = None

def _llm_client():
    """One shared client (connection pool + TLS session reused across
    calls; a fresh client per call paid a new TLS handshake every
    time). Timeout is bounded and retries are off: every caller has
    a safe fallback, and the SDK's default retry backoff could
    triple a slow call's latency."""
    global _llm_client_cache
    if _llm_client_cache is not None:
        return _llm_client_cache
    key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not key:
        return None, None
    from openai import OpenAI
    client = OpenAI(api_key=key, base_url=os.getenv("LLM_BASE_URL") or None,
                    timeout=60.0, max_retries=0)
    _llm_client_cache = (client, os.getenv("LLM_MODEL", "gpt-4o-mini"))
    return _llm_client_cache

def _is_transient_llm_error(e: Exception, allow_timeout: bool = True) -> bool:
    """Retryable LLM failures: timeouts/connections (optionally),
    429 rate limits and 5xx. Anything else (bad request, auth) would
    fail identically on a retry."""
    status = getattr(e, "status_code", None)
    if status == 429 or (isinstance(status, int) and status >= 500):
        return True
    name = type(e).__name__
    if "Connection" in name:
        return True
    return allow_timeout and ("Timeout" in name or "timed out" in str(e).lower())

def _llm_chat(client, model, system, user, max_tokens,
              timeout: float = 30.0, retries: int = 0,
              retry_timeouts: bool = True):
    """One chat completion with a per-stage timeout budget. A single
    60s client timeout let one slow Gemini call dominate a whole
    answer (fast runs of 105-125s); each stage now caps its own wait
    and every caller keeps its existing fallback (keyword anchors,
    retrieval-order judging, extractive answer, original Arabic)."""
    import time as _time
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = client.with_options(timeout=timeout, max_retries=0).chat.completions.create(
                model=model, temperature=0.1, max_tokens=max_tokens,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}])
            return (resp.choices[0].message.content or "").strip()
        except Exception as e:
            last = e
            if attempt < retries and _is_transient_llm_error(e, retry_timeouts):
                _time.sleep(2.0)
                continue
            raise
    raise last  # pragma: no cover

def _check_citations(text: str, n_hits: int) -> str | None:
    """Drop citations that do not exist; require at least one valid citation.

    Valid citations are rewritten in Persian digits so the answer text,
    the source list and the web UI all show one numbering style."""
    valid = {str(i) for i in range(1, n_hits + 1)}
    used = set(re.findall(r"\[(\d+)\]", text))
    text = re.sub(r"\[(\d+)\]",
                  lambda m: f"[{_fa_num(int(m.group(1)))}]"
                  if m.group(1) in valid else "", text)
    return text if (used & valid) else None

def _parse_json(text: str):
    """Tolerant JSON extraction from an LLM reply (object or array)."""
    if not text:
        return None
    import json as _json
    text = text.strip()
    pairs = [("{", "}"), ("[", "]")]
    pairs.sort(key=lambda p: (text.find(p[0]) < 0, text.find(p[0])))
    for opener, closer in pairs:
        i, j = text.find(opener), text.rfind(closer)
        if 0 <= i < j:
            try:
                return _json.loads(text[i:j + 1])
            except Exception:
                continue
    return None

def _understand_question(query: str, deep: bool) -> dict | None:
    """First understand the question, then search: the LLM states what
    the user is really asking, what a correct answer must establish,
    the topic's key words (fa+ar) and alternative search phrasings.
    Retrieval and judging then work against that understanding instead
    of raw keywords alone."""
    try:
        client, model = _llm_client()
        if client is None:
            return None
        n_exp = 4 if deep else 2
        text = _llm_chat(
            client, model,
            "تو سؤال کاربر را برای جست‌وجو در یک کتابخانه فارسی و عربی تحلیل می‌کنی.",
            f"سؤال: {query}\n\n"
            "فقط یک JSON برگردان با این کلیدها:\n"
            '{"intent": "منظور دقیق سؤال در یک جمله", '
            '"criteria": "پاسخ درست باید دقیقاً چه چیزی را روشن کند", '
            '"anchors": ["کلمه‌های کلیدی موضوع، فارسی و معادل عربی"], '
            f'"expansions": ["حداکثر {n_exp} عبارت جست‌وجوی کوتاه فارسی یا عربی که متن پاسخ را پیدا کند"]}}\n'
            "بدون هیچ توضیح اضافه.", 350, timeout=12.0)
        data = _parse_json(text)
        if not isinstance(data, dict):
            return None
        anchors = [str(a) for a in (data.get("anchors") or []) if str(a).strip()]
        expansions = [str(e).strip() for e in (data.get("expansions") or [])
                      if len(str(e).strip()) >= 4 and str(e).strip() != query]
        return {"intent": str(data.get("intent") or ""),
                "criteria": str(data.get("criteria") or ""),
                "anchors": anchors[:8], "expansions": expansions[:n_exp]}
    except Exception as e:
        print(f"LLM understand failed: {e}", flush=True)
        return None

def _select_judged(pool: list[tuple[Chunk, float]], scores: dict[int, int],
                   anchors: set, limit: int) -> list[tuple[Chunk, float]]:
    """Keep chunks the judge scored as answering the question (3=direct
    answer, 2=important part of the answer). A passing mention (1)
    survives only when nothing better exists and it carries an anchor
    word; unrelated chunks (0) never reach the answer."""
    ranked = sorted(range(len(pool)), key=lambda i: (-scores.get(i, 0), i))
    kept = [pool[i] for i in ranked if scores.get(i, 0) >= 2]
    if not kept:
        kept = [pool[i] for i in ranked
                if scores.get(i, 0) == 1 and _chunk_anchor_count(pool[i][0], anchors) >= 1][:3]
    return kept[:limit]

def _judge_pool(query: str, understanding: dict | None,
                pool: list[tuple[Chunk, float]], anchors: set,
                limit: int) -> tuple[list[tuple[Chunk, float]], list[tuple[Chunk, float]]] | None:
    """Read the candidate texts and judge which of them actually answer
    this question — the step that separates understanding from plain
    search. Returns (kept, related): kept chunks answer the question;
    related chunks are nearby places that may also interest the asker
    (score 2 beyond the limit, or score 1 carrying an anchor word).
    Returns None when judging is unavailable (caller falls back to
    retrieval order); kept=[] when nothing answers the question."""
    try:
        client, model = _llm_client()
        if client is None or not pool:
            return None
        intent = (understanding or {}).get("intent", "")
        criteria = (understanding or {}).get("criteria", "")
        scores: dict[int, int] = {}
        batch = 8
        starts = list(range(0, len(pool), batch))

        def _judge_batch(start: int) -> dict[int, int]:
            part = pool[start:start + batch]
            blocks = []
            for k, (ch, _) in enumerate(part, start=1):
                head = ch.title + (f"، {ch.section}" if ch.section else "")
                blocks.append(f"[{k}] {head}\n{_focused_text(ch, anchors, 600)}")
            text = _llm_chat(
                client, model,
                "تو داور ارتباط متن‌ها با سؤال کاربر هستی؛ سخت‌گیر باش.",
                f"سؤال کاربر: {query}\n"
                + (f"منظور سؤال: {intent}\n" if intent else "")
                + (f"پاسخ درست باید این را روشن کند: {criteria}\n" if criteria else "")
                + "\nمتن‌ها:\n" + "\n\n".join(blocks) + "\n\n"
                "برای هر متن نمره بده: ۳ یعنی مستقیم جواب همین سؤال است؛ ۲ یعنی بخش مهمی از جواب را دارد؛ "
                "۱ یعنی فقط اشاره گذرا یا موضوع نزدیک است ولی جواب سؤال نیست؛ ۰ یعنی نامرتبط است. "
                "متنی که درباره موضوع دیگری حرف می‌زند، حتی اگر کلمه‌ای از سؤال در آن باشد، نمره ۰ یا ۱ می‌گیرد. "
                "صفحه عنوان، مشخصات چاپ یا فهرست مطالب یک کتاب پاسخ هیچ سؤال محتوایی نیست و نمره ۰ یا ۱ می‌گیرد، حتی اگر نام کتاب با سؤال یکی باشد. "
                "اما اگر متنی تیتر فصل یا فهرست دارد ولی جمله‌های محتوایی و احکام واقعی هم دارد، نمره را بر اساس همان جمله‌های محتوایی بده؛ فقط متنی که هیچ جمله محتوایی ندارد و صرفاً عنوان یا فهرست است ۰ یا ۱ می‌گیرد. "
                "متن‌های فقهی که به صورت مسئله و حکم پشت سر هم آمده‌اند محتوای واقعی‌اند و اگر حکم سؤال را بیان کنند نمره ۲ یا ۳ می‌گیرند. "
                'فقط JSON برگردان: [{"i":1,"s":3},{"i":2,"s":0}]', 300,
                timeout=18.0, retries=1)
            out: dict[int, int] = {}
            data = _parse_json(text)
            if isinstance(data, list):
                for item in data:
                    try:
                        i = int(item.get("i", 0)) - 1
                        s = int(item.get("s", 0))
                    except Exception:
                        continue
                    if 0 <= i < len(part):
                        out[start + i] = max(0, min(3, s))
            return out

        # Batches are independent network waits; run them concurrently
        # (judging used to cost one serial LLM round trip per batch).
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, len(starts))) as ex:
            for part_scores in ex.map(_judge_batch, starts):
                scores.update(part_scores)
        if not scores:
            return None
        kept = _select_judged(pool, scores, anchors, limit)
        kept_ids = {ch.id for ch, _ in kept}
        ranked = sorted(range(len(pool)), key=lambda i: (-scores.get(i, 0), i))
        related = []
        for i in ranked:
            ch = pool[i][0]
            if ch.id in kept_ids:
                continue
            s = scores.get(i, 0)
            if s >= 2 or (s == 1 and _chunk_anchor_count(ch, anchors) >= 1):
                related.append(pool[i])
            if len(related) >= 5:
                break
        hist = {s: sum(1 for v in scores.values() if v == s) for s in (3, 2, 1, 0)}
        print(f"judge pool={len(pool)} scores={hist} kept={len(kept)} related={len(related)}", flush=True)
        return kept, related
    except Exception as e:
        print(f"LLM judge failed: {e}", flush=True)
        return None

def _expand_queries(query: str) -> list[str]:
    """Deep mode only: ask the LLM for up to 3 alternative search phrasings
    (Persian and Arabic terms) so retrieval reaches sources that phrase the
    topic differently. Expansions only widen retrieval; the answer is still
    grounded solely in retrieved sources."""
    try:
        client, model = _llm_client()
        if client is None:
            return []
        text = _llm_chat(
            client, model,
            "تو برای جست‌وجو در یک کتابخانه فارسی و عربی، عبارت‌های جست‌وجوی جایگزین پیشنهاد می‌دهی.",
            f"سؤال: {query}\n\nحداکثر ۳ عبارت جست‌وجوی کوتاه و متفاوت برای پیدا کردن پاسخ این سؤال در کتاب‌ها بنویس؛ "
            "یکی با واژه‌های فارسی، یکی با واژه‌های عربی معادل، و یکی با مترادف یا صورت دیگر موضوع. "
            "هر عبارت در یک خط جدا، بدون شماره و توضیح اضافه.", 200, timeout=15.0)
        out = []
        for line in text.splitlines():
            line = line.strip(" -•\t0123456789.۰۱٢٣٤٥٦٧٨٩")
            if len(line) >= 4 and line != query:
                out.append(line)
        return out[:3]
    except Exception as e:
        print(f"LLM expand failed: {e}", flush=True)
        return []

_BASE_RULES = ("تو فقط بر اساس متن‌های داده‌شده جواب می‌دهی. هیچ اطلاعاتی بیرون از این متن‌ها اضافه نکن. "
               "برای هر ادعا ارجاع [شماره] بگذار. اگر پاسخ در متن‌ها نیست، دقیقاً بنویس: در منابع موجود پیدا نشد. "
               "به زبان سؤال جواب بده. "
               "مستقیم به همان موضوعی که پرسیده شده جواب بده و پاسخ را با پاسخ مستقیم به سؤال شروع کن؛ "
               "منابعی که درباره موضوع سؤال نیستند را نادیده بگیر و مطلب نامرتبط به سؤال (مثل بحث‌های دیگر همان متن‌ها) را در پاسخ نیاور. "
               "منابع فارسی را اول بیاور و منابع عربی را بعد از آن‌ها. "
               "اگر سؤال فارسی است و شاهد در منبع عربی است، معنای شاهد عربی را به فارسی سلیس و روان ترجمه کن و در پاسخ بیاور؛ "
               "ترجمه طبیعی و روان باشد، نه کلمه‌به‌کلمه و خشک، ولی دقیقاً همان معنای متن عربی حفظ شود و چیزی به آن اضافه یا از آن کم نشود. "
               "اگر سؤال عربی است و شاهد فارسی است، همین کار را برعکس انجام بده.")

_QUESTION_WORDS = {"یعنی", "چی", "چیست", "چرا", "چگونه", "چطور", "کی", "کجا",
                   "معنای", "معنی", "چه", "آیا", "مگر", "چقدر", "چند", "کدام"}

def _anchor_tokens(query: str) -> set:
    from .normalize import topical_tokens
    return {t for t in topical_tokens(query) if t not in _QUESTION_WORDS}

def _chunk_anchor_count(ch: Chunk, anchors: set) -> int:
    if not anchors:
        return 0
    toks = set(content_tokens(ch.text))
    toks |= {t[2:] for t in toks if t.startswith("ال") and len(t) > 4}
    return len(anchors & toks)

def _anchor_score(ch: Chunk, anchors: set) -> float:
    """How much this chunk is *about* the asked topic: anchor words in
    the title/section weigh most, repeated mentions next; a single
    passing mention inside a long unrelated chunk scores low."""
    if not anchors:
        return 0.0
    from collections import Counter
    toks = content_tokens(ch.text)
    counts = Counter(toks)
    counts.update({t[2:]: c for t, c in list(counts.items())
                   if t.startswith("ال") and len(t) > 4})
    score = sum(min(counts.get(a, 0), 3) for a in anchors)
    head_toks = set(content_tokens((ch.title or "") + " " + (ch.section or "")))
    head_toks |= {t[2:] for t in head_toks if t.startswith("ال") and len(t) > 4}
    score += 3 * len(anchors & head_toks)
    return float(score)

_TOC_TAIL_MARKERS = ("سر فصل ها", "فهرست موضوعات کتاب", "فهرست کتاب",
                     "فهرست مطالب", "جدول المحتويات", "فهرس المحتويات")

def _strip_toc_tail(text: str) -> str:
    """Chapter web chunks often append the book's chapter listing after
    the ruling text («…نمازش را تمام می‌خواند. سر فصل ها فهرست
    موضوعات کتاب…»). The listing tail made the judge read real ruling
    chapters as TOC pages; cut it when real content precedes it."""
    cut = None
    for m in _TOC_TAIL_MARKERS:
        i = text.find(m)
        if i > 60 and (cut is None or i < cut):
            cut = i
    return text[:cut].rstrip() if cut is not None else text

def _focused_text(ch: Chunk, anchors: set, cap: int) -> str:
    """Context for the LLM: the chunk's sentences that discuss the asked
    topic (anchor tokens, ±1 neighbour), not the whole tangential chunk.
    Falls back to the chunk head when no anchor sentence exists."""
    if not anchors:
        return _strip_toc_tail(ch.text[:cap])
    sents = split_sentences(ch.text)
    keep = set()
    for i, s in enumerate(sents):
        toks = set(content_tokens(s))
        toks |= {t[2:] for t in toks if t.startswith("ال") and len(t) > 4}
        if anchors & toks:
            keep.update({i - 1, i, i + 1})
    if not keep:
        return _strip_toc_tail(ch.text[:min(cap, 700)])
    picked = [sents[i] for i in sorted(keep) if 0 <= i < len(sents)]
    return _strip_toc_tail(" ".join(picked)[:cap])

def _llm_answer(query: str, hits: list[tuple[Chunk, float]], mode: str = "fast",
                understanding: dict | None = None, anchors: set | None = None) -> str | None:
    try:
        client, model = _llm_client()
        if client is None:
            return None
        per_chunk = 1500 if mode == "deep" else 1200
        anchors = anchors if anchors is not None else _anchor_tokens(query)
        intent = (understanding or {}).get("intent", "")
        criteria = (understanding or {}).get("criteria", "")
        q_block = f"سؤال: {query}\n"
        if intent:
            q_block += f"منظور سؤال: {intent}\n"
        if criteria:
            q_block += f"پاسخ درست باید این را روشن کند: {criteria}\n"
        context = "\n\n".join(
            f"[{i}] ({ch.title}{'، صفحه '+str(ch.page) if ch.page else ''}{'، '+ch.section if ch.section else ''})\n{_focused_text(ch, anchors, per_chunk)}"
            for i, (ch, _) in enumerate(hits, start=1))
        if mode == "deep":
            # Pass 1: map the evidence in each source before composing.
            evidence = _llm_chat(
                client, model, _BASE_RULES,
                f"{q_block}\nمتن منابع:\n{context}\n\n"
                "برای هر منبع شماره‌دار، نکته‌های مرتبط با سؤال را جداگانه و کوتاه فهرست کن و برای هر نکته ارجاع [شماره] بگذار. "
                "اگر منبعی به سؤال ربطی ندارد بنویس: نامرتبط. فقط همین فهرست را بنویس.", 1400,
                timeout=45.0)
            # Pass 2: compose a thorough, structured answer from the evidence map.
            text = _llm_chat(
                client, model, _BASE_RULES,
                f"{q_block}\nنقشه شواهد منابع:\n{evidence}\n\nمتن منابع:\n{context}\n\n"
                "بر اساس نقشه شواهد و متن منابع، یک پاسخ عمیق و کامل بنویس با این ساختار:\n"
                "۱) «پاسخ کوتاه»: نتیجه اصلی در چند جمله.\n"
                "۲) «بررسی منابع»: هر منبع مرتبط چه می‌گوید؛ اگر منابع با هم اختلاف دارند، اختلاف را صریح بگو.\n"
                "۳) «جمع‌بندی»: نتیجه‌گیری از مجموع منابع.\n"
                "برای هر ادعا ارجاع [شماره] بگذار و هیچ مطلبی بیرون از منابع نیاور.", 2400,
                timeout=45.0)
        else:
            text = _llm_chat(
                client, model,
                _BASE_RULES + " کوتاه، روان و دقیق جواب بده؛ مثل یک دستیار هوش مصنوعی توضیح بده اما فقط از روی همین متن‌ها.",
                f"{q_block}\nمتن منابع:\n{context}", 700, timeout=30.0)
        checked = _check_citations(text, len(hits))
        if checked is None and hits:
            # One retry with an explicit citation demand: a rejected
            # answer must not turn into a refusal when the judge kept
            # answering hits (نماز مسافر, 2026-12-16).
            print("LLM answer rejected: no valid citation; retrying", flush=True)
            retry = _llm_chat(
                client, model,
                _BASE_RULES + " پاسخ قبلی به دلیل نداشتن ارجاع معتبر رد شد. این بار حتماً برای هر ادعا ارجاع [شماره] بگذار و فقط از شماره‌های موجود در متن منابع استفاده کن.",
                f"{q_block}\nمتن منابع:\n{context}\n\n"
                "پاسخ را دوباره بنویس؛ هر جمله‌ای که ادعایی دارد باید ارجاع [شماره] داشته باشد.", 700,
                timeout=30.0)
            checked = _check_citations(retry, len(hits))
        if checked is None:
            print("LLM answer rejected: no valid citation", flush=True)
            return None  # uncited answer -> fall back to extractive (safe)
        return checked
    except Exception as e:
        print(f"LLM answer failed: {e}", flush=True)
        return None

_POINTER_RE = re.compile(r"(?:پرسش|سؤال|السؤال|سوال)\s*[:：]?\s*([0-9۰-۹٠-٩]+)")
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

_pointer_titles_cache: tuple[int, dict, list] | None = None

def _pointer_title_maps() -> tuple[dict, list]:
    """Normalized-title maps for pointer following, built once per
    library version (rebuilding them re-normalized ~8k titles on
    every question)."""
    global _pointer_titles_cache
    from .normalize import normalize
    from .store import library_version, source_titles
    total = library_version()
    if _pointer_titles_cache is not None and _pointer_titles_cache[0] == total:
        return _pointer_titles_cache[1], _pointer_titles_cache[2]
    titles: dict[str, list[str]] = {}
    norm_titles: list[tuple[str, str]] = []
    for sid, title in source_titles():
        t = normalize(title)
        norm_titles.append((sid, t))
        if len(t) >= 4:
            titles.setdefault(t, []).append(sid)
            if t.startswith("ال"):
                titles.setdefault(t[2:], []).append(sid)
    _pointer_titles_cache = (total, titles, norm_titles)
    return titles, norm_titles

def _pointer_followup(query: str, hits: list[tuple[Chunk, float]]) -> list[tuple[Chunk, float]]:
    """If a top hit only *points* to the answer in another book by question
    number (e.g. «در جلد سوم متشابهات مطرح گردید / پرسش83: معنای قبله...»),
    retrieve the answer text itself: one follow-up search on the pointer's
    topic, plus a bounded scan of the named book's chunks ranked by
    semantic similarity to the user's question (pointer/footnote chunks
    that merely repeat the reference are excluded). Bounded: a single
    extra search + one book scan, only when the named book exists."""
    from .normalize import content_tokens, normalize, topical_tokens
    from .store import iter_source_chunks, source_titles

    titles, norm_titles = _pointer_title_maps()
    # Collect every pointer candidate in the top hits and keep the one
    # whose topic is actually about the user's question. A hit chunk can
    # mention several question numbers (e.g. تفسیر p.159 cites پرسش31
    # about یوسف and پرسش83 about قبله); taking the first match — or a
    # one-word generic title like «قرآن»/«سجده» — follows the wrong
    # pointer. Book titles must be at least 5 chars and the longest
    # matching title wins.
    user_q = set(topical_tokens(query))
    generic = {"معنای", "معنی"}
    candidates = []
    for ch, _ in hits[:6]:
        sents = split_sentences(ch.text)
        # the book name and the question number may sit in adjacent
        # sentences («...در جلد سوم متشابهات مطرح گردید؛ پرسش83: ...»)
        windows = sents + [sents[i] + " " + sents[i + 1] for i in range(len(sents) - 1)]
        for s in windows:
            m = _POINTER_RE.search(s)
            if not m:
                continue
            ns = normalize(s)
            matched = [t for t in titles if len(t) >= 5 and t in ns]
            if not matched:
                continue
            cand_title = max(matched, key=len)
            cand_topic = s[m.end():].strip(" :：")
            if len(cand_topic) < 8:
                cand_topic = s
            cand_tokens = set(topical_tokens(cand_topic))
            overlap = user_q & cand_tokens
            specific = overlap - generic
            if not specific and len(overlap) < 2:
                continue  # pointer to a different question, not this one
            score = (len(specific), len(overlap), len(cand_title))
            candidates.append((score, s, cand_title, cand_topic, cand_tokens))
    if not candidates:
        return [], []
    candidates.sort(key=lambda x: x[0], reverse=True)
    _, pointer_sentence, book_title, topic, topic_tokens = candidates[0]

    have = {ch.id for ch, _ in hits}
    book_hits: list[tuple[Chunk, float]] = []

    # 1) scan the named book for chunks that discuss the topic (not chunks
    #    that merely repeat the pointer, e.g. footnote lists). Ranked by
    #    cosine to the pointer's topic phrase — chunk-vs-question cosine
    #    is too weak a signal for a 3-word question.
    try:
        from .embeddings import _embed_query, embed_texts
        # every source whose title contains the book name (all volumes /
        # editions), not just an exact-title source
        book_sids = []
        for sid, nt in norm_titles:
            if book_title in nt or (nt.startswith("ال") and book_title in nt[2:]):
                book_sids.append(sid)
        # Arabic chunks carry the definite article (القبلة -> القبله)
        scan_tokens = topic_tokens | {"ال" + t for t in topic_tokens}
        from .ingest import garble_score
        ranked = []
        scanned = 0
        token_df: dict[str, int] = {}
        # Memory-light scan: intersect the book's chunk ids with FTS
        # hits for the topic tokens instead of decompressing every
        # chunk of every volume (that peaked near the 512MB cap).
        scan_chunks = None
        try:
            from .retrieval import _fts_search_ids
            from .store import get_chunks_by_ids as _gcbi, source_chunk_ids
            book_ids: list[str] = []
            for sid in dict.fromkeys(book_sids):
                book_ids += source_chunk_ids(sid, limit=6000)
            book_id_set = set(book_ids)
            fts_hits = _fts_search_ids(" ".join(sorted(topic_tokens)), top_k=600,
                                       and_only=True)
            if fts_hits:
                cand_ids = [cid for cid, _ in fts_hits if cid in book_id_set]
                if cand_ids:
                    scan_chunks = _gcbi(cand_ids[:400])
        except Exception:
            scan_chunks = None
        if scan_chunks is None:
            scan_chunks = (ch for sid in dict.fromkeys(book_sids)
                           for ch in iter_source_chunks(sid))
        from .retrieval import chunk_facts
        for ch in scan_chunks:
                if ch.id in have:
                    continue
                scanned += 1
                if scanned % 1000 == 0:
                    _malloc_trim()  # keep scan transients from inflating arenas
                # memoized per chunk id (normalize + tokenize + garble
                # used to repeat for every question scanning this book)
                _ctoks, toks, _garble, norm = chunk_facts(ch)
                ov = len(scan_tokens & toks)
                if ov < 1:
                    continue
                matched = {t for t in topic_tokens
                           if t in toks or ("ال" + t) in toks}
                for t in matched:
                    token_df[t] = token_df.get(t, 0) + 1
                if _POINTER_RE.search(norm) and len(topic_tokens & toks) >= 2:
                    continue  # repeats the pointer; not the answer
                if "فهرست" in ch.section or (ch.text.count("پرسش") >= 4 and ch.text.count("؟") >= 4):
                    continue  # table-of-contents / question listing, not answer text
                if ch.text.count("#") >= 5:
                    continue  # hashtag/tag-cloud block from lesson pages
                if _garble > 0.08:
                    continue  # extraction-damaged chunk; sentences unusable
                in_question_section = 1 if re.search(r"پرسش\s*[0-9۰-۹٠-٩]+", ch.section) else 0
                # keep ids only: holding every matching chunk's text
                # across all volumes blew the 512MB cap
                ranked.append((ov, in_question_section, matched, ch.id))
        # The winning sentence must contain the rarest anchor token (the
        # user-question topic word with the lowest df in this book, e.g.
        # قبله, not معنای) — cosine alone rewards «معنای ... چیست؟»
        # patterns from unrelated questions.
        anchors = set(topical_tokens(query)) & topic_tokens
        if anchors:
            required = min(anchors, key=lambda t: token_df.get(t, 0))
            required_set = {required, "ال" + required}
        else:
            required = None
            required_set = scan_tokens
        # Prefilter: anchor-bearing question-section chunks first — the
        # answer chunk may share only the anchor token with the topic
        # phrase (پرسش 87 shares only قبله), so raw-overlap ranking
        # would bury it under معنای-heavy chunks.
        ranked.sort(key=lambda x: (1 if (required is None or required in x[2]) else 0,
                                   x[1], x[0]), reverse=True)
        from .store import get_chunks_by_ids
        _by_id = {c.id: c for c in get_chunks_by_ids([cid for _, _, _, cid in ranked[:40]])}
        cands = [_by_id[cid] for _, _, _, cid in ranked[:40] if cid in _by_id]
        ranked = []
        if cands:
            # Score by best sentence vs the topic phrase: chunk-head cosine
            # rewards header/TOC chunks, sentence cosine finds the chunk
            # that actually discusses the topic. Small batches + periodic
            # trims keep ORT activations inside the memory cap.
            tv = _embed_query(topic)
            flat: list[tuple[int, str]] = []
            for ci, c in enumerate(cands):
                for s in split_sentences(c.text)[:6]:
                    if required_set & set(content_tokens(s)) and garble_score(s) <= 0.08:
                        flat.append((ci, s))
            best: dict[int, float] = {}
            for i in range(0, len(flat), 4):
                part = flat[i:i + 4]
                vecs = embed_texts([s for _, s in part])
                _malloc_trim()
                for v, (ci, _) in zip(vecs, part):
                    sc = float(v @ tv)
                    if sc > best.get(ci, -1):
                        best[ci] = sc
                if (i // 8) % 5 == 4:
                    _malloc_trim()
            scored = sorted(((sc, cands[ci]) for ci, sc in best.items()),
                            key=lambda x: x[0], reverse=True)
            for sc, ch in scored[:2]:
                if sc >= 0.5:
                    ch._sem = sc
                    ch._book = True  # extraction treats these leniently
                    book_hits.append((ch, sc))
    except Exception:
        pass
    _malloc_trim()

    # 2) topic search across the library
    try:
        extra = search(topic, top_k=6)
    except Exception:
        extra = []
    _malloc_trim()
    seen = have | {ch.id for ch, _ in book_hits}
    topic_hits = [(ch, sc) for ch, sc in extra if ch.id not in seen]
    return book_hits, topic_hits

def _diversify(hits: list[tuple[Chunk, float]], limit: int, per_source: int,
               pinned: int = 0) -> list[tuple[Chunk, float]]:
    """Keep the answer grounded in varied, book-first sources.

    ahmedalhasan.com republishes much of the books' text as clean web
    pages, so raw ranking fills the answer with that one site (often the
    same page several times) while the books themselves — the citations
    the owner wants, e.g. «شرح شرایع اسلام، جلد 2» — sink below. So:
    drop duplicate/overlapping chunks preferring the book (pdf) copy,
    cap chunks per source, and make sure book chunks are represented."""
    from .normalize import normalize
    if not hits:
        return hits
    head, rest = hits[:pinned], hits[pinned:]
    # 1) exact-duplicate text (or same source+page+section): keep the book copy
    by_fp: dict[str, tuple[Chunk, float]] = {}
    order: list[str] = []
    for ch, sc in rest:
        fp = normalize(ch.text[:300])
        loc = f"{ch.source_id}|{ch.page}|{ch.section}" if ch.page is not None else None
        key = loc if (loc and loc in by_fp) else fp
        if key not in by_fp and fp not in by_fp:
            by_fp[fp] = (ch, sc)
            if loc:
                by_fp[loc] = (ch, sc)
            order.append(fp)
        else:
            cur_key = fp if fp in by_fp else loc
            if cur_key and not _is_book(by_fp[cur_key][0]) and _is_book(ch):
                by_fp[cur_key] = (ch, sc)
                if fp in by_fp:
                    by_fp[fp] = (ch, sc)
    rest = [by_fp[fp] for fp in order]
    # 2) a web page that substantially repeats a book chunk loses to the book
    def _toks(ch: Chunk) -> set:
        return set(content_tokens(ch.text[:900]))
    pdf_toks = [(ch, _toks(ch)) for ch, _ in rest if _is_book(ch)]
    if pdf_toks:
        kept = []
        for ch, sc in rest:
            if _is_book(ch):
                kept.append((ch, sc))
                continue
            t = _toks(ch)
            dup = False
            for _pch, pt in pdf_toks[:60]:
                inter = len(t & pt)
                if inter and inter / max(len(t | pt), 1) >= 0.5:
                    dup = True
                    break
            if not dup:
                kept.append((ch, sc))
        rest = kept
    # 3) greedy by score with a per-source cap
    rest.sort(key=lambda x: x[1], reverse=True)
    selected: list[tuple[Chunk, float]] = []
    counts: dict[str, int] = {}
    for ch, sc in rest:
        if counts.get(ch.source_id, 0) >= per_source:
            continue
        selected.append((ch, sc))
        counts[ch.source_id] = counts.get(ch.source_id, 0) + 1
        if len(selected) >= limit:
            break
    # 4) books must be represented when the pool has them
    pdf_pool = [(ch, sc) for ch, sc in rest
                if _is_book(ch) and all(ch.id != s.id for s, _ in selected)]
    want_pdf = min(3, len(pdf_pool) + sum(1 for ch, _ in selected if _is_book(ch)))
    have_pdf = sum(1 for ch, _ in selected if _is_book(ch))
    for ch, sc in pdf_pool:
        if have_pdf >= want_pdf:
            break
        # swap out the lowest-scored non-book selection
        for j in range(len(selected) - 1, -1, -1):
            if not _is_book(selected[j][0]):
                selected[j] = (ch, sc)
                have_pdf += 1
                break
    selected.sort(key=lambda x: x[1], reverse=True)
    return head + selected

_AHMED_AUTHOR = ("احمدالحسن", "احمد الحسن", "أحمد الحسن", "احمدالحسن(ع)", "سید احمد")

def _chunk_lang(ch: Chunk) -> str:
    """'fa' when the chunk carries Persian text (bilingual chunks with a
    Persian translation count as Persian), else 'ar'."""
    t = ch.text or ""
    fa = sum(t.count(c) for c in "پچگژیک")
    ar = sum(t.count(c) for c in "يكةؤئ")
    if fa >= 8 and fa >= ar * 0.35:
        return "fa"
    return "ar" if ar > fa else "fa"

def _type_rank(ch: Chunk) -> int:
    """0 = book by Ahmed Al-Hassan, 1 = other book (Ansar etc.),
    2 = article / other text."""
    if not _is_book(ch):
        return 2
    author = (ch.author or "").replace("‌", "")
    if any(a in author for a in _AHMED_AUTHOR):
        return 0
    return 1

def _order_by_priority(hits: list[tuple[Chunk, float]]) -> list[tuple[Chunk, float]]:
    """Owner's source priority: Persian sources first, then Arabic;
    books before articles; Ahmed Al-Hassan's books first among books.
    Stable: relevance order is preserved inside each tier."""
    return sorted(hits, key=lambda x: (0 if _chunk_lang(x[0]) == "fa" else 1,
                                       _type_rank(x[0])))

def _translate_to_fa(ch: Chunk) -> str | None:
    """Fluent Persian translation of an Arabic chunk (cached in the DB)."""
    from .store import get_translation, save_translation
    cached = get_translation(ch.chunk_id)
    if cached:
        return cached
    try:
        client, model = _llm_client()
        if client is None:
            return None
        text = _llm_chat(
            client, model,
            "تو مترجم عربی به فارسی هستی.",
            "این متن عربی را به فارسی سلیس و روان ترجمه کن؛ ترجمه طبیعی و روان باشد، "
            "نه کلمه‌به‌کلمه و خشک، ولی معنا دقیقاً حفظ شود و چیزی اضافه یا کم نشود. "
            "فقط ترجمه را بنویس:\n\n" + display_clean(ch.text)[:3000], 1600,
            timeout=20.0, retries=1, retry_timeouts=False)
        if text:
            save_translation(ch.chunk_id, text)
            return text
    except Exception as e:
        print(f"translate failed: {e}", flush=True)
    return None

def translate_many(chunks: list[Chunk]) -> dict[str, str | None]:
    """Persian translations for the Arabic chunks among `chunks`,
    fetched concurrently (each uncached translation is an LLM round
    trip; serial fetching made Arabic-heavy answers wait for every
    source one after another). Cache hits cost nothing."""
    todo = [ch for ch in chunks if _chunk_lang(ch) == "ar"]
    if not todo:
        return {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(8, len(todo))) as ex:
        results = list(ex.map(_translate_to_fa, todo))
    return {ch.chunk_id: tr for ch, tr in zip(todo, results)}

_PUA_MAP = {"\uf050": "﴿", "\uf04f": "﴾", "\uf0b7": "•", "\uf0a7": "§"}

def display_clean(text: str) -> str:
    """Make stored chunk text presentable: ornament glyphs become
    ﴿ ﴾, other private-use/control glyphs are dropped."""
    out = []
    for ch in text or "":
        if ch in _PUA_MAP:
            out.append(_PUA_MAP[ch])
        elif 0xE000 <= ord(ch) <= 0xF8FF or (ord(ch) < 32 and ch not in "\n\t"):
            continue
        else:
            out.append(ch)
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()

# --- fuller source passages -------------------------------------------------
# A stored chunk is at most ~950 chars and never crosses a page, so a
# source shown as one chunk reads as a fragment: it starts mid-argument
# (the chunker's 160-char overlap tail) and stops at the page edge.
# The owner asked for fuller source texts (2026-12-17): each cited
# source now shows the cited chunk merged with its reading-order
# neighbors into one continuous passage, trimmed at sentence
# boundaries, with the cited sentence marked.
_PASSAGE_CAP = 5200        # chars per source passage
_PASSAGE_NEIGHBORS = 6     # chunks considered on each side
_PASSAGE_CACHE: dict[str, dict] = {}


def _is_furniture_sentence(s: str) -> bool:
    """Running heads / dot-leader lines / imprint lines that PDF page
    chunks carry at their edges («178 ......... انتشارات انصار امام
    مهدی», «کتاب نماز ............»). Not passage text."""
    t = (s or "").strip()
    if not t:
        return True
    dots = t.count(".") + t.count("…") + t.count("·")
    if dots / max(len(t), 1) > 0.30:
        return True
    if re.match(r"^\d{1,4}\s*[.…·]{2,}", t):
        return True
    if len(t) < 140 and ("انتشارات انصار" in t or "إصدارات أنصار" in t
                         or "اصدارات انصار" in t):
        return True
    return False


_IMPRINT_RE = re.compile(
    r"(انتشارات انصار(?: امام مهدی)?|إصدارات أنصار(?: الإمام المهدي)?"
    r"|اصدارات انصار(?: الامام المهدي)?|إصدارات انصار(?: الامام المهدي)?)")

def _strip_imprint_prefix(s: str) -> str:
    """Cut a running-head imprint («… انتشارات انصار امام مهدی ـ …»)
    glued onto the front of a real sentence, keeping the sentence."""
    m = _IMPRINT_RE.search(s)
    if not m or m.start() > 40:
        return s
    rest = s[m.end():].lstrip(" ـ-–—:،.")
    return rest if len([c for c in rest if c.isalpha()]) >= 25 else ""

def _passage_sentences(ch: Chunk) -> list[str]:
    """A chunk's display sentences with page furniture and TOC tails
    removed (the cited chunk's own sentences are never dropped by the
    nav/TOC chunk gates — those gates apply to neighbors only)."""
    text = _strip_toc_tail(display_clean(ch.text))
    out = []
    for s in split_sentences(text):
        s = _strip_imprint_prefix(s)
        if s and not _is_furniture_sentence(s):
            out.append(s)
    return out


# Copula/auxiliary tails: a display text opening with one of these
# (or with a two-letter non-word followed by one) is the tail of a
# sentence whose beginning lies in the previous chunk («ته است…»,
# «باقی باشد،…», «ن نماز عشا…»).
_FRAG_COPULA = {"است", "بود", "شد", "شود", "می‌شود", "نمی‌شود", "نیست",
                "باشد", "خواهد", "دارد", "می‌شد", "می‌بود", "گردد",
                "آید", "دهد", "گیرد", "رسد", "کند", "می‌کند", "کرد"}
_FRAG_PARTICIPLE = {"کرده", "شده", "گفته", "داده", "گرفته", "خوانده",
                    "آمده", "رفته", "نوشته", "خواسته", "گذاشته"}
# Real one/two-letter words that may legitimately open a sentence;
# a two-letter opening token outside this set, followed by a copula,
# is a word fragment («ته است» = tail of «…گرفته است»).
_FRAG_COMMON_SHORT = {
    "و", "او", "آن", "این", "ما", "تو", "وی", "چه", "که", "هر", "دو",
    "سه", "ده", "تا", "بر", "در", "به", "از", "با", "را", "یا", "هم",
    "نه", "بی", "پس", "آب", "حق", "جا", "سر", "شب", "روز", "ای", "آه",
    "فی", "من", "لا", "لم", "لن", "هو", "هي", "هی", "أن", "ان", "إن",
    "قد", "بل", "ثم", "ما", "على", "علی", "إلى", "الی", "عن", "كل",
    "کل", "أي", "ای",
}

def _frag_tok(tok: str) -> str:
    return tok.strip("،.:؛؟!«»()ـ‌").replace("‌", "")

def _is_fragment_head(s: str) -> bool:
    """A sentence that is really the tail of the previous page's last
    sentence: it opens with a one-letter fragment («ی که…», «ر دهند…»),
    a bare verb tail («گردد و وقت آن…»), a word fragment plus copula
    («ته است 3- نماز خواندن…» — the «موضوع‌های نزدیک» full text of
    2026-12-17 opened exactly like this), a past participle plus
    copula («کرده باشد»امامان جمعه…»), or a subject-less predicate
    clause («باقی باشد، و اگر فراموش کرده باشد…»). Displayed text
    must never open with such a fragment; the first complete
    sentence start is used instead."""
    toks = (s or "").split()
    if not toks:
        return True
    t0 = _frag_tok(toks[0])
    if len(t0) <= 1:
        return True
    if t0 in _FRAG_COPULA:
        return True
    if len(toks) > 1:
        t1 = _frag_tok(toks[1])
        if t0 in _FRAG_PARTICIPLE and (
                t1 in _FRAG_COPULA or t1.startswith(("باشد", "است", "بود"))):
            return True
        if len(t0) == 2 and t0 not in _FRAG_COMMON_SHORT and (
                t1 in _FRAG_COPULA or toks[1].startswith(("می‌", "نمی‌"))):
            return True
    # subject-less predicate opening: first clause of ≤3 tokens
    # ending in a copula («باقی باشد،…», «تمام است،…»)
    clause = re.split(r"[،؛.؟!:]", s, maxsplit=1)[0].split()
    if 1 < len(clause) <= 3 and _frag_tok(clause[-1]) in _FRAG_COPULA \
            and _frag_tok(clause[0]) not in _FRAG_COMMON_SHORT:
        return True
    return False


def _sent_key(s: str) -> str:
    from .normalize import normalize
    return re.sub(r"\s+", " ", normalize(s)).strip(" .،؛:؟!«»()")


def _join_sentence_lists(base: list[str], extra: list[str],
                         extra_first: bool) -> list[str]:
    """Merge two consecutive chunks' sentence lists, dropping the
    chunker's overlap: the next chunk repeats the previous chunk's
    last ~160 chars (whole sentences and/or a mid-word fragment)."""
    if not extra:
        return base
    if not base:
        return list(extra)
    head, tail = (extra, base) if extra_first else (base, extra)
    # drop tail sentences already present at the end of head
    drop = 0
    for k in range(min(3, len(head), len(tail)), 0, -1):
        hk = [_sent_key(s) for s in head[-k:]]
        tk = [_sent_key(s) for s in tail[:k]]
        if all(a == b or a in b or b in a for a, b in zip(hk, tk)):
            # a fuller tail sentence replaces its truncated head twin
            for j in range(k):
                if len(tail[j]) > len(head[-k + j]):
                    head[-k + j] = tail[j]
            drop = k
            break
    if not drop and tail:
        # a lone overlap fragment: the next chunk's first "sentence"
        # is the tail end of the previous chunk's last sentence
        fk = _sent_key(tail[0])
        if fk and fk in _sent_key(head[-1]):
            drop = 1
        elif _sent_key(head[-1]) and _sent_key(head[-1]) in fk:
            head[-1] = tail[0]
            drop = 1
    return head + tail[drop:]


def _merged_sentences(ch: Chunk) -> dict:
    """Cited chunk + reading-order neighbors as one sentence list.

    Neighbors that are site-navigation headers or book title/TOC
    chunks are skipped (they are not passage text); expansion
    alternates next/previous until the cap is reached. Cached per
    chunk: the library is immutable within a process."""
    cached = _PASSAGE_CACHE.get(ch.chunk_id)
    if cached is not None:
        return cached
    from .store import get_chunks_range
    lo = ch.chunk_index - _PASSAGE_NEIGHBORS
    hi = ch.chunk_index + _PASSAGE_NEIGHBORS
    try:
        window = get_chunks_range(ch.source_id, lo, hi)
    except Exception:
        window = [ch]
    by_idx = {c.chunk_index: c for c in window}
    by_idx.setdefault(ch.chunk_index, ch)

    def _usable(c: Chunk) -> bool:
        return c.chunk_id == ch.chunk_id or not (
            _is_nav_chunk(c.text) or _is_title_toc_chunk(c))

    sents = _passage_sentences(ch)
    cited = (0, len(sents))  # sentence range of the cited chunk
    pages = [ch.page] if ch.page else []
    lo_i = hi_i = ch.chunk_index
    total = sum(len(s) + 1 for s in sents)
    step = 1
    while total < _PASSAGE_CAP and step <= _PASSAGE_NEIGHBORS:
        grew = False
        for idx, first in ((ch.chunk_index + step, False),
                           (ch.chunk_index - step, True)):
            c = by_idx.get(idx)
            if c is None or not _usable(c):
                continue
            cs = _passage_sentences(c)
            if not cs:
                continue
            before = len(sents)
            sents = _join_sentence_lists(sents, cs, first)
            added = len(sents) - before
            if first:
                cited = (cited[0] + added, cited[1] + added)
                lo_i = idx
            else:
                hi_i = idx
            if c.page:
                pages.append(c.page)
            total = sum(len(s) + 1 for s in sents)
            grew = True
            if total >= _PASSAGE_CAP:
                break
        if not grew and step > 1:
            break
        step += 1
    # a passage must not open with the tail of a sentence whose
    # beginning lies outside the window («ی که آنجاست نمازش تمام
    # است…», «ته است…»): drop leading fragment sentences. This
    # applies even when the fragment is the cited chunk's own first
    # sentence (its beginning sits in a chunk the window could not
    # include); the cited evidence sentence is located by text
    # afterwards, so display cleanup cannot lose the mark.
    def _drop_fragment_head():
        nonlocal cited
        while len(sents) > 1 and _is_fragment_head(sents[0]):
            sents.pop(0)
            cited = (max(0, cited[0] - 1), max(0, cited[1] - 1))
    _drop_fragment_head()
    # trim to the cap at sentence boundaries, farthest from the
    # cited chunk first; cited sentences are never dropped
    while sents and sum(len(s) + 1 for s in sents) > _PASSAGE_CAP:
        head_room = cited[0]
        tail_room = len(sents) - cited[1]
        if tail_room >= head_room and tail_room > 0:
            sents.pop()
        elif head_room > 0:
            sents.pop(0)
            cited = (cited[0] - 1, cited[1] - 1)
        else:
            break
    _drop_fragment_head()
    out = {
        "sentences": sents,
        "cited": cited,
        "pages": (min(pages), max(pages)) if pages else None,
        "lo_idx": lo_i,
        "hi_idx": hi_i,
    }
    if len(_PASSAGE_CACHE) > 512:
        _PASSAGE_CACHE.clear()
    _PASSAGE_CACHE[ch.chunk_id] = out
    return out


def merged_passage(ch: Chunk, quote: str = "") -> dict:
    """The fuller source passage for display: merged text, page range,
    and the evidence sentence's span (for highlighting) when found."""
    m = _merged_sentences(ch)
    sents = m["sentences"] or _passage_sentences(ch) or [display_clean(ch.text)]
    text = " ".join(sents)
    mark = None
    mark_text = ""
    if quote:
        qk = _sent_key(quote)
        if qk:
            pos = 0
            for s in sents:
                sk = _sent_key(s)
                if sk and (sk == qk or qk in sk or sk in qk):
                    mark = (pos, pos + len(s))
                    mark_text = s
                    break
                pos += len(s) + 1
    return {"text": text, "pages": m["pages"], "mark": mark,
            "mark_text": mark_text, "lo_idx": m["lo_idx"],
            "hi_idx": m["hi_idx"]}


def _wrap_mark(text: str, mark) -> str:
    """Plain-text highlight (Telegram): the cited sentence in «»."""
    if not mark:
        return text
    s, e = mark
    if 0 <= s < e <= len(text):
        return text[:s] + "«" + text[s:e] + "»" + text[e:]
    return text


def _sentence_excerpt(text: str, cap: int = 300) -> str:
    """Opening sentences of a text up to `cap` chars — never cut
    mid-sentence (the old [:260] excerpts ended mid-word), and
    never opened with a sentence fragment: chunks begin at page
    edges, so the first "sentence" is often the tail of the
    previous page's last sentence («ته است…», «ن نماز عشا…»);
    the excerpt starts at the first complete sentence instead."""
    # same head cleanup as merged passages: page furniture and
    # running-head imprints are not excerpt text («198 .........
    # احکام شریعت…» once opened a related excerpt)
    sents = []
    for s in split_sentences(text):
        s = _strip_imprint_prefix(s)
        if s and not _is_furniture_sentence(s):
            sents.append(s)
    while len(sents) > 1 and _is_fragment_head(sents[0]):
        sents.pop(0)
    out = []
    total = 0
    for s in sents:
        if out and total + len(s) + 1 > cap:
            break
        out.append(s)
        total += len(s) + 1
    return " ".join(out) if out else (text or "")[:cap]


def _passage_translation_key(ch: Chunk, passage: dict) -> str:
    import hashlib
    digest = hashlib.sha256(passage["text"].encode()).hexdigest()[:16]
    return (f"passage:{ch.source_id}:{passage['lo_idx']}-{passage['hi_idx']}"
            f":{digest}")


def _translate_passage(ch: Chunk, passage: dict) -> str | None:
    """Fluent Persian translation of a merged Arabic passage, cached
    by passage identity+content (a logic change that alters the
    merge re-translates instead of replaying a stale text)."""
    from .store import get_translation_by_key, save_translation_by_key
    key = _passage_translation_key(ch, passage)
    cached = get_translation_by_key(key)
    if cached:
        return cached
    try:
        client, model = _llm_client()
        if client is None:
            return None
        text = _llm_chat(
            client, model,
            "تو مترجم عربی به فارسی هستی.",
            "این متن عربی را به فارسی سلیس و روان ترجمه کن؛ ترجمه طبیعی و روان باشد، "
            "نه کلمه‌به‌کلمه و خشک، ولی معنا دقیقاً حفظ شود و چیزی اضافه یا کم نشود. "
            "فقط ترجمه را بنویس:\n\n" + passage["text"][:6000], 3200,
            timeout=30.0, retries=1, retry_timeouts=False)
        if text:
            save_translation_by_key(key, text)
            return text
    except Exception as e:
        print(f"passage translate failed: {e}", flush=True)
    return None


def translate_passages(items: list[tuple[Chunk, dict]]) -> dict[str, str | None]:
    """Merged-passage translations for the Arabic sources among
    `items`, fetched concurrently like translate_many."""
    todo = [(ch, p) for ch, p in items if _chunk_lang(ch) == "ar"]
    if not todo:
        return {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(8, len(todo))) as ex:
        results = list(ex.map(lambda cp: _translate_passage(*cp), todo))
    return {ch.chunk_id: tr for (ch, _), tr in zip(todo, results)}


def compose_answer_text(query: str, result: dict) -> str:
    """Full plain-text rendering: the complete answer first, then a
    separate sources section with each source's full text, then
    nearby topics that may also be relevant."""
    parts = [result["answer"]]
    hits = result.get("hits") or []
    related = result.get("related") or []
    import time as _time
    _tt0 = _time.perf_counter()
    passages = {ch.chunk_id: merged_passage(ch, _evidence_quote(query, ch))
                for ch, _ in hits}
    translations = translate_passages(
        [(ch, passages[ch.chunk_id]) for ch, _ in hits])
    rel_translations = translate_many([ch for ch, _ in related])
    print(f"timing compose translate={_time.perf_counter() - _tt0:.2f}s", flush=True)
    if hits:
        parts.append("📚 منابع")
        for i, (ch, _) in enumerate(hits, start=1):
            p = passages[ch.chunk_id]
            label = _cite_label(i, ch, pages=p["pages"]).splitlines()[0]
            tr = translations.get(ch.chunk_id) if _chunk_lang(ch) == "ar" else None
            if tr:
                parts.append(f"{label}\nمتن کامل منبع (ترجمه فارسی):\n{tr}")
            else:
                body = _wrap_mark(p["text"], p["mark"])
                parts.append(f"{label}\nمتن کامل منبع:\n{body}")
    # defence in depth: listings never render as nearby topics,
    # whatever path produced the related list
    related = [(ch, sc) for ch, sc in related
               if not _is_nav_chunk(ch.text) and not _is_title_toc_chunk(ch)]
    if related:
        parts.append("🔗 موضوع‌های نزدیک به سؤال شما")
        for ch, _ in related:
            label = _cite_label(0, ch).splitlines()[0].strip()
            if _chunk_lang(ch) == "ar":
                tr = rel_translations.get(ch.chunk_id)
                excerpt = _sentence_excerpt(tr or display_clean(ch.text))
            else:
                excerpt = _sentence_excerpt(display_clean(ch.text))
            parts.append(f"• {label}\n{excerpt}…")
    return "\n\n".join(parts)

import threading as _threading

# Retrieval (matrix scans, chunk fetches, pointer book scan) is the
# memory/CPU-heavy phase; the LLM stages are network waits. One
# retrieval at a time (measured: two concurrent retrievals pushed
# peak anon past the 512MB cap) still lets several questions overlap
# their LLM waits, which is where most of the time goes.
_RETRIEVAL_SEM = _threading.Semaphore(1)

# Bump when answer/selection logic changes in a way that must not
# replay answers computed by the old logic (the library content hash
# alone would keep serving them). v2: English nav-header chunks
# ("Skip to content") filtered from evidence, 2026-12-16.
# v3: Persian ahmedalhasan.com header/download chunks («پرونده ای
# برای پخش موجود نیست», «دانلود PDF ... فهرست مطالب») filtered
# from selection and evidence, 2026-12-16.
# v4: book title/TOC chunks excluded from evidence (شرائع title
# pages once answered «حکم نماز مسافر» with reversed TOC text),
# anchor-pair FTS retrieval, reversed-text quote guard, 2026-12-16.
# v5: a rejected LLM answer over judge-kept hits falls back to the
# extractive cited answer (never a refusal); judge prompt scores
# ruling chapters on their content sentences, TOC tails stripped
# from focused text (نماز مسافر refusal, 2026-12-16).
# v6: sources show fuller merged passages (cited chunk + reading-
# order neighbors, sentence-boundary trimmed, page-range citations,
# cited sentence marked) instead of a single ~950-char chunk,
# 2026-12-17. Cached answers store only chunk ids and passages are
# rebuilt at render time, but the bump also drops answers composed
# under the old source selection.
# v7: web-book TOC chunks with page=None are listing-checked too
# (number/dash/heading/question-index shapes), TOC chunks never
# serve as evidence quotes or extractive sentences, thin/TOC-only
# pools widen retrieval, and نماز شب content surfaces, 2026-12-17.
# v8: dash-numbered topic indexes («3- … 4- … -5- …») are TOC
# chunks too and are excluded from «موضوع‌های نزدیک» on every
# path (judge, pool, cache replay, web render); displayed texts
# (passages, excerpts, evidence quotes) never open with a sentence
# fragment («ته است…»), 2026-12-17.
_ANSWER_LOGIC_VERSION = 8

def _cache_key(query: str, mode: str) -> str:
    import hashlib
    from .normalize import normalize
    from .store import library_version
    # Content-derived version (store.library_version): keying on the DB
    # file's mtime made every WAL checkpoint invalidate the whole
    # cache, so identical repeat questions kept re-running the full
    # pipeline.
    return hashlib.sha256(
        f"{normalize(query)}|{mode}|{library_version()}"
        f"|logic{_ANSWER_LOGIC_VERSION}".encode()).hexdigest()

def _from_cache(query: str, mode: str) -> dict | None:
    from .store import get_cached_answer, get_chunks_by_ids
    payload = get_cached_answer(_cache_key(query, mode))
    if not payload:
        return None
    try:
        by_id = {c.id: c for c in get_chunks_by_ids(
            list(payload.get("hit_ids") or []) + list(payload.get("related_ids") or []))}
        hits = [(by_id[cid], 0.0) for cid in payload.get("hit_ids") or [] if cid in by_id]
        related = [(by_id[cid], 0.0) for cid in payload.get("related_ids") or [] if cid in by_id]
        # a cached payload must not replay nav/TOC chunks into the
        # sources or «موضوع‌های نزدیک» after a detector improvement
        hits = [(ch, sc) for ch, sc in hits
                if not _is_nav_chunk(ch.text) and not _is_title_toc_chunk(ch)]
        related = [(ch, sc) for ch, sc in related
                   if not _is_nav_chunk(ch.text) and not _is_title_toc_chunk(ch)]
        if payload.get("found") and not hits:
            return None  # library changed under the cache entry
        return {"answer": payload["answer"], "hits": hits,
                "related": related, "found": bool(payload.get("found"))}
    except Exception:
        return None

def _to_cache(query: str, mode: str, result: dict):
    from .store import put_cached_answer
    put_cached_answer(_cache_key(query, mode), {
        "answer": result["answer"],
        "hit_ids": [ch.id for ch, _ in result.get("hits") or []],
        "related_ids": [ch.id for ch, _ in result.get("related") or []],
        "found": bool(result.get("found")),
    })

def answer_question(query: str, mode: str = "fast") -> dict:
    """Returns {"answer", "hits", "related", "found"}.
    mode='fast': top sources, one concise LLM pass.
    mode='deep': wider retrieval (query expansion + more sources) and a
    two-pass LLM answer (evidence map, then structured composition).
    Identical repeat questions replay from the answer cache."""
    import time as _time
    t0 = _time.perf_counter()
    cached = _from_cache(query, mode)
    if cached is not None:
        print(f"timing mode={mode} cache=hit total={_time.perf_counter() - t0:.2f}s",
              flush=True)
        return cached
    # First cache-miss after boot waits for retrieval warm-up (FTS
    # build + dummy searches) instead of paying those costs inside
    # its own search stage; later questions pass straight through.
    from .retrieval import wait_warm
    wait_warm()
    result = _answer_question_fresh(query, mode)
    _to_cache(query, mode, result)
    return result

def _answer_question_fresh(query: str, mode: str = "fast") -> dict:
    deep = mode == "deep"
    # Per-stage timings, one compact log line per question so slow
    # answers show exactly which stage ate the time (understand and
    # the base search overlap, so stage times can sum past total).
    import time as _time
    _t0 = _time.perf_counter()
    _st: dict[str, float] = {}

    def _mark(name: str, since: float):
        _st[name] = _time.perf_counter() - since

    def _done(result: dict) -> dict:
        stages = " ".join(f"{k}={v:.2f}s" for k, v in _st.items())
        print(f"timing mode={mode} cache=miss {stages} "
              f"total={_time.perf_counter() - _t0:.2f}s", flush=True)
        return result

    # 1) Understand the question (intent, criteria, key words fa/ar,
    #    alternative phrasings) while the base search — which needs
    #    only the raw question — runs concurrently. Without an LLM
    #    understanding degrades to plain keyword anchors.
    from concurrent.futures import ThreadPoolExecutor

    def _base_search():
        _ts = _time.perf_counter()
        with _RETRIEVAL_SEM:
            _st["sem_wait"] = _time.perf_counter() - _ts
            out = search(query, 36 if deep else 24)
        _mark("search", _ts)
        return out

    with ThreadPoolExecutor(max_workers=1) as ex:
        base_future = ex.submit(_base_search)
        # The understand call is a network wait; it must not hold the
        # retrieval semaphore while other questions wait to search.
        _tu = _time.perf_counter()
        understanding = _understand_question(query, deep)
        _mark("understand", _tu)
        hits = base_future.result()
    expansions = (understanding or {}).get("expansions") or []
    if deep and not expansions:
        expansions = _expand_queries(query)
    anchors = _anchor_tokens(query)
    for a in (understanding or {}).get("anchors") or []:
        anchors |= set(content_tokens(a))
    # 2) Expansion searches share one semantic-matrix pass.
    _te = _time.perf_counter()
    with _RETRIEVAL_SEM:
        if expansions:
            seen = {ch.id for ch, _ in hits}
            try:
                for alt_hits in search_many(
                        [(alt, 12 if deep else 10) for alt in expansions]):
                    for ch, sc in alt_hits:
                        if ch.id not in seen:
                            seen.add(ch.id)
                            hits.append((ch, sc))
            except Exception as e:
                print(f"expansion search failed: {e}", flush=True)
        _mark("expansions", _te)
        _malloc_trim()
        if not hits:
            return _done({"answer": NOT_FOUND, "hits": [], "related": [], "found": False})
        _tp = _time.perf_counter()
        book_hits, topic_hits = _pointer_followup(query, hits)
        _mark("pointer", _tp)
    merged, seen = [], set()
    for ch, sc in book_hits + hits + topic_hits:
        if ch.id not in seen:
            seen.add(ch.id)
            merged.append((ch, sc))
    pool = _diversify(merged, limit=32 if deep else 20,
                      per_source=3 if deep else 2, pinned=len(book_hits))
    # Title/TOC chunks must never reach the judge as evidence when
    # real content exists: judged on their headings alone they beat
    # the نماز مسافر chapter itself (2026-12-16), and a web-book TOC
    # chunk was the sole kept hit for «نماز شب چگونه است؟» and got
    # quoted as the answer (2026-12-17). Retrieval already holds
    # them back; this is the second line of defence. When the pool
    # is all TOC (or thin because TOC chunks crowded it), widen
    # retrieval — larger window plus anchor-pair phrasings — rather
    # than answering from a listing.
    from .retrieval import _is_title_toc_chunk
    def _drop_toc(pairs):
        return [(ch, sc) for ch, sc in pairs
                if not _is_title_toc_chunk(ch) and not _is_nav_chunk(ch.text)]
    def _widen(seen_ids: set) -> list[tuple[Chunk, float]]:
        specs = [(query, 48 if deep else 36)]
        _atoks = sorted(anchors)
        for _i in range(len(_atoks)):
            for _j in range(_i + 1, len(_atoks)):
                specs.append((f"{_atoks[_i]} {_atoks[_j]}", 16))
        for _e in expansions:
            specs.append((_e, 16))
        out: list[tuple[Chunk, float]] = []
        try:
            with _RETRIEVAL_SEM:
                for _alt in search_many(specs):
                    for _ch, _sc in _alt:
                        if _ch.id not in seen_ids:
                            seen_ids.add(_ch.id)
                            out.append((_ch, _sc))
        except Exception as e:
            print(f"widened search failed: {e}", flush=True)
        return _drop_toc(out)
    _non_toc = _drop_toc(pool)
    _had_toc = len(_non_toc) < len(pool)
    if _non_toc:
        pool = _non_toc
    if not _non_toc or (len(pool) < 3 and _had_toc):
        _tw = _time.perf_counter()
        _w = _widen(set(seen))
        _mark("widen", _tw)
        if _w:
            pool = _diversify(_w + _non_toc, limit=32 if deep else 20,
                              per_source=3 if deep else 2)
        elif not _non_toc:
            pool = []
    if not pool:
        return _done({"answer": NOT_FOUND, "hits": [], "related": [],
                      "found": False})
    # 3) Read the candidates and keep only the ones that actually answer
    #    this question. Judging unavailable -> retrieval order with the
    #    asked topic's anchor words leading.
    _tj = _time.perf_counter()
    judged = _judge_pool(query, understanding, pool, anchors,
                         limit=16 if deep else 8)
    _mark("judge", _tj)
    related: list[tuple[Chunk, float]] = []
    if judged is not None:
        hits, related = judged
        _stripped = len(hits)
        hits = _drop_toc(hits)
        related = _drop_toc(related)
        _stripped -= len(hits)
        if not hits and (_stripped or len(pool) < 8):
            # The judge kept only TOC chunks, or the pool was thin:
            # retrieval likely missed the answering chapter. Widen
            # once and re-judge before refusing — a listing must
            # never be quoted as the answer, and a refusal must mean
            # the library truly has nothing (نماز شب, 2026-12-17).
            _tw = _time.perf_counter()
            _w = _widen(set(seen) | {ch.id for ch, _ in pool})
            _mark("widen", _tw)
            if _w:
                _pool2 = _diversify(_w, limit=32 if deep else 20,
                                    per_source=3 if deep else 2)
                _tj2 = _time.perf_counter()
                _judged2 = _judge_pool(query, understanding, _pool2, anchors,
                                       limit=16 if deep else 8)
                _mark("judge", _tj2)
                if _judged2 is not None:
                    hits, related = _drop_toc(_judged2[0]), _drop_toc(_judged2[1])
                else:
                    hits = _pool2[:24 if deep else 12]
        if not hits:
            return _done({"answer": NOT_FOUND, "hits": [], "related": related,
                          "found": False})
    else:
        # Wider than the judged top-8: without judge scores the
        # anchor weighting and the extractive picker rank chunks and
        # sentences themselves, and pointer-topic chunks carrying
        # foreign-query semantic scores can push the answering
        # chapter below rank 8 (نماز مسافر chapter, 2026-12-16).
        hits = pool[:24 if deep else 12]
        if anchors:
            # Weight anchors by rarity inside the pool: قرآن appears in
            # nearly every candidate and must not outweigh زیتون, the
            # word the question is actually about.
            import math
            df_pool = {a: sum(1 for ch, _ in pool
                              if _chunk_anchor_count(ch, {a}) >= 1)
                       for a in anchors}
            weights = {a: math.log((len(pool) + 1) / (df_pool[a] + 1)) + 0.5
                       for a in anchors}
            def _weighted(ch: Chunk) -> float:
                from collections import Counter
                counts = Counter(content_tokens(ch.text))
                counts.update({t[2:]: c for t, c in list(counts.items())
                               if t.startswith("ال") and len(t) > 4})
                head = set(content_tokens((ch.title or "") + " " + (ch.section or "")))
                head |= {t[2:] for t in head if t.startswith("ال") and len(t) > 4}
                return sum(weights[a] * (min(counts.get(a, 0), 3)
                                         + (3 if a in head else 0))
                           for a in anchors)
            hits = sorted(hits, key=lambda x: -_weighted(x[0]))
        # Nearby topics without a judge: pool chunks beyond the answer
        # set that still carry an anchor word.
        hit_ids = {ch.id for ch, _ in hits}
        related = [(ch, sc) for ch, sc in pool
                   if ch.id not in hit_ids
                   and _chunk_anchor_count(ch, anchors) >= 1][:5]
    # «موضوع‌های نزدیک» is display material like the sources: a
    # nav-header or title/TOC chunk must never appear there either
    # (a dash-numbered topic index headed the نماز شب related list
    # on 2026-12-17, opening mid-word). Final gate over every path
    # that produced `related` (judge, no-judge pool, widen).
    related = _drop_toc(related)
    # Owner's source priority orders the final set (and its citation
    # numbers): Persian first, books before articles, Ahmed's books first.
    hits = _order_by_priority(hits)
    related = _order_by_priority(related)
    _malloc_trim()
    print(f"answer mode={mode} hits={len(hits)} related={len(related)}", flush=True)
    _ta = _time.perf_counter()
    llm = _llm_answer(query, hits, mode=mode, understanding=understanding,
                      anchors=anchors)
    _mark("answer", _ta)
    _malloc_trim()
    if llm:
        return _done({"answer": llm, "hits": hits, "related": related, "found": True})
    # The LLM answer was rejected (or unavailable). When the judge
    # kept answering hits, that must never become a refusal: fall
    # back to the extractive cited answer over the kept hits, then
    # widen to the judge's related chunks, then quote the best
    # readable evidence sentence. Refusal is only for kept=0 above.
    _ms = 10 if deep else 5
    text, used = _extractive_answer(query, hits, max_sentences=_ms,
                                    judged=judged is not None)
    if not used and related:
        _seen_ids = {ch.id for ch, _ in hits}
        _wider = hits + [(ch, sc) for ch, sc in related if ch.id not in _seen_ids]
        text, used = _extractive_answer(query, _wider, max_sentences=_ms,
                                        judged=True)
    if not used:
        for ch, sc in hits + related:
            _quote = _evidence_quote(query, ch)
            if _quote:
                return _done({"answer": f"بر اساس منابع:\n«{_quote}» [{_fa_num(1)}]",
                              "hits": [(ch, sc)], "related": related,
                              "found": True})
    if not used:
        return _done({"answer": text, "hits": [], "related": related, "found": False})
    return _done({"answer": text, "hits": used, "related": related, "found": True})
