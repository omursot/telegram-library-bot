import os
import re
from functools import lru_cache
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

def _evidence_quote(query: str, ch: Chunk, max_chars: int = 400) -> str:
    # A table-of-contents or nav chunk is never evidence, however
    # topical its headings look: quoted verbatim it once became the
    # whole answer to «نماز شب چگونه است؟» (2026-12-17).
    if _is_nav_chunk(ch.text) or _is_title_toc_chunk(ch):
        return ""
    # Quote from the merged passage's cited-chunk sentences: they
    # are overlap-deduped (a chunk's first "sentence" is often the
    # tail of the previous chunk's last sentence — «تر به آن سه تا…»
    # once quoted as evidence), repaired or dropped when scrambled,
    # and free of page furniture. Quoting the raw chunk reintroduced
    # every one of those defects (2026-12-17 text-quality sweep).
    m = _merged_sentences(ch)
    sents = [s for s, c in zip(m["sentences"], m["cited_flags"]) if c]
    if not sents:
        sents = list(m["sentences"])
    if not sents:
        return ""
    # a quote never starts with a sentence fragment («7 : آیا…»,
    # «د لله رب العالمین…»): fragment-headed cited sentences are
    # passage context, not quotable openings
    whole = [s for s in sents if not _is_fragment_head(s)]
    if whole:
        sents = whole
    # a heading («(شرح شرائع الإسلام، 1، کتاب نماز)») can outscore
    # the ruling sentence on book-name tokens alone; quotable
    # evidence is prose, so short heading-like sentences only
    # compete when nothing prose-like exists
    prose = [s for s in sents
             if len([t for t in s.split() if any(c.isalpha() for c in t)]) >= 6]
    if prose:
        sents = prose
    q = set(content_tokens(query))
    best_i, best_score = 0, (-1, -1)
    for i, s in enumerate(sents):
        stoks = set(content_tokens(s))
        # prefix-aware overlap: «نمازش» counts for «نماز», so the
        # ruling sentence («بر مسافر جایز نیست… نمازش را بشکند»)
        # outscores a merely topical one
        overlap = sum(1 for qt in q if qt in stoks or (
            len(qt) >= 3 and any(st.startswith(qt) or qt.startswith(st)
                                 for st in stoks)))
        sc = (overlap, min(len(s), 200))
        if sc > best_score:
            best_i, best_score = i, sc
    picked = [sents[best_i]]
    total = len(picked[0])
    j = best_i + 1
    while total < 150 and j < len(sents) and total + len(sents[j]) + 1 <= max_chars:
        picked.append(sents[j])
        total += len(sents[j]) + 1
        j += 1
    q_text = " ".join(picked).strip()
    if q_text and not _TERMINAL_PUNCT_RE.search(q_text):
        q_text += "."
    return q_text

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
            if sum(1 for t in _alpha
                   if len(t) == 1 and t not in ("و", "ی", "ع", "ص", "س", "ج", "ه", "ق")) / len(_alpha) > 0.06:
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
        # Sentences come from the merged passage's cited-chunk set:
        # overlap-deduped (no sentence tails), repaired or dropped
        # when scrambled, furniture-free. Quoting raw chunk sentences
        # put fragments and reversed text into answers (2026-12-17).
        _m = _merged_sentences(ch)
        _cited_sents = [s for s, c in zip(_m["sentences"], _m["cited_flags"])
                        if c]
        sents = [s for s in (_cited_sents or _m["sentences"])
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
        # the sources' own bracketed footnote refs («[355]») must not
        # read as our citations — the web UI linkifies [n] in the
        # answer text; show them as parenthesised refs instead
        s = re.sub(r"\[([0-9۰-۹٠-٩]+)\]",
                   lambda m: f"({_fa_num(_to_int(m.group(1)))})", s)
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
    Falls back to the chunk head when no anchor sentence exists.
    Sentences come from the display-cleaned set (scrambled sentences
    repaired or dropped, furniture removed) so the judge and the
    answer model never read — or quote — extraction damage, and the
    cap cuts at a sentence boundary."""
    sents = [s for s, _ in _display_sentences_cached(
        _strip_toc_tail(display_clean(ch.text)),
        drop_leading_fragment=True)]
    if not sents:
        return ""
    if anchors:
        keep = set()
        for i, s in enumerate(sents):
            toks = set(content_tokens(s))
            toks |= {t[2:] for t in toks if t.startswith("ال") and len(t) > 4}
            if anchors & toks:
                keep.update({i - 1, i, i + 1})
        picked = [sents[i] for i in sorted(keep) if 0 <= i < len(sents)]
        if picked:
            sents = picked
    out = []
    total = 0
    for s in sents:
        if out and total + len(s) + 1 > cap:
            break
        out.append(s)
        total += len(s) + 1
    if out:
        return " ".join(out)
    return sents[0][:cap].rsplit(" ", 1)[0] + "…"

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
_FOCUSED_SENTS_CACHE: dict[str, list] = {}


def _is_furniture_sentence(s: str) -> bool:
    """Running heads / dot-leader lines / imprint lines that PDF page
    chunks carry at their edges («178 ......... انتشارات انصار امام
    مهدی», «کتاب نماز ............»). Not passage text."""
    t = (s or "").strip()
    if not t:
        return True
    dots = t.count(".") + t.count("…") + t.count("·")
    if len(t) >= 12 and dots / max(len(t), 1) > 0.30:
        return True
    if re.match(r"^\d{1,4}\s*[.…·]{2,}", t):
        return True
    if re.search(r"\.{5,}|…{3,}", t):
        return True  # dot-leader / omission runs, never prose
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
    # web byline glued to the first sentence («از کاربر2 / 15
    # آگوست 2018 دکتر شیخ محمد عطیه…»): strip it, keep the prose
    s = re.sub(r"^\s*از\s+کاربر\s*\d*\s*/\s*\d{1,2}\s+\S+\s+\d{4}\s+",
               "", s)
    m = _IMPRINT_RE.search(s)
    if not m or m.start() > 40:
        return s
    rest = s[m.end():].lstrip(" ـ-–—:،.")
    return rest if len([c for c in rest if c.isalpha()]) >= 25 else ""

# --- display sentence quality ---------------------------------------------
# Stored chunk text carries extraction damage that must never reach
# the reader: visual-order (char-reversed) sentences («ار شزامن دیاب
# ایآ ،دناوخب لماک ار زامن…»), word-order-reversed Arabic, site
# footers («مقالات مشابه…», «حقِ نشر © …»), page-number soup and
# sentence tails from the chunker's overlap. The 2026-12-17
# text-quality sweep (40-question battery) found scrambled or
# fragment sentences in most displayed passages, so every sentence
# shown to the reader now passes one gate: readable as-is, repaired
# by deterministic reversal when that clearly restores it, or
# dropped (with a «…» elision marker when the drop is interior).
_TERMINAL_PUNCT_RE = re.compile(r"[.!؟?؛…][»\"')\]]*$")

_COMMON_WORDS = {
    "است", "و", "که", "در", "به", "از", "را", "با", "این", "آن", "می",
    "شود", "بود", "شد", "برای", "بر", "تا", "نیز", "هم", "اگر", "اما",
    "خواهد", "باشد", "دارد", "کنند", "گفت", "نیست", "هر", "خود", "پس",
    "پیش", "بین", "روی", "نماز", "خدا", "الله", "فی", "من", "الی", "او",
    "علی", "ما", "لا", "هو", "هي", "كان", "قال", "إلى", "على", "أن",
    "إن", "لم", "لن", "عند", "بعد", "قبل", "بين", "في", "منه", "به",
}
_REVERSED_COMMON = {w[::-1] for w in _COMMON_WORDS
                    if len(w) >= 2 and w[::-1] not in _COMMON_WORDS}
_PREP_WORDS = {"از", "به", "در", "با", "بر", "برای", "تا", "را", "فی",
               "من", "إلى", "على", "عن", "في", "لدى", "بين"}
# «که است» is a column-interleave seam in Persian (Arabic «أن يكون»
# is legitimate, so أن/إن stay out of the seam set; «من است» is
# Persian «I am», so من stays out too)
_SEAM_PREP_WORDS = {"از", "به", "در", "با", "بر", "برای", "تا", "را",
                    "که", "في", "على", "إلى", "عن", "لدى"}
_COPULA_WORDS = {"است", "بود", "شد", "شود", "می‌شود", "نیست", "باشد",
                 "خواهد", "دارد", "كان", "يكون", "ليس"}
_PREP_END_WORDS = {"و", "که", "در", "به", "از", "با", "را", "برای", "ال",
                   "تا", "یا", "هم", "نیز", "بر", "بلکه", "چون", "زیرا",
                   "اما", "اگر", "ولی", "پس", "في", "من", "إلى", "على",
                   "ما", "لا", "لم", "لن", "أن", "إن", "لأن", "لكن",
                   "بل", "ثم", "حتى", "عند"}

def _ar_verb_shape(t: str) -> bool:
    """Arabic imperfect-verb shape, excluding the noun shapes that
    share its prefixes: أ-nouns dominate after prepositions (أحمد،
    أساسه، أبيه، أحدهما), ة-nouns (ترجمة، نسخة), فعال nouns (نظام،
    سلام), فعيل nouns (يقين) and تفعيل masdars (تفسير، تعريف) are
    not verbs. Counting them as verbs falsely condemned clean
    Arabic prose («حكى عن أحمد بن الحسين», «ذكر في ترجمة الخيبري»)
    and even triggered word-order "repairs" that reversed clean
    sentences."""
    if len(t) < 4 or t[0] not in "يتن":
        return False
    if t.endswith("ة") or t.startswith("ال"):
        return False
    if len(t) == 4 and t[2] in "اي":
        return False
    if t[0] == "ت" and len(t) >= 5 and t[3] == "ي":
        return False
    return _token_df(t) > 0

_VERB_START_WORDS = {"است", "بود", "شد", "می‌شود", "شود", "کند", "دارد",
                     "باشد", "نیست", "خواهد"}

_DF_CACHE: dict[str, int] = {}

def _unknown_share(alpha_toks: list[str]) -> float:
    """Share of tokens absent from the library vocabulary: char-
    reversed soup is full of tokens that exist nowhere in the
    library; clean prose is not. Meaningless on a tiny library
    (every token is rare there), so it stays off below 5k chunks."""
    try:
        if not _lib_big():
            return 0.0
        from .retrieval import fts_conn_ready
        conn = fts_conn_ready()
        if conn is None:
            return 0.0
        from .normalize import normalize as _norm
        unknown = 0
        for t in alpha_toks:
            nt = _norm(t)
            dfv = _DF_CACHE.get(nt)
            if dfv is None:
                if len(_DF_CACHE) > 20000:
                    _DF_CACHE.clear()
                row = conn.execute(
                    "SELECT doc FROM chunks_fts_vocab WHERE term=?",
                    (nt,)).fetchone()
                dfv = int(row[0]) if row else 0
                _DF_CACHE[nt] = dfv
            if dfv <= 0:
                unknown += 1
        return unknown / max(len(alpha_toks), 1)
    except Exception:
        return 0.0

@lru_cache(maxsize=8192)
def _clean_tok(t: str) -> str:
    import unicodedata as _ud
    t = _ud.normalize("NFKC", t).replace("ـ", "")
    # parenthesized honorifics («باقر(ع)») must not hide the word:
    # split at brackets and keep the word itself
    t = t.replace("(", " ").replace(")", " ").replace("«", " ") \
        .replace("»", " ")
    parts = t.split()
    t = parts[0] if parts else ""
    t = t.strip("،.:؛؟!…•|\"")
    return re.sub(r"[ً-ٰٟ]", "", t)  # harakat: «اِفراد» compares as «افراد»

@lru_cache(maxsize=8192)
def _sentence_readable(s: str) -> bool:
    """One display gate for every sentence a reader may see. Catches
    the extraction-damage shapes found in the library: char-reversed
    words, word-order reversal (sentences ending in a preposition,
    starting with a finite verb, or carrying a preposition+copula
    seam like «از است» from column interleaving), single-letter and
    diacritic fragment soup, mojibake, and vocabulary-foreign text."""
    if not s or "\ufffd" in s:
        return False
    if _is_reversed_text(s):
        return False
    toks = [_clean_tok(t) for t in s.split()]
    toks = [t for t in toks if t]
    # ZWNJ compounds («نمی‌پذیرند») are alpha tokens too
    alpha = [t for t in toks if t.replace("\u200c", "").isalpha()]
    if not alpha:
        return False
    rev_n = sum(1 for t in alpha if t in _REVERSED_COMMON)
    com_n = sum(1 for t in alpha if t in _COMMON_WORDS)
    if rev_n >= 2 and rev_n >= com_n:
        return False
    # A preposition/conjunction ending is impossible prose at any
    # length («به هداهم الله لأن» is a reversed clause); the
    # verb-start check stays at 6+ tokens (short Arabic sentences
    # legitimately open with a verb)
    if len(alpha) >= 3 and (alpha[-1] in _PREP_END_WORDS
                            or alpha[-1].startswith("لأن")):
        return False
    if len(alpha) >= 6:
        if alpha[0] in _VERB_START_WORDS \
                or alpha[0].startswith(("می‌", "نمی‌")):
            return False
        if any(a in _SEAM_PREP_WORDS and b in _COPULA_WORDS
               for a, b in zip(alpha, alpha[1:])):
            return False
        if any(a in _SEAM_PREP_WORDS
               and b in ("که", "چون", "اگر", "اما", "ولی", "زیرا", "بلکه", "و")
               for a, b in zip(alpha, alpha[1:])):
            return False
        if any(a in ("غربی", "شرقی", "جنوبی", "شمالی")
               and b in ("جنوب", "شمال", "شرق", "غرب")
               for a, b in zip(alpha, alpha[1:])):
            return False
        if any(a in _SEAM_PREP_WORDS and b == "مرا"
               for a, b in zip(alpha, alpha[1:])):
            return False  # «بر مرا» is reversed «مرا بر»
        # Arabic word-order reversal seams: a preposition directly
        # before an imperfect verb («على يلتوي»), or a verb directly
        # before a relative pronoun («تحدد التي») — both impossible
        # in logical Arabic order
        def _ar_verb(t: str) -> bool:
            return _ar_verb_shape(t)
        if any(a in ("على", "في", "إلى", "عن", "لدى") and _ar_verb(b)
               for a, b in zip(alpha, alpha[1:])):
            return False
        if any(_ar_verb(a) and b in ("الذي", "التي", "الذين", "اللذين")
               for a, b in zip(alpha, alpha[1:])):
            return False
    if len(alpha) >= 10:
        if sum(1 for t in alpha
               if len(t) == 1 and t not in ("و", "ی", "ع", "ص", "س", "ج", "ه", "ق")) / len(alpha) > 0.08:
            return False
        raw = s.split()
        frag = sum(1 for t in raw if len(t) <= 4 and re.search(r"[ً-ْٰ]", t))
        if raw and frag / len(raw) > 0.10:
            return False
        if _unknown_share(alpha) > 0.35:
            return False
    if len(s) >= 50:
        from .ingest import garble_score
        if garble_score(s) > 0.20:
            return False
    return True


_LIB_BIG: tuple[float, bool] = (0.0, False)


def _lib_big() -> bool:
    """True when the library is large enough for vocabulary-based
    text-quality judging. Cached for two minutes: chunk_count()
    stats the DB files, and the quality gates call it per token
    (129k stats for one passage, 2026-12-17)."""
    import time as _time
    global _LIB_BIG
    now = _time.monotonic()
    if now - _LIB_BIG[0] < 120.0:
        return _LIB_BIG[1]
    try:
        from .store import chunk_count
        big = chunk_count() > 5000
    except Exception:
        big = False
    _LIB_BIG = (now, big)
    return big


_TOKEN_DF_RAW: dict[str, int] = {}


def _token_df(t: str) -> int:
    """Document frequency of the token in the library vocabulary
    (a large value when the library is too small to judge)."""
    raw = _TOKEN_DF_RAW.get(t)
    if raw is not None:
        return raw
    try:
        if not _lib_big():
            return 10 ** 9
        from .retrieval import fts_conn_ready
        conn = fts_conn_ready()
        if conn is None:
            return 10 ** 9
        # chunks_fts_vocab is created once by _fts_conn; running the
        # DDL on every token lookup serialized concurrent questions
        # on the schema lock (2026-12-17 speed regression)
        from .normalize import normalize as _norm
        # ZWNJ compounds normalize to several vocab terms
        # («هک‌یماگنه» -> «هک یماگنه»); the rarest part governs
        parts = _norm(t).split() or [_norm(t)]
        vals = []
        for nt in parts:
            dfv = _DF_CACHE.get(nt)
            if dfv is None:
                if len(_DF_CACHE) > 20000:
                    _DF_CACHE.clear()
                row = conn.execute(
                    "SELECT doc FROM chunks_fts_vocab WHERE term=?",
                    (nt,)).fetchone()
                dfv = int(row[0]) if row else 0
                _DF_CACHE[nt] = dfv
            vals.append(dfv)
        out = min(vals)
        if len(_TOKEN_DF_RAW) > 20000:
            _TOKEN_DF_RAW.clear()
        _TOKEN_DF_RAW[t] = out
        return out
    except Exception:
        return 10 ** 9

def _vocab_df_many(terms: list[str]) -> dict[str, int]:
    """Batch vocabulary DF lookup: one IN query per 400 terms
    instead of a seek per term (swap-variant scoring asked for
    ~50 variants per token, 2026-12-17). Terms are already
    normalized single tokens."""
    out: dict[str, int] = {}
    todo = []
    for t in terms:
        v = _DF_CACHE.get(t)
        if v is None:
            todo.append(t)
        else:
            out[t] = v
    if todo:
        try:
            from .retrieval import fts_conn_ready
            conn = fts_conn_ready()
            if conn is None:
                raise RuntimeError("no fts")
            if len(_DF_CACHE) > 20000:
                _DF_CACHE.clear()
            for i in range(0, len(todo), 400):
                part = todo[i:i + 400]
                q = ",".join("?" * len(part))
                found = {t: int(d) for t, d in conn.execute(
                    f"SELECT term, doc FROM chunks_fts_vocab "
                    f"WHERE term IN ({q})", part)}
                for t in part:
                    v = found.get(t, 0)
                    _DF_CACHE[t] = v
                    out[t] = v
        except Exception:
            for t in todo:
                out[t] = 0
    return out


def _token_known(t: str) -> bool:
    return _token_df(t) > 0

@lru_cache(maxsize=8192)
def _rev_count(s: str) -> int:
    return sum(1 for t in (_clean_tok(x) for x in s.split())
               if t in _REVERSED_COMMON)

def _token_reversedish(tok: str) -> bool:
    t = _clean_tok(tok)
    if not t or not t.replace("\u200c", "").isalpha():
        return False
    if t in _REVERSED_COMMON:
        return True
    if len(t) < 3 or t in _COMMON_WORDS:
        return False
    # reversed tokens exist in the vocabulary too (reversed books
    # are indexed), but far less often than their logical forms:
    # «شزامن» vs «نمازش» differ by orders of magnitude
    df_t, df_r = _token_df(t), _token_df(t[::-1])
    return df_r >= 5 and df_r >= 3 * max(df_t, 1)

@lru_cache(maxsize=4096)
def _repair_segments(s: str) -> str | None:
    """Repair a sentence whose first part is char-reversed while the
    rest is clean (two extraction layers glued: «مه نم نادنزرف زا و
    :تفگ( »َنيِمِلاَّظلا يِدْهَع گفت: عهد و پیمان من به ظالمان
    نمی‌رسد)…»). Maximal reversed-token runs are reversed whole;
    the result must pass the display gate with fewer reversed
    markers than the original."""
    toks = s.split()
    flags = [_token_reversedish(t) for t in toks]
    if sum(flags) < 3:
        return None

    def _loose(tok: str) -> bool:
        # run-edge tokens whose reversed form is merely more common
        # («مهد» for «دهم» at a run edge)
        t = _clean_tok(tok)
        return len(t) >= 2 and t not in _COMMON_WORDS \
            and _token_df(t[::-1]) > _token_df(t)

    out = []
    i = 0
    changed = False
    while i < len(toks):
        if flags[i]:
            j, last = i, i
            while j < len(toks) and (flags[j] or j - last <= 1):
                if flags[j]:
                    last = j
                j += 1
            if sum(flags[i:last + 1]) >= 3:
                start, end = i, last
                while start > 0 and i - start < 2 and _loose(toks[start - 1]):
                    start -= 1
                while end + 1 < len(toks) and end - last < 2 \
                        and _loose(toks[end + 1]):
                    end += 1
                # tokens before the expanded run were already emitted
                # only when start == i; expansion into emitted tokens
                # is impossible here (start moves left into `out`)
                if start < i:
                    out = out[:-(i - start)] if i - start <= len(out) else out
                out.append(" ".join(toks[start:end + 1])[::-1])
                changed = True
                i = end + 1
                continue
        out.append(toks[i])
        i += 1
    if not changed:
        return None
    cand = re.sub(r"\s+", " ", " ".join(out)).strip()
    if _sentence_readable(cand) and _rev_count(cand) == 0 \
            and _word_order_hard_signals(cand) == 0 \
            and not any(_token_reversedish(t) for t in cand.split()):
        return cand
    # Per-token char reversal: some extraction layers reverse each
    # word's glyphs but keep word order («لا بجي اهيلع ،مميتلا
    # نكلو…» = «لا يجب عليها التيمم، ولكن…»)
    def _rev_tok(tok: str) -> str:
        m = re.match(r"^([،؛:.؟!()«»\[\]]*)(.*?)([،؛:.؟!()«»\[\]]*)$", tok)
        if not m:
            return tok[::-1]
        lead, core, trail = m.groups()
        lead_clause = "".join(c for c in lead if c in "،؛:")
        trail_final = "".join(c for c in trail if c in ".؟!")
        brackets = "".join(c for c in trail if c in "()«»[]")
        return core[::-1] + lead_clause + brackets + trail_final
    out_b = [_rev_tok(t) if f else t for t, f in zip(toks, flags)]
    cand_b = re.sub(r"\s+", " ", " ".join(out_b)).strip()
    if _sentence_readable(cand_b) and _rev_count(cand_b) == 0 \
            and _word_order_hard_signals(cand_b) == 0 \
            and not any(_token_reversedish(t) for t in cand_b.split()):
        return cand_b
    return None

@lru_cache(maxsize=8192)
def _word_order_hard_signals(s: str) -> int:
    """Seams that never occur in logical Persian/Arabic prose:
    reversed punctuation («،٬»), extraction junk chars, Arabic
    preposition+verb and verb+relative seams, dash endings,
    preposition+copula seams. A readable sentence carrying one
    plus any other seam is scrambled beyond doubt."""
    toks = [_clean_tok(t) for t in s.split()]
    alpha = [t for t in toks if t.replace("\u200c", "").isalpha()]
    sig = 0
    if "،٬" in s or "٬" in s:
        sig += 1
    if any("¥" in t or "|" in t or "\ufffe" in t or "\uffff" in t
           or (re.search(r"[A-Za-z]", t) and re.search(r"[\u0600-\u06FF]", t))
           for t in s.split()):
        sig += 1
    if s.rstrip().rstrip(".!؟?؛…»\"')").rstrip().endswith(("–", "-", "—")):
        sig += 1
    if any(a in _SEAM_PREP_WORDS and b in _COPULA_WORDS
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(a in _SEAM_PREP_WORDS
           and b in ("که", "چون", "اگر", "اما", "ولی", "زیرا", "بلکه", "پس", "و")
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(len(t) == 1 and t not in ("و", "ی", "ع", "ص", "س", "ج", "ه", "ق") for t in alpha):
        sig += 1
    if any(a in ("غربی", "شرقی", "جنوبی", "شمالی")
           and b in ("جنوب", "شمال", "شرق", "غرب")
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(a in ("است", "بود", "شد", "شود", "باشد", "نیست")
           and b in _FRAG_PARTICIPLE
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(a in ("خواهد", "نخواهد") and b in (
            "او", "من", "تو", "ما", "شما", "ایشان", "وی")
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(a in ("از", "به", "در", "با", "بر", "برای", "تا") and b in (
            "کند", "دهد", "گیرد", "رسد", "آید", "گردد", "خورد", "برد",
            "زند", "گوید", "بیند", "شنود", "خواند", "نویسد", "داند",
            "خواهد", "نخواهد", "بشکند", "بخواند", "بگیرد", "بدهد")
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    def _ar_verb3(t: str) -> bool:
        return _ar_verb_shape(t)
    if any(a == b and a in ("عن", "في", "على", "إلى", "من", "لدى")
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(a in ("على", "في", "إلى", "عن", "لدى") and _ar_verb3(b)
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(_ar_verb3(a) and b in ("الذي", "التي", "الذين", "اللذين")
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    return sig

@lru_cache(maxsize=8192)
def _word_order_signals(s: str) -> int:
    toks = [_clean_tok(t) for t in s.split()]
    alpha = [t for t in toks if t.replace("\u200c", "").isalpha()]
    sig = 0
    if alpha and alpha[-1] in _PREP_END_WORDS:
        sig += 1
    if s.rstrip().rstrip(".!؟?؛…»\"')").rstrip().endswith(("–", "-", "—")):
        sig += 1
    if s.lstrip().startswith(("(", "«", ":", "،")):
        sig += 1  # reversed text opens with the logical text's closing punct
    if any(a in _SEAM_PREP_WORDS and b in _COPULA_WORDS
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(t in ("إن", "أن", "که", "اگر", "چون", "اما", "ولی", "زیرا", "بلکه")
           and i >= 4
           for i, t in enumerate(alpha)):
        sig += 1
    if any(len(t) == 1 and t not in ("و", "ی", "ع", "ص", "س", "ج", "ه", "ق") for t in alpha):
        sig += 1
    if alpha and alpha[0] in _VERB_START_WORDS:
        sig += 1
    if any("¥" in t or "|" in t or "\ufffe" in t or "\uffff" in t
           or (re.search(r"[A-Za-z]", t) and re.search(r"[\u0600-\u06FF]", t))
           for t in s.split()):
        sig += 1  # extraction junk inside tokens («¥م|ن», «الحتميةXا»)
    def _ar_verb2(t: str) -> bool:
        return _ar_verb_shape(t)
    if any(a in ("على", "في", "إلى", "عن", "لدى") and _ar_verb2(b)
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(_ar_verb2(a) and b in ("الذي", "التي", "الذين", "اللذين")
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if alpha and len(alpha[0]) >= 2 and _token_df(alpha[0]) == 0:
        sig += 1  # opens with a vocabulary-foreign fragment («قه»)
    if "،٬" in s or "٬" in s:
        sig += 1  # reversed punctuation («،٬» for logical «،»)
    return sig

_PHRASE_DF_CACHE: dict[str, int] = {}

def _phrase_df(phrase: str) -> int:
    """Document frequency of an exact phrase in the library (a huge
    value when the library is too small to judge)."""
    if phrase in _PHRASE_DF_CACHE:
        return _PHRASE_DF_CACHE[phrase]
    try:
        if not _lib_big():
            return 10 ** 9
        from .retrieval import fts_conn_ready
        from .normalize import normalize as _norm
        conn = fts_conn_ready()
        if conn is None:
            return 10 ** 9
        val = conn.execute(
            "SELECT count(*) FROM (SELECT 1 FROM chunks_fts "
            "WHERE chunks_fts MATCH ? LIMIT 500)",
            ('"%s"' % _norm(phrase).replace('"', " "),)).fetchone()[0]
    except Exception:
        val = 0
    _PHRASE_DF_CACHE[phrase] = val
    return val

_NGRAM_CACHE: dict[str, float | None] = {}

def _ngram_avg(s: str) -> float | None:
    if s in _NGRAM_CACHE:
        return _NGRAM_CACHE[s]
    val = _ngram_avg_compute(s)
    if len(_NGRAM_CACHE) > 4096:
        _NGRAM_CACHE.clear()
    _NGRAM_CACHE[s] = val
    return val

@lru_cache(maxsize=8192)
def _arabic_dominant(s: str) -> bool:
    toks = [t for t in (_clean_tok(x) for x in s.split())
            if t.replace("\u200c", "").isalpha()]
    if len(toks) < 4:
        return False
    # char-reversed Arabic («بجي اهيلع مميتلا») hides its markers:
    # reversedish tokens count as Arabic evidence too
    return sum(1 for t in toks
               if re.search(r"[ةؤئإأىءآ]", t)
               or t in ("في", "على", "إلى", "الذي", "التي", "إن", "أن")
               or _token_reversedish(t)) \
        / len(toks) >= 0.15

def _ngram_avg_compute(s: str) -> float | None:
    """Mean log phrase-frequency of the sentence's bigrams and
    trigrams. Logical Persian/Arabic scores ~2.8-4.0; word-order
    reversed extraction scores ~2.4-2.6 (calibrated on شرايع
    الإسلام قبله/مسافر pages, 2026-12-17). None when the sentence
    is too short or the vocabulary cannot judge."""
    import math as _math
    toks = [t for t in (_clean_tok(x) for x in s.split())
            if t.replace("\u200c", "").isalpha()]
    if len(toks) < 6:
        return None
    # Long sentences score a bounded, evenly spaced sample of
    # their n-grams (short ones score in full — the calibrated
    # thresholds flip on small samples): the average over 24
    # strided n-grams of a long sentence discriminates logical
    # from reversed order as well as the full set, at a fraction
    # of the phrase queries (2026-12-17 speed regression)
    if _phrase_df(" ".join(toks[:2])) >= 10 ** 9:
        return None
    arabic = _arabic_dominant(s)
    total = 0.0
    count = 0
    for n in ((2, 3) if arabic else (2,)):
        nb = len(toks) - n + 1
        idxs = range(nb) if nb <= 30 else sorted(
            {round(i * (nb - 1) / 23) for i in range(24)})
        for i in idxs:
            total += _math.log1p(_phrase_df(" ".join(toks[i:i + n])))
            count += 1
    return total / max(count, 1)

_BIGRAM_CACHE: dict[str, float | None] = {}
_SWAP_FIX_CACHE: dict[str, str] = {}


def _bigram_avg(s: str) -> float | None:
    if s in _BIGRAM_CACHE:
        return _BIGRAM_CACHE[s]
    val = _bigram_avg_compute(s)
    if len(_BIGRAM_CACHE) > 4096:
        _BIGRAM_CACHE.clear()
    _BIGRAM_CACHE[s] = val
    return val


def _bigram_avg_compute(s: str) -> float | None:
    import math as _math
    toks = [t for t in (_clean_tok(x) for x in s.split())
            if t.replace("\u200c", "").isalpha()]
    if len(toks) < 4:
        return None
    nb = len(toks) - 1
    idxs = range(nb) if nb <= 30 else sorted(
        {round(i * (nb - 1) / 23) for i in range(24)})
    vals = [_math.log1p(_phrase_df(" ".join(toks[i:i + 2])))
            for i in idxs]
    return sum(vals) / max(len(vals), 1)

def _word_order_repair_ok(cand: str, orig: str) -> bool:
    """A word-order repair is adopted only when the candidate is
    clean prose AND reads measurably more like library Persian/
    Arabic than the original (n-gram win), so clean sentences are
    never "repaired" into reversed ones."""
    if not cand or not _sentence_readable(cand):
        return False
    if orig.lstrip().startswith("(") and _is_fragment_head(orig):
        return False  # citation headings drop, never reverse
    if _word_order_hard_signals(cand) >= 1 or _is_fragment_head(cand):
        return False
    cb, ob = _bigram_avg(cand), _bigram_avg(orig)
    if cb is not None and ob is not None and cb < ob - 0.4 \
            and _word_order_hard_signals(orig) == 0:
        return False
    ca, oa = _ngram_avg(cand), _ngram_avg(orig)
    if ca is not None and oa is not None:
        if ca > oa + 0.15:
            return True
        if _word_order_hard_signals(orig) >= 1 and ca >= oa - 0.15:
            return True
        # removing the sentence's only seam (a late conjunction
        # rotated to the front) at no n-gram cost is a repair
        return (_word_order_signals(cand) == 0
                and _word_order_signals(orig) >= 1
                and ca >= oa - 0.15)
    return _word_order_signals(cand) < _word_order_signals(orig)

def _repair_word_order(s: str, min_signals: int = 2) -> str | None:
    """Repair word-order-reversed extraction (words in reverse
    order, letters intact: «نقاط ثلاث على ركز المؤمنين أمير إن وهو
    آخر تنبيه وهنا…») by reversing token order. Only attempted on
    sentences with reversal seams, and accepted only when the
    candidate passes the display gate with fewer seams."""
    if _word_order_signals(s) < min_signals:
        return None
    cand = " ".join(reversed(s.split())).strip(" .،؛:()«»")
    if cand and not _TERMINAL_PUNCT_RE.search(cand):
        cand += "."
    if cand and _word_order_repair_ok(cand, s):
        return cand
    return None

@lru_cache(maxsize=8192)
def _broken_token_count(s: str) -> int:
    """Tokens that look glyph-broken: rare themselves, with a
    common adjacent-swap variant («مجع» -> «جمع»)."""
    n = 0
    for tok in s.split():
        t = _clean_tok(tok)
        if len(t) < 3 or t in _COMMON_WORDS:
            continue
        d0 = _token_df(t)
        if d0 >= 5000:
            continue
        variants = {t[:i] + t[i + 1] + t[i] + t[i + 2:]
                    for i in range(len(t) - 1)}
        if len(t) <= 12:
            for v in list(variants):
                variants.update(v[:i] + v[i + 1] + v[i] + v[i + 2:]
                                for i in range(len(v) - 1))
        if any(_token_df(v) >= 50 and _token_df(v) >= 5 * max(d0, 1)
               for v in variants):
            n += 1
    return n

@lru_cache(maxsize=4096)
def _repair_broken_tokens(s: str) -> str | None:
    """Repair glyph-swap/split-word extraction («نویسن ده» for
    «نویسنده», «مجع» for «جمع», «امحداحلسن» for «احمدالحسن»):
    merge split words and apply adjacent-letter swaps when the
    repaired token is common library vocabulary and the broken
    one is not. Adopted only when the result reads no worse."""
    toks = s.split()
    if len(toks) < 4:
        return None
    changed = False
    if _is_fragment_head(s):
        # a verb-tail fragment opening («...کند و عالء سامل…»)
        # drops before token repairs can validate
        while len(toks) > 4 and _clean_tok(toks[0]) in (
                "کند", "شود", "باشد", "است", "بود", "دهد", "گیرد",
                "رسد", "آید", "گردد", "و", "ی", "می", "نمی"):
            toks.pop(0)
            changed = True
    def _core(tok: str) -> str:
        return _clean_tok(tok)
    def _swap_fix(core: str) -> str:
        if len(core) < 2:
            return core
        _hit = _SWAP_FIX_CACHE.get(core)
        if _hit is not None:
            return _hit
        out = _swap_fix_fresh(core)
        if len(_SWAP_FIX_CACHE) > 8192:
            _SWAP_FIX_CACHE.clear()
        _SWAP_FIX_CACHE[core] = out
        return out

    def _swap_fix_fresh(core: str) -> str:
        d0 = _token_df(core)
        def _swaps(w: str):
            return [w[:i] + w[i + 1] + w[i] + w[i + 2:]
                    for i in range(len(w) - 1)]
        variants = set(_swaps(core))
        if len(core) <= 12:
            for v in list(variants):
                variants.update(_swaps(v))
        # one batched vocab lookup for all variants (each variant's
        # DF is the min over its normalized parts, as in _token_df)
        from .normalize import normalize as _norm
        _parts = {v: (_norm(v).split() or [_norm(v)]) for v in variants}
        _dfs = _vocab_df_many(
            sorted({p for ps in _parts.values() for p in ps}))
        best, best_df = None, 0
        for var in variants:
            dv = min(_dfs.get(p, 0) for p in _parts[var])
            if dv > best_df:
                best, best_df = var, dv
        if best and best_df >= 50 and best_df >= 5 * max(d0, 1):
            return best
        return core
    # merge split words («نویسن» + «ده» -> «نویسنده»)
    merged = []
    i = 0
    while i < len(toks):
        if i + 1 < len(toks):
            a, b = _core(toks[i]), _core(toks[i + 1])
            if a and b and len(a) >= 2 and len(b) >= 2:
                both = a + b
                db = _token_df(both)
                if db >= 50 and (
                        min(_token_df(a), _token_df(b)) < 20
                        or db >= 20 * max(_token_df(a), _token_df(b), 1)
                        or (b in ("ده", "ها", "های", "گان", "مند", "وار",
                                  "کار", "گر", "بان", "ستان", "زار",
                                  "گاه", "دان", "نامه", "شده", "کرده")
                            and a not in _COMMON_WORDS
                            and db >= _token_df(a))):
                    trail = toks[i + 1][len(toks[i + 1].rstrip("،؛:.؟!")):]
                    merged.append(both + trail)
                    changed = True
                    i += 2
                    continue
        merged.append(toks[i])
        i += 1
    out = []
    for tok in merged:
        m = re.match(r"^([،؛:.؟!()«»\[\]]*)(.*?)([،؛:.؟!()«»\[\]]*)$", tok)
        if not m:
            out.append(tok)
            continue
        lead, core, trail = m.groups()
        core0 = core.replace("\u200c", "")
        fixed = _swap_fix(core0)
        if fixed == core0 and len(core0) >= 5 and _token_df(core0) < 20:
            best_split = None
            for i in range(2, len(core0) - 1):
                lf = _swap_fix(core0[:i])
                rf = _swap_fix(core0[i:])
                if _token_df(lf) >= 50 and _token_df(rf) >= 50:
                    score = min(_token_df(lf), _token_df(rf))
                    if best_split is None or score > best_split[0]:
                        best_split = (score, lf + " " + rf)
            if best_split:
                fixed = best_split[1]
        if fixed != core0:
            changed = True
            out.append(lead + fixed + trail)
        else:
            out.append(tok)
    if not changed:
        return None
    cand = re.sub(r"\s+", " ", " ".join(out)).strip()
    if not _sentence_readable(cand):
        wo = _best_word_order_repair(cand)
        if wo and _sentence_readable(wo):
            ca, oa = _ngram_avg(wo), _ngram_avg(s)
            if ca is None or oa is None or ca >= oa - 0.05:
                return wo
        return None
    ca, oa = _ngram_avg(cand), _ngram_avg(s)
    if ca is not None and oa is not None and ca < oa - 0.05:
        return None
    return cand

@lru_cache(maxsize=4096)
def _best_word_order_repair(s: str) -> str | None:
    cands = [c for c in (_repair_word_order_segments(s),
                         _repair_word_order(s, min_signals=1)) if c]
    if not cands:
        return None
    return max(cands, key=lambda c: (_ngram_avg(c) or 0.0))

def _repair_word_order_segments(s: str, _once: bool = False) -> str | None:
    """Repair a word-order-reversed segment glued to clean text at
    a quote boundary («اش و بدار قدم ثابت صراط پل بر مرا لغزد، می
    قدمها که روزی آن در »«خدایا! …»): reversing the segment's
    token order restores it. Candidates split at «» tokens."""
    toks = s.split()
    base_signals = _word_order_signals(s)
    cands = []
    # drop leading fragment tokens («یَ. ﴿ 1-: برخی از قرائت…») —
    # only when the opening is fragment-like, never on clean prose
    _t0 = _clean_tok(toks[0]) if toks else ""
    if _is_fragment_head(s) or not _t0.isalpha() or _token_df(_t0) == 0:
        for _drop in (1, 2, 3):
            if len(toks) - _drop >= 4:
                cands.append(" ".join(toks[_drop:]))
    for i, t in enumerate(toks):
        if "«" in t or "»" in t:
            if i >= 3:
                cands.append(" ".join(reversed(toks[:i]))
                             + " " + " ".join(toks[i:]))
            if len(toks) - i >= 3:
                cands.append(" ".join(toks[:i]) + " "
                             + " ".join(reversed(toks[i:])))
        if "،" in t or _clean_tok(t) in ("با", "در", "از", "به", "بر", "برای", "یا"):
            head = [x.strip("،") for x in toks[:i + 1] if x.strip("،")]
            tail = toks[i + 1:]
            if len(head) >= 4 and len(tail) >= 2:
                rev_head = list(reversed(head))
                cands.append(" ".join(rev_head) + " " + " ".join(tail))
                if rev_head and (rev_head[0] in _FRAG_COPULA
                                 or rev_head[0] in _FRAG_PARTICIPLE):
                    cands.append(" ".join(rev_head[1:]) + " "
                                 + " ".join(tail))
                cands.append(" ".join(head) + " "
                             + " ".join(reversed(tail)))
            if len(head) >= 6:
                # truncation: keep the clean head, drop the
                # scrambled tail («…بشکند یا در اگر البته کند»)
                cands.append(" ".join(head).rstrip(" ،یا") + ".")
        if _clean_tok(t) in ("اگر", "چون", "که", "اما", "ولی", "زیرا", "بلکه", "و"):
            head, tail = toks[:i], toks[i:]
            if len(head) >= 3 and len(tail) >= 2:
                cands.append(" ".join(tail) + " " + " ".join(head))
                cands.append(" ".join(reversed(tail)) + " "
                             + " ".join(head))
                cands.append(" ".join(head) + " "
                             + " ".join(reversed(tail)))
                _rt = list(reversed(tail))
                if _rt and _clean_tok(_rt[-1]) in _PREP_END_WORDS:
                    cands.append(" ".join(head) + " "
                                 + " ".join(_rt[:-1]))
                if _rt and len(_clean_tok(_rt[0])) <= 1:
                    cands.append(" ".join(_rt[1:]) + " "
                                 + " ".join(head))
                cands.append(" ".join(reversed(head)) + " "
                             + " ".join(tail))
                cands.append(" ".join([tail[0], head[-1]] + head[:-1]
                                      + [x for x in tail[1:]
                                         if _clean_tok(x) != "و"]))
                cands.append(" ".join([tail[0]] + head
                                      + [x for x in tail[1:]
                                         if _clean_tok(x) != "و"]))
                if len(tail) >= 3:
                    cands.append(" ".join(list(reversed(tail[:-1]))
                                          + head + tail[-1:]))
        if ":" in t or "：" in t:
            # clause swap around a colon: «إن القوم استضعفوني وكادوا
            # يقتلونني : موسى إنه قال لأخيه» -> «قال موسى لأخيه: إن
            # القوم استضعفوني وكادوا يقتلونني»
            head, tail = toks[:i], toks[i + 1:]
            if len(head) >= 3 and len(tail) >= 2:
                head_clean = [x for x in head
                              if not re.fullmatch(r"[0-9۰-۹٠-٩().\s]+", x)]
                cands.append(" ".join(reversed(tail)) + ": "
                             + " ".join(head_clean))
    cheap = []
    seen_c = set()
    for cand in cands:
        cand = re.sub(r"\s+", " ", cand).strip().lstrip(" .،؛:")
        if cand in seen_c or _rev_count(cand) != 0:
            continue
        seen_c.add(cand)
        if _sentence_readable(cand) \
                and _word_order_hard_signals(cand) == 0 \
                and not _is_fragment_head(cand):
            cheap.append(cand)
    # only the first three candidates by (signals, -bigram) are
    # ever validated, so phrase-score just the signal groups that
    # can fill those three slots (same selection, fewer queries)
    cheap.sort(key=lambda c: _word_order_signals(c))
    ordered: list[str] = []
    _i = 0
    while _i < len(cheap) and len(ordered) < 3:
        _sig = _word_order_signals(cheap[_i])
        _grp = []
        while _i < len(cheap) and _word_order_signals(cheap[_i]) == _sig:
            _grp.append(cheap[_i])
            _i += 1
        _grp.sort(key=lambda c: -(_bigram_avg(c) or 0.0))
        ordered.extend(_grp)
    valid = [c for c in ordered[:3] if _word_order_repair_ok(c, s)]
    if not valid:
        return None
    best = max(valid, key=lambda c: (_ngram_avg(c) or 0.0))
    if _once:
        return best
    # a second reversed segment may remain («…قائم صفت و اند، کرده
    # ذکر…»): iterate while repairs keep improving the text
    for _ in range(2):
        nxt = _repair_word_order_segments_once(best)
        if not nxt:
            break
        best = nxt
    return best

def _repair_word_order_segments_once(s: str) -> str | None:
    return _repair_word_order_segments(s, _once=True)

def _repair_run(run: list[str], next_sent: str | None) -> list[str] | None:
    """Deterministic repair of a run of unreadable sentences by
    whole-run character reversal — visual-order PDF extraction
    stores the text stream reversed at every level, so reversing
    the run restores reading order across sentence boundaries
    («ار شزامن دیاب ایآ ،دناوخب لماک ار زامن…» -> «پرسش: اگر
    شکستن نماز بر او واجب شود و عمداً نماز را کامل بخواند…»).
    Accepted only when every repaired sentence passes the display
    gate (a repaired tail that is still incomplete merges with the
    following clean sentence when that completes it). Runs with
    multi-digit numbers are never reversed: reversal would flip
    the digits themselves."""
    joined = " ".join(run)
    # digit runs: Persian/Latin digits are extracted in logical
    # order even inside visual-order text («۴۰۸» in a reversed
    # پرسش heading), so whole-string reversal must restore them;
    # Arabic-Indic digits in visual-order Arabic books are stored
    # flipped («٩٤٢» for ٢٤٩) and reversal restores them as-is
    # a clean fragment run («عَهْدِي الظَّالِمِينَ» (گفت: و از
    # فرزندان من هم.») completes with the clean sentence after it;
    # merging beats reversing it into garbage
    if next_sent:
        merged = (joined.rstrip(" .،؛:") + " " + next_sent).strip()
        if _sentence_readable(merged) and _rev_count(merged) == 0 \
                and _word_order_hard_signals(merged) == 0 \
                and not any(_token_reversedish(t) for t in merged.split()):
            return [merged, "\x00MERGED_NEXT"]
    # a run sentence may be reversed only in part (reversed body +
    # clean tail «…:شسرپ تکرار کند؟»): segment repair restores it
    # without flipping the clean tail
    seg = []
    for s in run:
        fixed = _repair_segments(s) or _repair_word_order_segments(s) \
            or _repair_word_order(s, min_signals=1)
        if fixed:
            seg.append(fixed)
        elif _sentence_readable(s):
            seg.append(s)
        else:
            seg = None
            break
    if seg:
        return seg

    def _clean_cand(c: str) -> bool:
        # a repaired sentence must carry no reversed markers at
        # all: a clean tail diluting the reversed ratio once let
        # reversed garbage through («مه نم نادنزرف زا و… گفت: عهد
        # و پیمان من به ظالمان نمی‌رسد»)
        return _sentence_readable(c) and _rev_count(c) == 0 \
            and _word_order_hard_signals(c) == 0 \
            and not any(_token_reversedish(t) for t in c.split())

    # word-order-reversed runs: reversing token order of the whole
    # run restores clause order across the sentence splits that
    # extraction inserted («…التمهيد.ثالثة…»)
    if _word_order_signals(joined) >= 1:
        cand_text = " ".join(reversed(joined.split())).strip(" .،؛:()«»")
        cand = [c.strip(" .،؛:") for c in split_sentences(cand_text)]
        cand = [c + ("." if c and not _TERMINAL_PUNCT_RE.search(c) else "")
                for c in cand if c]
        if cand and all(_clean_cand(c) for c in cand) \
                and sum(_word_order_signals(c) for c in cand) \
                < _word_order_signals(joined):
            return cand
    _rev_text = re.sub(r"[0-9۰-۹]+",
                       lambda m: m.group(0)[::-1], joined[::-1])
    cand = [c.strip() for c in split_sentences(_rev_text)]
    cand = [c.lstrip(" .،؛:") for c in cand if c.strip(" .،؛:")]
    if not cand:
        return None
    out = []
    for i, c in enumerate(cand):
        if _clean_cand(c):
            out.append(c)
            continue
        # an incomplete repaired tail («…نمازش را») completes with
        # the clean sentence that follows the run («تکرار کند؟»)
        if i == len(cand) - 1 and next_sent:
            merged = (c.rstrip(" .،؛:") + " " + next_sent).strip()
            if _clean_cand(merged):
                out.append(merged)
                return out + ["\x00MERGED_NEXT"]
        return None
    return out

_FOOTER_MARKERS = ("مقالات مشابه", "مقالاتی که شاید", "کلمات کلیدی",
                   "حق نشر", "حقِ نشر", "پیمایش به بالا", "ساوندکلاود",
                   "موسسه رسانه", "مؤسسه رسانه", "نظرات خود را",
                   "اشتراک گذاری", "اشتراک‌گذاری")

def _is_footer_junk(s: str) -> bool:
    """Site footer / related-links / keyword blocks that web article
    chunks carry at their tails («… #قائم #وصی مقالات مشابه مقالاتی
    که شاید با این مقاله مرتبط باشند جوانان احمد الحسن 2026»)."""
    t = s or ""
    if any(m in t for m in _FOOTER_MARKERS):
        return True
    if re.search(r"https?://|www\.", t):
        return True  # link lists («جلسه اول: https://m.facebook.com/…»)
    if "لینک زیر" in t or "لینک‌های زیر" in t or "لينك" in t and "http" in t:
        return True  # «در لینک زیر پیگیری نمایید» announcements
    if re.search(r"کاربر\s*\d+\s+از\s*/", t) or (
            "بعدی" in t and re.search(r"کاربر\s*\d", t)):
        return True  # WordPress tail («… بعدی 3 راه اساسی… کاربر2 از / تاریخ…»)
    if re.search(r"/\s*دیدگاه", t):
        return True  # comment-count meta («برگزیده / دیدگاه یک»)
    if re.match(r"^\s*(بعدی|قبلی)\b", t):
        return True  # prev/next nav head («بعدی شبهه 52: احمد الحسن می‌گوید…»)
    if re.search(r"از\s+کاربر\s*\d", t):
        return True  # byline furniture («احکام مهدوی / از کاربر2 جستجو…»)
    if t.count("جستجو") >= 2 or t.count("به قلم") >= 2:
        return True  # search box / article-list furniture
    if "دقیقه بخوانید" in t or "گالری عکس" in t or "گالری چند" in t:
        return True  # read-time / gallery header furniture
    if "قبلی" in t and "بعدی" in t:
        return True  # prev/next article navigation («قبلی کتاب… بعدی شبهه…»)
    if t.count("#") >= 2:
        return True
    toks = t.split()
    if len(toks) >= 5:
        alpha = sum(1 for x in toks if any(c.isalpha() for c in x))
        if alpha / len(toks) < 0.3:
            return True  # page-number / separator soup («161 175 177…»)
    if len([c for c in t if c.isalpha()]) < 3 and len(t) >= 4:
        return True  # «******» separators and the like
    return False

def _is_sentence_junk(s: str) -> bool:
    """Sentence-level site junk for display filtering: menu
    breadcrumbs, keyword blocks, player headers. Deliberately
    narrower than the chunk-level _is_nav_junk — its «»>=2 and
    unique-ratio rules false-positive on legit quoted prose
    (hadith sentences carry several «» pairs)."""
    t = s or ""
    if "کلمات کلیدی" in t or "تماس با ما" in t or "پرش به محتوا" in t:
        return True
    if "skip to content" in t.lower() or "انتقل إلى المحتوى" in t:
        return True
    if "پرونده ای برای پخش" in t or "پرونده‌ای برای پخش" in t:
        return True
    if t.count("|") >= 3:
        return True
    toks = t.split()
    if len(toks) >= 8:
        menu_ratio = sum(1 for x in toks
                         if x.strip("،.:؛؟|«»()") in _MENU_WORDS) / len(toks)
        if t.count("»") >= 2 and menu_ratio >= 0.2:
            return True
        if t.count("|") >= 1 and menu_ratio >= 0.2:
            return True
    return False

def _is_strong_fragment_head(s: str) -> bool:
    """Fragment heads that are never a real sentence start (one-letter
    or copula openings, participle+copula, word-fragment+copula).
    The weaker subject-less-predicate shape («تمام است،…») can be a
    legitimate elliptical sentence mid-text, so it is only dropped
    at a passage head, not in the interior."""
    toks = (s or "").split()
    if not toks:
        return True
    if (s or "").lstrip()[:1] in (":", "،", "؛", ".", ":", "؟"):
        return True
    # a verbless parenthetical citation («(احکامالشریعة بین السائل
    # و المجیب جزء دوم.») is a footnote tail, not a sentence
    if (s or "").lstrip().startswith("("):
        _alpha0 = [t for t in (_frag_tok(x) for x in toks)
                   if t.replace("\u200c", "").isalpha()]
        if 2 <= len(_alpha0) <= 9 and not any(
                t in _FRAG_COPULA for t in _alpha0):
            return True
    t0 = _frag_tok(toks[0])
    if len(t0) >= 2 and len(toks) >= 2 and _token_df(t0) == 0 \
            and _token_df(_frag_tok(toks[1])) > 0:
        return True
    if t0 == "را":
        return True
    if toks[0].endswith("،") and len(t0) <= 4 and _token_df(t0) < 1000:
        return True
    if len(toks) >= 2 and _frag_tok(toks[1]) == "ی":
        return True
    if len(toks) >= 2 and _frag_tok(toks[1]) == "که" \
            and _token_df(t0) < 1000:
        return True
    # «انی که…»: the Persian adjective suffix alone is a word tail
    # (زمانی/مکانی are complete words and stay)
    if len(toks) >= 2 and _frag_tok(toks[1]) == "که" \
            and t0.endswith("انی") and len(t0) <= 4:
        return True
    if len(t0) == 2 and t0 not in _FRAG_COMMON_SHORT \
            and _token_df(t0) < 1000:
        return True
    if 2 <= len(t0) <= 5 and t0 not in _FRAG_COMMON_SHORT \
            and len(toks) >= 2:
        d0 = _token_df(t0)
        if d0 < 1000:
            best = max(_token_df(p + t0) for p in "نمبتایسکدروپچگهخشعفق")
            if best >= 2000 and best >= 20 * max(d0, 1):
                return True
    if len(t0) <= 1 or t0 in _FRAG_COPULA:
        return True
    if len(toks) > 1:
        t1 = _frag_tok(toks[1])
        if t0 in _FRAG_PARTICIPLE and (
                t1 in _FRAG_COPULA or t1.startswith(("باشد", "است", "بود"))
                or t1 in ("یا", "و", "که", "اما", "ولی")):
            return True
        if len(t0) == 2 and t0 not in _FRAG_COMMON_SHORT and (
                t1 in _FRAG_COPULA or toks[1].startswith(("می‌", "نمی‌"))):
            return True
    return False


def _clean_display_pieces(s: str) -> tuple[str | None, bool]:
    """Final display validation for one assembled sentence.

    Assembly and chunk-level reversal can glue a clean clause to a
    scrambled one («من در ،های ایشان شامل… می. ...کند و عالء سامل
    نویسن ده مجع…»): the composite passes sentence gates while a
    re-split piece is unreadable. Re-split and validate every
    piece: repair a bad piece when a deterministic repair clearly
    restores it, otherwise drop it behind a «…» elision marker.
    Returns (cleaned_sentence_or_None, leading_gap)."""
    pieces = [p.strip() for p in split_sentences(s or "") if p and p.strip()]
    if not pieces:
        return None, False
    if len(pieces) == 1 and pieces[0] == (s or "").strip():
        p = pieces[0]
        if _is_furniture_sentence(p) or _is_sentence_junk(p) \
                or _is_footer_junk(p):
            return None, True
        if _sentence_readable(p):
            if _broken_token_count(p) >= 2 or _rev_count(p) >= 1 \
                    or _word_order_hard_signals(p) >= 1:
                fixed = _repair_segments(p) or _repair_broken_tokens(p) \
                    or _best_word_order_repair(p)
                if fixed and all(_sentence_readable(x)
                                 for x in split_sentences(fixed) if x.strip()):
                    return fixed, False
            return p, False
        fixed = _repair_broken_tokens(p) or _best_word_order_repair(p) \
            or _repair_segments(p)
        if fixed and all(_sentence_readable(x)
                         for x in split_sentences(fixed) if x.strip()):
            return fixed, False
        return None, True
    out_parts: list[str] = []
    leading_gap = False
    pending_elision = False
    for p in pieces:
        if _is_furniture_sentence(p) or _is_sentence_junk(p) \
                or _is_footer_junk(p):
            if out_parts:
                pending_elision = True
            else:
                leading_gap = True
            continue
        if _sentence_readable(p):
            if _broken_token_count(p) >= 2 or _rev_count(p) >= 1 \
                    or _word_order_hard_signals(p) >= 1:
                fixed = _repair_segments(p) or _repair_broken_tokens(p) \
                    or _best_word_order_repair(p)
                if fixed and all(_sentence_readable(x)
                                 for x in split_sentences(fixed) if x.strip()):
                    p = fixed
            if pending_elision and out_parts:
                out_parts.append("…")
                pending_elision = False
            out_parts.append(p)
            continue
        fixed = _repair_broken_tokens(p) or _best_word_order_repair(p) \
            or _repair_segments(p)
        if fixed and all(_sentence_readable(x)
                         for x in split_sentences(fixed) if x.strip()):
            if pending_elision and out_parts:
                out_parts.append("…")
                pending_elision = False
            out_parts.append(fixed)
        elif out_parts:
            pending_elision = True
        else:
            leading_gap = True
    if not out_parts:
        return None, True
    joined = " ".join(out_parts)
    if _is_furniture_sentence(joined) or _is_footer_junk(joined) \
            or _is_sentence_junk(joined):
        # pieces can pass alone yet read as nav/footer together
        # («بعدی شبهه 52…» + «…از کاربر2 جستجو…»): drop the
        # nav-bearing pieces, keep clean prose only
        kept = [p for p in out_parts
                if p != "…"
                and not re.search(r"بعدی|قبلی|کاربر|جستجو|https?://|لینک زیر", p)
                and not _is_furniture_sentence(p)
                and not _is_footer_junk(p) and not _is_sentence_junk(p)]
        if not kept:
            return None, True
        joined = " ".join(kept)
        if _is_furniture_sentence(joined) or _is_footer_junk(joined) \
                or _is_sentence_junk(joined):
            return None, True
        leading_gap = leading_gap or kept[0] != out_parts[0]
    return joined, leading_gap

def _display_sentences(text: str, drop_leading_fragment: bool = False) -> list[tuple[str, bool]]:
    """A chunk text as display sentences: (sentence, gap_before).
    Page furniture, nav/footer junk and unreadable sentences are
    removed; reversed runs are repaired when reversal clearly
    restores them; gap_before marks where content was dropped so
    the passage can show a «…» elision instead of a silent jump.
    The first sentence is kept even when it is an overlap fragment
    (passage assembly merges it with the previous chunk); interior
    strong-fragment sentences are dropped."""
    import unicodedata as _ud
    text = _ud.normalize("NFKC", text or "")
    text = re.sub(r"\.(?=[0-9۰-۹٠-٩])", ". ", text)
    # mid-sentence footnote markers («که 3. روزۀ…») stay inside
    # their sentence as parentheticals, not sentence boundaries
    text = re.sub(r"([^\s.،؛:؟!])\s([0-9۰-۹٠-٩]{1,3})\s*\.\s",
                  r"\1 (\2) ", text)
    raw = []
    for s in split_sentences(text):
        s = _strip_imprint_prefix(s.replace("ـ", ""))
        s = s.replace("¥", "").replace("|", " ") \
            .replace("\ufffe", "").replace("\uffff", "") \
            .replace("االله", "الله").replace("هللا", "الله") \
            .replace("با ید", "باید").replace("با \u064aد", "باید")
        s = re.sub(r"\s([0-9۰-۹٠-٩]{1,3})\s*\.\s", r" (\1) ", s)
        raw.append(re.sub(r"\s+", " ", s).strip())
    items: list[tuple[str, bool]] = []
    pending_gap = False
    _repair_budget = [10]
    # Wall-clock guard: a pathological chunk must not hold a whole
    # answer hostage (one live question ran 35+ minutes inside
    # display cleaning, 2026-12-17). Past the budget, sentences
    # keep the cheap gates only — readable ones stay as-is,
    # unreadable runs drop with an elision marker.
    import time as _time
    _t_clean0 = _time.perf_counter()
    _over_budget = lambda: _time.perf_counter() - _t_clean0 > 6.0
    i = 0
    while i < len(raw):
        s = raw[i]
        if not s or _is_furniture_sentence(s):
            i += 1
            continue
        if _is_sentence_junk(s) or _is_footer_junk(s):
            pending_gap = True
            i += 1
            continue
        if _sentence_readable(s):
            # a readable sentence can still carry a scrambled seam:
            # a char-reversed run glued to clean text, or reversed
            # word order. Repair when clearly possible; drop when
            # the seam is strong and repair fails.
            _hard_n = _word_order_hard_signals(s)
            _sig_n = _word_order_signals(s)
            _rev_n = _rev_count(s)
            _ar = _arabic_dominant(s)
            _bt = _broken_token_count(s)
            # n-gram scoring costs one FTS phrase query per bigram/
            # trigram, so compute it only where it can change the
            # outcome: the drop rules read _ng only together with a
            # hard signal, and with no signals at all _ng < 2.6 is
            # the sole repair trigger. Signal-only sentences enter
            # repair on their signals alone (2026-12-17: scoring
            # every signalled sentence made fresh answers take
            # 300-400s on the live host)
            _signalled = (_rev_n >= 1 or _hard_n >= 1 or _sig_n >= 1
                          or _bt >= 2)
            _ng = _ngram_avg(s) if (_hard_n >= 1
                                    or (_ar and not _signalled)) else None
            if _over_budget():
                _ng = None
            if not _over_budget() and (_signalled
                    or (_ng is not None and _ng < 2.6)):
                # char/broken-token repairs are cheap (cached df
                # lookups); the budget caps word-order searches
                fixed = _repair_segments(s) or _repair_broken_tokens(s)
                if not fixed and _repair_budget[0] > 0:
                    _repair_budget[0] -= 1
                    fixed = _best_word_order_repair(s)
                if fixed:
                    s = fixed
                elif _rev_n >= 3 or (
                        _sig_n >= 2
                        and _hard_n >= 1) or (
                        _hard_n >= 1
                        and _ng is not None and _ng < 2.6) or (
                        _ar and _hard_n >= 1
                        and _ng is not None and _ng < 2.2):
                    # Arabic n-gram alone never drops a sentence:
                    # glyph-noisy logical Arabic (presentation
                    # forms, «رواʮت») scores low yet reads fine
                    # scrambled beyond repair: never display it
                    pending_gap = True
                    i += 1
                    continue
            if items and _is_strong_fragment_head(s):
                pending_gap = True
                i += 1
                continue
            if items and _is_fragment_head(s):
                # an interior fragment-headed sentence («١(. إن
                # القوم…») is reversed clause order, not prose:
                # repair it or drop it with a gap marker; a
                # parenthetical citation heading drops outright
                if s.lstrip().startswith("("):
                    pending_gap = True
                    i += 1
                    continue
                fixed = _best_word_order_repair(s) if not _over_budget() else None
                if fixed and not _is_fragment_head(fixed):
                    s = fixed
                else:
                    pending_gap = True
                    i += 1
                    continue
            # a lone unknown token («ینطور.») is an overlap tail
            # fragment, not a sentence
            _alpha = [t for t in (_clean_tok(x) for x in s.split())
                      if t.replace("\u200c", "").isalpha()]
            if items and len(_alpha) <= 2 and _unknown_share(_alpha) >= 0.5:
                pending_gap = True
                i += 1
                continue
            items.append((s, pending_gap))
            pending_gap = False
            i += 1
            continue
        # collect the unreadable run and try to repair it whole
        run = []
        j = i
        while j < len(raw):
            sj = raw[j]
            if sj and not _is_furniture_sentence(sj) \
                    and not _is_sentence_junk(sj) and not _is_footer_junk(sj) \
                    and not _sentence_readable(sj):
                run.append(sj)
                j += 1
            else:
                break
        nxt = None
        if j < len(raw) and raw[j] and _sentence_readable(raw[j]):
            nxt = raw[j]
        repaired = _repair_run(run, nxt) if run and not _over_budget() else None
        if repaired:
            merged_next = bool(repaired and repaired[-1] == "\x00MERGED_NEXT")
            if merged_next:
                repaired = repaired[:-1]
            for k, rs in enumerate(repaired):
                # run reversal restores word order but not glyph
                # swaps («عالء سامل نویسن ده مجع»): token repair next
                rs = _repair_broken_tokens(rs) or rs
                items.append((rs, pending_gap and k == 0))
            pending_gap = False
            i = j + 1 if merged_next else j
        else:
            fixed_any = False
            for sj in run:
                if _over_budget():
                    break
                fixed = _repair_broken_tokens(sj) \
                    or _best_word_order_repair(sj)
                if fixed:
                    items.append((fixed, pending_gap and not fixed_any))
                    fixed_any = True
            pending_gap = not fixed_any
            i = j if run else i + 1
    # Clause order can be inverted across sentence splits even when
    # each piece reads cleanly («…من جهة التمهيد.ثالثة إليه ومؤمن
    # به من جهة، كما أنه قائم بأمره… من جهة ثانية…»): reversing
    # token order over a run of seam-carrying sentences restores
    # the logical clause sequence.
    repaired_items = []
    i = 0
    while i < len(items):
        if _word_order_signals(items[i][0]) >= 1:
            j = i
            while j < len(items) and _word_order_signals(items[j][0]) >= 1:
                j += 1
            run = items[i:j]
            if len(run) >= 2:
                joined = " ".join(s for s, _ in run)
                cand_text = " ".join(reversed(joined.split())).strip(" .،؛:()«»")
                cand = [c.strip(" .،؛:") for c in split_sentences(cand_text)]
                cand = [c + ("." if c and not _TERMINAL_PUNCT_RE.search(c)
                             else "") for c in cand if c]
                if cand and all(_sentence_readable(c) and _rev_count(c) == 0
                                and _word_order_hard_signals(c) == 0
                                for c in cand) \
                        and sum(_word_order_signals(c) for c in cand) \
                        < sum(_word_order_signals(s) for s, _ in run):
                    for k, c in enumerate(cand):
                        repaired_items.append(
                            (_repair_broken_tokens(c) or c,
                             run[0][1] if k == 0 else False))
                    i = j
                    continue
            repaired_items.extend(run)
            i = j
        else:
            repaired_items.append(items[i])
            i += 1
    items = repaired_items
    # Chunk-level scramble: some Arabic books were extracted in
    # visual order throughout — every sentence is word-order
    # reversed yet individually plausible («قال :قلت : أم أفضل
    # المهدي ،٬االله نبي يا قال أبوه؟», footnote digits flipped
    # «٩٤٢» for ٢٤٩). Sentence gates cannot catch each clause, so
    # when hard seams pervade the chunk, repair the whole chunk by
    # token-order reversal (digit runs reversed too), or exclude
    # the chunk from display entirely.
    _raw_sents = [s for s in raw
                  if s and not _is_furniture_sentence(s)
                  and not _is_sentence_junk(s)
                  and not _is_footer_junk(s)]
    if len(_raw_sents) >= 2:
        _hard_share = sum(1 for s in _raw_sents
                          if _word_order_hard_signals(s) >= 1) / len(_raw_sents)
        _seam_share = sum(1 for s in _raw_sents
                          if _word_order_hard_signals(s) >= 1
                          or _word_order_signals(s) >= 2
                          or not _sentence_readable(s)) / len(_raw_sents)
        # a chunk whose sentences mostly failed the gates is
        # scramble-suspect even when its seam shares look mild
        _low_yield = len(_raw_sents) >= 4 and \
            len(items) <= max(1, 0.25 * len(_raw_sents))
        if _hard_share >= 0.35 or _seam_share >= 0.5 or _low_yield:
            def _digit_rev(tok: str) -> str:
                # only Arabic-Indic runs are stored flipped in
                # visual-order books; Persian/Latin runs stay logical
                return re.sub(r"[٠-٩]+",
                              lambda m: m.group(0)[::-1], tok)
            cand_text = " ".join(_digit_rev(t)
                                 for t in reversed(text.split()))
            # visual-order punctuation artifacts that token reversal
            # alone does not undo
            cand_text = cand_text.replace("،٬", "،").replace("٬", "،") \
                .replace("االله", "الله").replace("X", " ")
            cand_items = []
            cand_total = 0
            for s in split_sentences(cand_text):
                s = _strip_imprint_prefix(s.replace("ـ", ""))
                s = s.replace("¥", "").replace("|", " ") \
                    .replace("\ufffe", "").replace("\uffff", "")
                s = re.sub(r"\s+", " ", s).strip()
                # numbering junk left at a sentence head by reversal
                # («)١(.»); footnote markers («١-») stay
                _toks = s.split()
                while _toks and re.fullmatch(r"[0-9۰-۹٠-٩().:：-]+", _toks[0]) \
                        and ("(" in _toks[0] or ")" in _toks[0]):
                    _toks.pop(0)
                s = " ".join(_toks)
                if not s or _is_furniture_sentence(s) \
                        or _is_sentence_junk(s) or _is_footer_junk(s):
                    continue
                cand_total += 1
                if _sentence_readable(s) \
                        and _word_order_hard_signals(s) == 0:
                    cand_items.append(
                        (_repair_segments(s) or _repair_broken_tokens(s)
                         or _best_word_order_repair(s) or s, False))
            cand_hard = (sum(1 for s, _ in cand_items
                             if _word_order_hard_signals(s) >= 1)
                         / max(len(cand_items), 1))
            # candidate sentences still carrying reversed Arabic
            # segments («حيحص» for «صحيح») repair or drop
            _cand_filtered = []
            for _cs, _cg in cand_items:
                if _arabic_dominant(_cs):
                    _cng = _ngram_avg(_cs)
                    if _cng is not None and _cng < 2.2:
                        _fixed = _repair_segments(_cs) \
                            or _repair_broken_tokens(_cs) \
                            or _best_word_order_repair(_cs)
                        if _fixed and (_ngram_avg(_fixed) or 0) >= 2.2:
                            _cand_filtered.append((_fixed, _cg))
                        continue
                _cand_filtered.append((_cs, _cg))
            cand_items = _cand_filtered
            _orig_ngs = [v for v in (_ngram_avg(s) for s in _raw_sents)
                         if v is not None]
            _cand_ngs = [v for v in (_ngram_avg(s) for s, _ in cand_items)
                         if v is not None]
            _ng_win = bool(_orig_ngs and _cand_ngs
                           and sum(_cand_ngs) / len(_cand_ngs)
                           > sum(_orig_ngs) / len(_orig_ngs) + 0.2)
            if cand_items and cand_total and (
                    (len(cand_items) / cand_total >= 0.75
                     and cand_hard < _hard_share)
                    or (len(cand_items) >= 2
                        and len(cand_items) >= len(items) and _ng_win)):
                items = cand_items
            else:
                # Reversal did not restore the chunk. Keep its clean
                # sentences (seam-carrying ones dropped, gaps marked)
                # rather than discarding good content with the bad;
                # a chunk left with nothing is excluded by the
                # display gate.
                kept: list[tuple[str, bool]] = []
                dropped = False
                for s, g in items:
                    if _word_order_hard_signals(s) >= 1:
                        dropped = True
                        continue
                    kept.append((s, g or dropped))
                    dropped = False
                items = kept
    # final piece-level validation: no assembled sentence may
    # carry an unreadable re-split piece into display
    _validated: list[tuple[str, bool]] = []
    _gap_next = False
    for _s, _g in items:
        _cleaned, _lead_gap = _clean_display_pieces(_s)
        if _cleaned is None:
            _gap_next = True
            continue
        _validated.append((_cleaned, _g or _lead_gap or _gap_next))
        _gap_next = False
    items = _validated
    if drop_leading_fragment:
        while len(items) > 1 and _is_fragment_head(items[0][0]):
            items.pop(0)
    return items


_DISPLAY_SENTS_CACHE: dict[str, list] = {}


def _display_sentences_cached(text: str,
                              drop_leading_fragment: bool = False
                              ) -> list[tuple[str, bool]]:
    """_display_sentences memoized by text: the judge's focused
    text (drop=True) and passage items (drop=False) clean the
    same chunk text, and the drop variant differs only by the
    final leading-fragment pop, so one cleaning serves both
    (2026-12-17)."""
    import hashlib as _hl
    key = _hl.sha1((text or "").encode()).hexdigest()
    base = _DISPLAY_SENTS_CACHE.get(key)
    if base is None:
        base = _display_sentences(text)
        if len(_DISPLAY_SENTS_CACHE) > 1024:
            _DISPLAY_SENTS_CACHE.clear()
        _DISPLAY_SENTS_CACHE[key] = base
    items = list(base)
    if drop_leading_fragment:
        while len(items) > 1 and _is_fragment_head(items[0][0]):
            items.pop(0)
    return items

_ITEMS_CACHE: dict[str, list] = {}


def _passage_items(ch: Chunk) -> list[tuple[str, bool]]:
    """A chunk's display sentences with TOC tails removed (the
    cited chunk's own sentences are never dropped by the nav/TOC
    chunk gates — those gates apply to neighbors only). A running
    head repeating the book title at a page top («احکام شریعتدر
    قالب پرسش و پاسخ، جلد دوم کوفه، حائر حسینی؛») is stripped: it
    is page furniture glued to the previous page's tail fragment.
    Cached per chunk: neighboring cited chunks share neighbors, and
    re-cleaning them per citation dominated fresh-answer time
    (2026-12-17)."""
    cached = _ITEMS_CACHE.get(ch.chunk_id)
    if cached is not None:
        return list(cached)
    items = _passage_items_fresh(ch)
    if len(_ITEMS_CACHE) > 1024:
        _ITEMS_CACHE.clear()
    _ITEMS_CACHE[ch.chunk_id] = items
    return list(items)


def _passage_items_fresh(ch: Chunk) -> list[tuple[str, bool]]:
    items = _display_sentences_cached(
        _strip_toc_tail(display_clean(ch.text)))
    title = (ch.title or "").strip()
    if items and len(title) >= 10:
        def _squash(t: str) -> str:
            t = t.replace("ي", "ی").replace("ك", "ک").replace("ة", "ه") \
                .replace("إ", "ا").replace("أ", "ا").replace("ؤ", "و")
            return re.sub(r"[\s\u200c،؛:()«»-]", "", t)
        sq_title = _squash(title)
        s0, g0 = items[0]
        sq_s = _squash(s0)
        common = 0
        for a, b in zip(sq_s, sq_title):
            if a != b:
                break
            common += 1
        if sq_title and common >= 12 and common >= 0.6 * len(sq_title):
            # walk the original sentence past the title characters
            need = common
            pos = 0
            seen = 0
            while pos < len(s0) and seen < need:
                if _squash(s0[pos]):
                    seen += 1
                pos += 1
            rest = s0[pos:].lstrip(" ،؛:")
            if rest and _sentence_readable(rest) \
                    and not _is_fragment_head(rest):
                items[0] = (rest, g0)
            else:
                items = items[1:]
                if items:
                    items[0] = (items[0][0], True)
    if items and len(title) >= 10:
        # a running head can also glue mid-sentence at a page break
        # («اگر به احکام شریعتدر قالب پرسش و پاسخ، جلد دوم باشد…»):
        # cut the title phrase out wherever it sits
        def _squash_map(t: str):
            out = []
            pos = []
            for i, ch in enumerate(t):
                c = ch.replace("ي", "ی").replace("ك", "ک") \
                    .replace("ة", "ه").replace("إ", "ا") \
                    .replace("أ", "ا").replace("ؤ", "و")
                if c and not re.match(r"[\s\u200c،؛:()«»-]", c):
                    out.append(c)
                    pos.append(i)
            return "".join(out), pos
        sq_t, _ = _squash_map(title)
        cleaned_items = []
        dropped = False
        for s, g in items:
            sq_s, pos = _squash_map(s)
            at = sq_s.find(sq_t[:max(12, int(0.6 * len(sq_t)))]) \
                if len(sq_t) >= 12 else -1
            if at >= 0:
                # extend to the longest title match at this spot
                end = at
                while end < len(sq_s) and end - at < len(sq_t) \
                        and sq_s[end] == sq_t[end - at]:
                    end += 1
                s2 = (s[:pos[at]] + s[pos[end - 1] + 1:]) if end > at else s
                s2 = re.sub(r"\s+", " ", s2).strip(" ،؛")
                fixed = _best_word_order_repair(s2) or s2
                if fixed and _sentence_readable(fixed) \
                        and not _is_fragment_head(fixed):
                    cleaned_items.append((fixed, g or dropped))
                    dropped = False
                else:
                    dropped = True
                continue
            cleaned_items.append((s, g or dropped))
            dropped = False
        items = cleaned_items
    if items and len(title) >= 10:
        # a bare title sentence anywhere in the chunk («موجز عن
        # دعوة السيد أحمد الحسن») is a running head, not evidence
        def _squash2(t: str) -> str:
            t = t.replace("ي", "ی").replace("ك", "ک").replace("ة", "ه") \
                .replace("إ", "ا").replace("أ", "ا").replace("ؤ", "و")
            return re.sub(r"[\s\u200c،؛:()«»-]", "", t)
        sq_title = _squash2(title)
        kept = []
        dropped = False
        for s, g in items:
            sq_s = _squash2(s)
            if len(sq_s) >= 10 and sq_title.startswith(sq_s):
                dropped = True
                continue
            kept.append((s, g or dropped))
            dropped = False
        items = kept
    return items

def _chunk_had_content(ch: Chunk) -> bool:
    """True when the chunk carried body sentences that display
    cleaning removed entirely (so skipping it must show an elision
    marker); furniture-only chunks skip silently."""
    for s in split_sentences(display_clean(ch.text)):
        s = _strip_imprint_prefix(s)
        if s and not _is_furniture_sentence(s):
            return True
    return False



# Copula/auxiliary tails: a display text opening with one of these
# (or with a two-letter non-word followed by one) is the tail of a
# sentence whose beginning lies in the previous chunk («ته است…»,
# «باقی باشد،…», «ن نماز عشا…»).
_FRAG_COPULA = {"است", "بود", "شد", "شود", "می‌شود", "نمی‌شود", "نیست",
                "باشد", "خواهد", "دارد", "می‌شد", "می‌بود", "گردد",
                "آید", "دهد", "گیرد", "رسد", "کند", "می‌کند", "کرد"}
_FRAG_PARTICIPLE = {"کرده", "شده", "گفته", "داده", "گرفته", "خوانده",
                    "آمده", "رفته", "نوشته", "خواسته", "گذاشته",
                    "بوده", "مانده", "نشسته", "ایستاده", "خوابیده",
                    "افتاده"}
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

@lru_cache(maxsize=8192)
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
    if (s or "").lstrip()[:1] in (":", "،", "؛", ".", ":", "؟"):
        return True
    # a verbless parenthetical citation («(احکامالشریعة بین السائل
    # و المجیب جزء دوم.») is a footnote tail, not a sentence
    if (s or "").lstrip().startswith("("):
        _alpha0 = [t for t in (_frag_tok(x) for x in toks)
                   if t.replace("\u200c", "").isalpha()]
        if 2 <= len(_alpha0) <= 9 and not any(
                t in _FRAG_COPULA for t in _alpha0):
            return True
    t0 = _frag_tok(toks[0])
    if len(t0) >= 2 and len(toks) >= 2 and _token_df(t0) == 0 \
            and _token_df(_frag_tok(toks[1])) > 0:
        return True
    if t0 == "را":
        return True
    if toks[0].endswith("،") and len(t0) <= 4 and _token_df(t0) < 1000:
        return True
    if len(toks) >= 2 and _frag_tok(toks[1]) == "ی":
        return True
    if len(toks) >= 2 and _frag_tok(toks[1]) == "که" \
            and _token_df(t0) < 1000:
        return True
    # «انی که…»: the Persian adjective suffix alone is a word tail
    # (زمانی/مکانی are complete words and stay)
    if len(toks) >= 2 and _frag_tok(toks[1]) == "که" \
            and t0.endswith("انی") and len(t0) <= 4:
        return True
    if len(t0) == 2 and t0 not in _FRAG_COMMON_SHORT \
            and _token_df(t0) < 1000:
        return True
    if 2 <= len(t0) <= 5 and t0 not in _FRAG_COMMON_SHORT \
            and len(toks) >= 2:
        d0 = _token_df(t0)
        if d0 < 1000:
            best = max(_token_df(p + t0) for p in "نمبتایسکدروپچگهخشعفق")
            if best >= 2000 and best >= 20 * max(d0, 1):
                return True
    if len(t0) <= 1:
        # «و» legitimately opens Persian sentences («و آیا…»), and a
        # spelled-out word («ی م ا ن ی = …») opens with single
        # letters on purpose; overlap fragments starting with «و»
        # are caught by containment alignment instead
        if t0 == "و":
            pass
        elif len(toks) >= 3 and all(len(_frag_tok(t)) == 1
                                    for t in toks[1:3]):
            pass
        else:
            return True
    if t0 in _FRAG_COPULA:
        return True
    if len(toks) <= 2 and (t0.startswith("می") or t0.startswith("نمی")):
        return True
    # a bare item number («7 : آیا…») is the tail of «پرسش 7:»
    if re.fullmatch(r"[0-9۰-۹٠-٩]{1,3}", t0) and len(toks) > 1 \
            and toks[1].startswith((":", "：", "-", "–")):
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


def _sent_match(ak: str, bk: str) -> bool:
    """Two normalized sentence keys are the same sentence: equal, or
    one contains the other with substantial overlap (a truncated
    twin from the chunker's overlap tail). Short keys must match
    exactly — containment on short strings matches by accident."""
    if not ak or not bk:
        return False
    if ak == bk:
        return True
    if len(ak) >= 20 and len(bk) >= 20:
        short, long_ = (ak, bk) if len(ak) <= len(bk) else (bk, ak)
        if short in long_ and len(short) / len(long_) >= 0.6:
            return True
    return False

def _char_overlap_merge(a: str, b: str) -> str | None:
    """Merge a hard-split sentence across a chunk boundary: the
    next chunk begins with the previous chunk's last ~160 chars,
    so a long suffix of `a` is a prefix of `b`. Returns the joined
    sentence, or None when no substantial overlap exists."""
    max_l = min(len(a), len(b))
    for length in range(max_l, 24, -1):
        if a[-length:] == b[:length]:
            return a + b[length:]
    return None

def _join_items(head: list, tail: list) -> list:
    """Merge two consecutive chunks' display items [(sentence,
    origin_chunk_index, gap_before, cited)], removing the
    chunker's overlap. The overlap is a 160-char tail: whole
    sentences plus possibly a fragment of the sentence before
    them, and it can span more than three short sentences — the
    old fixed 3-sentence window missed those and duplicated
    sentences mid-passage. Alignment search: the largest k where
    tail's first k sentences match head's last k, optionally with
    tail[0] as a fragment of the head sentence just before the
    aligned suffix (a fragment is a suffix of its host sentence,
    down to a few chars: «ینطور.»). Hard-split sentences merge by
    character overlap. A merged/replaced sentence keeps its head
    position's origin (reading order stays monotonic) and counts
    as cited when either side was the cited chunk."""
    if not tail:
        return head
    if not head:
        return list(tail)
    hk = [_sent_key(s) for s, _, _, _ in head]
    tk = [_sent_key(s) for s, _, _, _ in tail]

    def _frag_of(frag_key: str, host_key: str) -> bool:
        if not frag_key or not host_key:
            return False
        if len(frag_key) >= 12 and frag_key in host_key:
            return True
        return len(frag_key) >= 4 and host_key.endswith(frag_key)

    def _replace(pos: int, tail_item):
        h = head[pos]
        head[pos] = (tail_item[0], h[1], h[2], h[3] or tail_item[3])

    max_k = min(12, len(head), len(tail))
    for k in range(max_k, 0, -1):
        # option A: tail[:k] repeats head[-k:]
        if all(_sent_match(hk[-k + j], tk[j]) for j in range(k)):
            for j in range(k):
                if len(tail[j][0]) > len(head[-k + j][0]):
                    _replace(-k + j, tail[j])
                else:
                    h = head[-k + j]
                    head[-k + j] = (h[0], h[1], h[2], h[3] or tail[j][3])
            return head + tail[k:]
        # option B: tail[0] is the overlap fragment of head[-k-1],
        # tail[1:k+1] repeats head[-k:]
        if len(head) > k and len(tail) > k:
            frag_ok = _frag_of(tk[0], hk[-k - 1])
            merged = None
            if not frag_ok:
                merged = _char_overlap_merge(head[-k - 1][0], tail[0][0])
                frag_ok = merged is not None
            if frag_ok and all(_sent_match(hk[-k + j], tk[1 + j])
                               for j in range(k)):
                if merged:
                    h = head[-k - 1]
                    head[-k - 1] = (merged, h[1], h[2], h[3] or tail[0][3])
                for j in range(k):
                    if len(tail[1 + j][0]) > len(head[-k + j][0]):
                        _replace(-k + j, tail[1 + j])
                    else:
                        h = head[-k + j]
                        head[-k + j] = (h[0], h[1], h[2],
                                        h[3] or tail[1 + j][3])
                return head + tail[1 + k:]
    # hard-split sentence at the boundary (no whole-sentence overlap)
    merged = _char_overlap_merge(head[-1][0], tail[0][0])
    if merged:
        h = head[-1]
        head[-1] = (merged, h[1], h[2], h[3] or tail[0][3])
        return head + tail[1:]
    # a lone overlap fragment contained in the head's last sentence
    if _frag_of(tk[0], hk[-1]):
        return head + tail[1:]
    if hk[-1] and len(hk[-1]) >= 12 and hk[-1] in tk[0]:
        _replace(-1, tail[0])
        return head + tail[1:]
    return head + tail

def _merged_sentences(ch: Chunk) -> dict:
    """Cited chunk + reading-order neighbors as one item list.

    Assembly is sequential in chunk order (never a reordered
    merge): neighbors join one by one with overlap alignment, so
    passage sentences follow source reading order by construction.
    Nav/TOC neighbors and missing chunks are skipped with an
    elision gap, never silently concatenated. Expansion alternates
    next/previous until the cap; trimming then removes only head
    or tail sentences farthest from the cited chunk — cited
    sentences and middle content are never trimmed. Cached per
    chunk: the library is immutable within a process."""
    cached = _PASSAGE_CACHE.get(ch.chunk_id)
    if cached is not None:
        return cached
    from .store import get_chunks_range
    idx = ch.chunk_index
    n = _PASSAGE_NEIGHBORS
    try:
        # one extra chunk on each side: head/tail cleanup checks
        # whether the passage edge sentence continues outside
        window = get_chunks_range(ch.source_id, idx - n - 1, idx + n + 1)
    except Exception:
        window = [ch]
    by_idx = {c.chunk_index: c for c in window}
    by_idx.setdefault(idx, ch)

    def _usable(c: Chunk) -> bool:
        return c.chunk_id == ch.chunk_id or not (
            _is_nav_chunk(c.text) or _is_title_toc_chunk(c))

    items_by_idx: dict[int, list] = {}

    # Neighbor cleaning is independent per chunk and dominated by
    # FTS phrase scans (which release the GIL): clean the window
    # concurrently instead of one chunk at a time (2026-12-17).
    # Prefetch only the range the 5200-char cap can reach
    # (estimated from raw chunk lengths, +1 chunk of slack):
    # cleaning the whole ±7 window would waste most of the work.
    _est = {idx}
    _tot = len(by_idx[idx].text or "")
    _step = 1
    while _tot < _PASSAGE_CAP and _step <= n:
        for ci in (idx + _step, idx - _step):
            c = by_idx.get(ci)
            if c is not None and _usable(c):
                _est.add(ci)
                _tot += len(c.text or "")
        _step += 1
    _lo = min(_est) - 1
    _hi = max(_est) + 1
    _todo = [c for ci, c in by_idx.items()
             if c is not None and _usable(c) and _lo <= ci <= _hi]
    if len(_todo) > 1:
        from concurrent.futures import ThreadPoolExecutor as _TPE
        # 2 workers: the display gate already runs 4 assemblies
        # concurrently, and 16 cleaning threads on 2 vCPU thrash
        with _TPE(max_workers=2) as _ex:
            for c, its in zip(_todo, _ex.map(_passage_items, _todo)):
                items_by_idx[c.chunk_index] = its

    def _items_of(ci: int) -> list:
        if ci not in items_by_idx:
            c = by_idx.get(ci)
            items_by_idx[ci] = _passage_items(c) if c is not None else []
        return items_by_idx[ci]

    def _chunk_len(ci: int) -> int:
        return sum(len(s) + 1 for s, _ in _items_of(ci))

    included = {idx}
    total = _chunk_len(idx)
    step = 1
    while total < _PASSAGE_CAP and step <= n:
        grew = False
        for ci in (idx + step, idx - step):
            c = by_idx.get(ci)
            if c is not None and _usable(c) and _items_of(ci):
                included.add(ci)
                total += _chunk_len(ci)
                grew = True
                if total >= _PASSAGE_CAP:
                    break
        if not grew and step > 1:
            break
        step += 1
    lo_i, hi_i = min(included), max(included)

    items: list = []
    gap_pending = False
    pages = []
    for ci in range(lo_i, hi_i + 1):
        c = by_idx.get(ci)
        if c is None or not _usable(c):
            gap_pending = True
            continue
        cs = _items_of(ci)
        if not cs:
            if _chunk_had_content(c):
                gap_pending = True
            continue
        if c.page:
            pages.append(c.page)
        chunk_items = [(s, ci, g or (gap_pending and k == 0), ci == idx)
                       for k, (s, g) in enumerate(cs)]
        items = _join_items(items, chunk_items)
        gap_pending = False
    # Post-join cleanup: overlap duplicates can survive alignment
    # when a chunk repeats sentences non-consecutively (web pages
    # that duplicate an answer block), and an overlap fragment can
    # sit a few sentences after its host. Within a short window,
    # drop a sentence that duplicates an earlier one from a
    # neighbouring chunk, and merge/drop a strong-fragment
    # sentence contained in an earlier sentence. Genuine repeats
    # far apart in the book (footnote refs, salawat) stay.
    merged_items = []
    _i = 0
    while _i < len(items):
        it = items[_i]
        _merges = 0
        while _i + 1 < len(items) and _merges < 2 and not \
                _TERMINAL_PUNCT_RE.search(it[0].rstrip()):
            nxt = items[_i + 1]
            merged_s = it[0].rstrip() + " " + nxt[0].lstrip()
            if not _sentence_readable(merged_s):
                break
            it = (merged_s, it[1], it[2], it[3] or nxt[3])
            _i += 1
            _merges += 1
        merged_items.append(it)
        _i += 1
    items = merged_items
    cleaned = []
    for it in items:
        s, o, g, c = it
        k = _sent_key(s)
        drop = False
        for _pi in range(max(0, len(cleaned) - 10), len(cleaned)):
            prev = cleaned[_pi]
            pk = _sent_key(prev[0])
            if len(k) >= 25 and k == pk and abs(o - prev[1]) <= 2:
                if c and not prev[3]:
                    cleaned[_pi] = (prev[0], prev[1], prev[2], True)
                drop = True
                break
            if _is_strong_fragment_head(s) and len(k) >= 10 and k in pk:
                drop = True
                break
        if drop:
            continue
        if cleaned and _is_strong_fragment_head(s):
            merged = _char_overlap_merge(cleaned[-1][0], s)
            if merged:
                p = cleaned[-1]
                cleaned[-1] = (merged, p[1], p[2], p[3] or c)
                continue
        if cleaned and _is_fragment_head(s):
            if s.lstrip().startswith("("):
                continue
            fixed = _best_word_order_repair(s)
            if fixed and not _is_fragment_head(fixed):
                cleaned.append((fixed, o, g, c))
            # else: an unrepairable interior fragment is dropped
            continue
        _k = _sent_key(s)
        _contained = False
        if len(_k) >= 8:
            for _pi in range(max(0, len(cleaned) - 10), len(cleaned)):
                _pk = _sent_key(cleaned[_pi][0])
                if _k != _pk and _k in _pk:
                    if c and not cleaned[_pi][3]:
                        _p = cleaned[_pi]
                        cleaned[_pi] = (_p[0], _p[1], _p[2], True)
                    _contained = True
                    break
        if _contained:
            continue
        # a lone word («ار», «مترجم.») is extraction debris, not a
        # passage sentence
        if len([t for t in s.split()
                if t.replace("\u200c", "").strip("،.:؛؟!«»()").isalpha()]) <= 1:
            continue
        cleaned.append(it)
    items = cleaned

    def _cited_span() -> tuple[int, int]:
        pos = [i for i, (_, _, _, c) in enumerate(items) if c]
        return (pos[0], pos[-1] + 1) if pos else (0, 0)

    # head cleanup: the first sentence may be the tail of a sentence
    # whose beginning sits in the chunk before the window
    prev = by_idx.get(lo_i - 1)
    prev_items = _items_of(lo_i - 1) if prev is not None and _usable(prev) else []
    while len(items) > 1:
        first = items[0][0]
        fk = _sent_key(first)
        if prev_items:
            pk = _sent_key(prev_items[-1][0])
            if fk and len(fk) >= 12 and fk in pk:
                items.pop(0)
                continue
            merged = _char_overlap_merge(prev_items[-1][0], first)
            if merged:
                items[0] = (merged, items[0][1], items[0][2], items[0][3])
                break
        if _is_fragment_head(first):
            if items[0][3] and not any(c for _, _, _, c in items[1:]):
                # the only cited sentence: repair it in place
                # rather than popping the evidence away
                fixed = _best_word_order_repair(first)
                if fixed and not _is_fragment_head(fixed):
                    items[0] = (fixed, items[0][1], items[0][2], True)
                break
            items.pop(0)
            continue
        break
    # tail cleanup: the last sentence may continue into the chunk
    # after the window (hard-split); complete it or drop the partial
    nxt = by_idx.get(hi_i + 1)
    nxt_items = _items_of(hi_i + 1) if nxt is not None and _usable(nxt) else []
    while len(items) > 1 and not _TERMINAL_PUNCT_RE.search(items[-1][0].rstrip()):
        if nxt is None:
            break  # the source itself ends here; keep its last words
        if nxt_items:
            merged = _char_overlap_merge(items[-1][0], nxt_items[0][0])
            if merged and _TERMINAL_PUNCT_RE.search(merged.rstrip()):
                items[-1] = (merged, items[-1][1], items[-1][2], items[-1][3])
                break
        if items[-1][3]:
            # the cited sentence is never dropped for a missing
            # period: extraction lost it, the clause is complete
            items[-1] = (items[-1][0].rstrip() + ".",
                         items[-1][1], items[-1][2], True)
            break
        items.pop()
    # trim to the cap: head or tail sentences farthest from the
    # cited chunk first; cited sentences are never dropped and
    # middle content is never removed
    def _total() -> int:
        return sum(len(s) + 1 for s, _, _, _ in items)
    while items and _total() > _PASSAGE_CAP:
        a, b = _cited_span()
        head_room, tail_room = a, len(items) - b
        if tail_room >= head_room and tail_room > 0:
            items.pop()
        elif head_room > 0:
            items.pop(0)
        else:
            break
    # assembly (overlap joins, hard-split merges) can glue a clean
    # clause to a scrambled piece; validate every re-split piece
    # of every assembled sentence before display
    _validated_items = []
    _gap_next = False
    for _s, _o, _g, _c in items:
        _cleaned, _lead_gap = _clean_display_pieces(_s)
        if _cleaned is None:
            _gap_next = True
            continue
        _validated_items.append(
            (_cleaned, _o, _g or _lead_gap or _gap_next, _c))
        _gap_next = False
    items = _validated_items
    # repairs above can turn a scrambled overlap copy into a twin
    # of its clean neighbour («واجب می‌شود که تا طلوع فجر…» twice,
    # origins 16/17): dedup once more on the final texts
    _deduped = []
    for _s, _o, _g, _c in items:
        _k = _sent_key(_s)
        _drop = False
        if len(_k) >= 25:
            for _pi in range(max(0, len(_deduped) - 10), len(_deduped)):
                _p = _deduped[_pi]
                if _sent_key(_p[0]) == _k and abs(_o - _p[1]) <= 2:
                    if _c and not _p[3]:
                        _deduped[_pi] = (_p[0], _p[1], _p[2], True)
                    _drop = True
                    break
        if not _drop:
            _deduped.append((_s, _o, _g, _c))
    items = _deduped
    while len(items) > 1 and _is_fragment_head(items[0][0]):
        items.pop(0)
    # a passage must never open on a fragment («7ا حجة الموعود
    # اليماي (.»): repair the head sentence, or drop it — a chunk
    # left with nothing is excluded by the display gate
    while items and _is_fragment_head(items[0][0]):
        _h = items[0][0]
        _fixed = _repair_broken_tokens(_h) or _best_word_order_repair(_h) \
            or _repair_segments(_h)
        if _fixed and _sentence_readable(_fixed) \
                and not _is_fragment_head(_fixed):
            items[0] = (_fixed, items[0][1], items[0][2], items[0][3])
            break
        items.pop(0)
    while items and nxt is not None \
            and not _TERMINAL_PUNCT_RE.search(items[-1][0].rstrip()):
        if items[-1][3]:
            # cited tail: extraction lost the period, the clause
            # is complete — close it, never drop the evidence
            items[-1] = (items[-1][0].rstrip() + ".",
                         items[-1][1], items[-1][2], True)
            break
        if len(items) <= 1:
            break
        items.pop()

    out = {
        "sentences": [s for s, _, _, _ in items],
        "origins": [o for _, o, _, _ in items],
        "gaps": [g for _, _, g, _ in items],
        "cited_flags": [c for _, _, _, c in items],
        "cited": _cited_span(),
        "pages": (min(pages), max(pages)) if pages else None,
        "lo_idx": lo_i,
        "hi_idx": hi_i,
    }
    if len(_PASSAGE_CACHE) > 512:
        _PASSAGE_CACHE.clear()
    _PASSAGE_CACHE[ch.chunk_id] = out
    return out


def merged_passage(ch: Chunk, quote: str = "") -> dict:
    """The fuller source passage for display: merged text (with «…»
    where content was elided), page range, and the evidence
    sentence's span (for highlighting) when found."""
    m = _merged_sentences(ch)
    sents = m["sentences"]
    if not sents:
        # never fall back to raw chunk text: a chunk with no
        # readable sentence shows nothing rather than scrambled text
        fallback = _passage_items(ch)
        sents = [s for s, _ in fallback]
        gaps = [g for _, g in fallback]
        while sents and _is_fragment_head(sents[0]):
            sents.pop(0)
            gaps.pop(0)
    else:
        gaps = m["gaps"]
    parts = []
    offsets = []
    pos = 0
    for i, s in enumerate(sents):
        if gaps[i] and parts:
            parts.append("…")
            pos += 2
        offsets.append((pos, pos + len(s)))
        parts.append(s)
        pos += len(s) + 1
    text = " ".join(parts)
    mark = None
    mark_text = ""
    if quote:
        q_sents = [_sent_key(s) for s in split_sentences(quote)]
        q_sents = [k for k in q_sents if k]
        keys = [_sent_key(s) for s in sents]
        start = None
        if q_sents:
            for i in range(len(keys)):
                # the quote's first sentence may be the opening of
                # a composite passage sentence («که هنگامی است. که
                # مخیر است…» merged from two chunk sentences)
                if _sent_match(keys[i], q_sents[0]) or (
                        len(q_sents[0]) >= 10 and q_sents[0] in keys[i]):
                    start = i
                    break
        if start is not None:
            end = start
            qi = 1
            while end + 1 < len(keys) and qi < len(q_sents) \
                    and _sent_match(keys[end + 1], q_sents[qi]):
                end += 1
                qi += 1
            mark = (offsets[start][0], offsets[end][1])
            mark_text = text[mark[0]:mark[1]]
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
    mid-sentence, never opened with a sentence fragment, and built
    from the same cleaned/repaired sentences as passages (the raw
    chunk text once opened related excerpts mid-word and carried
    scrambled sentences verbatim)."""
    sents = [s for s, _ in _display_sentences(text, drop_leading_fragment=True)]
    out = []
    total = 0
    for s in sents:
        if out and total + len(s) + 1 > cap:
            break
        out.append(s)
        total += len(s) + 1
    if out:
        text_out = " ".join(out)
        if not _TERMINAL_PUNCT_RE.search(text_out.rstrip()):
            text_out += "."
        return text_out
    return (text or "")[:cap]


def _related_excerpt(ch: Chunk, cap: int = 300) -> str:
    """«موضوع‌های نزدیک» excerpt: the related chunk's own cleaned
    sentences from its merged passage (overlap fragment removed,
    scrambled sentences repaired or dropped), so the excerpt starts
    at a true sentence boundary in reading order."""
    m = _merged_sentences(ch)
    sents = [s for s, c in zip(m["sentences"], m["cited_flags"]) if c]
    if not sents:
        sents = list(m["sentences"])
    while len(sents) > 1 and _is_fragment_head(sents[0]):
        sents.pop(0)
    out = []
    total = 0
    for s in sents:
        if out and total + len(s) + 1 > cap:
            break
        out.append(s)
        total += len(s) + 1
    if out:
        text_out = " ".join(out)
        if not _TERMINAL_PUNCT_RE.search(text_out.rstrip()):
            text_out += "."
        return text_out
    return _sentence_excerpt(display_clean(ch.text), cap)


_DISPLAYABLE_CACHE: dict[str, bool] = {}


def _displayable(ch: Chunk) -> bool:
    """A chunk may be shown (source or related topic) only when its
    merged passage still carries at least one readable sentence of
    its own after cleaning — a chunk whose text is entirely
    scrambled beyond repair must not reach the reader. Memoized
    per chunk: cache-replay validation asked this of every hit on
    every repeat question (2026-12-17)."""
    ok = _DISPLAYABLE_CACHE.get(ch.chunk_id)
    if ok is None:
        m = _merged_sentences(ch)
        ok = bool(m["sentences"]) and any(m["cited_flags"]) \
            and not _is_fragment_head(m["sentences"][0])
        if len(_DISPLAYABLE_CACHE) > 2048:
            _DISPLAYABLE_CACHE.clear()
        _DISPLAYABLE_CACHE[ch.chunk_id] = ok
    return ok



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
    # whatever path produced the related list; a chunk with no
    # readable sentence of its own does not render either
    related = [(ch, sc) for ch, sc in related
               if not _is_nav_chunk(ch.text) and not _is_title_toc_chunk(ch)
               and _displayable(ch)]
    if related:
        parts.append("🔗 موضوع‌های نزدیک به سؤال شما")
        for ch, _ in related:
            label = _cite_label(0, ch).splitlines()[0].strip()
            if _chunk_lang(ch) == "ar":
                tr = rel_translations.get(ch.chunk_id)
                excerpt = _sentence_excerpt(tr) if tr else _related_excerpt(ch)
            else:
                excerpt = _related_excerpt(ch)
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
# v9: systemic text-quality sweep (2026-12-17): every displayed
# sentence passes one readability gate — char-reversed runs are
# repaired by reversal when that clearly restores them, other
# scrambled/footer/furniture sentences are dropped with a «…»
# elision marker; passage assembly is sequential with alignment
# overlap dedup (no duplicated sentences, no silent jumps over
# skipped chunks, head/tail-only trimming, origins tracked so
# cited sentences are never trimmed); evidence quotes and
# extractive answers draw on the cleaned cited sentences; chunks
# with no readable sentence are gated out before generation;
# source footnote brackets no longer read as citations.
_ANSWER_LOGIC_VERSION = 11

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
        # sources or «موضوع‌های نزدیک» after a detector improvement;
        # dropping a nav/TOC hit would renumber the cached answer's
        # citations, so recompute instead (related topics may drop)
        if any(_is_nav_chunk(ch.text) or _is_title_toc_chunk(ch)
               for ch, _ in hits):
            return None
        related = [(ch, sc) for ch, sc in related
                   if not _is_nav_chunk(ch.text) and not _is_title_toc_chunk(ch)]
        # No display-gate revalidation here: the cache key carries
        # the answer-logic version, and every display/detector
        # change bumps it, so a same-version payload's hits are
        # displayable by construction. Re-running the merged-
        # passage gate on every replay made cache hits take
        # 24-37s (2026-12-17); the cheap nav/TOC check above stays
        # as defence against a detector change without a bump.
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
    # Display gate: a chunk whose own text is entirely scrambled
    # beyond repair (no readable sentence survives cleaning) must
    # not be shown as a source or nearby topic — the 2026-12-17
    # sweep found such chunks rendering as scrambled passages.
    # Gating before generation keeps citation numbers aligned with
    # the source cards actually shown.
    _td = _time.perf_counter()
    _gate = [(ch, sc) for ch, sc in hits + related]
    if len(_gate) > 1:
        from concurrent.futures import ThreadPoolExecutor as _TPE2
        with _TPE2(max_workers=4) as _ex:
            _ok = list(_ex.map(lambda p: _displayable(p[0]), _gate))
    else:
        _ok = [_displayable(ch) for ch, _ in _gate]
    _nh = len(hits)
    hits = [p for p, ok in zip(_gate[:_nh], _ok[:_nh]) if ok]
    related = [p for p, ok in zip(_gate[_nh:], _ok[_nh:]) if ok]
    _mark("display", _td)
    # Owner's source priority orders the final set (and its citation
    # numbers): Persian first, books before articles, Ahmed's books first.
    hits = _order_by_priority(hits)
    related = _order_by_priority(related)
    _malloc_trim()
    print(f"answer mode={mode} hits={len(hits)} related={len(related)}", flush=True)
    _ta = _time.perf_counter()
    llm = _llm_answer(query, hits, mode=mode, understanding=understanding,
                      anchors=anchors) if hits else None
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
                _quote = re.sub(r"\[([0-9۰-۹٠-٩]+)\]",
                                lambda m: f"({_fa_num(_to_int(m.group(1)))})",
                                _quote)
                return _done({"answer": f"بر اساس منابع:\n«{_quote}» [{_fa_num(1)}]",
                              "hits": [(ch, sc)], "related": related,
                              "found": True})
    if not used:
        return _done({"answer": text, "hits": [], "related": related, "found": False})
    return _done({"answer": text, "hits": used, "related": related, "found": True})
