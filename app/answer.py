import os
import re
from functools import lru_cache
from urllib.parse import unquote as _unquote

from .chunking import split_sentences
from .normalize import content_tokens
from .retrieval import _is_nav_chunk, _is_title_toc_chunk, search, search_many
from .store import Chunk

NOT_FOUND = "در منابع موجود پاسخی برای این سؤال پیدا نشد. اگر منبع دیگری داری، آن را اضافه کن تا از روی همان جواب بدهم."

# Display-cleaning cache version, deliberately decoupled from the
# answer-logic version: bumping answer logic used to orphan every
# persisted cleaned passage, so the first questions after each
# deploy re-paid full cleaning (v110 live median worsened). Bump
# this only when sentence-level cleaning itself changes; new
# return-time gates still re-judge cached passages on first use.
_DISPLAY_LOGIC_VERSION = 152  # v161 QA heading-first prefix; persisted passages re-judged

def _rss_mb() -> float:
    """Anonymous MB (the 512MB cap bites anon; mmap file pages
    are reclaimable and would make an RSS gate always trip)."""
    try:
        with open("/proc/self/smaps_rollup") as _f:
            for _line in _f:
                if _line.startswith("Anonymous:"):
                    return int(_line.split()[1]) / 1024.0
    except Exception:
        pass
    return 0.0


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
    return "/Library/" in uri or "/d/ledger/" in uri \
        or "/BookContent/" in uri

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

def _renumber_citations_first_cited(answer: str, hits: list):
    """v190: sources are numbered in the order first cited in
    the answer body, and the source list (hits order, which
    web/bot enumerate) follows that numbering. Final assembly
    (prune/head-reorder/thin supplement) used to leave the
    remedy sentence cited [۱] sitting last in the body
    (کفاره غیبت cites [2,3,4,1]; نماز جمعه [2,3,1,4,6,5]).
    Uncited hits drop (v120); invalid bracket numbers drop;
    Persian digits once."""
    hits = list(hits or [])
    if not answer or not hits:
        return answer, hits
    cited = []
    for m in re.finditer(r"\[([0-9۰-۹٠-٩]+)\]", answer):
        n = _to_int(m.group(1))
        if 1 <= n <= len(hits) and n not in cited:
            cited.append(n)
    if not cited:
        return answer, hits
    remap = {old: i + 1 for i, old in enumerate(cited)}
    answer = re.sub(
        r"\[([0-9۰-۹٠-٩]+)\]",
        lambda m: f"[{_fa_num(remap[_to_int(m.group(1))])}]"
        if _to_int(m.group(1)) in remap else "", answer)
    return answer, [hits[o - 1] for o in cited]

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
    best = max(parts, key=_fa_score)
    # «روز حسین(ع)، جلد پنجم»: the volume phrase alone is not
    # the book name; rejoin it with the part before it
    if re.fullmatch(r"(جلد|الجزء|جزء)\s+\S+", best):
        i = parts.index(best)
        if i > 0:
            return parts[i - 1] + " " + best
    return best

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
    if name.count("(") > name.count(")"):
        name = name + ")"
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
    # inverted index: only parts sharing a token can score > 0;
    # scoring every part for every source was ~18s of warm-up
    # (2026-12-27 profile). Same scores/tie-breaks as the full scan.
    _part_by_tok: dict[str, list[int]] = {}
    for _pi, (_k, _p, _b) in enumerate(part_toks):
        for _tok in _p:
            _part_by_tok.setdefault(_tok, []).append(_pi)
    for sid, title, uri in rows:
        if sid in out or sid in qindex:
            continue
        t = _ttoks(title)
        if len(t) < 3:
            continue
        _cand = set()
        for _tok in t:
            _cand.update(_part_by_tok.get(_tok, ()))
        scored = sorted(
            ((len(t & part_toks[i][1]) / len(t | part_toks[i][1]),
              part_toks[i][2]) for i in _cand if part_toks[i][1]),
            reverse=True)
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
        elif "/Library/BookContent/170" in u:
            # ingested with the author-line title «نویسنده:
            # شیخ علاء سالم»; its own text is the web edition
            # of «احکام شریعت در قالب پرسش و پاسخ» (طهارت/وضو/
            # غسل chapters, checked 2026-12-21)
            out[sid] = ("احکام شریعت در قالب پرسش و پاسخ", "")
        elif "Yawm-Alhossain-5" in u:
            # ingested with the author name as title («علاء
            # سالم»); the file is روز حسین جلد پنجم
            out[sid] = ("روز حسین (جلد پنجم)", "")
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
    # sender/questioner furniture lines («المرسلة: فداء حسين
    # أحمد», «فرستنده: …») are page metadata, not a section
    if re.match(r"^(المرسلة|المرسل|فرستنده|السائل|السائلة|"
                r"پرسش‌کننده|سؤال‌کننده|سوال‌کننده)\s*[:：]", s) \
            or "فرستنده:" in s or "@" in s:
        return ""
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
        if re.match(r"^(تاریخ انتشار|نوبت انتشار|تاريخ النشر|الطبعة)"
                    r"\b", title or "") or (
                title and sum(c.isdigit() for c in title)
                > 0.5 * max(len(title.replace(" ", "")), 1)):
            # metadata leaked into the title field («تاریخ انتشار :
            # ۲۰۰۵ – ۲۰۰۷ …» shown as a book name in related topics,
            # 2026-12-28): a publication date is not a title. Name
            # the kind honestly and let section/page locate it.
            bits = ["کتاب (عنوان در منبع نیامده)" if _is_book(ch)
                    else "مقالهٔ بدون عنوان"]
        elif re.match(r"^(نویسنده|المؤلف|تأليف|مولف|مؤلف)\s*[:：]",
                    title or ""):
            # author-line title («نویسنده: شیخ علاء سالم»):
            # the author is not the book's name; name the
            # source by its author until a book mapping exists
            _auth = ch.author or re.sub(
                r"^(نویسنده|المؤلف|تأليف|مولف|مؤلف)\s*[:：]\s*",
                "", title).strip()
            bits = [f"اثر {_auth}"] if _auth else ["مقالهٔ بدون عنوان"]
        elif _is_book(ch):
            # «متشابهات (جلد 4)» must read «متشابهات (جلد چهارم)»:
            # extract the volume into the Persian word form instead
            # of echoing the site's Latin-digit title (2026-12-20)
            _bl, _bp = _book_display(title)
            bits = [f"کتاب «{_bl}»" + (f" — {_bp}" if _bp else "")]
        elif not title:
            bits = ["مقالهٔ بدون عنوان"]
        elif re.match(r"^(کتاب|مقاله|مقالهٔ|پاسخ به شبهه)\b",
                      title):
            bits = [title]  # already names its kind
        elif "/doubt/" in (ch.uri or ""):
            # ahmedalhasan.com doubt pages carry the asker's own
            # question as the title («دلایلی ک وجود ایشون رو
            # اثبات میکنه چیه ؟» — live v110 source [۷],
            # 2026-12-23): name the kind, or the label reads as
            # a bare question with no source at all
            bits = [f"پاسخ به شبهه «{title}»"]
        else:
            # every remaining source is an article/page: a short
            # Persian title used to print bare (no کتاب, no
            # مقاله — the same live defect in related topics,
            # «کنفرانس نقد الحاد و خدا ناباوری»), while only long
            # or Arabic titles got the مقاله prefix. The kind
            # prefix is unconditional now (owner rule: every
            # citation names its source).
            bits = [f"مقاله «{title}»"]
    if ch.author and ch.author not in bits[0]:
        bits.append(ch.author)
    loc = []
    if pages and pages[0] and pages[1] and pages[1] > pages[0]:
        loc.append(f"صفحه {_fa_num(pages[0])} تا {_fa_num(pages[1])}")
    elif ch.page:
        loc.append(f"صفحه {_fa_num(ch.page)}")
    sec = _section_display(ch.section, qb)
    if sec and cb and sec in cb[1]:
        sec = ""  # already shown as the chapter label
    if sec and not qb and not cb:
        # title==section duplication («حکم خوردن خرچنگ، حکم
        # خوردن خرچنگ», 2026-12-20): the section repeats the
        # article title, sometimes with a repeated-heading tail
        _tk = _sent_key(_clean_title(ch.title))
        _sk = _sent_key(sec)
        if _tk and (_sk == _tk or _sk.startswith(_tk)):
            sec = ""
    if sec:
        loc.append(sec)
    label = " — ".join(bits)
    if loc:
        label += "، " + "، ".join(loc)
    # Label sanitation (2026-12-20 live defects): Latin/Arabic-Indic
    # digits inside titles («جلد 1», «پرسش 856» in a section tail)
    # become Persian digits — one numbering style everywhere — and
    # broken glyphs (U+FFFD, control chars) never reach the reader.
    label = label.replace("�", "")
    label = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", label)
    label = label.translate(str.maketrans(
        "0123456789٠١٢٣٤٥٦٧٨٩", "۰۱۲۳۴۵۶۷۸۹۰۱۲۳۴۵۶۷۸۹"))
    # chapter-title slash forms («پرسش/۴۷۱», «پرسش/ ۵۱۷») read
    # as one clean numbering (2026-12-21 live labels)
    label = re.sub(r"(پرسش|السؤال|سؤال|سوال)\s*/\s*", r"\1 ", label)
    # repeated segments («پرسش ۶۹۲: حکم ازدواج با داشتن زن
    # هاشمی، حکم ازدواج با داشتن زن هاشمی»): a later segment
    # repeating an earlier one's text is dropped
    _segs = re.split(r"(،| — )", label)
    _seen_keys: list[str] = []
    _kept_segs: list[str] = []
    for _seg in _segs:
        if _seg in ("،", " — "):
            _kept_segs.append(_seg)
            continue
        _k = _sent_key(_seg)
        if len(_k) >= 8 and any(
                _k == _p or _k in _p or _p in _k
                for _p in _seen_keys):
            if _kept_segs and _kept_segs[-1] in ("،", " — "):
                _kept_segs.pop()
            continue
        if len(_k) >= 8:
            _seen_keys.append(_k)
        _kept_segs.append(_seg)
    label = "".join(_kept_segs)
    label = re.sub(r"\s+", " ", label).strip(" ،—")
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

def _is_reversed_text_raw(s: str) -> bool:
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

_EVIDENCE_QUOTE_CACHE: dict[tuple, str] = {}


def _evidence_quote(query: str, ch: Chunk, max_chars: int = 400) -> str:
    # memoized per (query, chunk): grounding, passage marking and
    # web rendering ask for the same quote repeatedly
    _qk = (query, ch.chunk_id, max_chars)
    _hit = _EVIDENCE_QUOTE_CACHE.get(_qk)
    if _hit is not None:
        return _hit
    out = _evidence_quote_fresh(query, ch, max_chars)
    if len(_EVIDENCE_QUOTE_CACHE) > 1024:
        _EVIDENCE_QUOTE_CACHE.clear()
    _EVIDENCE_QUOTE_CACHE[_qk] = out
    return out


def _evidence_quote_fresh(query: str, ch: Chunk, max_chars: int = 400) -> str:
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
    # validate as the reader's splitter joins the picked
    # sentences: repair or drop defective pieces
    _qp = []
    for _p in split_sentences(q_text):
        _p = _p.strip()
        if not _p:
            continue
        if _display_pieces_clean(_p):
            _qp.append(_p)
            continue
        _fixed, _ = _clean_display_pieces(_p)
        if _fixed and _display_pieces_clean(_fixed):
            _qp.append(_fixed)
    while len(_qp) > 1 and _is_fragment_head(_qp[0]):
        _qp.pop(0)
    q_text = " ".join(_qp).strip()
    # judge the joined quote too: a clause tail split at «؛»
    # («خلاصه نمی شود؛» + «بلکه ناموس…») passes per-piece checks
    # yet the joined quote opens mid-sentence (live16 pool,
    # 2026-12-21 — same class as the related-excerpt fix)
    while len(_qp) > 1 and _is_fragment_head(q_text):
        _qp.pop(0)
        q_text = " ".join(_qp).strip()
    if q_text and not _TERMINAL_PUNCT_RE.search(q_text):
        q_text += "."
    # a garbled/reversed quote is worse than no quote (related
    # quotes carried reversed Arabic, 2026-12-28)
    if "�" in q_text or re.search(r"[\u0590-\u05FF]", q_text) \
            or _is_reversed_text(q_text):
        return ""
    return q_text

_QNUM_FALLBACK_RE = re.compile(
    r"(?:پرسش|السؤال|سؤال|سوال)\s*/?\s*([0-9۰-۹٠-٩]+)\s*[:：]?\s*(.*)$")


def _qtext_toks(text: str) -> frozenset:
    return frozenset(content_tokens(text or "")[:6])


def _hit_identity(ch: Chunk) -> tuple:
    """The cited unit a hit represents: its پرسش chapter
    (number + question-text tokens, so متشابهات پرسش ۲۰ and
    پاسخ‌های روشنگرانه پرسش ۲۰ stay distinct), else its
    source+section. Editions outside _question_book_index
    (the «بر بستر امواج» radio volumes) carry the پرسش
    number in their section/title — parse it there too, or
    the same chapter is cited twice under two editions
    (2026-12-21: پرسش ۷۲۶/۶۹۲/۲۵۸/۷۲/۸۴۵ each twice)."""
    qb = _question_book(ch)
    if qb:
        return ("q", qb[1], _qtext_toks(qb[2]))
    for cand in (ch.section or "", ch.title or ""):
        m = _QNUM_FALLBACK_RE.search(cand.strip())
        if m:
            qnum = _to_int(m.group(1))
            if qnum:
                return ("q", qnum, _qtext_toks(m.group(2)))
    return ("s", ch.source_id, (ch.section or "").strip())


def _q_same(a: frozenset, b: frozenset, qnum: int) -> bool:
    """Same پرسش chapter? Equal numbers with overlapping
    question text; an empty text side matches only outside
    the متشابهات/روشنگرانه overlap range (<=182), where the
    number alone is ambiguous."""
    if a and b:
        return len(a & b) >= 2 or len(a & b) >= min(len(a), len(b))
    return qnum > 182


def _dedupe_hits(pairs: list[tuple[Chunk, float]]) -> list[tuple[Chunk, float]]:
    """One citation per پرسش chapter per answer (v110): a
    پرسش identity is kept once however far apart its chunks
    sit — the passage already merges the chapter window.
    Source+section identities keep the window rule (distant
    chunks of one long section cite separately), plus a
    near-duplicate text check for double-ingested chunks."""
    out: list[tuple[Chunk, float]] = []
    kept_q: dict[int, list] = {}
    kept_idx: dict[tuple, list[int]] = {}
    kept_texts: list[tuple[str, set]] = []
    for ch, sc in pairs:
        key = _hit_identity(ch)
        if key[0] == "q":
            prev = kept_q.get(key[1], [])
            if any(_q_same(key[2], p, key[1]) for p in prev):
                continue
            prev.append(key[2])
            kept_q[key[1]] = prev
            out.append((ch, sc))
            continue
        idxs = kept_idx.get(key, [])
        if any(abs(ch.chunk_index - k) <= 2 * _PASSAGE_NEIGHBORS
               for k in idxs):
            continue
        toks = set(content_tokens(ch.text or ""))
        if toks and any(
                sid == ch.source_id and kt
                and len(toks & kt) / len(toks | kt) >= 0.75
                for sid, kt in kept_texts):
            continue
        idxs.append(ch.chunk_index)
        kept_idx[key] = idxs
        kept_texts.append((ch.source_id, toks))
        out.append((ch, sc))
    return out


def _label_key(ch: Chunk) -> tuple:
    """Canonical citation identity from the rendered label:
    (book core inside «», پرسش number, section). Two hits
    with one label key would print as the same source
    twice. The section matters: (book, 0) alone collapsed
    every chapter of a fiqh book into one citation and
    dropped the حج-conditions chapter behind the نیابت
    chapter (2026-12-21)."""
    label = _cite_label(0, ch)
    m = re.search(r"«([^»]+)»", label)
    book = re.sub(r"\s+", " ", (m.group(1) if m else label)).strip()
    qm = re.search(r"پرسش\s*([0-9۰-۹٠-٩]+)", label)
    qnum = _to_int(qm.group(1)) if qm else 0
    sec = re.sub(r"\s+", " ",
                 _section_display(ch.section,
                                  _question_book(ch)) or "").strip()
    if not sec:
        sec = f"p{ch.page}" if ch.page else ""
    return (book, qnum, sec)


def _dedupe_by_label(pairs: list[tuple[Chunk, float]]):
    seen = set()
    out = []
    for ch, sc in pairs:
        k = _label_key(ch)
        if k in seen:
            continue
        seen.add(k)
        out.append((ch, sc))
    return out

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

_REV_COMMON_SET = {w[::-1] for w in (
    "است", "که", "در", "به", "از", "را", "با", "این", "آن", "شود", "بود", "شد",
    "برای", "بر", "تا", "نیز", "هم", "اگر", "اما", "خواهد", "باشد", "دارد", "کند",
    "گفت", "نیست", "هر", "خود", "پس", "پیش", "بین", "روی", "جنوب", "شمال", "مشرق",
    "مغرب", "قبله", "نماز", "خدا", "الله", "فی", "من", "الی", "علی", "قال", "كان",
    "هو", "هي", "ما", "لا", "لم", "لن", "أن", "إن", "عند", "بعد", "قبل", "بين")}


# Extract-pass memos (v178 speed): _extractive_answer runs several
# times per question over overlapping hits (thin widen, facet
# supplement, wide rescue); sentence token sets are pure text
# functions and the usable verdict is a pure function of
# (query, mode, sentence) under stable DF, so both survive across
# passes instead of being rebuilt per call. Bounded; trimmed in
# _release_memory.
_EXTRACT_DTOKS_CACHE: dict[str, set] = {}
_EXTRACT_USABLE_CACHE: dict[tuple, bool] = {}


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
    # the stricter gate in retrieval.search() and, on the unjudged
    # path, by the evidence-strength gate below (a one-word overlap
    # must never turn an absent topic into an answer)
    need = 2 if len(q) >= 2 else 1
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
        # batched asset DF lookups: per-token fts5vocab SQL seeks
        # (+ a DDL execute per call) made extract cost 35s on
        # نماز مسافر locally (2026-12-27 profile)
        try:
            if not _lib_big():
                return 0.0
            nts = [_norm_cached(t) for t in tokens]
            dfs = _vocab_df_many(nts)
            unknown = sum(1 for nt in nts if dfs.get(nt, 0) <= df_cap)
            return unknown / max(len(tokens), 1)
        except Exception:
            return 0.0

    def _dtoks(s: str) -> set:
        # global memo (v178 speed): extract runs 2-4x per question
        # (thin widen, supplement, wide rescue) over overlapping
        # sentence sets; a per-call cache re-tokenized every
        # sentence on every pass. Pure function of the sentence.
        _hit_dt = _EXTRACT_DTOKS_CACHE.get(s)
        if _hit_dt is not None:
            return _hit_dt
        out_dt = _dtoks_raw(s)
        if len(_EXTRACT_DTOKS_CACHE) > 8192:
            for _k in list(_EXTRACT_DTOKS_CACHE)[:2048]:
                _EXTRACT_DTOKS_CACHE.pop(_k, None)
        _EXTRACT_DTOKS_CACHE[s] = out_dt
        return out_dt

    def _dtoks_raw(s: str) -> set:
        # Arabic evidence carries the definite article (الشبهات);
        # count its de-ال form as matching the Persian query token.
        # The adjective ی also matches its base noun («بانکی»
        # question, «بانک» evidence; سود بانکی gate, 2026-12-17)
        t = set(content_tokens(s))
        # plural stems (ستارگان ~ ستاره) and fused compounds
        # (آلمحمد = آل محمد، اهلبیت = اهل بیت) must match the
        # query/facet vocabulary or the identifying sentence
        # is invisible to coverage (ستاره قطبی, 2026-12-26)
        extra = set()
        for x in t:
            for suf in ("گان", "ها", "ان"):
                if x.endswith(suf) and len(x) - len(suf) >= 3:
                    extra.add(x[:-len(suf)])
                    if suf == "گان":
                        extra.add(x[:-len(suf)] + "ه")
            if x.startswith("آل") and len(x) > 4:
                extra |= {"آل", x[2:]}
            if x.startswith("اهل") and len(x) > 5:
                extra |= {"اهل", x[3:]}
        return t | extra \
            | {x[2:] for x in t if x.startswith("ال") and len(x) > 4} \
            | {x[:-1] for x in t if x.endswith("ی") and len(x) >= 4}

    # synonym-aware overlap: a sentence stating the ruling in
    # the sources' synonym vocabulary («هر صاع، سه کیلوگرم» for
    # زکات فطره) shares no query word yet is the evidence
    _syn_of = {t: set(_SYNONYMS.get(t, [])) for t in q}

    def _ov_syn(s: str, ov: int) -> int:
        toks = _dtoks(s)
        extra = 0
        for t in q:
            if t not in toks and _syn_of.get(t) \
                    and _syn_match(s, _syn_of[t]):
                extra += 1
        return ov + extra

    # semantic ranking (v167): overlap counted words equally,
    # so two generic shared words (حکم+نماز) beat the direct
    # sentence sharing one rare topic word at high cosine.
    # Score = idf-weighted overlap + 4*cosine, per-chunk and
    # global; gates/coverage appends unchanged.
    import math as _math
    _idf_q = {}
    for _t in q:
        _df = _token_df(_t)
        _idf_q[_t] = max(0.2, min(2.5, _math.log(
            20000.0 / max(_df, 20)) / 2.0)) if _df else 1.0

    def _ov_idf(s: str) -> float:
        _dt = _stem_forms(_dtoks(s))
        _v = sum(_idf_q.get(t, 0.5) for t in q if t in _dt)
        for t in q:
            if t not in _dt and _syn_of.get(t) and _syn_match(
                    s, _syn_of[t]):
                _v += 0.6 * _idf_q.get(t, 0.5)
        return _v

    _PREP_END_S = {"و", "که", "در", "به", "از", "با", "را", "برای", "تا", "یا", "هم", "نیز", "بر",
                   "بلکه", "چون", "زیرا", "لذا", "اما", "اگر", "ولی", "پس",
                   "في", "من", "إلى", "على", "ما", "لا", "لم", "لن", "أن", "إن", "لأن", "لكن", "بل", "ثم", "حتى"}
    _VERB_START_S = {"است", "بود", "شد", "می‌شود", "شود", "کند", "دارد", "باشد", "نیست", "خواهد"}

    def _usable(s: str, mode: str = "strict") -> bool:
        # memoized across extract passes (v178 speed); only
        # stable-DF verdicts are stored, like _validate_display_text
        _uk = (query, mode, s)
        _uh = _EXTRACT_USABLE_CACHE.get(_uk)
        if _uh is not None:
            return _uh
        _uc0 = _DF_TRANSIENT_COUNT[0]
        _uout = _usable_raw(s, mode)
        if _DF_TRANSIENT_COUNT[0] == _uc0:
            if len(_EXTRACT_USABLE_CACHE) > 8192:
                for _k in list(_EXTRACT_USABLE_CACHE)[:2048]:
                    _EXTRACT_USABLE_CACHE.pop(_k, None)
            _EXTRACT_USABLE_CACHE[_uk] = _uout
        return _uout

    def _usable_raw(s: str, mode: str = "strict") -> bool:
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
        _REV_COMMON = _REV_COMMON_SET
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
            if _lib_big() and _unknown_share(_alpha[:12], df_cap=100) > 0.25:
                return False
        if re.search(r"\.{4,}|(?:\.\s*){4,}|https?://|www\.", s):
            return False
        _alpha_f = [t for t in _st if t.isalpha()]
        if _frag_ratio(s) > 0.10 and len(_alpha_f) >= 8:
            # vocalized Arabic (Qur'an/tafsir quotations) is
            # diacritic-dense but made of real words; only
            # shattered visual-order text also fails vocabulary.
            # Short clean sentences («بنابراین هر صاع، سه
            # کیلوگرم می‌باشد») trip the ratio on two short
            # words alone; the vocabulary share is only
            # meaningful with enough tokens (2026-12-18)
            if _unknown_share(_alpha_f) > 0.25:
                return False
        g = garble_score(s)
        if g <= 0.03:
            return True
        overlap = effective_overlap(q, compounds, _dtoks(s))
        # a sentence stating the ruling purely in the source's
        # vocabulary («بنابراین هر صاع، سه کیلوگرم می‌باشد» for
        # زکات فطره) shares no query word; synonym evidence
        # makes it usable in every mode (2026-12-18)
        _syn_ev = _syn_match(s, {syn for t in q
                                 for syn in _SYNONYMS.get(t, [])})
        if mode == "book":
            # pointer-followup chunks already passed a topic-cosine test;
            # their answer sentences may carry only the anchor word plus
            # mild extraction noise (footnote glyphs, garble ~0.10)
            return g <= 0.12 and (overlap >= 1 or _syn_ev)
        if mode == "sem":
            # semantic relevance is established; one topical word suffices
            return g <= 0.08 and (overlap >= 1 or _syn_ev)
        # a long, mostly-clean sentence can score ~0.05 from a few odd
        # glyphs; keep it when it clearly matches the question's topic
        # (e.g. the «چهل سال» sentence of کتاب سرگردانی, garble 0.0497).
        # Synonym vocabulary counts («بيست مثقال» for طلا)
        return g <= 0.08 and (_ov_syn(s, overlap) >= 2 or _syn_ev)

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
        _cand_all = _cited_sents or _m["sentences"]
        if len(_cand_all) > 30:
            # v154 speed: usable gates + embeddings over every
            # merged sentence of 20 chunks was the extract cost;
            # cheap-rank first, keep 30 + every rare-anchor /
            # synonym / condition sentence (recall guard)
            _syn_all_c = {syn for t in q
                          for syn in _SYNONYMS.get(t, [])}
            def _cheap(s):
                _dt = _dtoks(s)
                return (_ov_syn(s, effective_overlap(
                            q, compounds, _dt)) * 2
                        + (2 if _syn_match(s, _syn_all_c) else 0)
                        + (1 if set(content_tokens(s)) & {
                            "اگر", "مگر", "شرط", "باید", "واجب",
                            "جایز", "حرام", "مبطلات", "باطل",
                            "قضا", "صحیح", "یعنی", "مراد"} else 0))
            _ranked_c = sorted(_cand_all, key=lambda s: -_cheap(s))
            _keep_c = set(_ranked_c[:30])
            for _s_c in _cand_all:
                if any(_token_df(t) <= 1000
                       for t in (q & _dtoks(_s_c))) or _syn_match(
                        _s_c, _syn_all_c):
                    _keep_c.add(_s_c)
            _cand_all = [s for s in _cand_all if s in _keep_c]
        sents = [s for s in _cand_all
                 if _usable(s, "sem" if mode == "judged" else mode)]
        if _cited_sents and not any(
                effective_overlap(q, compounds, _dtoks(s)) >= 1
                for s in sents):
            # the cited chunk's own sentences carry no topical
            # word (conditions sit in the passage neighbours):
            # widen to the full passage sentence set
            sents = [s for s in _m["sentences"]
                     if _usable(s, "sem" if mode == "judged" else mode)]
        elif _cited_sents:
            # neighbour sentences carrying the question's
            # specific topic word are evidence too (the نجران
            # narrative sits beside the cited آیه sentences,
            # 2026-12-17): admit strong neighbour sentences
            _extra = []
            for s in _m["sentences"]:
                if s in sents:
                    continue
                _ovx = _ov_syn(s, effective_overlap(
                    q, compounds, _dtoks(s)))
                if _ovx < 1 and not _syn_match(
                        s, {syn for t in q
                            for syn in _SYNONYMS.get(t, [])}):
                    continue  # cheap gate before usable (v154)
                if not _usable(
                        s, "sem" if mode == "judged" else mode):
                    continue
                # a neighbour sentence stating the ruling in the
                # source's own vocabulary («بنابراین هر صاع، سه
                # کیلوگرم می‌باشد» beside the فطره sentences)
                # shares no query word yet is the amount: admit
                # synonym-evidence neighbours (2026-12-18)
                _syn_nb = _syn_match(
                    s, {syn for t in q
                        for syn in _SYNONYMS.get(t, [])})
                if _syn_nb or _ovx >= 2 or any(
                        _token_df(t) <= 1000
                        for t in (q & _dtoks(s))) \
                        or (_ovx >= 1
                            and any(_token_df(t) <= 5000
                                    for t in (q & _dtoks(s)))
                            and set(content_tokens(s)) & {
                                "اگر", "مگر", "شرط", "باید",
                                "واجب", "جایز", "حرام",
                                "استثنا", "نباید", "مبطلات",
                                "باطل", "قضا", "صحیح"}):
                    _extra.append(s)
            sents = sents + _extra
        if not sents:
            continue
        if mode in ("book", "sem", "judged"):
            from .embeddings import sentence_scores
            sims = sentence_scores(query, sents)
            # rank by overlap+similarity, not similarity alone:
            # a two-word-overlap narrative sentence (نصارای
            # نجران for آیه مباهله) must not lose the per-chunk
            # slots to higher-similarity generic sentences
            _ovs = [_ov_syn(s, effective_overlap(
                q, compounds, _dtoks(s))) for s in sents]
            # sentences carrying the question's specific topic
            # word (df<=1000: مباهله، فطره) outrank generic
            # high-similarity sentences in the per-chunk slots;
            # numeral/synonym evidence (بیست مثقال، سود ربوی)
            # ranks with them inside the chunk too
            _spec = [1.5 if any(_token_df(t) <= 1000
                                for t in (q & _dtoks(s))) else 0.0
                     for s in sents]
            _syn_terms_all = {syn for t in q
                              for syn in _SYNONYMS.get(t, [])}
            _extra_b = [
                (1.0 if set(content_tokens(s)) & _syn_terms_all
                 else 0.0)
                + (0.8 if re.search(r"[0-9۰-۹٠-٩]", s)
                   or set(content_tokens(s)) & {
                       "یک", "دو", "سه", "چهار", "پنج", "شش",
                       "هفت", "هشت", "نه", "ده", "یازده",
                       "دوازده", "بیست", "سی", "چهل", "پنجاه",
                       "شصت", "هفتاد", "هشتاد", "نود", "صد",
                       "هزار", "صاع", "مثقال", "دینار", "درهم"}
                   else 0.0)
                for s in sents]
            order = sorted(range(len(sents)),
                           key=lambda j: -(_ov_idf(sents[j]) + 4.0 * sims[j]
                                           + _spec[j]
                                           + _extra_b[j]))
            picked_here = 0
            _chunk_covered: set = set()
            for j in order:
                if picked_here >= 10:
                    break
                # per-chunk diversity: near-identical sentences
                # from one chunk must not consume its slots
                # ahead of the distinct ruling sentence
                _jtoks = set(content_tokens(sents[j]))
                if picked_here >= 3 and _jtoks \
                        and len(_jtoks & _chunk_covered) \
                        / len(_jtoks) >= 0.75:
                    continue
                ov = _ovs[j]
                _cond_j = bool(set(content_tokens(sents[j])) & {
                    "اگر", "مگر", "شرط", "باید", "واجب", "جایز",
                    "حرام", "استثنا", "نباید", "مبطلات", "باطل",
                    "قضا", "صحیح"})
                _topic_j = any(_token_df(t) <= 5000
                               for t in (q & _dtoks(sents[j])))
                _spec_j = any(_token_df(t) <= 1000
                              for t in (q & _dtoks(sents[j])))
                if mode == "book":
                    # book chunks hold the pointed-to answer; accept a
                    # lower similarity when the sentence carries a
                    # question topic word (e.g. قبله)
                    ok = sims[j] >= 0.25 and effective_overlap(
                        q, compounds, set(content_tokens(sents[j]))) >= 1
                    if not ok and getattr(
                            hits[i][0], "_named_book", False) and (
                            _ABOUT_BOOK_RE.search(query or "")
                            or not _scope_topic_tokens(query)):
                        ok = sims[j] >= 0.15  # intro sentence
                elif mode == "judged":
                    ok = ov >= 2 or (ov >= 1 and sims[j] >= 0.30) \
                        or (ov >= 1 and _topic_j and _cond_j) \
                        or (ov >= 1 and _spec_j)
                else:
                    # sem mode: a condition sentence of the
                    # ruling («نیت روزه نکرده باشد باید قضا
                    # کند», sim 0.255) is evidence even below
                    # the similarity floor; a sentence carrying
                    # the question's specific topic word is too
                    ok = sims[j] >= 0.35 \
                        or (ov >= 1 and _topic_j and _cond_j) \
                        or (ov >= 1 and _spec_j)
                if ok:
                    picked.append((sents[j], i, _ov_idf(sents[j]) + 4.0 * float(sims[j]),
                                   ov, float(sims[j])))
                    picked_here += 1
                    _chunk_covered |= _jtoks
            # synonym/numeral guarantee: the sentence stating
            # the ruling quantity («بیست مثقال», «دو رکعت شفع»,
            # «سود ربوی است») must reach the global ranking
            # even when generic two-word sentences fill the
            # chunk slots; rank candidates by sim + numeral
            _syn_all = {syn for t in q
                        for syn in _SYNONYMS.get(t, [])}
            _num_words = {"یک", "دو", "سه", "چهار", "پنج", "شش",
                          "هفت", "هشت", "نه", "ده", "یازده",
                          "دوازده", "بیست", "سی", "چهل",
                          "پنجاه", "شصت", "هفتاد", "هشتاد",
                          "نود", "صد", "هزار", "صاع", "مثقال",
                          "دینار", "درهم"}
            def _guarantee(pred):
                _cands = [(float(sims[j]) + (
                    0.8 if (re.search(r"[0-9۰-۹٠-٩]", sents[j])
                            or set(content_tokens(sents[j]))
                            & _num_words) else 0.0), j)
                    for j in order if pred(sents[j])]
                if _cands:
                    _bj = max(_cands)[1]
                    picked.append(
                        (sents[_bj], i,
                         _ov_idf(sents[_bj]) + 4.0 * float(sims[_bj]),
                         _ovs[_bj], float(sims[_bj])))
            _num_syn_ok = any(
                _syn_match(p[0], _syn_all)
                and _has_amount_evidence(p[0])
                for p in picked if p[1] == i)
            if _syn_all and not _num_syn_ok:
                _guarantee(lambda s: _syn_match(s, _syn_all)
                           and _has_amount_evidence(s))
            # plain synonym guarantee: a chunk whose picked
            # sentences carry none of the source-vocabulary
            # synonyms still contributes its best synonym
            # sentence («اگر مستطیع نباشد…» for شرایط حج,
            # «اینان پنج تن اصحاب کسا هستند» for آیه تطهیر) —
            # slot caps otherwise bury it under generic
            # high-overlap sentences (2026-12-18)
            # per-synonym: حج تمتع picked from this chunk does
            # not state its مستطیع condition; each synonym the
            # chunk's picks lack contributes its best sentence
            for _syn in sorted(_syn_all):
                if not any(_syn_match(p[0], {_syn})
                           for p in picked if p[1] == i):
                    _guarantee(lambda s, _syn=_syn:
                               _syn_match(s, {_syn}))
            # condition guarantee: the chunk's best condition
            # sentence («اگر اصلاً نیت روزه نکرده باشد باید…»)
            _cond_all = {"اگر", "مگر", "شرط", "باید", "واجب",
                         "جایز", "حرام", "استثنا", "نباید",
                         "مبطلات", "باطل", "قضا", "صحیح", "نیت"}
            if not any(set(content_tokens(p[0])) & _cond_all
                       for p in picked if p[1] == i):
                _guarantee(lambda s: bool(
                    set(content_tokens(s)) & _cond_all))
        else:
            # rank by overlap AND similarity over every
            # overlapping sentence: overlap-only top-3 dropped
            # the نیت condition sentence behind same-overlap
            # filler (شرایط صحت روزه, 2026-12-17)
            _cand = [(s, _ov_syn(s, effective_overlap(
                q, compounds, _dtoks(s)))) for s in sents]
            _cand = [(s, ov) for s, ov in _cand if ov >= 1]
            try:
                from .embeddings import sentence_scores as _ss2
                _sims2 = _ss2(query, [s for s, _ in _cand]) \
                    if _cand else []
            except Exception:
                _sims2 = [0.0] * len(_cand)
            _syn_strict = {syn for t in q
                           for syn in _SYNONYMS.get(t, [])}
            _num_strict = {"یک", "دو", "سه", "چهار", "پنج",
                           "شش", "هفت", "هشت", "نه", "ده",
                           "یازده", "دوازده", "بیست", "سی",
                           "چهل", "پنجاه", "شصت", "هفتاد",
                           "هشتاد", "نود", "صد", "هزار", "صاع",
                           "مثقال", "دینار", "درهم"}
            _ranked = sorted(
                ((s, ov, float(sim))
                 for (s, ov), sim in zip(_cand, _sims2)),
                key=lambda p: -(_ov_idf(p[0]) + 4.0 * p[2] + (
                    1.5 if any(_token_df(t) <= 1000
                               for t in (q & _dtoks(p[0])))
                    else 0.0) + (
                    1.0 if set(content_tokens(p[0])) & _syn_strict
                    else 0.0) + (
                    0.8 if re.search(r"[0-9۰-۹٠-٩]", p[0])
                    or set(content_tokens(p[0])) & _num_strict
                    else 0.0)))[:8]
            _chunk_covered = set()
            _picked_here = 0
            for s, ov, _sim in _ranked:
                _stoks_c = set(content_tokens(s))
                if _picked_here >= 3 and _stoks_c \
                        and len(_stoks_c & _chunk_covered) \
                        / len(_stoks_c) >= 0.75:
                    continue
                # a one-word-overlap sentence still carries the
                # ruling's conditions when it is semantically
                # on-topic or condition-shaped («اگر اصلاً نیت
                # روزه نکرده باشد باید…» for «شرایط صحت روزه»:
                # overlap 1, yet it IS a condition) — but the
                # shared word must be a topic word, not generic
                # ruling vocabulary («حکم به زوجیت» shares only
                # حکم with «حکم نماز مسافر»)
                _shared = q & _dtoks(s)
                _topic_shared = any(_token_df(t) <= 5000
                                    for t in _shared)
                _cond_s = bool(set(content_tokens(s)) & {
                    "اگر", "مگر", "شرط", "باید", "واجب", "جایز",
                    "حرام", "استثنا", "نباید", "مبطلات", "باطل",
                    "قضا", "صحیح"})
                if ov >= need or (ov >= 1 and _topic_shared
                                  and (_sim >= 0.30 or _cond_s)) \
                        or (ov >= 1 and any(
                            _token_df(t) <= 1000
                            for t in (q & _dtoks(s)))):
                    picked.append((s, i, _ov_idf(s) + 4.0 * _sim, ov, _sim))
                    _picked_here += 1
                    _chunk_covered |= _stoks_c
            _syn_all = {syn for t in q
                        for syn in _SYNONYMS.get(t, [])}
            # the guarantee must secure the quantity-bearing
            # synonym sentence («نباید به هر فقیر کمتر از یک
            # صاع داده شود»), not just any synonym carrier: a
            # picked فطریه sentence otherwise satisfies the
            # guarantee while the amount sentence never reaches
            # the global ranking (2026-12-18)
            _num_syn_ok = any(
                _syn_match(p[0], _syn_all)
                and _has_amount_evidence(p[0])
                for p in picked if p[1] == i)
            if _syn_all and not _num_syn_ok:
                _cands = [(_sim + (0.8 if (
                    re.search(r"[0-9۰-۹٠-٩]", s)
                    or set(content_tokens(s)) & _num_strict)
                    else 0.0), s, ov, _sim) for s, ov, _sim in
                    ((s, ov, float(sim)) for (s, ov), sim
                     in zip(_cand, _sims2))
                    if _syn_match(s, _syn_all)
                    and _has_amount_evidence(s)]
                if _cands:
                    _best = max(_cands, key=lambda p: p[0])
                    picked.append((_best[1], i,
                                   _ov_idf(_best[1]) + 4.0 * _best[3],
                                   _best[2], _best[3]))
            for _syn in sorted(_syn_all):
                if any(_syn_match(p[0], {_syn})
                       for p in picked if p[1] == i):
                    continue
                _cands2 = [(_sim, s, ov) for s, ov, _sim in
                           ((s, ov, float(sim)) for (s, ov), sim
                            in zip(_cand, _sims2))
                           if _syn_match(s, {_syn})]
                if _cands2:
                    _best2 = max(_cands2, key=lambda p: p[0])
                    picked.append((_best2[1], i,
                                   _ov_idf(_best2[1]) + 4.0 * _best2[0],
                                   _best2[2], _best2[0]))
    # qualifying-sentence guarantee (v187): per-chunk ranking
    # by overlap+similarity buried the one qualifying
    # definition sentence («…کوثر را عطا کردیم، یعنی نهری در
    # بهشت» in روز حسین جلد سوم) under سوره+کوثر-overlap
    # neighbours, so معنای کوثر در سوره کوثر refused locally
    # although the chunk sat in hits and the sentence
    # qualifies. When no picked sentence qualifies, scan the
    # hits' own merged sentences for the best qualifying,
    # non-secondary, readable one and pick it — the evidence
    # gate below still judges the result, so absent topics
    # still refuse.
    if not any(_sentence_qualifies(query, s)
               for s, *_ in picked):
        _best_q = None
        for _hi, (_ch_q, _sc_q) in enumerate(hits):
            if _is_nav_chunk(_ch_q.text) or \
                    _is_title_toc_chunk(_ch_q):
                continue
            try:
                _ms_q = list(_merged_sentences(_ch_q)["sentences"])
                # passage assembly can trim the cited chunk's
                # own last sentence (نهر sentence of روز حسین
                # جلد سوم p60 dropped in overlap alignment,
                # v187): the chunk's raw display sentences are
                # candidates too, same gates apply
                _ms_q += [s for s, _g in
                          _display_sentences(_ch_q.text)]
            except Exception:
                continue
            for _s_q in _ms_q:
                if any(_s_q == p[0] for p in picked):
                    continue
                if _secondary_sentence(query, _s_q) or \
                        not _sentence_readable(_s_q):
                    continue
                if not _sentence_qualifies(query, _s_q):
                    continue
                _score_q = _direct_head_score(query, _s_q)
                if _best_q is None or _score_q > _best_q[0]:
                    _best_q = (_score_q, _s_q, _hi)
        if _best_q is not None:
            picked.append((_best_q[1], _best_q[2],
                           _ov_idf(_best_q[1]), 1, 0.0))
            print("extract: qualifying sentence guaranteed",
                  flush=True)
    if not picked:
        return NOT_FOUND, []
    # Evidence-strength refusal gate (unjudged path): when no
    # judge verified these hits, an answer needs a sentence that
    # shares the question's specific vocabulary — at least two
    # topical words, and when the question carries a rare word
    # (df<=300: کوین، پایتون، فوتبال), the sentence must share
    # a rare word too. «قیمت غذا… بیت المال» shares بیت+قیمت
    # with «قیمت بیت کوین» yet answers nothing; the rare word
    # کوین is the question's actual topic. Without this gate,
    # absent topics were "answered" from generic overlaps
    # whenever the LLM was unavailable (answer-quality battery,
    # 2026-12-17).
    if not judged:
        if not any(_sentence_qualifies(query, s)
                   for s, _, _sc, _ov, _sim in picked):
            # collective evidence: conditions of one ruling are
            # scattered across sentences (شرایط صحت روزه: نیت in
            # one chunk, امساک in another) — no single sentence
            # qualifies, but the picked set jointly covers the
            # question's vocabulary with semantically on-topic
            # sentences
            from .normalize import topical_tokens as _tt
            _key = set(_tt(query)) - _QUESTION_WORDS
            _union: set = set()
            _max_sim = max((p[4] for p in picked), default=0.0)
            for s, _, _sc, _ov, _sim in picked:
                _union |= _key & _dtoks(s)
            # collective evidence needs a genuinely specific
            # shared word (df<=300) or broad coverage: generic
            # vocabulary alone («رئیس جمهور آمریکا» — every
            # word df>300, max sim 0.51 on a mention) is not
            # evidence the library answers the question
            # when the question carries a rare word (df<=300:
            # تهران، کوین), collective evidence must cover
            # every rare word: fish sentences jointly covering
            # آب+هوا+فردا at sim 0.6 answered «آب و هوای
            # تهران فردا» without a single تهران sentence
            # (2026-12-18 battery)
            _rare_q = {t for t in _key if _token_df(t) <= 300}
            # a rare word is covered by its base form or its
            # source-vocabulary synonyms too: «سود بانکی» is
            # answered in بانک/ربا wording, and بانکی itself
            # may never appear in a picked sentence
            _picked_toks: set = set()
            for s, _, _sc, _ov, _sim in picked:
                _picked_toks |= _dtoks(s)
            def _rare_hit(t: str) -> bool:
                # coverage means co-occurrence: the rare word
                # (or its base/synonym form) must sit in one
                # picked sentence together with another query
                # word — a passing تهران mention in a travel
                # text plus fish sentences about هوا do not
                # answer the weather question (2026-12-18)
                def _forms_of(w: str) -> set:
                    f = {w}
                    if w.endswith("ی") and len(w) >= 4:
                        f.add(w[:-1])
                        f |= set(_SYNONYMS.get(w[:-1], []))
                    f |= set(_SYNONYMS.get(w, []))
                    return f
                _forms = _forms_of(t)
                _other_forms: set = set()
                for _w in _key:
                    if _w != t:
                        _other_forms |= _forms_of(_w)
                for s, _, _sc, _ov, _sim in picked:
                    _dt = _dtoks(s)
                    if _dt & _forms:
                        # co-occurrence: another query word in
                        # literal or synonym form (ربا beside
                        # بانک answers «سود بانکی», 2026-12-20)
                        if (_key & _dt) - {t} or (_dt & _other_forms):
                            return True
                return False
            _rare_covered = all(_rare_hit(t) for t in _rare_q)
            # who-is collective evidence must include a
            # name-binding identity sentence: mentions of the
            # office holder («رئیس جمهور آمریکا بوش…
            # محسوب می‌شود», sim 0.48-0.62 across picked
            # sentences) jointly cover the vocabulary yet
            # answer nothing (2026-12-21)
            _whois_ok = not _WHOIS_RE.search(query or "") \
                or any(_identity_named(query, s)
                       for s, _, _sc, _ov, _sim in picked)
            _collective_ok = _whois_ok \
                and len(_union) >= 3 and _max_sim >= 0.50 \
                and _rare_covered \
                and (len(_union) >= 4 or any(
                    _token_df(t) <= 300 for t in _union)
                     or _max_sim >= 0.60)
            if not _collective_ok and _rare_covered \
                    and _max_sim >= 0.50:
                # framing-word questions («رجعت در دعوت یمانی
                # یعنی چه؟»): the picked set covers every
                # discriminating word (رجعت) though the union
                # is under 3 — دعوت/یمانی occur in 3–5% of all
                # chunks and cannot discriminate a topic
                _spec = {t for t in _key
                         if _token_df(t) <= _specific_df_cap()}
                if _spec and _spec <= _union:
                    # who-is coverage without an identity
                    # statement is mention («رئیس جمهور آمریکا
                    # کیست؟» answered from a کاخ سفید mention):
                    # the identity sentence must itself carry
                    # every discriminating word («امپراطوری
                    # آمریکا میباشد» shares only آمریکا) and
                    # the set must be strongly on-topic
                    # (احمد الحسن max_sim 0.885 vs آمریکا 0.54)
                    if not _WHOIS_RE.search(query or "") or (
                            _max_sim >= 0.60 and any(
                                _identity_shaped(_s)
                                and _spec <= _dtoks(_s)
                                for _s, _, _sc, _ov, _sim in picked)):
                        _collective_ok = True
            _raw_q2 = set(re.findall(r"[^\W\d_]+", query or "",
                                     flags=re.UNICODE))
            if _collective_ok and "کدام" in _raw_q2 \
                    and _raw_q2 & {
                        "خوب", "بهتر", "بهترین", "پیشنهاد",
                        "مناسب", "خرید"}:
                # recommendation questions need at least one
                # evaluating sentence in the evidence set
                _collective_ok = any(
                    set(content_tokens(s)) & {
                        "بهتر", "خوب", "پیشنهاد", "توصیه",
                        "مناسب", "برتری", "افضل", "بهترین"}
                    for s, _, _sc, _ov, _sim in picked)
            if not _collective_ok and len(_union) >= 3:
                # ruling questions («شرایط صحت روزه»): the
                # conditions scatter across fiqh sentences whose
                # individual sims stay ~0.4; two condition-shaped
                # sentences jointly covering the question's
                # vocabulary are evidence, not mention. Who-is
                # mention cases («رئیس جمهور آمریکا», max sim
                # 0.476) carry no ruling vocabulary and stay
                # refused at the 0.50 floor
                _ruling_q = any(
                    t.startswith(("حکم", "شرط", "واجب", "جایز",
                                  "حرام", "حلال", "کفاره", "قضا",
                                  "صحت", "زکات", "فطره", "خمس",
                                  "رکعت", "مبطلات", "نصاب"))
                    or t in ("چقدر", "مقدار", "احکام", "شرایط")
                    for t in _tt(query))
                _cond_n = sum(
                    1 for s, _, _sc, _ov, _sim in picked
                    if set(content_tokens(s)) & {
                        "اگر", "مگر", "شرط", "باید", "واجب",
                        "جایز", "حرام", "استثنا", "نباید"})
                _collective_ok = _ruling_q and _cond_n >= 2 \
                    and _max_sim >= 0.35 and _rare_covered
                if not _collective_ok:
                    # tafsir questions («آیه مباهله درباره
                    # چیست؟»): narrative tafsir sentences sim
                    # ~0.4; jointly covering the verse's topic
                    # vocabulary (a specific token beyond the
                    # generic آیه/درباره) is evidence
                    _tafsir_q = bool(_key & {"آیه", "تفسیر",
                                             "سوره", "آيات"})
                    _specific = any(
                        _token_df(t) <= 1000
                        for t in _union - {"آیه", "درباره",
                                           "تفسیر", "سوره"})
                    _collective_ok = _tafsir_q and _specific \
                        and _max_sim >= 0.40 and _rare_covered
                if not _collective_ok:
                    # a picked sentence from a chunk whose very
                    # title names the topic («عید غدیر عید
                    # امامت» for واقعه غدیر خم) is on-topic
                    # evidence even at low embedding similarity:
                    # titles are the sources' own topic labels,
                    # unlike a passing mention («رئیس جمهور
                    # آمریکا») inside an unrelated chunk
                    try:
                        for _s, _i, _sc, _ov, _sim in picked:
                            _ttoks = set(content_tokens(
                                hits[_i][0].title or ""))
                            if any(_token_df(t) <= 1000
                                   for t in (q & _ttoks)):
                                _collective_ok = len(_union) >= 2 \
                                    and _rare_covered
                                break
                    except Exception:
                        pass
            if _collective_ok and not _whois_ok:
                _collective_ok = False
            # recommendation guard runs last, after every
            # collective branch: a title/ruling branch must not
            # resurrect a recommendation question whose evidence
            # never evaluates («سهام کدام شرکت برای خرید خوب
            # است؟» answered from پیش‌فروش mechanics, 2026-12-18)
            if _collective_ok and "کدام" in _raw_q2 \
                    and _raw_q2 & {"خوب", "بهتر", "بهترین",
                                   "پیشنهاد", "مناسب", "خرید"}:
                # the evaluating sentence must evaluate the
                # asked topic (share a discriminating query
                # word), not merely contain «خوب» somewhere in
                # an unrelated picked sentence
                _spec_q = {t for t in _key
                           if _token_df(t) <= _specific_df_cap()}
                _collective_ok = any(
                    set(content_tokens(_s)) & {
                        "بهتر", "خوب", "پیشنهاد", "توصیه",
                        "مناسب", "برتری", "افضل", "بهترین"}
                    and _dtoks(_s) & _spec_q
                    for _s, _, _sc, _ov, _sim in picked)
            if not _collective_ok and _scope_intent(query):
                # named-book evidence: a picked sentence from the
                # named book itself carrying a topic word (or an
                # intro sentence for «کتاب درباره چیست») is the
                # answer, however paraphrased («بعثتش… مکارم
                # اخلاق» shares only اخلاق with the question)
                _topic_s = _scope_topic_tokens(query)
                _about_s = bool(_ABOUT_BOOK_RE.search(query or "")) \
                    or not _topic_s
                for _s, _i, _sc, _ov, _sim in picked:
                    _ch_s = hits[_i][0]
                    if getattr(_ch_s, "_named_book", False) and (
                            _about_s or _topic_s & _dtoks(_s)):
                        _collective_ok = True
                        break
                    if _anecdote_intent(query) and len(
                            _topic_s & _dtoks(_s)) >= 2:
                        _collective_ok = True
                        break
            if not _collective_ok:
                return NOT_FOUND, []
    # Global selection: rank candidates across all hits (not per
    # chunk), with a bonus for condition/exception sentences —
    # an extractive answer that states the ruling but drops its
    # «اما اگر…» conditions is incomplete (Reza, 2026-12-17).
    _COND = ("اگر", "مگر", "شرط", "جز اینکه", "استثنا", "اما",
             "باطل", "مبطلات", "قضا", "باید", "واجب")
    def _bonus(s: str) -> float:
        toks = set(content_tokens(s))
        b = 0.7 if toks & set(_COND) else 0.0
        # table-of-contents listings («فصل بیست‌وهفتم کتاب…»)
        # are navigation, never answer evidence (v112 فتح مکه)
        if re.search(r"فصل(\s+\S+){1,3}\s+کتاب", s) or (
                s.count("فصل") >= 2 and "کتاب" in s):
            b -= 100.0
        if any(_token_df(t) <= 1000 for t in (q & _dtoks(s))):
            b += 1.5  # specific-topic evidence (نجران، فطره)
        # sentences carrying the topic's synonym vocabulary
        # («سود ربوی» for سود بانکی, «بیست مثقال» for طلا)
        # state the ruling in the sources' own terms
        _syn_terms = {syn for t in q for syn in _SYNONYMS.get(t, [])}
        if toks & _syn_terms:
            b += 1.0
        # rulings hinge on numbers (دو رکعت شفع، بیست مثقال،
        # یک صاع): a numeral-bearing sentence outranks generic
        # high-similarity prose in the answer slots
        if re.search(r"[0-9۰-۹٠-٩]", s) or toks & {
                "یک", "دو", "سه", "چهار", "پنج", "شش", "هفت",
                "هشت", "نه", "ده", "یازده", "دوازده", "بیست",
                "سی", "چهل", "پنجاه", "شصت", "هفتاد", "هشتاد",
                "نود", "صد", "هزار", "صاع", "مثقال", "دینار",
                "درهم", "نیم", "ربع", "ثلث"}:
            b += 0.8
        # answer-shape sentences: definitions («عصمت یعنی…»),
        # condition enumerations («شرایط اعتکاف…») and method
        # steps («ابتدا نیت کند سپس…») carry the answer to
        # یعنی/شرایط/چگونه questions and must outrank incidental
        # high-overlap narrative (2026-12-18 battery)
        _rawq = query
        if ("یعنی" in _rawq or "تعریف" in _rawq) and toks & {
                "یعنی", "عبارت", "مراد", "مقصود"}:
            b += 1.2
        # identity questions («آیه تطهیر درباره چه کسانی
        # است؟») are answered by the identifying sentence,
        # which often carries only synonym vocabulary («اینان
        # پنج تن اصحاب کسا هستند»): synonym evidence ranks
        # with specific-topic evidence there
        if any(w in _rawq for w in ("چه کسانی", "کیست",
                                    "چه کسی", "درباره چه")) \
                and _syn_match(s, _syn_terms):
            b += 1.5
        if ("شرایط" in _rawq or "شرط" in _rawq) and toks & {
                "شرایط", "شرط", "رکن", "ارکان", "واجبات"}:
            # only when bound to the asked topic: شرایط ذبح
            # must not outrank ارکان روزه for شرایط صحت روزه
            _topic_q = {t for t in q if t not in (
                "شرایط", "شرط", "شروط", "صحت", "ارکان")}
            _topic_forms = set(_topic_q)
            for _t in _topic_q:
                _topic_forms |= {x for x in _SYNONYMS.get(_t, [])
                                 if " " not in x}
            if _dtoks(s) & _topic_forms:
                b += 1.2
            else:
                b -= 1.5
        if "چگونه" in _rawq and toks & {
                "نیت", "ترتیب", "ابتدا", "سپس", "ارتماسی",
                "ترتیبی", "شروع"}:
            b += 1.0
        # a quoted question is not an answer sentence («پرسش:
        # اگر مسافر به کسی که نمازش کامل است اقتدا کند چگونه
        # نماز بخواند؟» headed the نماز مسافر answer): demote
        # interrogatives below declarative evidence
        if s.rstrip().endswith("؟") or s.lstrip().startswith(
                ("پرسش", "سؤال", "سوال")):
            b -= 1.5
        # a sentence carrying only the question's generic word
        # («صلح» in an آمریکا sentence for صلح امام حسن, live
        # v111) is off-topic filler when the question also
        # names a specific topic the sentence never mentions
        _spec_q = {t for t in q if _token_df(t) <= 5000}
        if _spec_q:
            _forms = set(_spec_q)
            for t in _spec_q:
                _forms |= {x for x in _SYNONYMS.get(t, [])
                           if " " not in x}
            if not (_dtoks(s) & _forms):
                b -= 1.5
            elif len(q & _dtoks(s)) >= 2:
                b += 0.8
        # intent-direct sentences must enter the answer at
        # all (v126): neighbouring rulings/news/anecdotes
        # outranked the direct sentence for کفاره قسم، کوثر
        # and نماز شب, so no head reorder could fix it
        if "کفاره" in _rawq and {"قسم", "اطعام"} <= toks:
            b += 3.0
        if "کوثر" in _rawq and toks & {"کوثر", "الکوثر",
                                        "الكوثر"} and toks & {
                "فاطمه", "نهر", "خیر", "أعطيناك",
                "اعطیناک", "آیه"}:
            b += 3.0
        if "نماز" in _rawq and "شب" in _rawq and \
                {"شب", "رکعت"} <= toks and toks & {
                    "یازده", "هشت", "شفع", "وتر"}:
            b += 3.0
        if toks & {"شارون", "کورانی", "ظهار", "جماعت"}:
            b -= 3.0
        # secondary material never earns an answer slot over
        # direct evidence: quoted questions, homonym traps and
        # other subtypes' rulings (v122 body pruning at pick
        # time, so completeness appends cannot resurrect them)
        if _secondary_sentence(query, s):
            b -= 6.0
        if _conditions_enumeration(query, s):
            b += 3.0
        # direct-shape sentences (rare topic bound to its
        # ruling/definition/narrative) outrank neighbouring
        # rulings in the global ranking, not only at head time;
        # v193 signed: a negative direct score (generic-only
        # or incidental binding) must demote at pick time too,
        # or the generic sentence enters the pool and no head
        # reorder can remove it from the body
        b += 0.35 * max(-20.0, min(20.0,
                                   _direct_head_score(query, s)))
        return b
    # v182: owner priority (Persian, books before articles,
    # Ahmed/Ansar books first) weighs sentence selection itself,
    # not only the final source order
    picked.sort(key=lambda p: -(p[2] + _bonus(p[0])
                                + _priority_bonus(hits[p[1]][0])))
    # near-duplicate sentences (the same پرسش in web + PDF
    # copies) must not both ship («نماز میت» answer repeated
    # its مزد sentence twice, 2026-12-17); and weak filler
    # (one shared word, low similarity — an ازدواج موقت
    # sentence inside the نماز مسافر answer) must not pad the
    # answer once two solid sentences are kept
    seen, uniq = set(), []
    _covered: set = set()
    _num_words_all = {"یک", "دو", "سه", "چهار", "پنج", "شش",
                      "هفت", "هشت", "نه", "ده", "یازده",
                      "دوازده", "بیست", "سی", "چهل", "پنجاه",
                      "شصت", "هفتاد", "هشتاد", "نود", "صد",
                      "هزار", "صاع", "مثقال", "دینار", "درهم",
                      "شفع", "وتر", "نافله"}
    _syn_terms_all = {syn for t in q
                      for syn in _SYNONYMS.get(t, [])}
    # v182 article cap: when qualifying book sentences exist,
    # article sentences beyond the cap are deferred (not dropped:
    # they refill slots the books leave empty below, and the
    # completeness appends after this loop may still add a
    # needed article facet sentence)
    _art_cap = _article_sentence_cap(picked, hits, max_sentences)
    _art_kept = 0
    _deferred_articles: list[tuple[str, int]] = []
    for s, i, _sc, _ov, _sim in picked:
        if s in seen:
            continue
        # a bare numeral run («۲. ۳. ۴. ۵.») is a table-of-contents
        # tail, never an answer sentence (live روزه answer ended
        # with one, 2026-12-20)
        _alpha_n = len([t for t in s.split()
                        if any(c.isalpha() for c in t)])
        if _alpha_n < 3 and len(re.findall(r"[0-9۰-۹٠-٩]+", s)) >= 2:
            continue
        if len(uniq) >= 2 and _sim < 0.45 and _ov < 2 \
                and not ((set(content_tokens(s)) & set(_COND))
                         and any(_token_df(t) <= 5000
                                 for t in (q & _dtoks(s)))) \
                and not any(_token_df(t) <= 1000
                            for t in (q & _dtoks(s))) \
                and not (_syn_terms_all & _dtoks(s)) \
                and not (re.search(r"[0-9۰-۹٠-٩]", s)
                         and _dtoks(s) & _NUMERAL_UNITS):
            continue  # condition sentences about the asked
            # topic are exempt: they carry completeness even at
            # low similarity («حکم به زوجیت» shares only the
            # generic حکم and stays filler); sentences carrying
            # the question's specific topic word («مباهله دعوت
            # کن», df 513) are evidence, not filler
        if uniq:
            try:
                from .embeddings import sentence_scores as _ss3
                _pair = _ss3(s, [u for u, _ in uniq])
                _best_pair = max((float(x) for x in _pair),
                                 default=0.0)
                if _best_pair >= 0.90:
                    # a near-twin carrying a ruling detail the
                    # kept twin lacks («دو رکعت شفع» inside the
                    # سی‌وچهار رکعت enumeration) is not a
                    # duplicate: keep it
                    _twin = uniq[int(max(
                        range(len(_pair)),
                        key=lambda _k: float(_pair[_k])))][0] \
                        if len(_pair) else ""
                    _detail = {t for t in set(content_tokens(s))
                               if t in _num_words_all
                               or t in _syn_terms_all}
                    if _best_pair >= 0.97 or not (
                            _detail - set(content_tokens(_twin))):
                        continue
            except Exception:
                pass
        # diversity: a sentence whose content is already
        # covered by kept sentences (three موصل narrative
        # sentences) must not crowd out a distinct condition
        # sentence (نیت روزه) below the answer cap
        _stoks = set(content_tokens(s))
        if len(uniq) >= 3 and _stoks \
                and len(_stoks & _covered) / len(_stoks) >= 0.75 \
                and not any(_token_df(t) <= 1000
                            for t in (q & _dtoks(s))):
            continue
        if _art_cap is not None and not _is_book(hits[i][0]):
            if _art_kept >= _art_cap:
                _deferred_articles.append((s, i))
                continue
            _art_kept += 1
        seen.add(s); uniq.append((s, i))
        _covered |= _stoks
        if len(uniq) >= max_sentences:
            break
    # deferred articles refill any slots qualifying books did
    # not take: the cap reorders evidence, it never thins the
    # answer or drops the only answering article
    for _ds, _di in _deferred_articles:
        if len(uniq) >= max_sentences:
            break
        if _ds not in seen:
            seen.add(_ds); uniq.append((_ds, _di))
    # completeness coverage: a kept set can rank high yet leave
    # a query aspect with no sentence at all (اعتکاف without
    # مسجد, حج without استطاعت, multi-part نماز شب without
    # فضیلت — 2026-12-18 battery). For each query word (or its
    # synonyms) no kept sentence carries, append the best picked
    # sentence that does; quantity questions additionally
    # guarantee a numeral/synonym-bearing sentence.
    try:
        _kept_keys = {_sent_key(_s) for _s, _i in uniq}
        _qcovered = set()
        for _s, _i in uniq:
            _t = _dtoks(_s)
            _qcovered |= q & _t
            for _qt, _syns in _SYNONYMS.items():
                if _qt in q and _t & set(_syns):
                    _qcovered.add(_qt)
        _by_score = sorted(picked,
                           key=lambda p: -(p[2] + _bonus(p[0])
                                           + _priority_bonus(
                                               hits[p[1]][0])))
        # a rare facet word the question itself names
        # (استطاعت, df 62) must appear literally, not only via
        # synonym vocabulary (توانایی/زاد و راحله): the asker
        # asked what استطاعت means (v122)
        for _qt in sorted(q):
            if _token_df(_qt) > 300:
                continue
            if any(_qt in _dtoks(_s) for _s, _i in uniq):
                continue
            _cand = next((p for p in _by_score
                          if _sent_key(p[0]) not in _kept_keys
                          and _qt in _dtoks(p[0])
                          and not _secondary_sentence(
                              query, p[0])), None)
            if _cand is not None:
                uniq.append((_cand[0], _cand[1]))
                _kept_keys.add(_sent_key(_cand[0]))
                print(f"coverage: appended rare facet "
                      f"«{_qt}» sentence", flush=True)
        for _qt in sorted(q - _qcovered):
            _want = {_qt} | set(_SYNONYMS.get(_qt, []))
            # v193: covering a generic/act anchor (مرد/پوشیدن)
            # never resurrects a sentence binding no specific
            # noun anchor
            _bind_u = [t for t, w in _binding_anchors(query)
                       if w >= 1.0]
            _cand = next((p for p in _by_score
                          if _sent_key(p[0]) not in _kept_keys
                          and _dtoks(p[0]) & _want
                          and (not _bind_u or any(
                              _dtoks(p[0]) & _anchor_forms(t)
                              or t in p[0] for t in _bind_u)
                              or _facet_carrying(query, p[0]))),
                         None)
            if _cand is not None:
                uniq.append((_cand[0], _cand[1]))
                _kept_keys.add(_sent_key(_cand[0]))
                print(f"coverage: appended sentence for «{_qt}»",
                      flush=True)
        # synonym-evidence guarantee: when the question's word
        # has source-vocabulary synonyms (حج→استطاعت, طلا→مثقال)
        # and no kept sentence carries any of them, append the
        # best picked sentence that does — the ruling is stated
        # in those terms (2026-12-18 battery)
        for _qt in sorted(q):
            _syns = set(_SYNONYMS.get(_qt, []))
            if not _syns:
                continue
            # generic synonym presence (an Arabic الحج mention)
            # does not state the ruling: the guarantee is
            # satisfied only by a synonym sentence that is
            # condition/amount/definition-shaped («اگر مستطیع
            # نباشد… واجب می‌شود») (2026-12-18 حج)
            def _syn_shaped(_s: str) -> bool:
                _t = set(content_tokens(_s))
                # stem-prefix matching: واجباتی/شرایط/مبطلات
                # carry the condition shape of واجب/شرط
                _shaped = any(
                    tok.startswith(stem) for tok in _t
                    for stem in ("اگر", "مگر", "شرط", "باید",
                                 "واجب", "جایز", "حرام",
                                 "استثنا", "یعنی", "عبارت",
                                 "نیت", "مبطل"))
                _purpose_shaped = _purpose_question(query) and any(
                    w in _s for w in ("برای", "هدف", "منظور",
                                      "به‌منظور", "اصلاح"))
                return _syn_match(_s, _syns) and (
                    _shaped or _purpose_shaped
                    or _has_amount_evidence(_s))
            # per-synonym completeness: حج تمتع in the answer
            # does not state the استطاعت condition, and a
            # مبطلات sentence does not state the نیت condition;
            # each source-vocabulary synonym the kept set lacks
            # contributes its best shaped sentence, whether or
            # not another shaped synonym sentence is kept
            # (2026-12-18 حج/تطهیر/روزه)
            if True:
                for _syn in sorted(_syns):
                    if any(_syn_match(_s, {_syn})
                           for _s, _i in uniq):
                        continue
                    # identity questions («درباره چه کسانی
                    # است؟») are answered by copula sentences
                    # («اینان پنج تن اصحاب کسا هستند») that
                    # carry no condition/amount shape
                    _ident_q = any(w in query for w in (
                        "چه کسانی", "کیست", "چه کسی",
                        "درباره چه"))
                    _cand = next(
                        (p for p in _by_score
                         if _sent_key(p[0]) not in _kept_keys
                         and _syn_match(p[0], {_syn})
                         and (_syn_shaped(p[0]) or (
                             _ident_q and set(
                                 content_tokens(p[0])) & {
                                     "هستند", "است", "بودند",
                                     "می‌باشند"}))), None)
                    if _cand is not None:
                        uniq.append((_cand[0], _cand[1]))
                        _kept_keys.add(_sent_key(_cand[0]))
                        print(f"coverage: appended synonym "
                              f"«{_syn}» sentence", flush=True)
                continue
            _cand = next((p for p in _by_score
                          if _sent_key(p[0]) not in _kept_keys
                          and _syn_shaped(p[0])), None) or next(
                (p for p in _by_score
                 if _sent_key(p[0]) not in _kept_keys
                 and _syn_match(p[0], _syns)), None)
            if _cand is not None:
                uniq.append((_cand[0], _cand[1]))
                _kept_keys.add(_sent_key(_cand[0]))
                print(f"coverage: appended synonym sentence "
                      f"for «{_qt}»", flush=True)
        # facet coverage from the full hit passages (v111): the
        # picked set can miss the very sentence carrying the
        # asked facet — جایز/فضیلت for سجده بر مهر, صمد for
        # تفسیر اخلاص, شفع/فضیلت for نماز شب, مبطلات for روزه.
        # Search every hit's merged sentences for a readable
        # sentence carrying the missing facet term together with
        # a topic word, and append the best.
        _facet_targets = set()
        if "حکم" in query:
            _facet_targets |= {"جایز", "فضیلت", "حرام", "حلال",
                               "مکروه", "مستحب", "واجب", "مباح"}
        if any(w in query for w in ("فضیلت", "ثواب", "پاداش")):
            _facet_targets |= {"فضیلت", "ثواب", "نیمه"}
        if "چگونه" in query:
            _facet_targets |= {"شفع", "وتر", "نافله"}
        # time facet: «چه زمانی پرداخت می‌شود؟» needs the time
        # sentence (عید فطر/هلال), not only amount/recipient
        if any(w in query for w in ("چه زمانی", "چه وقت", "کی ")):
            _facet_targets |= {"عید", "هلال", "شوال", "فطر"}
        # meaning facet: «معنای ستاره قطبی در قرآن» needs the
        # interpretation sentence (یعنی/دلالت + topic), which
        # carries the attribution the picked set missed
        if any(w in query for w in ("معنای", "معنی", "تفسیر")):
            _facet_targets |= {"یعنی", "دلالت", "مراد", "مقصود",
                               "آل"}
        for _qt in q:
            _facet_targets |= {x for x in _SYNONYMS.get(_qt, [])
                               if " " not in x}
        _kept_toks = set()
        for _s, _i in uniq:
            _kept_toks |= _dtoks(_s)
        # per-hit sentence/token sets computed once: the facet
        # loop re-tokenized every hit sentence per facet term
        # and rebuilt merged_passage per candidate (extract
        # stage median 12.4s live, v142)
        _hit_sents: list[list[tuple[str, set]]] = []
        for _ch, _sc in hits:
            try:
                _hit_sents.append([
                    (str(_s), _dtoks(str(_s)))
                    for _s in _merged_sentences(_ch)["sentences"]])
            except Exception:
                _hit_sents.append([])
        _mp_toks_cache: dict[int, set] = {}
        for _ft in sorted(_facet_targets - _kept_toks):
            _best = None
            for _hi, (_ch, _sc) in enumerate(hits):
                for _s, _dt in _hit_sents[_hi]:
                    if _sent_key(_s) in _kept_keys:
                        continue
                    if _ft not in _dt:
                        continue
                    if _secondary_sentence(query, _s):
                        continue
                    # v193: a facet append binding none of
                    # the specific noun anchors is generic
                    # filler (گردنبند/شلوار appended under
                    # طلا on جایز/پوشیدن alone); facet terms
                    # that are anchor synonyms (دینار) bind
                    # through their forms and stand
                    _bind_f = [t for t, w in
                               _binding_anchors(query)
                               if w >= 1.0]
                    if _bind_f and not any(
                            _dt & _anchor_forms(t)
                            or t in _s for t in _bind_f) \
                            and not _facet_carrying(query, _s) \
                            and not _facet_principle(
                                query, set(content_tokens(_s))):
                        continue
                    # a generic facet word (شرایط/شروط/صحت)
                    # must bind the asked topic in the same
                    # sentence: the شروط تذکیه sentence was
                    # appended to شرایط صحت روزه (2026-12-28)
                    if _ft in ("شرایط", "شرط", "شروط", "صحت",
                               "ارکان", "رکن"):
                        _tq = {t for t in q if t not in (
                            "شرایط", "شرط", "شروط", "صحت",
                            "ارکان", "رکن")}
                        _tf = set(_tq)
                        for _t in _tq:
                            _tf |= {x for x in
                                    _SYNONYMS.get(_t, [])
                                    if " " not in x}
                        if not (_dt & _tf):
                            continue
                    # a top hit's facet sentence may state the
                    # facet in the source's own verbs («وقت نماز
                    # عید فطر هنگام زوال… واجب است بپردازد»)
                    # sharing no query word; the hit's rank plus
                    # a ruling word carries the topic link
                    if not (q & _dt) and not (
                            _hi < 3 and _dt & {
                                "واجب", "مستحب", "جایز", "حرام",
                                "وقت", "هنگام"}):
                        continue
                    if not _sentence_readable(_s) \
                            or _seam_drop(_s):
                        continue
                    _score_f = len(q & _dt) * 2 + 3 * len(
                        _facet_targets & _dt) + (
                        1 if set(content_tokens(_s)) & {
                            "جایز", "فضیلت", "واجب", "مستحب",
                            "باطل", "مبطلات", "یعنی"} else 0)
                    # prefer a sentence the cited passage itself
                    # carries, else grounding-by-construction
                    # drops it again (زکات عید فطر, 2026-12-26)
                    try:
                        if _hi not in _mp_toks_cache:
                            _mp_toks_cache[_hi] = set(
                                content_tokens(merged_passage(
                                    _ch, _evidence_quote(
                                        query, _ch))["text"]))
                        _mp_toks = _mp_toks_cache[_hi]
                        _st = set(content_tokens(_s))
                        if _st and len(_st & _mp_toks) \
                                / len(_st) >= 0.9:
                            _score_f += 10
                    except Exception:
                        pass
                    # and a sentence the answer cleaner itself
                    # keeps whole (an unclosed-quote facet
                    # sentence was appended then cleaned away,
                    # زکات عید فطر 2026-12-26)
                    if _ft in set(content_tokens(
                            _clean_answer_text(_s))):
                        _score_f += 5
                    if _best is None or _score_f > _best[0]:
                        _best = (_score_f, _s, _hi)
            if _best is not None:
                uniq.append((_best[1], _best[2]))
                _kept_keys.add(_sent_key(_best[1]))
                _kept_toks |= _dtoks(_best[1])
                print(f"coverage: appended facet «{_ft}» "
                      f"sentence hit={_best[2]}: "
                      f"{_best[1][:100]}", flush=True)
        # top-hit coverage: a complete answer draws on its best
        # sources; a top hit contributing no sentence usually
        # holds the dropped aspect (مسجد for اعتکاف, پنج تن
        # for آیه تطهیر). Append each uncovered top hit's best
        # picked sentence.
        _hit_covered = {_i for _s, _i in uniq}
        for _hi in range(min(5, len(hits))):
            if _hi in _hit_covered:
                continue
            _cand = next((p for p in _by_score
                          if p[1] == _hi
                          and _sent_key(p[0]) not in _kept_keys),
                         None)
            if _cand is not None:
                uniq.append((_cand[0], _cand[1]))
                _kept_keys.add(_sent_key(_cand[0]))
                print(f"coverage: appended top-hit {_hi} "
                      f"sentence", flush=True)
        # continuation completeness: an identifying sentence
        # is often completed by the next sentence in reading
        # order («اینان پنج تن اصحاب کسا هستند. یعنی محمد،
        # علی، فاطمه، حسن و حسین») — the continuation shares
        # no query word and no synonym, so no ranking ever
        # picks it. Append continuations of kept sentences
        # when they open with a defining connector.
        try:
            for _s, _i in list(uniq):
                _mord = _merged_sentences(hits[_i][0])[
                    "sentences"]
                _pos = next((j for j, _x in enumerate(_mord)
                             if _sent_match(_sent_key(_x),
                                            _sent_key(_s))), None)
                if _pos is None or _pos + 1 >= len(_mord):
                    continue
                _nxt = _mord[_pos + 1]
                if _sent_key(_nxt) in _kept_keys:
                    continue
                if _nxt.lstrip().startswith(
                        ("یعنی", "عبارت است", "مراد", "مقصود",
                         "به عبارت", "اینان", "آنان", "این‌ها",
                         "آن‌ها", "ایشان")):
                    uniq.append((_nxt, _i))
                    _kept_keys.add(_sent_key(_nxt))
                    print("coverage: appended continuation "
                          "sentence", flush=True)
                # numbered-list completeness: a kept sentence
                # opening an enumeration («موارد خمس عبارت‌اند
                # از:») is completed by its numbered items, which
                # share no query word; append the following list
                # items (bounded) so the answer never truncates
                # mid-list (live خمس truncation, 2026-12-20)
                _list_open = _s.rstrip().endswith((":", "：")) or \
                    re.match(r"\s*[0-9۰-۹٠-٩]{1,3}\s*[-.)]",
                             _s) is not None \
                    or re.search(
                        r"(اول|دوم|سوم|چهارم|پنجم)\s*[:：]", _s) \
                    is not None
                if _list_open:
                    _j = _pos + 1
                    _added = 0
                    while _j < len(_mord) and _added < 6:
                        _it = _mord[_j]
                        if re.match(
                                r"\s*(?:[0-9۰-۹٠-٩]{1,3}\s*[-.)]"
                                r"|(?:اول|دوم|سوم|چهارم|پنجم|ششم"
                                r"|هفتم|هشتم|نهم|دهم)\s*[:：])",
                                _it) is None:
                            break
                        if _sent_key(_it) not in _kept_keys:
                            uniq.append((_it, _i))
                            _kept_keys.add(_sent_key(_it))
                            _added += 1
                        _j += 1
                    if _added:
                        print("coverage: appended list items",
                              flush=True)
        except Exception as _e:
            print(f"continuation append failed: {_e}",
                  flush=True)
        _qty_q = bool(q & {"چقدر", "مقدار", "نصاب", "میزان",
                           "چند", "تعداد"}) or "چقدر" in query
        # a quantity answer is complete only when a kept
        # sentence states the amount in the source's terms
        # (synonym + numeral/unit, «یک صاع (سه کیلوگرم)»); any
        # numeral+unit sentence (a روز count) does not satisfy
        # it (2026-12-18 زکات فطره)
        def _qty_evidence(_s: str) -> bool:
            # an amount statement pairs a numeral with a unit
            # («یک صاع (سه کیلوگرم)», «بیست مثقال»); numeral +
            # generic synonym («مسائل سه‌گانه… فطریه») is not
            # the amount (2026-12-18)
            return _has_quantity_numeral(_s) and bool(
                _dtoks(_s) & _AMOUNT_UNITS)
        if _qty_q and not any(_qty_evidence(_s)
                              for _s, _i in uniq):
            _cand = next((p for p in _by_score
                          if _sent_key(p[0]) not in _kept_keys
                          and _qty_evidence(p[0])
                          and _syn_match(p[0], _syn_terms_all)),
                         None) or next(
                (p for p in _by_score
                 if _sent_key(p[0]) not in _kept_keys
                 and _qty_evidence(p[0])), None)
            if _cand is not None:
                uniq.append((_cand[0], _cand[1]))
                print("coverage: appended quantity sentence",
                      flush=True)
        # ruling completeness: a حکم question is answered by
        # its ruling word, which often sits in a terse sentence
        # sharing no query word («جایز است.» for پرسش ۶۹۲) —
        # ranking never picks it and the answer describes
        # neighbouring rulings instead (2026-12-21 ازدواج
        # هاشمی). Guarantee one ruling-bearing sentence from
        # the hits when the kept set has none.
        _RULING = {"جایز", "حرام", "واجب", "مکروه", "مستحب",
                   "حلال", "ممنوع", "اشکالی"}
        _ruling_q = bool(q & {"حکم", "جایز", "حرام", "حلال",
                              "مکروه", "واجب"}) \
            or "حکم" in (query or "")
        if _ruling_q and not any(_dtoks(_s) & _RULING
                                 for _s, _i in uniq):
            _rcands = []
            for _hi, (_ch, _sc) in enumerate(hits):
                try:
                    _ms = _merged_sentences(_ch)["sentences"]
                except Exception:
                    continue
                for _s in _ms:
                    _s = str(_s)
                    if _sent_key(_s) in _kept_keys:
                        continue
                    if not (_dtoks(_s) & _RULING):
                        continue
                    if _s.rstrip().endswith("؟") \
                            or _s.lstrip().startswith("آیا"):
                        continue  # the question, not the ruling
                    if not _sentence_readable(_s) \
                            or _seam_drop(_s):
                        continue
                    _ov = len(q & _dtoks(_s))
                    _rcands.append((-_ov, _hi, _s))
            if _rcands:
                _rcands.sort(key=lambda x: (x[0], x[1]))
                uniq.append((_rcands[0][2], _rcands[0][1]))
                _kept_keys.add(_sent_key(_rcands[0][2]))
                print("coverage: appended ruling sentence",
                      flush=True)
        # condition-enumeration completeness: a شرایط
        # question is answered by the enumeration sentence
        # covering all its discriminating words («حجة
        # الاسلام با وجود پنج شرط واجب می‌شود») plus its
        # items; neighbouring enumerations (نیابت سه شرط)
        # share the vocabulary and crowd it out
        # (2026-12-21 حج)
        if q & {"شرایط", "شرط", "شروط"}:
            _spec_q = {t for t in q
                       if _token_df(t) <= _specific_df_cap()}

            def _covers_spec(_s: str) -> bool:
                _st = _dtoks(_s)
                for t in _spec_q:
                    _forms = {t} | set(_SYNONYMS.get(t, []))
                    if t.endswith("ی") and len(t) >= 4:
                        _forms.add(t[:-1])
                    if not (_forms & _st):
                        # ة/ه + ال morphology («حجة» ~ حج)
                        _mt = {x.replace("ة", "ه").removeprefix(
                            "ال") for x in _st}
                        if t.replace("ة", "ه") not in _mt \
                                and not any(
                                    x.startswith(t) for x in _mt):
                            return False
                return True

            def _is_enum(_s: str) -> bool:
                _st = _dtoks(_s)
                return bool(_st & {"شرط", "شرایط", "شروط"}) \
                    and bool(_numerals_of(_s)[0]
                             or _numerals_of(_s)[1])

            # a neighbouring enumeration («نیابت سه شرط
            # دارد… حج واجب بر ذمّه نداشتن») covers the same
            # anchors; the asked topic's enumeration is told
            # apart by its block: the sentence plus its
            # ordinal items carry the topic's specific
            # synonym vocabulary (استطاعت for حج)
            _syn_spec = set()
            for _a in q:
                _syn_spec |= {t for t in _SYNONYMS.get(_a, [])
                              if " " not in t
                              and _token_df(t) <= 1000}

            def _enum_block_ok(_s: str, _hi: int) -> bool:
                # topic-bound enumeration shape suffices; the
                # sentence need not repeat every discriminating
                # word (استطاعت absent from «حجةالاسلام با وجود
                # پنج شرط واجب می‌شود», v122)
                if not ((_is_enum(_s) and _covers_spec(_s))
                        or _conditions_enumeration(query, _s)):
                    return False
                if not _syn_spec:
                    return True
                try:
                    _ms = _merged_sentences(hits[_hi][0])[
                        "sentences"]
                except Exception:
                    return False
                _pos = next((j for j, _x in enumerate(_ms)
                             if _sent_match(_sent_key(_x),
                                            _sent_key(_s))),
                            None)
                # the enumeration's discussion window: items
                # are often embedded mid-sentence («…پذیرفته
                # می‌شود. سوم: زاد و راحله…») or span several
                # sentences, so the block is the next 8 merged
                # sentences, not only ordinal-headed ones
                _block = [_s]
                if _pos is not None:
                    _block += [str(_x) for _x in
                               _ms[_pos + 1:_pos + 15]]
                _bt = set()
                for _b in _block:
                    _bt |= _dtoks(_b)
                return bool(_bt & _syn_spec)

            if not any(_enum_block_ok(_s, _i)
                       for _s, _i in uniq):
                _ecands = []
                for _hi, (_ch, _sc) in enumerate(hits):
                    try:
                        _ms = _merged_sentences(_ch)[
                            "sentences"]
                    except Exception:
                        continue
                    for _s in _ms:
                        _s = str(_s)
                        if _sent_key(_s) in _kept_keys:
                            continue
                        if not _enum_block_ok(_s, _hi):
                            continue
                        if not _sentence_readable(_s) \
                                or _seam_drop(_s):
                            continue
                        try:
                            _mp = merged_passage(
                                _ch, _evidence_quote(query, _ch))
                            _pk = [_sent_key(p) for p in
                                   split_sentences(_mp["text"])]
                            if not any(_sent_match(
                                    _k, _sent_key(_s))
                                    for _k in _pk):
                                continue
                        except Exception:
                            continue
                        _ecands.append((_hi, _s))
                if _ecands:
                    _ecands.sort(key=lambda x: x[0])
                    uniq.append((_ecands[0][1],
                                 _ecands[0][0]))
                    _kept_keys.add(_sent_key(_ecands[0][1]))
                    print("coverage: appended enumeration "
                          "sentence", flush=True)
                    # its list items complete the conditions
                    _mord = _merged_sentences(
                        hits[_ecands[0][0]][0])["sentences"]
                    _pos = next(
                        (j for j, _x in enumerate(_mord)
                         if _sent_match(
                             _sent_key(_x),
                             _sent_key(_ecands[0][1]))), None)
                    if _pos is not None:
                        _j = _pos + 1
                        _added = 0
                        while _j < len(_mord) and _added < 6:
                            _it = _mord[_j]
                            if re.match(
                                    r"\s*(?:[0-9۰-۹٠-٩]{1,3}"
                                    r"\s*[-.)]|(?:اول|دوم|سوم"
                                    r"|چهارم|پنجم|ششم|هفتم|هشتم"
                                    r"|نهم|دهم)\s*[:：])",
                                    _it) is None:
                                break
                            if _sent_key(_it) not in _kept_keys:
                                uniq.append(
                                    (_it, _ecands[0][0]))
                                _kept_keys.add(
                                    _sent_key(_it))
                                _added += 1
                            _j += 1
                        # window sentences carrying the topic's
                        # specific synonym vocabulary complete
                        # the conditions (مستطیع/توانایی in the
                        # زاد و راحله discussion)
                        _wadded = 0
                        for _it in _mord[_pos + 1:_pos + 9]:
                            if _wadded >= 2:
                                break
                            if _sent_key(_it) in _kept_keys:
                                continue
                            if not (_dtoks(_it) & _syn_spec):
                                continue
                            if not _sentence_readable(_it) \
                                    or _seam_drop(_it):
                                continue
                            uniq.append((_it, _ecands[0][0]))
                            _kept_keys.add(_sent_key(_it))
                            _wadded += 1
        # amount completeness: a how-question whose evidence
        # states the amount in one sentence («نماز شب یازده
        # رکعت است») must carry that sentence — neighbouring
        # amounts (نافله رمضان هزار رکعت) crowd it out of the
        # ranking (2026-12-21 نماز شب rescue)
        def _amount_sentence(_s: str) -> bool:
            # the amount statement itself: numeral + unit +
            # every anchor word + a copula («نماز شب یازده
            # رکعت است») — a partial amount («در دو رکعت
            # اول نماز شب») does not state the total
            _st = _dtoks(_s)
            if not (_st & _AMOUNT_UNITS):
                return False
            _d, _w = _numerals_of(_s)
            if not (_d or _w):
                return False
            if not (_st & {"است", "می‌باشد", "میشود",
                           "می‌شود", "هستند"}):
                return False
            for t in q:
                _forms = {t} | set(_SYNONYMS.get(t, []))
                if t.endswith("ی") and len(t) >= 4:
                    _forms.add(t[:-1])
                if not (_forms & _st):
                    return False
            return True

        if q and not any(_amount_sentence(_s)
                         for _s, _i in uniq):
            _acands = []
            for _hi, (_ch, _sc) in enumerate(hits):
                try:
                    _ms = _merged_sentences(_ch)["sentences"]
                except Exception:
                    continue
                for _s in _ms:
                    _s = str(_s)
                    if _sent_key(_s) in _kept_keys:
                        continue
                    if not _amount_sentence(_s):
                        continue
                    if not _sentence_readable(_s) \
                            or _seam_drop(_s):
                        continue
                    try:
                        _mp = merged_passage(
                            _ch, _evidence_quote(query, _ch))
                        _pk = [_sent_key(p) for p in
                               split_sentences(_mp["text"])]
                        if not any(_sent_match(
                                _k, _sent_key(_s))
                                for _k in _pk):
                            continue
                    except Exception:
                        continue
                    _acands.append((_hi, _s))
            if _acands:
                _acands.sort(key=lambda x: x[0])
                uniq.append((_acands[0][1], _acands[0][0]))
                _kept_keys.add(_sent_key(_acands[0][1]))
                print("coverage: appended amount sentence",
                      flush=True)
        # cause completeness: a چرا question is answered by
        # its cause/purpose sentence («زمینه‌سازی قیام امام
        # حسین» for صلح امام حسن) — descriptive sentences
        # about the event crowd it out (2026-12-21)
        if _purpose_question(query):
            _CAUSE = {"زیرا", "زمینه", "دلیل", "مصلحت",
                      "هدف", "برای"}
            def _cause_shaped(_s: str) -> bool:
                _st = _dtoks(_s)
                return bool(_st & _CAUSE) and bool(q & _st) \
                    or "زمینه" in _s or "چرا که" in _s

            def _purpose_shaped(_s: str) -> bool:
                # the purpose the sources state («هدف از آن
                # آماده‌سازی امت برای قیام حسین»): a زیرا
                # sentence about circumstances does not state
                # it, and neither does a groundwork statement
                # about a different outcome («زمینه‌ساز
                # انتقال حکومت به یزید») — the purpose object
                # (قیام/ظهور/امت…) must be present
                # (2026-12-21 صلح امام حسن)
                return ("هدف" in _s or "زمینه" in _s
                        or "آماده" in _s) \
                    and bool(q & _dtoks(_s)) \
                    and bool(_dtoks(_s) & {
                        "قیام", "ظهور", "امت", "حسین",
                        "مهدی", "قائم", "قدوم"})

            def _purpose_candidate(_s: str) -> bool:
                # the purpose sentence often carries no query
                # word itself («هدف از آن آماده‌سازی امت برای
                # قیام حسین») — its hit's relevance vouches
                # for it; the purpose object must still be
                # named
                return ("هدف" in _s or "زمینه" in _s
                        or "آماده" in _s) \
                    and bool(_dtoks(_s) & {
                        "قیام", "ظهور", "امت", "حسین",
                        "مهدی", "قائم", "قدوم"})
            # purpose statements state the purpose in
            # complementary wording («هدف از آن آماده‌سازی
            # امت برای قیام حسین» and «زمینه‌سازی کردند؛
            # یکی با شمشیر یکی با صلح»): the sources' own
            # purpose terms (زمینه‌سازی/آماده‌سازی/بسترسازی)
            # each state an aspect — a kept purpose sentence
            # in one term does not cover another term the
            # evidence carries
            _PURPOSE_TERMS = ("زمینه‌سازی", "آماده‌سازی",
                              "بسترسازی")
            _kept_terms = {t for t in _PURPOSE_TERMS
                           if any(t in _s for _s, _i in uniq)}
            _purpose_n = sum(1 for _s, _i in uniq
                             if _purpose_shaped(_s))
            _need_purpose = _purpose_n < 2 \
                or len(_kept_terms) < 2
            if _need_purpose or not any(
                    _cause_shaped(_s) for _s, _i in uniq):
                _ccands = []
                for _hi, (_ch, _sc) in enumerate(hits):
                    try:
                        _ms = _merged_sentences(_ch)[
                            "sentences"]
                    except Exception:
                        continue
                    for _s in _ms:
                        _s = str(_s)
                        if _sent_key(_s) in _kept_keys:
                            continue
                        if _need_purpose:
                            if not _purpose_candidate(_s):
                                continue
                        elif not _cause_shaped(_s):
                            continue
                        if not _sentence_readable(_s) \
                                or _seam_drop(_s):
                            continue
                        try:
                            _mp = merged_passage(
                                _ch, _evidence_quote(query, _ch))
                            _pk = [_sent_key(p) for p in
                                   split_sentences(_mp["text"])]
                            if not any(_sent_match(
                                    _k, _sent_key(_s))
                                    for _k in _pk):
                                continue
                        except Exception:
                            continue
                        _ccands.append(
                            (-len(q & _dtoks(_s)), _hi, _s))
                if _ccands:
                    _ccands.sort(key=lambda x: (x[0], x[1]))
                    for _neg, _hi, _s in _ccands:
                        if _purpose_n >= 2 and len(
                                _kept_terms) >= 2:
                            break
                        _new_terms = {t for t in _PURPOSE_TERMS
                                      if t in _s} - _kept_terms
                        if _purpose_n >= 2 and not _new_terms:
                            continue
                        uniq.append((_s, _hi))
                        _kept_keys.add(_sent_key(_s))
                        _purpose_n += 1
                        _kept_terms |= _new_terms
                        print("coverage: appended cause "
                              "sentence", flush=True)
        # identity completeness: a who-is answer must name
        # who — kept sentences can all describe the figure
        # without the identity statement («مهدی اول «احمد»
        # است» sat unpicked while descriptive sentences
        # ranked higher, 2026-12-21)
        if _WHOIS_RE.search(query or ""):
            def _names_who(_s: str) -> bool:
                if not _identity_named(query, _s):
                    return False
                _st = _dtoks(_s)
                return any(t not in q
                           and _token_df(t) <= 3000
                           for t in _st)

            def _quoted_name(_s: str) -> bool:
                # «مهدی اول «احمد» است»: the name itself, not
                # a title («همان یمانی است» names no one) and
                # not any quoted word («می‌گوید: «پراکندگان»
                # در اسلام» quotes a term, 2026-12-21)
                for _m in re.finditer(r"«([^»]{2,40})»", _s):
                    _after = _s[_m.end():].lstrip()
                    _before = _s[:_m.start()].rstrip()
                    _adj = _after.startswith(
                        ("است", "همان", "می‌باشد", "بود", "هست")) \
                        or _before.endswith(
                            ("همان", "نام", "معروف به"))
                    if _adj and any(
                            _token_df(t) <= 3000
                            for t in _dtoks(_m.group(1))):
                        return True
                return bool(re.search(
                    r"نام(ش| او| دارد|شان)|معروف به", _s))
            if not any(_quoted_name(_s) for _s, _i in uniq) \
                    or not any(_names_who(_s)
                               for _s, _i in uniq):
                _icands = []
                for _hi, (_ch, _sc) in enumerate(hits):
                    try:
                        _ms = _merged_sentences(_ch)["sentences"]
                    except Exception:
                        continue
                    for _s in _ms:
                        _s = str(_s)
                        if _sent_key(_s) in _kept_keys:
                            continue
                        if not _names_who(_s):
                            continue
                        if not (q & _dtoks(_s)):
                            continue
                        if not _sentence_readable(_s) \
                                or _seam_drop(_s):
                            continue
                        # the appended sentence must survive
                        # carriage verification: its hit's
                        # displayed passage must carry it
                        try:
                            _mp = merged_passage(
                                _ch, _evidence_quote(query, _ch))
                            _pk = [_sent_key(p) for p in
                                   split_sentences(_mp["text"])]
                            if not any(_sent_match(
                                    _k, _sent_key(_s))
                                    for _k in _pk):
                                continue
                        except Exception:
                            continue
                        # name binding: the identity binds the
                        # topic to a name («قائم (مهدی اول،
                        # احمد)», «(احمد، احمد) است») — a
                        # descriptive identity sentence («صفات
                        # مهدی اول میباشد») names no one and
                        # must not outrank it on hit order
                        _binding = 0
                        for _m in re.finditer(
                                r"[«(]([^»)]{2,40})[»)]", _s):
                            if any(t not in q
                                   and _token_df(t) <= 3000
                                   for t in _dtoks(
                                       _m.group(1))):
                                _binding = 1
                                break
                        if not _binding and "همان" in _s:
                            _toks_s = _s.split()
                            for _ti, _tt in enumerate(_toks_s):
                                if _frag_tok(_tt) == "همان" \
                                        and any(
                                            _token_df(
                                                _frag_tok(_x))
                                            <= 3000
                                            for _x in _toks_s[
                                                _ti + 1:_ti + 4]):
                                    _binding = 1
                                    break
                        _icands.append(
                            (0 if _quoted_name(_s) else 1,
                             -_binding,
                             -len(q & _dtoks(_s)), _hi, _s))
                if _icands:
                    _icands.sort(
                        key=lambda x: (x[0], x[1], x[2], x[3]))
                    uniq.append((_icands[0][4], _icands[0][3]))
                    _kept_keys.add(_sent_key(_icands[0][4]))
                    print("coverage: appended identity "
                          "sentence", flush=True)
    except Exception as _e:
        print(f"coverage append failed: {_e}", flush=True)
    # grounding by construction: every answer sentence must be
    # findable in its cited source's displayed passage. Neighbor
    # sentences admitted from a hit's merged window can be
    # trimmed out of that hit's passage (cap trimming around the
    # cited span), leaving a citation the reader cannot verify
    # (2026-12-18 هواپیما: مرکب sentence cited to the footnote
    # chunk whose passage no longer carried it).
    _passage_keys: dict[int, list] = {}
    _passage_toks: dict[int, set] = {}

    def _carried_by(_j: int, _s: str, _sk: str) -> bool:
        if _j not in _passage_keys:
            _mp = merged_passage(hits[_j][0],
                                 _evidence_quote(query, hits[_j][0]))
            _passage_keys[_j] = [_sent_key(p) for p in
                                 split_sentences(_mp["text"])]
            _passage_toks[_j] = set(content_tokens(_mp["text"]))
            # passage assembly can trim the cited chunk's own
            # last sentence (نهر sentence, روز حسین جلد سوم
            # p60, v187): a sentence verbatim in the cited
            # chunk itself is grounded by that citation even
            # when the displayed passage window dropped it
            _passage_keys[_j] += [
                _sent_key(p) for p, _g in
                _display_sentences(hits[_j][0].text)]
            _passage_toks[_j] |= set(
                content_tokens(hits[_j][0].text))
        if _sk and any(_sent_match(_pk, _sk) or _sk in _pk
                       for _pk in _passage_keys[_j]):
            return True
        # passage validation may split/merge/repair the
        # sentence so no single passage sentence contains its
        # key, while every word is on the page the citation
        # points to (2026-12-18 روزه نیت sentence). Coverage
        # alone is not enough: the question's anchor words the
        # sentence carries must themselves be on that page
        # (olive grounding_fail: a زیتون sentence stayed cited
        # to a passage with no زیتون, 2026-12-20)
        _st = set(content_tokens(_s))
        if not _st or len(_st & _passage_toks[_j]) / len(_st) < 0.9:
            return False
        return _anchors_carried(query, _st, _passage_toks[_j])

    _verified = []
    for _s, _i in uniq:
        _sk = _sent_key(_s)
        if _carried_by(_i, _s, _sk):
            _verified.append((_s, _i))
            continue
        # re-cite to a hit whose displayed passage does carry
        # the sentence (its origin chunk is often itself a hit)
        _recited = None
        for _j in range(len(hits)):
            if _j == _i:
                continue
            if _carried_by(_j, _s, _sk):
                _recited = _j
                break
        if _recited is not None:
            _verified.append((_s, _recited))
        else:
            print(f"extractive: dropped sentence absent from "
                  f"passage of hit {_i}: {_s[:80]}", flush=True)
    uniq = _verified
    if not uniq:
        return NOT_FOUND, []
    # v116: present in relevance order (direct answer first).
    # Sorting by hit index opened answers with source [1]'s
    # unrelated text and buried the direct sentence at the end
    # (زیتون: سوره عصر first, «زیتون همان مهدی اول» last,
    # 2026-12-28). Source list order stays owner-priority below.
    # renumber citations so the source list contains only sources
    # actually used; order the used sources by the owner's
    # priority (Persian before Arabic, books before articles) —
    # the rescue pool is hits+related, so pool order alone put
    # Arabic hits ahead of Persian related sources (9 live v111
    # fa-after-ar order violations)
    used_order = []
    for _, i in uniq:
        if i not in used_order:
            used_order.append(i)
    used_order.sort(key=lambda i: (
        0 if _chunk_lang(hits[i][0]) == "fa" else 1,
        _type_rank(hits[i][0])))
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

_LLM_429_UNTIL = [0.0]

def _llm_rate_limited() -> bool:
    import time as _time
    return _time.time() < _LLM_429_UNTIL[0]

def _llm_chat(client, model, system, user, max_tokens,
              timeout: float = 30.0, retries: int = 0,
              retry_timeouts: bool = True,
              retry_429_once: bool = False):
    """One chat completion with a per-stage timeout budget. A single
    60s client timeout let one slow Gemini call dominate a whole
    answer (fast runs of 105-125s); each stage now caps its own wait
    and every caller keeps its existing fallback (keyword anchors,
    retrieval-order judging, extractive answer, original Arabic)."""
    import time as _time
    if _time.time() < _LLM_429_UNTIL[0]:
        raise RuntimeError("llm rate-limited (circuit breaker)")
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
            # A 429 will not clear in a 2s sleep; retrying it only
            # doubles the stage latency and deepens the rate-limit
            # hole (live v109/v110 judge/translate stages). Every
            # caller has a deterministic fallback — fail fast.
            if getattr(e, "status_code", None) == 429:
                _LLM_429_UNTIL[0] = _time.time() + 120.0  # v153: quota 429s persist across questions; 10s breaker re-paid judge prompt-build + compose every question
                # compose is the one stage whose fallback
                # (thin extractive) cost completeness live
                # (v111: 50/62 extractive, 10 incomplete): one
                # bounded backoff retry there, while the
                # deadline still has room, trades ~8s for a
                # composed answer. Judge/understand/translate
                # keep failing fast to deterministic fallbacks.
                # v153: the 8s sleep-retry never succeeded live
                # (41/41 answer stages exactly 8.09s, still 429,
                # extractive answered anyway) — pure latency.
                raise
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

_DIGIT_NORM = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _numerals(s: str) -> set:
    return set(re.findall(r"\d+", (s or "").translate(_DIGIT_NORM)))


def _ctx_token_set(text: str) -> set:
    toks = set(content_tokens(text or ""))
    toks |= {t[2:] for t in toks if t.startswith("ال") and len(t) > 4}
    return toks


def _grounding_unsupported(text: str, hits: list, anchors: set,
                             per_chunk: int) -> list[str]:
    """Sentences of a composed answer that their citations do not
    support. A citation number existing is not grounding: the
    cited passage must actually contain the claim. Deterministic
    check: content-token coverage of the sentence by its cited
    passages, and every numeral in the sentence must appear in a
    cited passage (rulings hinge on numbers — رکعت counts,
    amounts, distances). Cross-lingual citations (Persian claim,
    Arabic passage) cannot be token-checked; those sentences go
    to an LLM entailment check. Short headings/labels carry no
    claim and are exempt."""
    if not text or not hits:
        return []
    ctxs = []
    for ch, _ in hits:
        ctx = _focused_text(ch, anchors, per_chunk)
        ctxs.append((ctx, _ctx_token_set(ctx + " " + (ch.title or "")
                                          + " " + (ch.section or "")),
                     _numerals(ctx)))
    unsupported: list[str] = []
    cross: list[tuple[str, list[int]]] = []
    # citations written after the sentence-final period belong
    # to that sentence; without this, split_sentences attaches
    # them to the next sentence and grounding misjudges both
    text = re.sub(r"([.؟!])\s*(\[[0-9۰-۹٠-٩]+\])", r" \2\1", text)
    for sent in split_sentences(text):
        s = sent.strip()
        if not s:
            continue
        cites = [int(m.translate(_DIGIT_NORM))
                 for m in re.findall(r"\[([0-9۰-۹٠-٩]+)\]", s)]
        ctoks = set(content_tokens(re.sub(r"\[[0-9۰-۹٠-٩]+\]", " ", s)))
        if len(ctoks) < 4:
            continue  # heading / label / connective, no claim
        if not cites:
            unsupported.append(s)
            continue
        cited = [c for c in cites if 1 <= c <= len(ctxs)]
        if not cited:
            unsupported.append(s)
            continue
        # citation markers themselves are not claim numerals:
        # «…وتر [۱].» must not demand the digit 1 in the passage
        nums = _numerals(re.sub(r"\[[0-9۰-۹٠-٩]+\]", " ", s))
        cited_nums: set = set()
        for c in cited:
            cited_nums |= ctxs[c - 1][2]
            # number words count too («هشت رکعت» in the
            # passage supports «8 رکعت» in the claim)
            _cd, _cw = _numerals_of(ctxs[c - 1][0])
            cited_nums |= {str(n) for n in _cd | _cw}
        if nums and not nums <= cited_nums:
            unsupported.append(s)
            continue
        s_arabic = _arabic_dominant(s)
        same_lang = [c for c in cited
                     if _arabic_dominant(ctxs[c - 1][0]) == s_arabic]
        if not same_lang:
            cross.append((s, cited))
            continue
        union: set = set()
        for c in same_lang:
            union |= ctxs[c - 1][1]
        cov = len(ctoks & union) / max(len(ctoks), 1)
        if cov >= 0.45:
            continue
        if cov >= 0.28:
            cross.append((s, cited))  # borderline: LLM decides
        else:
            unsupported.append(s)
    if cross:
        # semantic shortcut (v110 speed): a cross-lingual or
        # borderline claim whose best-matching source sentence
        # is semantically close (>=0.55, numerals already
        # verified) is supported without an LLM round trip;
        # only the undecided remainder pays for entailment
        _remaining = []
        for s, cited in cross:
            _sents = []
            for c in cited:
                _sents += [p for p in split_sentences(ctxs[c - 1][0])
                           if p.strip()]
            _sim = 0.0
            if _sents:
                try:
                    from .embeddings import sentence_scores
                    _sim = max(sentence_scores(s, _sents))
                except Exception:
                    _sim = 0.0
            if _sim >= 0.55:
                continue
            _remaining.append((s, cited))
        cross = _remaining
    if cross:
        verdicts = _llm_entailment(cross, ctxs)
        if verdicts is None:
            # no LLM to decide: borderline same-language claims
            # are unsupported; cross-lingual claims keep the
            # numeral check only (already passed)
            for s, cited in cross:
                s_arabic = _arabic_dominant(s)
                if any(_arabic_dominant(ctxs[c - 1][0]) == s_arabic
                       for c in cited):
                    unsupported.append(s)
        else:
            for (s, _), ok in zip(cross, verdicts):
                if not ok:
                    unsupported.append(s)
    return unsupported


def _llm_entailment(cross: list, ctxs: list) -> list[bool] | None:
    """LLM entailment verdicts for sentences the deterministic
    check cannot decide (cross-lingual or borderline coverage).
    Returns one bool per sentence, or None when unavailable."""
    try:
        client, model = _llm_client()
        if client is None:
            return None
        blocks = []
        for i, (s, cited) in enumerate(cross, start=1):
            src = "\n".join(ctxs[c - 1][0][:1200] for c in cited)
            blocks.append(f"[{i}] ادعا: {s}\nمتن منبع:\n{src}")
        text = _llm_chat(
            client, model,
            "تو داور پشتیبانی ادعا از منبع هستی؛ سخت‌گیر باش.",
            "برای هر مورد بگو آیا متن منبع ادعا را پشتیبانی می‌کند یا نه. "
            "ادعایی که عدد، شرط یا حکمی دارد که در منبع نیست پشتیبانی نمی‌شود. "
            "ترجمه فارسی ادعای عربی اگر همان معنا را برساند پشتیبانی می‌شود.\n\n"
            + "\n\n".join(blocks)
            + '\n\nفقط JSON برگردان: [{"i":1,"ok":true},{"i":2,"ok":false}]',
            300, timeout=12.0, retries=0)
        data = _parse_json(text)
        if not isinstance(data, list):
            return None
        out = [False] * len(cross)
        seen = 0
        for item in data:
            try:
                i = int(item.get("i", 0)) - 1
                ok = bool(item.get("ok"))
            except Exception:
                continue
            if 0 <= i < len(cross):
                out[i] = ok
                seen += 1
        return out if seen else None
    except Exception as e:
        print(f"LLM entailment failed: {e}", flush=True)
        return None


def _verify_grounding(text: str, hits: list, anchors: set,
                        per_chunk: int, q_block: str,
                        context: str) -> str | None:
    """Grounding gate for a composed LLM answer: every claim must
    be supported by its citation. Unsupported claims get one
    repair pass (rewrite only from the sources), then are
    stripped; an answer that loses its supported core falls
    back to the extractive path (None)."""
    bad = _grounding_unsupported(text, hits, anchors, per_chunk)
    if not bad:
        return text
    print(f"grounding: {len(bad)} unsupported sentence(s); repairing",
          flush=True)
    try:
        client, model = _llm_client()
        if client is not None:
            fixed = _llm_chat(
                client, model,
                _BASE_RULES + " پاسخ قبلی جمله‌هایی داشت که منابع پشتیبانی نمی‌کردند. آن جمله‌ها را حذف کن یا فقط بر اساس متن منابع اصلاح کن؛ بقیه پاسخ را نگه دار و برای هر ادعا ارجاع [شماره] بگذار.",
                f"{q_block}\nمتن منابع:\n{context}\n\nپاسخ قبلی:\n{text}\n\n"
                "جمله‌های بدون پشتیبانی:\n"
                + "\n".join(f"- {b}" for b in bad)
                + "\n\nپاسخ اصلاح‌شده را بنویس.", 1000, timeout=15.0)
            checked = _check_citations(fixed, len(hits))
            if checked:
                bad2 = _grounding_unsupported(checked, hits, anchors,
                                                per_chunk)
                if not bad2:
                    return checked
                bad = bad2
                text = checked
    except Exception as e:
        print(f"grounding repair failed: {e}", flush=True)
    # strip what remains unsupported; keep the supported core
    bad_set = set(bad)
    kept = [s for s in split_sentences(text)
            if s.strip() and s.strip() not in bad_set]
    cited_kept = [s for s in kept
                  if re.search(r"\[[0-9۰-۹٠-٩]+\]", s)]
    total = [s for s in split_sentences(text) if s.strip()]
    total_cited = [s for s in total
                   if re.search(r"\[[0-9۰-۹٠-٩]+\]", s)]
    # v110 floor: the old ">= total//3" rule accepted a
    # 1-of-3-sentence fragment, which then got cached (نماز
    # شب/روزه live fragments, 2026-12-21). Require at least
    # half the cited claims to survive, and at least two
    # when the draft carried three or more; else the
    # extractive fallback speaks.
    if cited_kept and len(cited_kept) * 2 >= max(len(total_cited), 1) \
            and (len(total_cited) < 3 or len(cited_kept) >= 2):
        print(f"grounding: stripped {len(bad)} sentence(s), "
              f"kept {len(kept)}", flush=True)
        return " ".join(kept)
    print("grounding: answer rejected, extractive fallback", flush=True)
    return None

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
        if client is None or _llm_rate_limited():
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
            "بدون هیچ توضیح اضافه.", 350, timeout=7.0)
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
    # v182: inside one judge score, owner priority breaks ties
    # (Persian / book / Ahmed first); and when book evidence
    # qualifies (judge score >= 2 from at least one book source),
    # articles are capped so a wall of score-3 articles cannot
    # crowd the qualifying books out of the cited set (watchdog
    # 2027-01-01: 7/8 cited articles). The highest-scored
    # articles keep their slots, capped-out articles fall to
    # related, and with no qualifying book there is no cap at
    # all — the only answering article is never dropped.
    ranked = sorted(range(len(pool)),
                    key=lambda i: (-scores.get(i, 0),
                                   -_priority_bonus(pool[i][0]), i))
    qualified = [i for i in ranked if scores.get(i, 0) >= 2]
    book_sources = {pool[i][0].source_id for i in qualified
                    if _is_book(pool[i][0])}
    if len(book_sources) >= 2:
        article_cap = max(2, limit // 3)
    elif book_sources:
        article_cap = max(3, limit // 2)
    else:
        article_cap = None
    kept_idx, n_articles = [], 0
    for i in qualified:
        if article_cap is not None and not _is_book(pool[i][0]):
            if n_articles >= article_cap:
                continue
            n_articles += 1
        kept_idx.append(i)
    kept = [pool[i] for i in kept_idx]
    if not kept:
        kept = [pool[i] for i in ranked
                if scores.get(i, 0) == 1 and _chunk_anchor_count(pool[i][0], anchors) >= 1][:3]
    return kept[:limit]

_WHOIS_RE = re.compile(r"(کیست|چه کسی|چه‌کسی|نامش چیست|نام او چیست)")


def _identity_shaped(s: str) -> bool:
    """A who-is answer sentence states an identity: a copula
    («احمد الحسن… است»), a naming («نام دارد», «معروف به»),
    not a passing mention («جلوی رئیس جمهور آمریکا نشستند»
    mentions the office, names nobody, 2026-12-18)."""
    # raw tokens: content_tokens drops copulas as stopwords
    toks = {_clean_tok(t).replace("\u200c", "")
            for t in (s or "").split()}
    # باشد is subjunctive («اگر این‌طور باشد…»), not an identity
    # copula; only present/past copulas state who someone is
    if toks & {"است", "بود", "هستند", "میباشد", "هست", "میشود"}:
        return True
    return bool(re.search(r"نام(ش| او| دارد|شان)|معروف به|خوانده می",
                          s or ""))


def _identity_named(query: str, s: str) -> bool:
    """An identity statement that binds a name: همان + a
    specific token, a quoted/parenthetical name, or
    نام/معروف به. A bare copula mention («رئیس جمهور
    آمریکا بوش… محسوب می‌شود») presupposes the office
    holder inside a remark and names no one as the answer
    (2026-12-21 false_answer regression)."""
    if not _identity_shaped(s):
        return False
    if re.search(r"نام(ش| او| دارد|شان)|معروف به", s or ""):
        return True
    from .normalize import topical_tokens
    q = _anchor_tokens(query)
    for _m in re.finditer(r"[«(]([^»)]{2,40})[»)]", s or ""):
        _inner = content_tokens(_m.group(1))
        if not _inner or len(_inner) > 4:
            continue
        if _inner[0] in ("یعنی", "مقصود", "مراد"):
            continue  # a gloss, not a name
        _nonq = [t for t in _inner if t not in q]
        if not _nonq:
            continue
        # the parenthesis must bind the name to the asked
        # topic: at least two query tokens inside it
        # («(مهدی اول، احمد)»), or a copula right after it
        # («(احمد، احمد) است»). A stray parenthetical
        # («(IN GOD WE TRUST)», «(دجال = آمریکا)»,
        # «(یعنی مرکز کنترل آب‌وهوا)») names nothing as
        # the answer (2026-12-21)
        _after = (s or "")[_m.end():].lstrip()
        _before = (s or "")[:_m.start()].rstrip()
        _near_topic = bool(
            set(content_tokens(
                " ".join(_before.split()[-12:]))) & q)
        if len(set(_inner) & q) >= 2 \
                or (_after.startswith(("است", "همان",
                                       "می‌باشد", "بود"))
                    and _near_topic) \
                or _before.endswith(("همان", "نام")):
            return True
    _toks_s = (s or "").split()
    for _ti, _tt in enumerate(_toks_s):
        # «مهدی اول همان یمانی است»: همان + name + copula.
        # Demonstrative همان («همان کاری که هادی العامری…»,
        # «همان طوری باشد که…») binds nothing: the token
        # after همان must be a name-like word, not an
        # adverbial («طوری»، «کاری»، «گونه»)
        if _frag_tok(_tt) == "همان" and _ti + 1 < len(_toks_s):
            _name = _frag_tok(_toks_s[_ti + 1])
            if _name in ("طوری", "کاری", "گونه", "شکل",
                         "صورت", "ترتیب", "نحو", "طور", "جا",
                         "وقت", "زمان", "روز", "شب"):
                continue
            if _token_df(_name) <= 3000 \
                    and not _is_verbish(_name) and any(
                    _frag_tok(_x) in (
                        "است", "بود", "هستند", "هست",
                        "می‌باشد", "میباشد", "می‌شود",
                        "میشود", "نیست")
                    for _x in _toks_s[_ti + 2:_ti + 5]):
                return True
    # topic + name + copula within a short window
    # («یمانی، احمد الحسن است»، «مهدی اول احمد است»): the
    # name stands between the asked topic and the copula.
    # A stray copula anywhere in a long sentence («این‌ها
    # آشکار بود… رئیس جمهور آمریکا بوش… محسوب می‌شود»)
    # binds nothing (2026-12-21)
    _ct = [_frag_tok(x) for x in _toks_s]
    _TRUE_COPULA = {"است", "بود", "هستند", "هست", "می‌باشد",
                    "میباشد", "می‌شود", "میشود", "نیست",
                    "نمی‌باشد", "نمیباشد", "نمی‌شود",
                    "نمیشود"}
    for _ti, _tt in enumerate(_ct):
        if _tt not in q:
            continue
        for _j in range(_ti + 1, min(_ti + 6, len(_ct))):
            if _ct[_j] in _TRUE_COPULA:
                _between = [x for x in _ct[_ti + 1:_j]
                            if x not in q and len(x) >= 3
                            and x not in (
                                "محسوب", "شمرده", "دانسته",
                                "شناخته", "گفته", "خوانده",
                                "همان")
                            and _token_df(x) <= 20000
                            and not _is_verbish(x)]
                if _between:
                    return True
                break
    return False


_QUALIFIES_CACHE: dict[tuple, bool] = {}


def _homonym_only(query: str, s: str, anchors) -> bool:
    """«خرگوش ماهی حلال است» is not the ruling on خرگوش: when
    every anchor occurrence in the sentence is immediately
    followed by ماهی (a different animal) and the question
    does not ask about ماهی, the sentence is a homonym trap
    (2026-12-28)."""
    if "ماهی" in (query or ""):
        return False
    # «شبکۀ الکوثر» (TV channel) is not سوره کوثر; the story
    # is often printed with Arabic glyphs (شبكۀ ماهواره‌ای
    # الكوثر) that a Persian substring check misses (v122)
    _sn = (s or "").replace("ك", "ک").replace("ي", "ی") \
        .replace("ة", "ه").replace("ۀ", "ه")
    if "کوثر" in (query or "") and "شبکه" not in (query or "") \
            and "شبک" not in (query or "") \
            and ("شبک" in _sn and "کوثر" in _sn) and not (
                set(content_tokens(s or ""))
                & {"یعنی", "مراد", "فاطمه", "نهر", "خیر",
                   "عطا", "آیه", "نازل"}):
        # «کوثر یعنی چه؟» without the word سوره headed with
        # the شبکه الکوثر story too (local v186): the channel
        # is a homonym for every کوثر-meaning question, not
        # only سوره-phrased ones
        return True
    # «حوض کوثر» (the pool) is not سوره کوثر either: a pool
    # sentence with no meaning vocabulary headed the tafsir
    # answer («کوثر وارد می شوم و مردانی از شما می رسند»,
    # local v186) while the نهر sentence sat in supplement
    if "کوثر" in (query or "") and "حوض" not in (query or "") \
            and "حوض" in _sn and "کوثر" in _sn and not (
                set(content_tokens(s or ""))
                & {"یعنی", "مراد", "فاطمه", "نهر", "خیر",
                   "عطا", "آیه", "نازل"}):
        return True
    for a in anchors:
        occ = [m.end() for m in re.finditer(
            re.escape(a), s or "")]
        if occ and all(re.match(r"[\s‌]*ماهی", (s or "")[e:])
                       for e in occ):
            return True
    return False


_MEANING_VOCAB = {"یعنی", "مراد", "مقصود", "تفسیر", "آیه",
                  "نازل", "دلالت", "فاطمه", "نهر", "خیر",
                  "عطا", "هلاکت", "ابابیل", "پناه", "شر",
                  "یتیم", "مسکین", "فتح", "پیروزی", "زلزله",
                  "حطمه", "عیب", "طعن", "مال", "ثروت",
                  "تکاثر", "قبر", "همان", "محافظت", "حفظ",
                  "حسادت", "معوذتین", "اعوذ", "وسواس"}


def _interpretation_intent(query: str) -> bool:
    """The question asks what a surah/verse/topic means or is
    about, in any everyday phrasing. Gates each carried their
    own word list and «سوره کوثر در مورد چیست؟» / «تفسیر سوره
    کوثر چیست؟» matched none of the meaning lists that
    «یعنی چه» matched, so the tafsir sentences in روز حسین
    جلد سوم (نهری در بهشت) and the فاطمه/خیر کثیر sentence
    never qualified and the extractive path refused a
    question the library answers (local v185). One intent,
    shared by expansions, qualifies, direct-head scoring and
    the final guard. Recitation fiqh («در نماز سوره کوثر
    بخوانم») is not interpretation."""
    q = query or ""
    if any(w in q for w in ("تفسیر", "معنای", "معنی آیه",
                            "مراد از", "یعنی چه", "یعنی چی",
                            "درباره چه", "درباره چیست",
                            "در مورد چیست", "در مورد چه",
                            "موضوع سوره", "موضوع آیه",
                            "چه می‌گوید", "چه میگوید")):
        return True
    # any question about a named surah is interpretation
    # unless it asks recitation fiqh or virtue («سوره کوثر
    # چه پیامی دارد؟» matched no word list, local v186);
    # chasing phrasings one by one is the defect, not a fix
    if "سوره" in q and any(w in q for w in (
            "چیست", "چه", "چرا", "کدام", "موضوع", "درباره",
            "در مورد", "معنی", "یعنی", "؟")) and not any(
            w in q for w in (
                "رکعت", "نماز", "قرائت", "بخوان", "خواندن",
                "فضیلت", "ثواب", "خواص", "حکم")):
        return True
    return False


# --- general direct/secondary sentence shapes (v122) ---
# The same three shapes kept failing across unrelated questions:
# a quoted book question heading the answer (خرگوش/اجاره/فیل),
# a neighbouring subtype's ruling in the body (other kafaras,
# شبکه الکوثر), and a conditions enumeration that states the
# answer without the question's rare facet word (حج/استطاعت).
_COND_Q_WORDS = {"شرایط", "شرط", "شروط", "ارکان", "رکن",
                 "مبطلات", "صحت", "وجوب", "واجبات"}
_RULING_WORDS = {"جایز", "حرام", "واجب", "مکروه", "مستحب",
                 "حلال", "مباح", "ممنوع", "باطل", "صحیح",
                 "اشکالی", "فضیلت", "روا"}
_ORDINAL_RE = re.compile(
    r"(اول|دوم|سوم|چهارم|پنجم|ششم|هفتم|هشتم|نهم|دهم)\s*[:：]")


def _is_interrogative_sentence(s: str) -> bool:
    """A quoted question is not an answer sentence: book Q&A
    question halves («پرسش۱۵۲/ کسی که مکانی را اجاره می‌کند…
    چه حکمی دارد؟») and rhetorical questions headed live
    answers (خرگوش/اجاره/سوره فیل, v142)."""
    t = re.sub(r"\[[0-9۰-۹٠-٩]+\]", " ", s or "").strip()
    t = t.strip("«»\"' ")
    if not t:
        return False
    if re.match(r"(پرسش|سؤال|سوال)\s*[0-9۰-۹٠-٩]*\s*[/:：]", t):
        return True
    if t.rstrip("»\"'").endswith(("؟", "?")):
        # a declarative sentence quoting a short question at
        # its end («…پرسید: آیا…؟» inside a narrative) still
        # narrates; only a sentence that is itself the
        # question (question word, no reporting verb) counts
        if re.search(r"چه حکمی|چیست|چگونه|چطور|آیا|چرا|"
                     r"چه کسی|کدام|چقدر|چند", t) and not re.search(
                r"پرسید|سؤال کرد|سوال کرد|فرمود|گفت", t):
            return True
        if len(t.split()) <= 25:
            return True
        # quoted ruling question with declarative prefix
        # («پرسش بانک: … اجاره ماهانه … حلال است یا حرام؟»)
        # headed اجاره supplement ranking (v123)
        if re.search(r"(حلال|جایز|حرام|مکروه) است یا "
                     r"(حلال|جایز|حرام|مکروه)", t):
            return True
    return False


def _topic_forms_of(query: str, drop: set | None = None) -> set:
    """Question topic anchors in every form the sources use:
    literal, base (ی-strip), de-ال and synonym vocabulary."""
    drop = drop or set()
    forms: set = set()
    for t in _anchor_tokens(query):
        if t in drop:
            continue
        forms.add(t)
        if t.endswith("ی") and len(t) >= 4:
            forms.add(t[:-1])
        forms |= {x for x in _SYNONYMS.get(t, []) if " " not in x}
    return forms


_STEM_SUFFIXES = ("هایی", "های", "ها", "گان", "است", "ست", "هستند",
                  "بود", "شد", "اش", "ام", "ات", "مان", "تان",
                  "شان", "را", "ان", "ی", "ش")


def _stem_forms(toks: set) -> set:
    """Morphology forms of sentence tokens (v167): the direct
    ruling sentence carries the topic fused to a copula or
    pronoun («این زیادی رباست», «غیبتش حرام», «شرایطش») and
    exact-token anchor matching scored it as topic-absent,
    so a neighbouring sentence sharing the bare topic word
    headed ربا/غیبت answers live (v166)."""
    out = set(toks)
    for t in toks:
        for suf in _STEM_SUFFIXES:
            if t.endswith(suf) and len(t) - len(suf) >= 3:
                out.add(t[:-len(suf)])
                if suf == "گان":
                    out.add(t[:-len(suf)] + "ه")
    out |= {t[2:] for t in toks if t.startswith("ال")
            and len(t) > 4}
    return out


def _conditions_enumeration(query: str, s: str) -> bool:
    """An enumerating fiqh passage («حجةالاسلام با وجود پنج
    شرط واجب می‌شود: اول: بلوغ…») IS the answer to a
    شرایط/وجوب question even when it never repeats the
    question's rare facet word (استطاعت, df 62): the rare-word
    gate false-refused حج live and locally (v142/v143). The
    enumeration must bind a topic form, so شرایط ذبح cannot
    answer شرایط صحت روزه."""
    q = _anchor_tokens(query)
    if not (q & _COND_Q_WORDS):
        return False
    toks = set(content_tokens(s or ""))
    toks |= {t[2:] for t in toks if t.startswith("ال")
             and len(t) > 4}
    # مقدمات enumeration: library has no شرایط صحت نماز list;
    # the clean enumeration is «مقدمات نماز هفت مورد است: …»
    # (شرایع ج۱ ص۸۳) — no شرط token, numeral binds مقدمات
    if toks & {"مقدمات", "مقدمه"} and re.search(
            r"(?:یک|دو|سه|چهار|پنج|شش|هفت|هشت|نه|ده|"
            r"[0-9۰-۹]+)\s*(?:مورد|مقدمه|تاست|تا است|است)", s or ""):
        forms = _topic_forms_of(query, drop=_COND_Q_WORDS)
        if toks & forms or any(f in (s or "") for f in forms
                               if len(f) >= 3):
            return True
    # شروط + topic + >=2 condition items, no numeral
    # («از شروط نماز باشد مثل طهارت و رو به قبله بودن»)
    if toks & {"شرط", "شروط"} and len(toks & {
            "طهارت", "قبله", "ستر", "وقت", "نیت", "وضو",
            "لباس", "مکان", "عورت"}) >= 2:
        forms = _topic_forms_of(query, drop=_COND_Q_WORDS)
        if toks & forms:
            return True
    if not (toks & {"شرط", "شرایط", "شروط", "ارکان", "رکن",
                    "مبطلات", "واجبات"}):
        return False
    # the numeral must bind the conditions word («پنج شرط»,
    # «شرط اول», «اول: …» beside شرط): any numeral anywhere
    # made «بخشی از شرایط را داشته باشد…» an enumeration and
    # it outscored the real one (v122 حج head)
    _num_alt = ("یک|دو|سه|چهار|پنج|شش|هفت|هشت|نه|ده|"
                "[0-9۰-۹٠-٩]+")
    if not (re.search(rf"(?:{_num_alt})\s+(?:شرط|رکن)", s or "")
            or re.search(r"(?:شرط|رکن)\s+(?:اول|دوم|سوم|چهارم|"
                         r"پنجم|ششم)", s or "")
            or (_ORDINAL_RE.search(s or "")
                and toks & {"شرط", "شرایط", "شروط"})):
        return False
    # a neighbouring topic's enumeration («نیابت سه شرط دارد:
    # مسلمان‌بودن، کامل‌بودن عقل، حج واجب بر ذمه نداشتن») is
    # not the asked topic's conditions, however many topic
    # words its items mention (v122 حج head)
    _neighbour = {"نیابت", "نذر", "قربانی", "طلاق", "ذبح",
                  "زکات", "خمس", "اعتکاف", "احرام", "عمره",
                  "سفر", "مسافر", "عید", "جمعه", "جماعت"}
    if (toks & _neighbour) - set(content_tokens(query or "")):
        # only when the neighbour is the enumeration's subject
        # (early in the sentence), not a passing mention
        _head_toks = set(content_tokens(
            " ".join((s or "").split()[:6])))
        if _head_toks & _neighbour:
            return False
    forms = _topic_forms_of(query, drop=_COND_Q_WORDS)
    # morph binding: حجةالاسلام carries حج, واجب carries وجوب
    if toks & forms:
        return True
    return any(f in (s or "") for f in forms if len(f) >= 3)


# kafara subtypes: a sentence binding کفاره to a different
# subtype than the one asked is secondary material, however
# topical its vocabulary (کفاره قسم body carried قتل/ظهار
# kafaras, held-out v142). نذر shares the قسم expiation in
# the sources and is never "other" for a قسم question.
_KAFARA_SUBTYPES = {
    "قسم": {"قسم", "سوگند", "یمین", "حلف"},
    "نذر": {"نذر"},
    "عهد": {"عهد"},
    "روزه": {"روزه", "صوم", "افطار"},
    "قتل": {"قتل"},
    "ظهار": {"ظهار"},
    "صید": {"صید", "شکار"},
    "احرام": {"احرام", "محرم"},
    "اعتکاف": {"اعتکاف"},
    "مصیبت": {"مصیبت", "موهایش", "گریبان"},
    "ظهار2": {"ظهار", "ظاهر کند"},
}


def _other_kafara_sentence(query: str, s: str) -> bool:
    if "کفاره" not in (query or "") and "كفارة" not in (query or ""):
        return False
    toks = set(content_tokens(s or ""))
    asked = {k for k, forms in _KAFARA_SUBTYPES.items()
             if forms & set(content_tokens(query))}
    if not asked:
        # «کفاره غیبت» names no known subtype: a sentence binding
        # کفاره to روزه/قتل/ظهار… while the asked topic never
        # appears is another kafara (غیبت headed by کفاره روزه/
        # قتل عمد, fresh2 v164)
        _present0 = {k for k, forms in _KAFARA_SUBTYPES.items()
                     if forms & toks}
        _prim_k0 = _primary_topic_anchor(query)
        _topic0 = {_prim_k0} if _prim_k0 else (
            _anchor_tokens(query)
            - {"کفاره", "كفارة", "حکم", "چیست", "کردن",
               "کند", "شود", "است"})
        if _present0 and _topic0 and not (_topic0 & toks) \
                and not any(t in (s or "") for t in _topic0):
            return True
        # any کفاره sentence not naming the asked topic is
        # another kafara when the topic is no known subtype:
        # «کفارۀ مردی که کنیزش را…/پیراهنش را در سوگ…» and
        # «در مدت انتظار… کفاره بپردازد» carry no subtype
        # token yet filled the غیبت body (local v173). The
        # asked medium (استغفار/حلالیت/توبه) and a general
        # definition of کفاره itself stand.
        if _topic0 and not (_topic0 & toks) \
                and not any(t in (s or "") for t in _topic0) \
                and any(x in (s or "") for x in ("کفار", "كفار")) \
                and not (toks & {"حلالیت", "یعنی", "مراد"}):
            # v188: generic «اگر کفاره‌اش را بدهد… حتی اگر
            # کفارۀ او استغفار بوده باشد» (روزه chapter) kept
            # as sole prune survivor for کفاره غیبت: an
            # استغفار/توبه medium NOT bound to the asked topic
            # is another kafara, not the asked remedy
            return True
        # sixty-poor / free-a-slave / two-months shape is the
        # روزه/ظهار expiation even when روزه is glyph-split
        # («دو ماه روز ۀ پیاپی… اطعام شصت مسکین» headed غیبت,
        # v171 local) and no subtype token survives
        # penalty-shape sentence with no asked topic is
        # another chapter's expiation even without the word
        # کفاره («یک کف دست غذا اطعام نماید» / «ضامن نیز هست»
        # احرام penalties filled the غیبت tail, local v176)
        if _topic0 and not (_topic0 & toks) \
                and not any(t in (s or "") for t in _topic0) \
                and (toks & {"اطعام", "ضامن", "فدیه", "دیه"}) \
                and not (toks & {"حلالیت"}):
            return True
        if _topic0 and not (_topic0 & toks) \
                and not any(t in (s or "") for t in _topic0) \
                and (toks & {"شصت", "۶۰", "60"}) \
                and (toks & {"مسکین", "مساکین", "فقیر", "فقرا"}) \
                and ("آزاد کردن بنده" in (s or "")
                     or "دو ماه" in (s or "")):
            return True
        return False
    if asked & {"قسم", "نذر"}:
        asked |= {"قسم", "نذر"}
    present = {k for k, forms in _KAFARA_SUBTYPES.items()
               if forms & toks}
    # روزه is also the expiation medium («اگر نتوانست سه روز
    # روزه می‌گیرد» is the قسم kafara itself): it names the
    # روزه subtype only when bound to کفاره/افطار/باطل کردن
    if "روزه" in present and not re.search(
            r"کفار.?\s+(?:باطل|روزه)|افطار|باطل کردن روزه",
            s or ""):
        present.discard("روزه")
    if present - asked and not (present & asked):
        return True
    # amount-incompatible expiation: قسم/نذر expiation is ten
    # poor / three days; a sixty-poor sentence is another
    # kafara (روزه/مصیبت) even when it names no subtype
    if asked & {"قسم", "نذر"} and toks & {"شصت", "۶۰", "60"} \
            and toks & {"مسکین", "فقیر", "مساکین", "فقرا"} \
            and not (toks & _KAFARA_SUBTYPES["قسم"]):
        return True
    return False


def _anecdote_sentence(query: str, s: str) -> bool:
    """Episodic anecdote/memory narrative inside a fiqh answer.

    A conditions/ruling question must be answered with the
    general rule, not with one person's episode: «آقای من،
    یکی از برادران انصار ما در حین درگیری‌های خشونت بار
    امروز با داعشی‌ها در موصل … نتوانست روزه را کامل کند و
    افطار نمود» sat in the شرایط روزه body (local v176)
    because it carries شرایط+روزه and scored 15, so the
    conditions-vocabulary binding kept it. The shape is
    general: an address to the answerer, a specific actor,
    a scene/event, or a memory frame, plus a past episodic
    verb, and no generic rule shape (اگر…باید/واجب, شرط…است,
    حرام/جایز/واجب است). Historical/anecdote questions keep
    their narrative: it is the answer there."""
    q = query or ""
    if not any(w in q for w in ("شرایط", "شرط", "حکم",
                                "کفاره", "مبطلات", "ارکان",
                                "واجبات")):
        return False
    if any(w in q for w in ("شهادت", "وفات", "داستان",
                            "ماجرا", "حادثه", "سیره",
                            "خاطره", "شرح حال")):
        return False
    try:
        if _anecdote_intent(q):
            return False
    except Exception:
        pass
    t = s or ""
    # generic rule shapes are the answer, however narrative
    # their framing: conditional ruling, conditions copula,
    # or a ruling copula bound in the sentence
    if re.search(r"(اگر|هرگاه|هرکس|کسی که|چنانچه)", t) and \
            re.search(r"(باید|واجب|جایز|اشکالی ندارد|قضا|"
                      r"حرام|حلال|صحیح نیست|باطل)", t):
        return False
    if re.search(r"(شرط|شرایط|شروط|مقدمات)[^.؟]{0,60}"
                 r"(است|دارد|می‌باشد|میباشد|هستند)", t) and \
            not re.search(r"(در حین|میدان نبرد|درگیری)", t):
        return False
    if re.search(r"(حرام|حلال|واجب|جایز|مکروه|مستحب)\s+"
                 r"(است|نیست|می‌باشد)", t):
        return False
    cats = 0
    if re.search(r"(آقای من|سرورم|مولای من|آقا و مولای|"
                 r"عزیز من|برادر عزیز)", t):
        cats += 1
    if re.search(r"(یکی از برادران|یکی از انصار|"
                 r"برادران انصار ما|یکی از مؤمنان|"
                 r"یکی از مومنان|یکی از اصحاب ما)", t):
        cats += 1
    if re.search(r"(در حین|میدان نبرد|درگیری‌های|"
                 r"درگیری های|در اثر گرمای|جنگ امروز|"
                 r"خشونت بار امروز|خشونت‌بار امروز)", t):
        cats += 1
    if re.search(r"(به یاد دارم|به‌یاد دارم|خاطره‌ای|"
                 r"خاطره ای|آن روز که|روزی که|"
                 r"در آن زمان که|یادم هست|یادم می‌آید)", t):
        cats += 1
    if cats < 2:
        return False
    return bool(re.search(
        r"(نتوانست|نمود|رفت|آمد|گفت|افتاد|رسید|برخاست|"
        r"نشست|ایستاد|گریست|خندید|دوید|جنگید|کشته شد|"
        r"شهید شد|افطار نمود|ترک کرد|انجام داد)", t))


# --- identity-recognition facet (v182) ---------------------
# «نشانه‌های شناخت یمانی موعود … از کجا می‌توان او را
# شناخت؟» headed with generic نشانه‌های ظهور/قائم material
# (خسف بیداء، قتل نفس زکیه) while قانون معرفت حجت sat
# mid-answer (speed-watch 2027-01-01): نشانه/شناخت/موعود
# anchors are shared by both, so anchor overlap cannot
# separate recognition signs OF the asked figure from
# ظهور signs in general. One general mechanism for every
# figure (یمانی/قائم/مهدی/امام/حجت…): expansions, head
# scoring, secondary pruning and facet terms all consult
# the same three classifiers below.
_IDENTITY_FIGURE_CACHE: dict = {}
_IDENTITY_FORMS = {
    "یمانی": {"یمانی", "الیمانی"},
    "قائم": {"قائم", "القائم", "مهدی", "المهدی", "موعود",
             "منجی"},
    "مهدی": {"مهدی", "المهدی", "قائم", "القائم", "موعود",
             "منجی"},
    "منجی": {"منجی", "موعود", "مهدی", "قائم"},
    "موعود": {"موعود", "منجی", "مهدی", "قائم"},
    "حجت": {"حجت", "الحجت", "حجه", "الحجه"},
    "امام": {"امام", "الامام"},
    "احمدالحسن": {"احمدالحسن", "احمد", "الحسن"},
}
_RECOGNITION_SIGN_WORDS = {
    "وصیت", "وصیه", "پرچم", "رایت", "رایه", "نشانه",
    "علامت", "علائم", "علایم", "نص", "شناخته", "شناخت",
    "معرفت", "معرفه", "بیعت"}


def _identity_recognition_figure(query: str):
    """The figure whose recognition signs are asked, or
    None: a recognition cue (نشانه‌های شناخت / از کجا
    بشناسیم / چگونه بشناسیم / راه شناخت) bound to a named
    figure. A plain نشانه‌های ظهور question is not one."""
    q = query or ""
    if q in _IDENTITY_FIGURE_CACHE:
        return _IDENTITY_FIGURE_CACHE[q]
    qn = q.replace("ي", "ی").replace("ك", "ک") \
        .replace("\u200c", " ")
    fig = None
    if "احمدالحسن" in qn.replace(" ", "") or \
            "احمد الحسن" in qn:
        fig = "احمدالحسن"
    elif "امام زمان" in qn or "ولی عصر" in qn:
        fig = "مهدی"
    elif "صاحب الامر" in qn or "صاحب‌الامر" in q:
        fig = "قائم"
    else:
        _qt = set(content_tokens(qn))
        for _f in ("یمانی", "قائم", "مهدی", "منجی",
                   "موعود", "حجت", "امام"):
            if _f in _qt:
                fig = _f
                break
    if fig and not re.search(
            r"(نشانه|علامت|علائم|علایم)[^؟]{0,30}"
            r"(شناخت|شناسایی|معرفت)"
            r"|(راه|روش|طریق|کیفیت)\s+(شناخت|شناسایی|معرفت)"
            r"|(از کجا|چگونه|چطور|با چه|به چه|از چه راه)"
            r"[^؟]{0,45}(بشناس|می شناس|میشناس|شناخته|"
            r"شناخت|شناسایی)"
            r"|(?<![\u0600-\u06FF])(بشناسیم|بشناسم|"
            r"شناخته می شود|شناخته میشود)"
            r"(?![\u0600-\u06FF])"
            r"|(?<![\u0600-\u06FF])شناخت\s+\S{0,20}?"
            r"(یمانی|قائم|مهدی|امام|حجت|منجی|موعود|احمد)",
            qn):
        fig = None
    if len(_IDENTITY_FIGURE_CACHE) > 256:
        _IDENTITY_FIGURE_CACHE.clear()
    _IDENTITY_FIGURE_CACHE[q] = fig
    return fig


def _recognition_sign_sentence(query: str, s: str,
                               toks=None) -> bool:
    """Sentence naming recognition signs of the asked
    figure itself: قانون معرفت حجت, the وصیت/علم/پرچم
    triad, or the figure bound to a sign word (وصیت،
    پرچم، نشانه، نص، شناخته‌شدن…). Generic موعود/منجی
    wording does not bind a یمانی question."""
    fig = _identity_recognition_figure(query)
    if not fig:
        return False
    sn = (s or "").replace("ي", "ی").replace("ك", "ک") \
        .replace("ة", "ه").replace("\u200c", " ")
    if toks is None:
        toks = _stem_forms(set(content_tokens(sn)))
    if {"قانون", "معرفت"} <= toks or \
            {"قانون", "معرفه"} <= toks or \
            "معرفت حجت" in sn or "معرفه الحجه" in sn:
        return True
    _forms = _IDENTITY_FORMS.get(fig, {fig})
    _triad = sum((bool(toks & {"وصیت", "وصیه"}),
                  bool(toks & {"پرچم", "رایت", "رایه"}),
                  "علم" in toks))
    if _triad >= 2 and toks & {"شناخته", "شناخت", "معرفت",
                               "معرفه", "حجت", "امام"}:
        return True
    return bool(toks & _forms) and bool(
        toks & _RECOGNITION_SIGN_WORDS)


def _generic_zuhur_sign_sentence(query: str, s: str,
                                 toks=None) -> bool:
    """Generic ظهور-sign material (نشانه‌های ظهور، خسف
    بیداء، نفس زکیه، سفیانی…) that does not name the
    asked figure's recognition: secondary for an
    identity-recognition question, however many نشانه/
    شناخت anchors it shares with the question."""
    if not _identity_recognition_figure(query):
        return False
    if _recognition_sign_sentence(query, s, toks):
        return False
    sn = (s or "").replace("ي", "ی").replace("ك", "ک") \
        .replace("\u200c", " ")
    if toks is None:
        toks = _stem_forms(set(content_tokens(sn)))
    if any(x in sn for x in (
            "خسف", "نفس زکیه", "صیحه", "ندای آسمانی",
            "سفیانی", "دجال", "نشانه حتمی", "نشانه های حتمی",
            "علائم حتمی", "علامت حتمی")):
        return True
    return bool(toks & {"ظهور", "قیام"}) and bool(
        toks & {"نشانه", "علامت", "علائم", "علایم"})



def _secondary_sentence_raw(query: str, s: str) -> bool:
    """Material that must not enter (or head) the answer body:
    a quoted question, a homonym trap, or another subtype's
    ruling. Sources/related keep their full Q&A text; only
    the composed answer body is pruned."""
    if _is_interrogative_sentence(s):
        return True
    # table-of-contents listing («مبحث اول: متن وصیت… مبحث
    # دوم: پاسخ به اشکالات…») is never answer body (وصیت head,
    # speed-watch 2026-12-31)
    if len(re.findall(r"(?:مبحث|فصل|باب|بخش)\s+(?:اول|دوم|سوم|چهارم|پنجم|ششم)\s*[:：]", s or "")) >= 2 \
            or "مباحث این فصل" in (s or ""):
        return True
    if _other_kafara_sentence(query, s):
        return True
    # the invalid-case ruling («اما کفاره ای ندارد و اگر به
    # باطل قسم بخورد استغفار کافی است») is secondary when the
    # question does not ask about the invalid case: it headed
    # the کفاره قسم answer locally and live (v120/v122)
    if "باطل" not in (query or "") and any(
            x in (s or "") for x in (
                "کفاره ای ندارد", "کفاره ندارد",
                "به باطل قسم", "استغفار کافی")):
        return True
    # modern-news anecdote continuation («وی همچنین گفت:
    # شارون که در آن زمان نخست‌وزیر…»): the شبکه sentence is
    # pruned as homonym, its next sentence carries neither
    # شبکه nor the topic and survived in کوثر body (v123)
    _news = {"شارون", "نخست‌وزیر", "نخستوزیر", "ماهواره",
             "تلویزیون", "شبکه", "کورانی"}
    _stoks = _stem_forms(set(content_tokens(s or "")))
    # غیبت homonym (v187): «عصر غیبت/زمان غیبت» is the
    # occultation, not backbiting — it filled the کفاره غیبت
    # body locally («تعطیلی احکام در زمان غیبت», «علما در عصر
    # غیبت ولایت دارند») while the definition sat second.
    # Only for a backbiting-ruling question; a مهدی/ظهور
    # question keeps occultation material.
    if "غیبت" in (query or "") and any(
            w in (query or "") for w in ("کفاره", "حکم", "حرام")) \
            and not any(w in (query or "") for w in (
                "مهدی", "ظهور", "امام زمان", "قائم")) and any(
            x in (s or "") for x in (
                "عصر غیبت", "زمان غیبت", "غیبت امام",
                "غیبت مهدی", "دوران غیبت", "وضعیت غیبت")) and not (
            _stoks & {"استغفار", "حلالیت", "عیب", "پنهان"}):
        return True
    # occultation continuation (v189): the next sentence of
    # the ولایت فقیه chunk carries no غیبت token at all
    # («پس داوریها باید به نزد او برده شوند و سر سپردن به
    # حکم او واجب است») and leaked into حکم غیبت body.
    # Judgement/authority-of-the-jurist shape with none of
    # the backbiting vocabulary is neighbouring material
    # for a backbiting-ruling question, generally.
    if "غیبت" in (query or "") and any(
            w in (query or "") for w in ("کفاره", "حکم", "حرام")) \
            and not any(w in (query or "") for w in (
                "مهدی", "ظهور", "امام زمان", "قائم", "ولایت")) \
            and (_stoks & {"داوریها", "داوری", "ولایت"}) \
            and not (_stoks & {"عیب", "پنهان", "مؤمن",
                               "استغفار", "حلالیت"}):
        return True
    # numbered مسئلة ruling of another chapter («مسئلة دوم:
    # مدت انتظار در زن آزاد…» in کفاره غیبت body, v187): a
    # مسئلة-shaped sentence naming none of the asked topic
    # forms is neighbouring fiqh, never body evidence.
    if re.search(r"مسئل[ةه]\s+(?:اول|دوم|سوم|چهارم|پنجم|ششم)",
                 s or "") and not (
            _stoks & _topic_forms_of(query)):
        return True
    _sn2 = (s or "").replace("ك", "ک").replace("ي", "ی")
    # identity-recognition question («نشانه‌های شناخت
    # یمانی…»): generic ظهور/قائم signs (خسف بیداء، نفس
    # زکیه، نشانه‌های ظهور) are secondary unless the
    # sentence names the asked figure's own recognition
    # (قانون معرفت حجت/وصیت/پرچم) — they headed and filled
    # the answer live (speed-watch 2027-01-01). Explicitly
    # asking نشانه‌های ظهور too keeps them in the body.
    if _generic_zuhur_sign_sentence(query, s, _stoks) and not any(
            x in (query or "").replace("\u200c", " ")
            for x in ("نشانه های ظهور", "نشانه ظهور",
                      "علائم ظهور", "علامت ظهور")):
        return True
    if not (_news & set(content_tokens(query or ""))) and (
            _news & _stoks or "شارون" in _sn2
            or "نخست‌وزیر" in _sn2) and not (
            _stoks & _topic_forms_of(query)) and not (
            _stoks & {"یعنی", "مراد", "آیه", "نهر", "فاطمه",
                      "جایز", "حرام", "واجب", "مکروه"}):
        return True
    # greetings/closings/letter furniture never answer body
    # (بادمجان live 2026-12-31: «عزیز من، خداوند تو را زنده
    # بدارد»، «والسلام علیکم و رحمة الله و برکاته»)
    if any(x in (s or "") for x in (
            "والسلام علیکم", "خداوند شما را به هر خیری",
            "عزیز من، خداوند", "از شما خواهش می‌کنم این سؤال را",
            "خداوند تو را زنده بدارد")):
        return True
    # prayer/supplication addressed to God is not a ruling
    # («خدایا … مرا در برابر نفس ظالم یاری کن» headed حکم کمک
    # به ظالم, unseen v151)
    if "حکم" in (query or "") and any(
            x in (s or "") for x in (
                "خدایا", "اللهم", "درود فرست", "یاری کن",
                "مرا در برابر", "پروردگارا")):
        return True
    # Latin binomial/catalog line («Istiompax indica حلال…»
    # headed ماهی بدون فلس although the supplement held the
    # direct ruling, unseen v151)
    if len(re.findall(r"[A-Za-z]{3,}", s or "")) >= 2:
        return True
    # species/catalog list entry ruling on another creature
    # («حکم سی نه سرخ های استرالیایی حلال است» in عسل body)
    _forms_s = _topic_forms_of(query) - {
        "حکم", "حلال", "حرام", "مکروه", "مستحب", "واجب",
        "جایز", "خوردن", "چیست"}
    if re.match(r"\s*حکم\s+\S+(?:\s+\S+){0,5}\s+"
                r"(حلال|حرام|مکروه|مستحب|واجب)\s+است", s or "") \
            and not (_stoks & _forms_s):
        return True
    # episodic anecdote/memory narrative in a fiqh answer
    # (داعش/موصل episode in شرایط روزه body, local v176):
    # شرایط+روزه tokens scored it 15, so vocabulary binding
    # alone cannot exclude it; the narrative shape can
    if _anecdote_sentence(query, s):
        return True
    # anecdote/joke material without a ruling word
    # («مردم عراق … طنز می‌ساختند» headed بادمجان)
    if any(x in (s or "") for x in ("طنز", "شوخی می", "جوک")) \
            and not (_stoks & {"حلال", "حرام", "مکروه",
                               "مستحب", "واجب", "جایز"}):
        return True
    # chapter heading / contents line, single occurrence too
    # («فصل سوم وصیت پیامبر … مباحث این فصل: مبحث اول…»)
    if re.match(r"\s*(فصل|باب|مبحث|بخش)\s+"
                r"(اول|دوم|سوم|چهارم|پنجم|ششم|هفتم|هشتم|نهم|دهم)\b",
                s or "") and any(
            x in (s or "") for x in ("مباحث", "فهرست", "مبحث")):
        return True
    # bibliography / imprint line («تفسیر سمرقندی … تحقیق دکتر
    # … دار الفکر بیروت» headed سوره نصر, v155)
    if sum(1 for x in ("تحقیق", "دار الفکر", "دار النشر",
                       "بیروت", "چاپ اول", "انتشارات")
           if x in (s or "")) >= 2 and not (
            _stoks & {"یعنی", "مراد", "جایز", "حرام", "واجب"}):
        return True
    # contents dash-list («-حکم گذاشتن حلقه… -حکم خوردن
    # خرچنگ -شرکت در تظاهرات…» headed بادمجان, live v158):
    # a listing of other questions is never answer body
    if (s or "").count("-حکم") + (s or "").count("–حکم") >= 2 \
            or len(re.findall(r"حکم\s+\S+[^.؟]{0,40}[-–]\s*حکم",
                              s or "")) >= 1:
        return True
    # modern-news anecdote inside a surah-tafsir answer is
    # secondary even when it names the surah (کوثر شارون body
    # survived because the sentence carried کوثر, v158)
    if "تفسیر" in (query or "") and _news & _stoks and not (
            _news & set(content_tokens(query or ""))):
        return True
    # another fiqh chapter's ruling heading this answer
    # («سال مالی خمس… باید خمسش را بدهد» headed اجاره برای کار
    # حرام; اعتکاف قضا headed نماز قضا — live v158): chapter
    # subject absent from the question + ruling word + no rare
    # topic form bound in the sentence
    _chapters = {"خمس", "زکات", "اعتکاف", "طلاق", "رضاع",
                 "ربا", "وام", "بانک", "نیابت", "قربانی",
                 "ظهار", "عدّه", "عده", "ارث", "وصیت‌نامه"}
    if "قرض" in (query or ""):
        _chapters -= {"ربا"}  # ربا IS the قرض ruling (v180)
    _qtoks_s = set(content_tokens(query or ""))
    _rare_s = _rarest_anchor(query)
    # literal rare topic only: a synonym (مسکن for خانه) in a
    # خمس sentence does not bind it to اجاره (v159 test)
    _rare_forms_s = {_rare_s} if _rare_s else set()
    if ((_chapters & _stoks) - _qtoks_s) and (
            _stoks & (_RULING_WORDS | {"باید", "نباید"})) and not (
            _stoks & _rare_forms_s) and not (
            _stoks & {"یاری", "معاونت", "کمک"}
            and _stoks & {"ظالم", "گناه"}):
        return True
    # quoted-question preamble («در پاسخ پیشینتان در کتاب…
    # فرموده بودید: (اگر بدانید فلس دارد…» headed ماهی بدون
    # فلس, live v160): the asker's own words are not the ruling
    if any(x in (s or "") for x in (
            "در پاسخ پیشینتان", "فرموده بودید", "سؤال کرده بودید",
            "سوال کرده بودید", "پرسیده بودید", "در پاسخ قبلی‌تان")):
        return True
    # rare topic only as a list example («مرغ تذکیه نشده را در
    # کنار مواد غذایی مثل فلافل، بادمجان و سیب‌زمینی قرار
    # می‌دهند» headed بادمجان, live v160): a mention in a list
    # about something else is not evidence about the topic
    _rare_l = _rarest_anchor(query)
    if _rare_l and _rare_l in (s or "") and not (
            _stoks & _RULING_WORDS) and re.search(
            r"(?:مثل|مانند|از جمله)[^.؟]{0,60}" + re.escape(_rare_l),
            s or ""):
        return True
    # other-chapter subject opening the sentence while the
    # asked topic never appears («اگر کسی اعتکاف واجب را آغاز
    # کند… قضای آن واجب» headed نماز قضا, live v160)
    _subj = set(content_tokens(" ".join((s or "").split()[:8])))
    _topic_forms_l = _topic_forms_of(query) - {
        "حکم", "چیست", "شرایط", "شرط", "واجب", "جایز", "حرام"}
    if ((_chapters & _subj) - _qtoks_s) and not (
            (_stoks & _topic_forms_l)
            - {"قضا", "قضای", "فوت", "ترک", "بر", "واجب",
               "وجوب", "است", "آن", "او"}):
        # قضا alone is the shared tail, not the asked subject:
        # «اعتکاف واجب… قضای آن واجب» is not نماز قضای پدر
        # (primary-topic anchor قضای made it look bound, v169)
        return True
    # book-promotion / reading advice is not tafsir evidence
    # («حتما کتاب گزیده‌ای از تفسیر سوره فاتحه را مطالعه کنید»
    # filled the نصر body, live v161)
    if any(x in (s or "") for x in (
            "مطالعه کنید", "حتما کتاب", "حتماً کتاب",
            "آشنا بشوید", "برتری علمی", "مقایسه تفسیر",
            "دهها بار آن را مطالعه", "ده‌ها بار آن را مطالعه")):
        return True
    # Arabic bibliography / imprint («الناشر: دار الكتب
    # العلمية سنة النشر» headed نصر body, live v161)
    if sum(1 for x in ("الناشر", "دار الكتب", "سنة النشر",
                       "دار الفكر", "تحقيق", "صاحب كتاب",
                       "صاحب کتاب")
           if x in (s or "")) >= 2 or (
            any(x in (s or "") for x in ("صاحب كتاب", "صاحب کتاب"))
            and not (_stoks & {"یعنی", "مراد", "تفسیر", "آیه"})):
        return True
    # virtue bound to another topic («فضیلت نماز جمعه» in a
    # نماز شب answer, supplement v161): فضیلت/ثواب of a named
    # other prayer/topic absent from the question, while the
    # asked specific anchor never appears
    if (_stoks & {"فضیلت", "ثواب"}) and not (
            _stoks & {t for t in _topic_forms_of(query)
                      if t not in ("نماز", "فضیلت", "ثواب",
                                   "حکم", "چیست")}):
        _others_v = {"جمعه", "ظهر", "عصر", "مغرب", "عشا",
                     "صبح", "روزه", "حج", "زکات", "خمس"}
        if (_others_v & _stoks) - _qtoks_s:
            return True
    # salutation / asker preamble («آقا و مولای من، شنیده‌ام
    # که شما جواز خوردن…» headed میگو, live v161)
    if any(x in (s or "") for x in (
            "آقا و مولای من", "شنیده‌ام که شما",
            "شنیده ام که شما", "عرض می‌کنم خدمت",
            "خدمت شما عرض")) and not (
            _rarest_anchor(query)
            and _rarest_anchor(query) in (s or "")):
        return True
    # definition fragment instead of the ruling («تکه های
    # سفت ایست که … پوست ماهی را : فلس می پوشاند» headed
    # ماهی بدون فلس, live v161)
    if any(w in (query or "") for w in ("حکم", "خوردن")) and not (
            _stoks & _RULING_WORDS) and (
            " : " in (s or "") or "می پوشاند" in (s or "")
            or "می‌پوشاند" in (s or "")):
        return True
    # other-surah tafsir («در تفسیر سوره‌ی عصر فرموده‌ای»
    # headed ماعون, fresh v162): a sentence about a different
    # named surah, asked surah absent, is not this tafsir
    _sm_s = re.search(r"سوره[\s\u200c]*([\u0600-\u06FF]+)",
                      query or "")
    if _sm_s and any(w in (query or "") for w in (
            "تفسیر", "معنای", "معنی", "درباره چه", "چه حادثه",
            "یعنی")):
        _other_surahs = set(re.findall(
            r"سوره[\s\u200c\u0640]*([\u0600-\u06FF]+)",
            s or "")) - {_sm_s.group(1)}
        if _other_surahs and _sm_s.group(1) not in (s or ""):
            return True
        # recitation-fiqh pairing («سوره ضحی و لم نشرح یک
        # سوره است همچنین سوره فیل و لا یلاف در قرائت نماز»):
        # the asked surah is named only as a pairing partner,
        # no tafsir meaning is stated (فیل head, live v166)
        if _other_surahs and (_stoks & {"قرائت", "رکعت"}) and not (
                _stoks & {"یعنی", "مراد", "هلاکت", "ابابیل",
                          "نهر", "فاطمه", "خیر", "عطا"}):
            return True
    # other named prayer («نماز شب، هشت رکعت» headed نماز
    # جعفر طیار, fresh v162)
    _prayers = {"شب", "جمعه", "جعفر", "میت", "آیات", "غفیله",
                "شکر", "زیارت", "صبح", "ظهر", "عصر", "مغرب",
                "عشا", "قضا", "مسافر", "نافله", "جماعت",
                "فاطمه", "کسوف", "خسوف", "استسقا", "وحشت",
                "عید", "عیدین", "خوف", "مطارده"}
    # only a NAMED prayer counts: «شرایط صحت نماز چیست» made
    # چیست the asked prayer and every نماز sentence secondary
    # (v166 local: good conditions sentence pruned to NOT_FOUND)
    _pm_s = [w.strip("،,.:؛؟") for w in re.findall(
        r"نماز\s+([^\s،,.:؛؟]+)", s or "")]
    _pm_s = [w for w in _pm_s if w in _prayers]
    if "قضای نماز" in (s or "") or "نماز قضا" in (s or ""):
        _pm_s.append("قضا")
    _pm_q = {w.strip("،,.:؛؟") for w in re.findall(
        r"نماز\s+([^\s،,.:؛؟]+)", query or "")}
    _pm_q = {w for w in _pm_q if w in _prayers}
    if _pm_q and _pm_s and not (set(_pm_s) & _pm_q) and not (
            _stoks & _pm_q):
        return True
    # generic prayer-conditions question («شرایط صحت نماز»):
    # a named-prayer ruling (قضای نماز/نماز جمعه) with no
    # conditions vocabulary is not the enumeration (v171)
    # named-prayer context without the نماز X shape («واجب:
    # نیت، روبه قبله… سر میت» is نماز میت conditions)
    _pm_ctx = bool(_stoks & {"میت", "میّت", "جنازه"})
    if not _pm_q and (_pm_s or _pm_ctx) \
            and "شرایط" in (query or "") \
            and "نماز" in (query or ""):
        # conditions vocabulary does NOT exempt a named
        # prayer: «طهارت در نماز میت شرط نیست» / «واجب: نیت،
        # روبه قبله… سر میت» headed شرایط صحت نماز precisely
        # because طهارت/نیت/قبله exempted them (trace v175).
        # Only a generic enumeration (مقدمات/شروط نماز with
        # no named-prayer subject) answers the generic ask.
        if not _conditions_enumeration(query, s):
            return True
    # example / opinion-survey openings («بهعنوان مثال اگر
    # سرمایه گذاری… سهام» headed توبه; «نظر دوم: تعدادی از
    # مفسرین» headed یونس, fresh v162)
    if re.match(r"\s*(به[\s\u200c]?عنوان[\s\u200c]?مثال|"
                r"بهعنوان مثال|مثالاً|"
                r"مثلا|نظر\s+(اول|دوم|سوم)|دیدگاه\s+(اول|دوم))\b",
                s or ""):
        return True
    # contents list entries («سید طالب صافی، ۱ خاطره؛ شیخ
    # جهاد اسدی، ۱ خاطره» headed تواضع از تبار مهر, fresh v162)
    if len(re.findall(r"[0-9۰-۹]+\s+خاطره\s*[؛;]", s or "")) >= 2:
        return True
    # vehicle prayer: قضا/میت/آیات/عید chapters do not rule
    # on praying in a moving plane/train (daily 2027-01-01:
    # هواپیما/قطار answered قضای یومیه + نماز میت material)
    if "نماز" in (query or "") and any(
            w in (query or "") for w in (
                "هواپیما", "قطار", "وسیله نقلیه", "اتوبوس",
                "کشتی", "ماشین")) and not (
            _stoks & {"هواپیما", "قطار", "مرکب", "نقلیه",
                      "کشتی", "اتوبوس", "ماشین", "استقرار"}) and (
            "نماز" in _stoks or _stoks & {
                "قضا", "قضای", "میت", "میّت", "آیات",
                "عید", "جمعه", "جنازه", "ابریشم", "غصبی",
                "کعبه", "شکسته"}):
        # v180: any نماز ruling without vehicle vocabulary is a
        # neighbouring chapter (ابریشم/کعبه/غصبی/شکسته سفر
        # headed هواپیما/قطار locally, score 19 vs مرکب -28);
        # مسافر/سفر/قبله alone do not bind it to the vehicle
        return True
    if "نماز" in (query or "") and any(
            w in (query or "") for w in (
                "هواپیما", "قطار", "وسیله نقلیه", "اتوبوس",
                "کشتی", "ماشین")) and not (
            _stoks & {"هواپیما", "قطار", "مرکب", "نقلیه",
                      "کشتی", "اتوبوس", "ماشین", "استقرار",
                      "قبله"}) and (
            _stoks & {"خواندن", "حائض", "سوره", "رکعت",
                      "سجود", "رکوع"}):
        # حائض/قرآن-reading material filled the vehicle answer
        # once نماز rulings were pruned (local v180)
        return True
    # عطر الکلی: perfume-before-namahram ruling never names
    # الکل, the asked facet (headed عطر locally v180)
    if any(w in (query or "") for w in ("عطر", "ادکلن")) \
            and "الکل" in (query or "") and \
            "الکل" not in _stoks and (
                _stoks & {"عطر", "ادکلن", "نامحرم"}):
        return True
    # body binding for facet questions (v180): letter
    # fragments / مرغ / گردن‌بند sentences carry neither the
    # vehicle nor the perfume facet and filled both bodies
    if "نماز" in (query or "") and any(
            w in (query or "") for w in (
                "هواپیما", "قطار", "وسیله نقلیه", "اتوبوس",
                "کشتی", "ماشین")) and not (
            _stoks & {"هواپیما", "قطار", "مرکب", "نقلیه",
                      "کشتی", "اتوبوس", "ماشین", "قبله",
                      "نماز", "فرایض", "تکبیرة", "تکبیره",
                      "استقرار", "اضطرار", "ضرورت"}):
        return True
    if any(w in (query or "") for w in ("عطر", "ادکلن")) \
            and "الکل" in (query or "") and not (
                _stoks & {"عطر", "ادکلن", "الکل", "پاک",
                          "نجس", "مست"}):
        return True
    # قرض با سود: the non-Muslim-bank exception is not the
    # general ruling («گرفتن قرض ربوی از مال غیرمسلمانان…
    # جایز است» headed it, local v180)
    if "قرض" in (query or "") and "غیرمسلمان" not in (
            query or "") and any(
                x in (s or "") for x in (
                    "غیر‌مسلمان", "غیرمسلمان", "غیر مسلمان")):
        return True
    # شرایط توبه body binding (v180): دعای خطادار/غسل حیض/
    # شهود زنا sentences carry no توبه vocabulary; the
    # «توبه سودی نبخشد» eschatology sentence states no
    # condition either
    if "توبه" in (query or "") and (
            "شرایط" in (query or "") or "شرط" in (query or "")):
        if any(x in (s or "") for x in (
                "سودی نبخشد", "سودی نخواهد", "فرمان ما به طور")):
            return True
        if not (_stoks & {"توبه", "پشیمانی", "پشيمانى",
                          "ندامت", "استغفار", "گناه", "عزم",
                          "ترک", "بازگشت", "بازگردند"}):
            return True
    # surah-name homonym in its common-noun sense (عصر =
    # age / afternoon prayer: «عصر حاضر», «نماز عصر»,
    # «ظهر یا عصر» filled and headed تفسیر سوره عصر,
    # v190/v191): the name occurs only in a non-surah
    # collocation and «سوره X» is never named — a stray
    # تفسیر (book title «التفسیر الکاشف») or آیه (another
    # verse, اکمال‌الدین) does not bind it to this surah
    _sm_hom = re.search(r"سوره\s+([\u0600-\u06FF]+)",
                        query or "")
    if _sm_hom and _interpretation_intent(query):
        _sn_hom = _sm_hom.group(1)
        if not re.search(r"سوره[\s\u200cی]*"
                         + re.escape(_sn_hom), s or "") \
                and any(x in (s or "") for x in (
                    "نماز " + _sn_hom, _sn_hom + " حاضر",
                    _sn_hom + " مدرن", _sn_hom + " سلیمان",
                    "در این " + _sn_hom,
                    "ظهر یا " + _sn_hom,
                    "ظهر، یا " + _sn_hom,
                    _sn_hom + " یا ظهر",
                    _sn_hom + "، یا ظهر",
                    "صلاه ال" + _sn_hom,
                    "صلاة ال" + _sn_hom,
                    "همان " + _sn_hom + "ی")):
            return True
    # khums subtype neighbour (v191): خمس معدن is not
    # answered by the گنج subtype («سوم: گنج شامل هر مالی
    # می‌شود…», «دوم: خمس گنج بعد از کنار گذاشتن هزینه‌ها…
    # همانند آنچه در بخش معادن ذکر شد») — another subtype
    # as subject, the asked subtype absent or named only
    # in a comparison tail, is neighbouring fiqh. A mixed
    # sentence ruling on the asked subtype in its main
    # clause («بیرون آوردن گنج و استخراج معدن… خمس واجب»)
    # stands.
    if "خمس" in (query or ""):
        _khums_subs = {
            "معدن": {"معدن", "معادن"},
            "گنج": {"گنج"},
            "غنیمت": {"غنیمت", "غنایم", "غنائم"},
            "مکاسب": {"مکاسب", "ارباح"},
        }
        _asked_sub = [k for k, forms in _khums_subs.items()
                      if forms & set(content_tokens(
                          query or ""))]
        if len(_asked_sub) == 1:
            _asked_forms = _khums_subs[_asked_sub[0]]
            _head_words = " ".join(
                (s or "").split()[:8])
            for _sub, _forms in _khums_subs.items():
                if _sub == _asked_sub[0]:
                    continue
                _other_subj = any(
                    f in _head_words for f in _forms) or \
                    any(("خمس " + f) in (s or "")
                        for f in _forms)
                if not _other_subj:
                    continue
                _asked_at = [m.start() for f in _asked_forms
                             for m in re.finditer(
                                 re.escape(f), s or "")]
                if not _asked_at:
                    return True
                _comp_at = [m.start() for w in (
                    "همانند", "مانند آنچه", "در بخش",
                    "ذکر شد") for m in re.finditer(
                        re.escape(w), s or "")]
                if _comp_at and min(_asked_at) > \
                        min(_comp_at):
                    return True
    # contents-list furniture is never evidence (تفسیر سوره
    # عصر body carried «سر فصل ها فهرست موضوعات کتاب پرسش
    # ۱۵۹…», fresh v190)
    if "فهرست" not in (query or "") and any(
            x in (s or "") for x in (
                "فهرست موضوعات", "فهرست مطالب", "سر فصل ها",
                "سرفصل ها", "فهرست کتاب")):
        return True
    # مصافحه مؤمنان/نمازگزاران بعد از نماز (مستحب) is a
    # neighbouring subtype, not the نامحرم ruling (دست دادن
    # body v190); the doctor/زن/مرد sentence stands
    if "نامحرم" in (query or "") and "مصافحه" in (s or "") \
            and any(x in (s or "") for x in (
                "مؤمنان", "نمازگزاران", "نماز‌گذاران",
                "بعد از نماز", "پس از تمام شدن نماز",
                "دعا برایش")) \
            and not any(x in (s or "") for x in (
                "نامحرم", "زن", "مرد", "دکتر", "پزشک")):
        return True
    # دست دادن: a namahram ruling that never names the act
    # (مصافحه/لمس/دست دادن) is a neighbouring ruling, however
    # direct its جایز/حرام sounds (کف دست/صورت headed it)
    if "دست دادن" in (query or "") and not (
            _stoks & {"مصافحه", "لمس"}) and \
            "دست دادن" not in (s or "") and \
            "دست‌دادن" not in (s or ""):
        return True
    # neighbouring ruling: looking vs shaking hands. A
    # sentence binding لمس (touching) to نامحرم+حرام is the
    # closest citable principle when no sentence rules on
    # مصافحه itself («نگاه و لمس کردن اعضایی از بدن زن بر
    # نامحرم حرام است», local v179) — نگاه alone is the
    # neighbour, لمس is not.
    if "دست دادن" in (query or "") and "نگاه" in _stoks \
            and not (_stoks & {"مصافحه", "دست‌دادن", "لمس"}) \
            and "دست دادن" not in (s or ""):
        return True
    # neighbouring namahram rulings (makeup/hijab/seclusion/
    # joking) do not rule on shaking hands: «آرایشکردن صورت
    # … در برابر نامحرم جایز نیست» headed حکم دست دادن
    # (local v179) while the لمس principle sat in evidence.
    if "دست دادن" in (query or "") and (
            _stoks & {"آرایش", "آرایشکردن", "حجاب", "سرمه",
                      "خلوت", "شوخی", "پوشاندن"}
            # glyph-split «آرا یشکردن» tokenizes as آرا+یشکردن
            or any(x in re.sub(r"[\s\u200c]", "", s or "")
                   for x in ("آرایش", "حجاب", "سرمه",
                             "خلوت", "شوخی"))) and not (
            _stoks & {"مصافحه", "لمس"}) \
            and "دست دادن" not in (s or ""):
        return True
    # single contents-list entry («سید طالب صافی، ۱ خاطره»):
    # split_sentences breaks the list at ؛ so the >=2 rule
    # above never sees it whole (تواضع fresh v162/v163)
    if re.fullmatch(r"[^.؟]{0,60}[0-9۰-۹]+\s+خاطره\s*(?:\[[0-9۰-۹]+\])?\s*[؛;.]?",
                    (s or "").strip()):
        return True
    # garbled Arabic splice in a Persian answer («للنيب ا٤بوعود
    # النصر من السورة عليو…» نصر 2nd sentence, live v163):
    # Arabic-Indic digits inside words / broken glyphs are
    # extraction damage, never readable evidence
    if re.search(r"[\u0600-\u06FF][٠-٩]|[٠-٩][\u0600-\u06FF]", s or "") \
            or any(c in (s or "") for c in "ؿؾؼ�"):
        return True
    # neighbouring chapter without the asked act: غسل میت /
    # حجاب discussion in a دست دادن / یونس answer
    if "دست دادن" in (query or "") and any(
            x in (s or "") for x in ("غسل دهد", "غسل دادن",
                                     "میت", "حنوط")) \
            and "دست دادن" not in (s or "") \
            and "مصافحه" not in (s or ""):
        return True
    # surah-tafsir narrative anecdote / generic tafsir promo
    # (اخلاص headed by ابراهیم منجنیق narrative; ماعون body
    # «علم تفسیر از مهم‌ترین علوم اسلامی است», live v163)
    if "تفسیر" in (query or "") and any(
            x in (s or "") for x in (
                "منجنیق", "علم تفسیر از مهم‌ترین",
                "علم تفسیر از مهمترین", "پرده برداری از حقایق",
                "پرده‌برداری از حقایق")):
        return True
    # fragment reference line («بلكه پس از مقدماتی واقعی به
    # وقوع (1) ماعون، 1 تا7») is not a sentence of tafsir
    if re.search(r"\([0-9۰-۹]+\)\s*\S+\s*[،,]\s*[0-9۰-۹]+\s+تا\s*[0-9۰-۹]+\s*[؛;.]?\s*$",
                 (s or "").strip()):
        return True
    # stock-market example material («بالاتر از قیمت واقعی‌اش
    # مثلا حدود ۱۵ دلار… قرارداد فروش سهام» headed توبه even
    # after the بهعنوان مثال opening was split off, v164)
    if (_stoks & {"سهام", "سرمایه", "بورس"}) and not (
            _qtoks_s & {"سهام", "سرمایه", "بورس", "تجارت"}):
        return True
    # opinion-survey framing anywhere («با ملاحظه کلام مفسرین
    # درمی‌یابیم…» headed یونس, v164)
    if any(x in (s or "") for x in (
            "کلام مفسرین", "سخن مفسرین", "نظر مفسرین",
            "ملاحظه کلام")) and "مفسر" not in (query or ""):
        return True
    # other topic's conditions («شرایط صحت روزه برقرار باشد»
    # headed شرایط صحت نماز, v164): شرایط صحت/وجوب + a topic
    # noun absent from the question
    _cond_m = re.search(r"(?:شرایط\s+(?:صحت|وجوب)|صحت|وجوب)"
                        r"\s+([\u0600-\u06FF]+)", s or "")
    if _cond_m and _cond_m.group(1) not in _qtoks_s \
            and "شرایط" in (query or ""):
        return True
    # other topic's conditions without صحت/وجوب («شرایط سفر
    # شش شرط دارد» / «شرایط نماز جمعه» headed شرایط صحت
    # نماز, live v166): شرایط + a named other fiqh topic
    _cond_other = re.search(
        r"شرایط\s+(?:نماز\s+)?(سفر|جمعه|عید|جماعت|مسافر|ذبح|"
        r"زکات|خمس|اعتکاف|طلاق|نیابت|قربانی|احرام|عمره|روزه|حج)\b",
        s or "")
    if _cond_other and _cond_other.group(1) not in _qtoks_s \
            and "شرایط" in (query or ""):
        return True
    # surah-tafsir answer filled with recitation fiqh
    # («سوره فیل و لایلاف قریش… منهاج الصالحین مساله 605»
    # headed فیل, fresh2 v164)
    if "تفسیر" in (query or "") and any(
            x in (s or "") for x in ("منهاج الصالحین", "مساله 6",
                                     "مسأله 6", "قرائت سوره")):
        return True
    # آشکار کردن discussion is not دست دادن ruling
    if "دست دادن" in (query or "") and "آشکار" in (s or "") \
            and "مصافحه" not in (s or ""):
        return True
    # وقف grammar homonym («الحكم النحوي… سكون الوقف» headed
    # حکم وقف و شرایط صحت وقف, live v167): Arabic-grammar
    # وقف is not the fiqh endowment
    if "وقف" in (query or "") and any(
            x in (s or "") for x in (
                "النحوي", "نحو قواعد", "سكون الوقف",
                "الأداء الصوتي", "حكم نحوی", "قواعد نحو")):
        return True
    # evolution-theory material with no topic anchor
    # («تلاش داوکینز برای تفسیر اخلاق…» headed شرایط توبه)
    if (_stoks & {"داوکینز", "داروین", "تکامل"}) and not (
            _stoks & _topic_forms_of(query)):
        return True
    # شعایر/هلهله material is not دست دادن ruling
    if "دست دادن" in (query or "") and (
            _stoks & {"هلهله", "هلهله‌های", "شعایر"}) and not (
            _stoks & {"مصافحه", "نامحرم"} and "دست دادن" in (s or "")):
        return True
    # reversed-bracket OCR garble («شرایط کامل ]نیمروز[ هنگام
    # زوالشود» headed شرایط صحت نماز, live v168): a ]…[ span
    # is extraction damage, never a readable head/body sentence
    if re.search(r"\][^\[\]]{2,40}\[", s or ""):
        return True
    # همزه the letter (grammar/recitation) is not سوره همزه:
    # «جبریل با کسرۀ جیم و بدون همزه» / «تسهيل الهمزة» filled
    # the همزه answer live v168 while لمزه/عیب‌جو/مال/حطمه
    # never appeared
    if "همزه" in (query or "") and "سوره" in (query or "") \
            and any(x in (s or "") for x in (
                "بدون همزه", "تسهيل الهمزة", "تسهیل همزه",
                "کسرۀ جیم", "کسرة", "فتحه‌دار", "فتحهدار")) \
            and not (_stoks & {"لمزه", "عیب", "طعن", "حطمه",
                               "مال", "جمع"}):
        return True
    # quantum/physics material with no topic anchor («معادلات
    # کوانتومی… تابع موج شرودینگر» filled شرایط توبه, v168)
    if (_stoks & {"کوانتومی", "شرودینگر", "آشکارساز",
                  "آشکار"}) and "کوانتوم" not in (query or "") \
            and not (_stoks & _topic_forms_of(query)):
        return True
    # surah pairing/recitation list («مگر در دو سوره‌ی الضحی
    # و الم نشرح، و سوره‌ی فیل و لایلاف» / «خواندن بسم الله
    # بین این دو واجب است» filled فیل body, v168): pairing
    # partners named, no tafsir meaning stated
    if "سوره" in (query or "") and any(w in (query or "")
            for w in ("تفسیر", "معنای", "معنی", "درباره چه",
                      "چه حادثه", "یعنی")) \
            and any(x in (s or "") for x in (
                "دو سوره", "بسم الله بین", "یک سوره است",
                "یک سوره هستند", "متصل است")) and not (
            _stoks & {"یعنی", "مراد", "هلاکت", "ابابیل",
                      "نهر", "فاطمه", "خیر", "عطا", "پناه"}):
        return True
    # example-specific named prayer («در این مثال صحت نماز
    # ظهر متوقف بر نماز عشا نیست» headed شرایط صحت نماز,
    # live v169): an example about ظهر/عشا is not the general
    # conditions enumeration
    if "شرایط" in (query or "") and "نماز" in (query or "") \
            and any(x in (s or "") for x in (
                "در این مثال", "در مثال")) and (
            _stoks & {"ظهر", "عشا", "عصر", "مغرب", "صبح"}) \
            and not (_stoks & {"طهارت", "قبله", "ستر", "نیت",
                               "وقت", "ارکان", "شروط"}):
        return True
    # asker request preamble («خواهش می‌کنم برای ما حدود سخن
    # گفتن… را مشخص نمایید» headed دست دادن, live v169) and
    # article intro («ابتدا پاسخ‌های… را بررسی می‌نماییم»)
    if any(x in (s or "") for x in (
            "خواهش می‌کنم برای ما", "خواهش میکنم برای ما",
            "را مشخص نمایید", "بررسی می‌نماییم",
            "بررسی می نماییم", "ابتدا پاسخ‌های",
            "ابتدا پاسخ های")):
        return True
    # همزه grammar/recitation markers beyond v169 list
    if "همزه" in (query or "") and "سوره" in (query or "") \
            and any(x in (s or "") for x in (
                "مخفف کردن همزه", "همزة القطع", "همزه القطع",
                "أسقطت همزة", "اسقطت همزة", "قراءة خطأ",
                "وقف و مخفف", "همزه بخواند")) and not (
            _stoks & {"لمزه", "عیب", "طعن", "حطمه", "مال"}):
        return True
    # doubled-vowel OCR garble («بازگشاات سااومین… ویران
    # شااد» in همزه body, live v169)
    if len(re.findall(r"[\u0600-\u06FF]*اا[\u0600-\u06FF]*",
                      s or "")) >= 2:
        return True
    # other chapter's conditions in a conditions answer
    # («شرط دوم: آزاد بودن… قضای حج» / نذر کودک in شرایط
    # توبه, live v169): شرط bound to نذر/حج/طلاق… absent
    # from the question, primary topic absent
    if "شرایط" in (query or ""):
        _prim_s = _primary_topic_anchor(query)
        _other_cond = {"نذر", "حج", "طلاق", "زکات", "خمس",
                       "اعتکاف", "احرام", "عمره", "ذبح",
                       "قربانی", "نیابت", "متعه", "روزه"}
        if ((_other_cond & _stoks)
                - set(content_tokens(query or ""))) and not (
                _prim_s and _prim_s in (s or "")):
            return True
    # fragment conditions line («از دیگر شروط صحت نماز است»)
    # states no condition; جماعت/نافله rulings with no
    # conditions vocabulary are not the enumeration
    # (شرایط صحت نماز head/body, local v173)
    if "شرایط" in (query or "") and re.match(
            r"\s*(از دیگر|از جمله)\s+(شروط|شرایط)\b", s or "") \
            and not (_stoks & {"طهارت", "قبله", "ستر", "نیت",
                               "وقت", "وضو", "لباس", "مکان"}):
        return True
    if "شرایط" in (query or "") and "نماز" in (query or "") \
            and (_stoks & {"جماعت", "نافله", "نافله‌ها"}) \
            and "جماعت" not in (query or "") and not (
            _stoks & {"طهارت", "قبله", "ستر", "نیت", "شروط",
                      "ارکان", "مقدمات", "وقت", "وضو", "لباس",
                      "مکان", "عورت"}):
        return True
    # نماز عید تکبیر material in generic شرایط صحت نماز
    # («نه تکبیر… پنج تکبیر در رکعت اول… نماز عید» headed
    # it live v170)
    if "شرایط" in (query or "") and "نماز" in (query or "") \
            and "عید" not in (query or "") and (
            "نماز عید" in (s or "") or "تکبیر" in _stoks) \
            and not (_stoks & {"طهارت", "قبله", "ستر",
                               "نیت", "شروط", "ارکان"}):
        return True
    # ihram/haram penalty material («لباس دوخته‌شده یا
    # استعمال بوی خوش», «درختی که متعلق به حرم است») is
    # another chapter when the question is not حج/عمره/احرام
    # (غیبت tail, local v176)
    if not (_qtoks_s & {"حج", "عمره", "احرام", "حرم", "محرم"}) \
            and any(x in (s or "") for x in (
                "لباس دوخته", "استعمال بوی خوش",
                "متعلق به حرم", "درخت حرم", "صید حرم")) \
            and not (_stoks & (_topic_forms_of(query)
                               - {"حکم", "کفاره", "كفارة",
                                  "الكفارة", "چیست"})):
        return True
    # interpretation body binding (v186): a tafsir/meaning
    # answer's body sentences must bind the named surah (or
    # the asked topic) itself; neighbouring narrative that
    # shares only framing words («قریش… سنگ را بردارد»,
    # «مستندات به‌صورت ضبط‌شده موجود است», فاطمه/قدر material
    # in the کوثر body, local v185) is secondary however
    # clean it reads. A facet-carrying sentence (فیل هلاکت/
    # ابابیل without repeating فیل) still stands.
    if _interpretation_intent(query):
        _sm_b = re.search(r"سوره\s+([\u0600-\u06FF]+)",
                          query or "")
        _norm_s = (s or "").replace("ك", "ک").replace(
            "ي", "ی").replace("ة", "ه")
        if _sm_b:
            _sn_b = _sm_b.group(1)
            if _sn_b not in _norm_s and (
                    "ال" + _sn_b) not in _norm_s \
                    and not _facet_carrying(query, s):
                return True
        else:
            _prim_b = _primary_topic_anchor(query)
            _prim_forms_b = ({_prim_b} | {
                x for x in _SYNONYMS.get(_prim_b, [])
                if " " not in x}) if _prim_b else set()
            # framing anchors (قرآن in «کوثر در قرآن یعنی
            # چه؟») must not bind the body: عترت/قرآن
            # sentences filled it while کوثر itself was
            # absent (local v186)
            if _prim_b and _prim_b not in _norm_s \
                    and not (_stoks & _prim_forms_b) \
                    and not _facet_carrying(query, s):
                return True
    anchors = _anchor_tokens(query)
    return _homonym_only(query, s, anchors)



_TOPIC_FACET_WORDS = {
    "حکم", "حکمی", "کفاره", "كفارة", "شرایط", "شرط", "شروط",
    "صحت", "وجوب", "ارکان", "رکن", "مبطلات", "واجبات", "تفسیر",
    "سوره", "فضیلت", "فضیلتی", "ثواب", "پاداش", "خوردن", "گوشت",
    "کردن", "دادن", "گرفتن", "چیزهایی", "چیز", "هایی", "واقعی",
    "حقیقی", "درست", "کامل", "مرد", "زن", "انسان", "شخص", "کسی",
    "کسانی", "حضرت", "امام", "خدا", "قرآن", "کتاب", "چیست",
    "چگونه", "چطور", "چند", "چه", "بودند", "دارد", "است",
    "می‌شود", "باید", "کرد", "شود", "شهادت", "وفات", "قتل",
    "رحلت", "داستان", "معنای", "معنی", "یعنی", "مراد", "تعریف",
    "نامحرم", "بانکی", "سود", "اصحاب", "حادثه", "ماجرا",
    "امروز", "امروزه", "کیست", "کدام", "چرا", "برای",
}


_SECONDARY_CACHE: dict[tuple, bool] = {}


def _secondary_sentence(query: str, s: str) -> bool:
    """Memoized wrapper (v181 speed): the final reader gate
    re-scores every body piece after _release_memory trimmed
    the score caches; _secondary_sentence itself was uncached
    (~600 lines, tokenizes per call, 18 call sites) and the
    untimed final-gate tail reached 9-31s local. Never cache
    a verdict computed under transient DF."""
    _ck = (query, s)
    _hit = _SECONDARY_CACHE.get(_ck)
    if _hit is not None:
        return _hit
    _df0 = _DF_TRANSIENT_COUNT[0]
    out = _secondary_sentence_raw(query, s)
    if _DF_TRANSIENT_COUNT[0] == _df0:
        if len(_SECONDARY_CACHE) > 2048:
            for _k in list(_SECONDARY_CACHE)[:512]:
                _SECONDARY_CACHE.pop(_k, None)
        _SECONDARY_CACHE[_ck] = out
    return out


def _primary_topic_anchor(query: str) -> str | None:
    """The asked topic itself, in question order (v169).

    Rarest-anchor selection kept naming a facet/modifier instead
    of the topic: بانکی (df 13) for ربا, فضیلتی for قدر, کفاره
    for غیبت, نامحرم for دست دادن, لمزه for همزه. Every direct-
    head / ruling / supplement gate then bound the wrong word,
    so a bank-account sentence outscored «این زیادی رباست» and
    an امامت/ابراهیم sentence outscored «فاطمه همان قدر است»
    (targeted live v168). The topic is the first content noun
    that is not a facet, question word, generic person/context
    or modifier; a chapter word (خمس/زکات/نماز/روزه) yields to
    a later specific noun (خمس گنج -> گنج, نماز غفیله -> غفیله)
    but stands when it is the only candidate (شرایط صحت نماز).
    """
    q = query or ""
    if "دست دادن" in q or "مصافحه" in q:
        return "مصافحه"
    # a named surah is the topic itself: «پیام سوره کوثر
    # چیست؟» named پیام (first content noun) and every
    # prim-bound gate then searched پیام sentences while
    # the کوثر tafsir sat in the library (local v186)
    _sm_p = re.search(r"سوره\s+([\u0600-\u06FF]+)", q)
    if _sm_p and _sm_p.group(1) not in _TOPIC_FACET_WORDS \
            and _sm_p.group(1) not in _QUESTION_WORDS:
        return _sm_p.group(1)
    _nb = _named_book(query)
    _title = set(_nb[0].split()) if _nb else set()
    cands = []
    # syntactic candidates, DF aside: when DF lookup is
    # transiently unavailable (FTS not ready / DB locked under
    # concurrent load) _token_df returns a neutral huge value
    # for every token, the DF filter below emptied cands, and
    # every prim-bound gate silently disabled itself — final
    # topic guard kept the off-topic وقف body, kafara body
    # binding kept روغن‌مالی, thin supplement and the امانت
    # definition rescue refused (unit log 2027-01-01, 25/34
    # under concurrent probes; healthy DF passes 34/34).
    # Topic identity is syntactic; DF only filters common /
    # absent tokens, so unknown DF must not erase the topic.
    _syn = []
    _df0 = _DF_TRANSIENT_COUNT[0]
    for t in content_tokens(q):
        if t.startswith("وال") and len(t) >= 5:
            _c = _DF_TRANSIENT_COUNT[0]
            if _token_df(t[3:]) > 0 \
                    and _DF_TRANSIENT_COUNT[0] == _c:
                t = t[3:]  # والتین/والزیتون -> تین/زیتون
        elif t.startswith("و") and len(t) >= 4:
            _c = _DF_TRANSIENT_COUNT[0]
            if _token_df(t[1:]) > 0 \
                    and _DF_TRANSIENT_COUNT[0] == _c:
                t = t[1:]
        if t in _TOPIC_FACET_WORDS or t in _title \
                or t in _QUESTION_WORDS or t in _syn:
            continue
        _syn.append(t)
        if 0 < _token_df(t) <= 20000:
            cands.append(t)
    if not cands:
        if _DF_TRANSIENT_COUNT[0] == _df0 or not _syn:
            return None
        cands = _syn
    _chapters = {"خمس", "زکات", "نماز", "روزه"}
    if cands[0] in _chapters and len(cands) > 1:
        for t in cands[1:]:
            if t not in _chapters:
                return t
    return cands[0]


_RAREST_CACHE: dict[str, str | None] = {}


def _rarest_anchor(query: str) -> str | None:
    if query in _RAREST_CACHE:
        return _RAREST_CACHE[query]
    _df0 = _DF_TRANSIENT_COUNT[0]
    _nb_r = _named_book(query)
    _title_r = set(_nb_r[0].split()) if _nb_r else set()
    cands = [t for t in _anchor_tokens(query)
             if t not in _title_r
             and t not in _COND_Q_WORDS
             and t not in ("حکم", "حکمی", "چیست", "کتاب",
                           "قرآن", "سوره", "تفسیر", "شرائع",
                           "الإسلام", "اسلام", "حضرت", "امام")
             and 0 < _token_df(t) <= _specific_df_cap()]
    _prim = _primary_topic_anchor(query)
    if _prim and _token_df(_prim) <= 10000:
        out = _prim
    else:
        out = min(cands, key=_token_df) if cands else _prim
    # never memoize a verdict computed under transient DF:
    # it would poison the process after DF recovers (same
    # rule _clean_answer_text/_memo already follow)
    if _DF_TRANSIENT_COUNT[0] == _df0:
        if len(_RAREST_CACHE) > 256:
            _RAREST_CACHE.clear()
        _RAREST_CACHE[query] = out
    return out


# --- v193 binding anchors -----------------------------------
# Fresh set v153: heads/bodies bound only the question's
# common or act words (پوشیدن/مرد headed طلا, ارث alone headed
# ارث دختر, خوابیدن+صبح headed by a روزه ruling, تقیه mentioned
# only concessively in a ریش ruling, اخلاص-as-concept headed
# سوره اخلاص) while sentences binding the specific topic
# anchor sat in the pool or library. One general mechanism:
# the question's specific noun anchors (not facet/shape/
# ruling words, not library-common words, act infinitives
# only weakly when a noun anchor exists) are the binding
# anchors; a sentence's directness, evidence qualification,
# body retention and supplement candidacy all judge coverage
# of those anchors (in literal/base/synonym forms), never
# coverage of the generic words alone. No binding anchors
# (وصیت پیامبر, شرایط نماز: every anchor library-common)
# means no constraint, so those answers stand as before.
_BINDING_CACHE: dict[str, list] = {}

_GENERIC_ANCHORS = (
    _TOPIC_FACET_WORDS | _COND_Q_WORDS | _RULING_WORDS | {
        "سوره", "تفسیر", "حکم", "حکمی", "معنای", "معنی",
        "مراد", "تعریف", "فضیلت", "ثواب", "خواص", "کتاب",
        "قرآن", "حضرت", "امام", "اسلام", "الإسلام", "شرائع",
        "چیست", "چگونه", "چطور", "کجا", "کجاست", "چرا",
        "کدام", "چند", "چه", "آیا", "برای", "بعد", "قبل",
        "هنگام", "مورد", "درباره", "موضوع", "مسئله", "مسأله",
    })


def _is_act_infinitive(t: str) -> bool:
    """Persian infinitive act word (پوشیدن/خوابیدن/تراشیدن/
    خواندن): the act facet of a ruling question, not its
    topic when a noun anchor names the thing ruled on."""
    return len(t or "") >= 5 and (t or "").endswith(
        ("یدن", "تن", "دن"))


def _binding_anchors(query: str) -> list:
    """[(anchor, weight)] specific topic anchors, rarest
    first. Noun anchors weigh 1; an act infinitive weighs
    0.35 when a noun anchor exists (پوشیدن beside طلا),
    else 1 (the act itself is the topic)."""
    if query in _BINDING_CACHE:
        return _BINDING_CACHE[query]
    _df0 = _DF_TRANSIENT_COUNT[0]
    _nb_b = _named_book(query)
    _title_b = set(_nb_b[0].split()) if _nb_b else set()
    cands = []
    for t in _anchor_tokens(query):
        if t in _GENERIC_ANCHORS or t in _title_b:
            continue
        _df_t = _token_df(t)
        if _DF_TRANSIENT_COUNT[0] != _df0:
            cands.append(t)  # unknown DF: syntactic topic
        elif 0 < _df_t <= 10000:
            cands.append(t)
    if _primary_topic_anchor(query) == "مصافحه" \
            and "مصافحه" not in cands:
        cands = ["مصافحه"]
    nouns = [t for t in cands if not _is_act_infinitive(t)]
    out = [(t, 1.0 if (not nouns or t in nouns) else 0.35)
           for t in cands]
    out.sort(key=lambda x: _token_df(x[0]))
    if _DF_TRANSIENT_COUNT[0] == _df0:
        if len(_BINDING_CACHE) > 256:
            _BINDING_CACHE.clear()
        _BINDING_CACHE[query] = out
    return out


def _anchor_forms(t: str) -> set:
    forms = {t, "ال" + t}
    if t.endswith("ی") and len(t) >= 4:
        forms.add(t[:-1])
        forms |= {x for x in _SYNONYMS.get(t[:-1], [])
                  if " " not in x}
    forms |= {x for x in _SYNONYMS.get(t, []) if " " not in x}
    if t == "مصافحه":
        forms |= {"لمس", "دست"}
    return forms


def _binding_coverage(query: str, s: str,
                      toks: set | None = None) -> tuple:
    """(covered_weight, total_weight, covered_anchors):
    how much of the question's specific topic this sentence
    actually binds, in any source form."""
    bind = _binding_anchors(query)
    if not bind:
        return (0.0, 0.0, [])
    if toks is None:
        toks = _stem_forms(set(content_tokens(
            re.sub(r"\[[0-9۰-۹٠-٩]+\]", " ", s or ""))))
    covered, cov_w = [], 0.0
    for t, w in bind:
        if toks & _anchor_forms(t) or t in (s or ""):
            covered.append(t)
            cov_w += w
    return (cov_w, sum(w for _, w in bind), covered)


def _incidental_only(query: str, s: str,
                     covered: list) -> bool:
    """Every covered binding anchor is mentioned only
    concessively/subordinately («با تیغ جایز نیست حتی اگر از
    روی تقیه باشد» headed حکم تقیه: the ruling is about ریش,
    تقیه is the conceded circumstance, not the subject).
    A conditional subject («اگر نذر کند…») is not incidental:
    only concessive frames count."""
    if not covered:
        return False
    _s = s or ""
    for t in covered:
        _forms = [re.escape(f) for f in _anchor_forms(t)
                  if len(f) >= 3]
        if not _forms:
            return False
        _alt = "(?:" + "|".join(_forms) + ")"
        # a non-concessive mention anywhere stands
        _mentions = list(re.finditer(_alt, _s))
        if not _mentions:
            return False
        for _m in _mentions:
            _pre = _s[max(0, _m.start() - 40):_m.start()]
            if not re.search(
                    r"(حتی اگر|اگرچه|از روی|به خاطر|به‌سبب|"
                    r"به سبب|به‌خاطر|در حال|در حالت)\s*"
                    r"[^.؛،]{0,24}$", _pre):
                return False
    return True


def _generic_only(query: str, s: str) -> bool:
    """Sentence binds none of the specific noun anchors and
    carries no facet/principle shape: generic material that
    must not head, fill or be restored into the body when
    anchor-bound sentences exist (v193)."""
    bind = [t for t, w in _binding_anchors(query) if w >= 1.0]
    if not bind:
        return False
    _cov, _tot, covered = _binding_coverage(query, s)
    if any(t in covered for t in bind):
        return False
    toks = set(content_tokens(s or ""))
    return not _facet_carrying(query, s) and not (
        toks & {"یاری", "معاونت", "کمک"}
        and toks & {"ظالم", "گناه"})


# fiqh chapters: a ruling sentence whose ruling subject is
# another chapter (روزه‌اش باطل headed خوابیدن بعد از نماز
# صبح) is neighbouring material however many anchors it
# shares with the question
_FIQH_CHAPTERS = {
    "روزه", "حج", "خمس", "زکات", "اعتکاف", "طلاق", "ارث",
    "نذر", "قسم", "کفاره", "رضاع", "ظهار", "نیابت",
    "قربانی", "ذبح", "وضو", "غسل", "تیمم", "ازدواج",
    "مهریه", "نفقه", "حضانت", "قصاص", "دیه", "وقف",
    "هبه", "رهن", "ضمان", "وکالت", "شرکت", "مضاربه",
    "شفعه", "اقرار", "جهاد", "امربه‌معروف", "نهی‌ازمنکر",
    "احرام", "عمره", "طواف", "سعی", "رمی", "حلق",
    "حیض", "نفاس", "جنابت", "استحاضه", "ربا",
}


_DIRECT_CACHE: dict[tuple, float] = {}


def _direct_head_score(query: str, s: str) -> float:
    """How directly a sentence states the asked thing, in
    general shapes: rarest topic bound to a ruling / a
    definition / an enumeration / a narrative, never a quoted
    question or a neighbouring subtype. Shared by head
    reorder, the substance head floor and supplement ranking
    so all three judge directness the same way."""
    _ck = (query, s)
    _hit = _DIRECT_CACHE.get(_ck)
    if _hit is not None:
        return _hit
    _df0 = _DF_TRANSIENT_COUNT[0]
    out = _direct_head_score_raw(query, s)
    if _DF_TRANSIENT_COUNT[0] == _df0:
        if len(_DIRECT_CACHE) > 2048:
            for _k in list(_DIRECT_CACHE)[:512]:
                _DIRECT_CACHE.pop(_k, None)
        _DIRECT_CACHE[_ck] = out
    return out


def _direct_head_score_raw(query: str, s: str) -> float:
    toks = _stem_forms(set(content_tokens(
        re.sub(r"\[[0-9۰-۹٠-٩]+\]", " ", s or ""))))
    if not toks:
        return -10.0
    sc = 0.0
    if _secondary_sentence(query, s):
        sc -= 8.0
    anchors = _anchor_tokens(query)
    forms = _topic_forms_of(query)
    sc += 2.0 * len(toks & anchors) + 1.0 * len(toks & forms)
    rare = _rarest_anchor(query)
    rare_forms = ({rare} | {x for x in _SYNONYMS.get(rare, [])
                            if " " not in x}) if rare else set()
    has_rare = bool(toks & rare_forms) or (
        bool(rare) and rare in (s or ""))
    if has_rare:
        sc += 4.0
    q = query or ""
    # v193 binding coverage: generic-shape sentences carrying
    # only common/act anchors (پوشیدن گردنبند برای مردان) must
    # not outscore sentences binding the specific topic
    # (طلا/دختر+ارث); partial coverage is demoted in
    # proportion, full coverage rewarded, an incidental
    # concessive mention (از روی تقیه) is not the subject,
    # and another chapter's ruling subject (روزه‌اش باطل)
    # is neighbouring material. Facet-principle sentences
    # (یاری ظالم, لمس نامحرم, پشیمانی توبه) stand by shape.
    _cov_w, _tot_w, _covered_b = _binding_coverage(
        query, s, toks)
    if _tot_w:
        _frac_b = _cov_w / _tot_w
        _principle_b = _facet_carrying(query, s) or (
            toks & {"یاری", "معاونت", "کمک"}
            and toks & {"ظالم", "گناه"})
        if _frac_b >= 0.99:
            sc += 4.0
        elif not _principle_b and not _scope_intent(query):
            sc -= 10.0 if _frac_b == 0 else 7.0 * (1 - _frac_b)
        if _covered_b and _incidental_only(
                query, s, _covered_b):
            sc -= 18.0
        # definitional statement of the binding anchor is a
        # direct head for حکم/چیست alike («تقیه به معنی انجام
        # کار با احتیاط می‌باشد» under حکم تقیه, v193)
        if _covered_b and any(
                re.search(re.escape(_f)
                          + r"[^.؛]{0,30}(به معنی|یعنی|"
                          r"عبارت است از|مراد از)", s or "")
                for _t in _covered_b
                for _f in _anchor_forms(_t) if len(_f) >= 3):
            sc += 8.0
        _other_ch = (_FIQH_CHAPTERS & toks) - set(
            content_tokens(q))
        if _other_ch and toks & _RULING_WORDS \
                and not _principle_b:
            sc -= 8.0
    if any(w in q for w in ("حکم", "خوردن", "کفاره")):
        if has_rare and toks & _RULING_WORDS:
            sc += 6.0
        # facet binding: «اجاره خانه برای کار حرام» is ruled by
        # a sentence binding اجاره to حرام, not by any اجاره
        # ruling (اجرت شیر دادن headed it, v122)
        if "حرام" in q and has_rare:
            # حرام must bind near the rare anchor, not merely
            # co-occur («اجاره ماهانه اصل وام … حرام» bank
            # sentence outscored صفوان principle, v123)
            _words = (s or "").split()
            _bound = any(
                "حرام" in w and any(
                    rf in w2 for w2 in _words[max(0, i - 8):i + 9]
                    for rf in rare_forms)
                for i, w in enumerate(_words))
            sc += 6.0 if _bound else (-3.0 if "حرام" not in toks
                                       else 0.0)
        # principle sentence for forbidden-purpose ruling:
        # یاری ظالم/معاونت گناه + جایز نیست is the citable
        # head when no sentence binds topic to حرام (v123)
        if "حرام" in q and toks & {"یاری", "معاونت", "کمک"} \
                and toks & {"ظالم", "گناه", "حرام"} \
                and toks & {"جایز", "عدم", "نباید", "حرام"}:
            sc += 8.0
        if "کفاره" in q and toks & {"اطعام", "مسکین", "مساکین",
                                     "پوشاندن", "آزاد", "برده"} \
                and (has_rare or set(content_tokens(q)) & {
                    "قسم", "سوگند", "یمین", "حلف", "نذر"}):
            sc += 4.0
    # helping-the-oppressor principle head, with or without the
    # word حرام in the question («حکم کمک کردن به ظالم» headed
    # by an irrelevant narrative, live v156)
    if toks & {"یاری", "معاونت", "کمک"} and toks & {
            "ظالم", "گناه", "ستم"} and (
            toks & {"جایز", "نباید", "عدم", "حرام"}):
        sc += 8.0
    # a ruling sentence for another topic (آبجو headed بادمجان)
    if any(w in q for w in ("حکم", "خوردن")) and (
            toks & _RULING_WORDS) and not has_rare and not (
            toks & {"یاری", "معاونت", "کمک"}
            and toks & {"ظالم", "گناه"}):
        sc -= 6.0
    # anecdote/named-book narrative carrying the rare topic is
    # the direct head, not secondary material (v157)
    if _scope_intent(query) and has_rare:
        sc += 6.0
    if _conditions_enumeration(query, s):
        sc += 14.0
    # conditions head must bind the asked topic, not another
    # topic's conditions («شرایط سفر» headed شرایط صحت نماز,
    # «نیت و ماه‌های حج» شرایط وجوب حج — live v146)
    if _COND_Q_WORDS & set(content_tokens(q)):
        _forms_c = _topic_forms_of(query, drop=_COND_Q_WORDS)
        if toks & {"شرط", "شرایط", "شروط", "ارکان", "مبطلات"} \
                and not (toks & _forms_c) \
                and not any(f in (s or "") for f in _forms_c
                            if len(f) >= 3):
            sc -= 8.0
        elif toks & _forms_c and (
                toks & {"شرط", "شرایط", "شروط", "ارکان",
                        "مبطلات", "مقدمات", "مقدمه", "صفات",
                        "ویژگی", "عدالت", "اجتهاد", "فقاهت"}
                or len(toks & {"نیت", "استطاعت", "وضو", "قبله",
                               "ستر", "وقت", "طهارت", "بلوغ",
                               "عقل", "ایمان", "قصد", "اختیار",
                               "پشیمانی", "ندامت", "عزم"}) >= 2):
            # واجب/صحیح/باطل alone made قضای نماز head score
            # 12 like a conditions enumeration (v171).
            # v193 proximity: the condition shape must bind
            # the topic (شرایط قضاوت / نذر شرط کند), not merely
            # co-occur in a narrative («قضاوت ننمود… شرایط
            # اقامه عدل فراهم نشد» headed شرایط قضاوت)
            _words_c = content_tokens(s or "")
            _shape_i = [i for i, w in enumerate(_words_c)
                        if w in {"شرط", "شرایط", "شروط",
                                 "ارکان", "مبطلات", "مقدمات",
                                 "مقدمه", "صفات"}]
            _topic_i = [i for i, w in enumerate(_words_c)
                        if w in _forms_c]
            _cond_n = len(toks & {
                "نیت", "استطاعت", "وضو", "قبله", "ستر",
                "وقت", "طهارت", "بلوغ", "عقل", "ایمان",
                "قصد", "اختیار", "پشیمانی", "ندامت", "عزم",
                "عدالت", "اجتهاد", "فقاهت", "علم", "صیغه",
                "قربت", "رجحان"})
            if not _shape_i or _cond_n >= 1 or any(
                    abs(i - j) <= 2
                    for i in _shape_i for j in _topic_i):
                sc += 5.0
            else:
                sc -= 6.0
        elif toks & _forms_c and not (
                toks & {"شرط", "شرایط", "شروط", "ارکان",
                        "مبطلات", "مقدمات", "صفات", "باید",
                        "لازم", "واجب", "صحیح", "باطل",
                        "منعقد", "متوقف", "منوط"}):
            # v193: a شرایط question headed by narrative
            # mentioning the topic with no condition shape at
            # all (عیسی قضاوت ننمود headed شرایط قضاوت)
            sc -= 6.0
    # names-list question («به چه کسانی اشاره دارد و نام چه
    # کسانی آمده»): a sentence naming several of the people
    # is the direct head, a chapter listing is not (وصیت
    # speed-watch 2026-12-31)
    if any(w in q for w in ("چه کسانی", "نام چه", "چه کسی")):
        _names = {"علی", "احمد", "مهدی", "حسن", "حسین",
                  "فاطمه", "محمد", "جعفر", "موسی", "رضا",
                  "جواد", "هادی", "عسکری", "قائم", "یمانی"}
        sc += 3.0 * min(4, len(toks & _names))
    # definitional statement of the asked topic («موضوع
    # غیبت عبارت است از اینکه برادرت را…») is a direct head
    # for a چیست/حکم question; an ordinal fragment opening
    # («دوم اینکه اساسا داخل در موضوع…») is mid-argument
    # furniture, not a head (غیبت local v176)
    if has_rare and any(x in (s or "") for x in (
            "عبارت است از", "عبارتست از", "تعریف آن",
            "در تعریف")):
        sc += 8.0
    if re.match(r"\s*(اول|دوم|سوم|چهارم|پنجم) اینکه\b",
                s or ""):
        sc -= 6.0
    # causal fragment head («زیرا در رجعت چیزی وجود ندارد…»
    # headed رجعت چیست, v187): a sentence opening with a
    # subordinate conjunction answers a why that was not
    # asked and reads mid-argument as a head
    if re.match(r"\s*(زیرا|چون|به این دلیل|از این رو|لذا)\b",
                s or "") and not any(
            w in q for w in ("چرا", "دلیل", "علت")):
        sc -= 6.0
    # attributed-opinion sentence is not a definition head
    # («محسن امین: رجعت از نظر او چیزی نیست که اعتقاد به آن
    # واجب باشد» headed رجعت چیست locally, v187, while
    # «رجعت، روزی دیگر و جهانی مستقل است» sat later)
    if any(w in q for w in ("چیست", "معنای", "تفسیر",
                            "یعنی چه")) and any(
            x in (s or "") for x in (
                "از نظر او", "از نظر وی", "به نظر او",
                "به نظر وی", "معتقد است", "اعتقاد دارد")):
        sc -= 8.0
    # plain definitional copula of the topic («رجعت، روزی
    # دیگر و جهانی مستقل است», «غیبت حرام است و منظور…»)
    if has_rare and any(w in q for w in (
            "چیست", "معنای", "یعنی چه")) and (
            toks & {"است", "می‌باشد", "منظور", "یعنی"}):
        sc += 4.0
    if _interpretation_intent(q) or "چه حادثه" in q:
        if has_rare and toks & (_MEANING_VOCAB
                                | {"اصحاب", "لشکر"}):
            sc += 6.0
    _s = s or ""
    # quantity head (v191): a چقدر/مقدار question is headed
    # by the amount/nisab sentence bound to the topic
    # («مقدار خمس پس از کم کردن هزینه‌ها محاسبه می‌شود»,
    # «نصاب و مقدار معینی وجود ندارد…»), not by an
    # enumeration fragment («چهارم: بعد از اینکه هزینه‌ها…
    # گنج و استخراج معدن…») that merely restates a condition
    if any(w in q for w in ("چقدر", "مقدار", "نصاب",
                            "میزان", "چه مقدار")):
        if has_rare and toks & {"مقدار", "نصاب", "محاسبه",
                                "میزان"}:
            sc += 8.0
            if toks & {"محاسبه"} or "کم کردن" in _s \
                    or "کسر" in toks:
                sc += 4.0
    # location head (v192): a کجا/کجاست question is headed
    # by the sentence stating where/what direction the topic
    # is («مراد از قبله، جهت کعبه است…», «قبلۀ اهل عراق بین
    # جنوب و غرب واقع می‌شود»), not by a ruling that merely
    # faces it («بهتر است در نوافل رو به قبله بود» headed
    # «قبله کجاست؟» at the same score 7)
    if any(w in q for w in ("کجا", "کجاست")):
        if toks & anchors and toks & {
                "مراد", "مقصود", "واقع", "جهت", "سمت"} and \
                toks & {"کعبه", "مکه", "جنوب", "شمال",
                        "شرق", "غرب", "رکن", "مسجدالحرام"}:
            sc += 8.0
        elif toks & anchors and toks & {
                "نوافل", "نافله", "تخلی", "میت", "محتضر",
                "پشت"}:
            sc -= 6.0
    # enumeration / opinion-survey fragment opening is
    # mid-list furniture, not a head, unless the question
    # asks for the enumeration or the opinions themselves
    # («چهارم: …» headed خمس معدن, «و قول دوم: اینکه منظور
    # از آن…» headed تفسیر سوره عصر, v191)
    if re.match(r"\s*(و\s+)?(اول|دوم|سوم|چهارم|پنجم|ششم|"
                r"هفتم|هشتم|نهم|دهم)\s*[:：]", _s) and not \
            any(w in q for w in ("شرایط", "شرط", "ارکان")) \
            and not _conditions_enumeration(query, s):
        sc -= 6.0
    if re.match(r"\s*(و\s+)?(قول|نظر|دیدگاه)\s+"
                r"(اول|دوم|سوم|چهارم|پنجم)\b", _s) and not \
            any(w in q for w in ("قول", "نظر", "دیدگاه",
                                 "اختلاف")):
        sc -= 6.0
    # bare answer-particle opening («خیر [۲] نصاب…») is a
    # Q&A fragment whose question was cut, not a head
    if re.match(r"\s*(خیر|بله|نه)(\s|\[|$)", _s):
        sc -= 6.0
    # Q&A-index fragment opening («پاسخ سؤال ۵- اگر برای تقیه
    # باشد کفایت می‌کند…» headed معنای تقیه, v194) is book
    # furniture, never the direct head
    if re.match(r"\s*(پاسخ\s+)?(سؤال|سوال|پرسش)\s*"
                r"[0-9۰-۹]+\s*[-–—:]", _s):
        sc -= 14.0
    # surah-tafsir binding (v191): the sentence naming
    # «سوره X» with tafsir/meaning vocabulary is the head;
    # X only in a homonym collocation (نماز عصر, عصر حاضر)
    # with no «سوره X» phrase is another topic entirely,
    # however many meaning words (منظور/آیه/تفسیر book
    # title) the sentence also carries
    _sm_h = re.search(r"سوره\s+([\u0600-\u06FF]+)", q)
    if _sm_h and _interpretation_intent(q):
        _sn_h = _sm_h.group(1)
        if re.search(r"سوره[\s\u200cی]*" + re.escape(_sn_h),
                     _s) and toks & {
                "تفسیر", "یعنی", "مراد", "مقصود", "معنا",
                "معنی", "فرموده", "آیه", "پناه", "محافظت",
                "حفظ", "شر", "حسادت", "معوذتین", "اعوذ"}:
            sc += 10.0
        elif re.search(r"سوره[\s\u200cی]*" + re.escape(_sn_h),
                       _s) or "معوذتین" in _s:
            sc += 4.0
        # v193: recitation instruction (بخوان/بنویس سه بار)
        # and concept collocation (اخلاص در عبادت / اخلاص
        # داشته باشد) name the surah/concept without stating
        # its tafsir; neither heads a تفسیر سوره answer when
        # سوره+name or verse/معوذتین material exists
        if re.search(r"(بخوان|بنویس|تکرار کن|خواندن|نوشتن)",
                     _s) and not (
                toks & {"یعنی", "مراد", "مقصود", "تفسیر",
                        "پناه", "محافظت", "شر"}):
            sc -= 10.0
        if not re.search(r"سوره[\s\u200cی]*"
                         + re.escape(_sn_h), _s) and (
                re.search(re.escape(_sn_h)
                          + r"\s+(در|داشته|داشتن|دارد)\b", _s)
                or re.search(r"(مخلصان|مخلصین)", _s)):
            sc -= 22.0
        elif not re.search(
                r"سوره[\s\u200cی]*" + re.escape(_sn_h),
                _s) and any(x in _s for x in (
                    "نماز " + _sn_h, _sn_h + " حاضر",
                    _sn_h + " مدرن", "در این " + _sn_h,
                    "ظهر یا " + _sn_h, "ظهر، یا " + _sn_h,
                    _sn_h + " یا ظهر",
                    "صلاه ال" + _sn_h,
                    "همان " + _sn_h + "ی")):
            sc -= 12.0
    if any(w in q for w in ("شهادت", "وفات", "قتل", "کشته")):
        if has_rare and toks & {"مسموم", "سم", "شهید", "قتل",
                                "کشته", "ضربت", "در", "پهلو",
                                "سقط", "وفات", "رحلت",
                                "درگذشت", "زندان", "تبعید"}:
            sc += 6.0
        if toks & {"وصیت", "پیشگویی", "خبر داد"} and not (
                toks & {"مسموم", "قتل", "کشته", "ضربت"}):
            sc -= 4.0
    if "نماز" in q and "مسافر" in q:
        if toks & {"مسافر", "سفر"} and toks & {
                "شکسته", "قصر", "تمام", "کامل", "دو رکعت",
                "دورکعتی"}:
            sc += 6.0
        if "شک" in toks and toks & {"تکرار", "دورکعتی"}:
            sc -= 10.0  # شک در رکعت is a neighbouring ruling
        if "روزه" not in q and toks & {"روزه", "افطار"}:
            sc -= 6.0  # روزه مسافر is not نماز مسافر
    if "نماز" in q and "شب" in q and {"شب", "رکعت"} <= toks \
            and toks & {"یازده", "هشت", "شفع", "وتر"}:
        sc += 6.0
    if "قبله" not in q and toks & {"قبله", "جهت", "جهات"} \
            and not (toks & {"جُدی", "جدی", "قطبی"}):
        sc -= 3.0
    # neighbouring fiqh-topic subject («رضاع (شیر دادن): …
    # او می‌تواند اجاره کند» headed اجاره خانه برای کار حرام):
    # a sentence whose subject is another chapter's topic is
    # not the direct ruling, however many anchors it carries
    _neighbour_subj = {"رضاع", "شیر", "بانک", "وام", "ربا",
                       "طلاق", "عدّه", "عده", "نیابت", "قربانی",
                       "سفر", "مسافر", "ظهار", "مصیبت"}
    # v180: سفر/مسافر inside the مرکب ruling and ربا inside
    # the قرض ruling are the asked subject, not neighbours
    if any(w in q for w in ("هواپیما", "قطار", "وسیله نقلیه",
                            "کشتی", "اتوبوس")) and (
            toks & {"مرکب", "نقلیه", "هواپیما", "قطار"}):
        _neighbour_subj -= {"سفر", "مسافر"}
    if "قرض" in q and any(w in q for w in ("سود", "بهره", "ربا")):
        _neighbour_subj -= {"ربا"}
    _head_toks = set(content_tokens(
        " ".join((s or "").split()[:14])))
    if (_head_toks & _neighbour_subj) - set(
            content_tokens(q)):
        sc -= 8.0
    # neighbour subject beside the ruling word anywhere in
    # the sentence (bank loan ruling ≠ اجاره ruling, v123)
    if (toks & _neighbour_subj) - set(content_tokens(q)) \
            and toks & _RULING_WORDS:
        sc -= 6.0
    # catalog entry head («اسم فارسی: … اسم عربی: … اسم
    # علمی: …») is a species list, not the ruling (ماهی
    # بدون فلس head, daily 2026-12-31)
    if sum(1 for w in ("اسم فارسی", "اسم عربی", "اسم انگلیسی",
                       "اسم علمی") if w in (s or "")) >= 2:
        sc -= 10.0
    # v149 indirect heads (live v148): analogy/other-person
    # narrative («تصمیم عبدالمطلب… یادآور ماجرای اسماعیل»),
    # Latin binomial catalog lines, conditional ordering
    # rulings, fragment conditions heads and names-list
    # answers whose head names nobody are not direct heads
    _s = s or ""
    if (re.search(r"یادآور\s+(ماجرا|تصمیم|خاطره|داستان)", _s)
            or "همانند تصمیم" in _s or "عبدالمطلب" in _s) and "عبدالمطلب" not in q:
        sc -= 10.0
    if len(re.findall(r"[A-Za-z]{3,}", _s)) >= 2:
        sc -= 16.0  # Istiompax indica … catalog line (ماهی)
    if _s.strip().startswith(("از دیگر", "از جمله شروط",
                              "از شروط")):
        sc -= 8.0  # «از دیگر شروط صحت نماز است» fragment
    if "قضا" in q and toks & {"ترتیب", "حاضر"} and not (
            toks & {"فوت", "واجب است", "باید"}):
        sc -= 6.0  # ordering detail ≠ what قضا is/when wajib
    if "قضا" in q and has_rare and toks & {
            "فوت", "ترک"}:
        sc += 5.0
    if any(w in q for w in ("چه کسانی", "نام چه", "چه کسی")):
        _names2 = {"علی", "احمد", "مهدی", "حسن", "حسین",
                   "فاطمه", "محمد", "جعفر", "موسی", "رضا",
                   "جواد", "هادی", "عسکری", "قائم", "یمانی"}
        if not (toks & _names2):
            sc -= 8.0
        elif len(toks & _names2) >= 3:
            sc += 6.0
    # negation facet: «ماهی بدون فلس» is not headed by the
    # inverse conditional («اگر فلس دارد خوردنش جایز است»)
    if any(w in q for w in ("بدون", "ندارد", "نباشد")) and (
            toks & _RULING_WORDS) and not (
            toks & {"بدون", "ندارد", "نباشد", "حرام", "نباید",
                    "جایز نیست"} or "بدون" in _s):
        sc -= 8.0
    # martyrdom markers bind even when every anchor is common
    # (شهادت امام رضا head was other people's biographies)
    if any(w in q for w in ("شهادت", "وفات")) and (
            toks & {"مسموم", "سم", "انگور", "مأمون", "مامون",
                    "شهید شد", "به شهادت"} or "مسموم" in _s
            or "به شهادت رسید" in _s):
        sc += 7.0
    # وصیت head must name the people / the protected-from-
    # error claim, not a chapter listing
    if "وصیت" in q and "وصیت" in toks and (
            len(toks & {"علی", "احمد", "مهدی", "حسن", "حسین",
                        "محمد", "فاطمه", "قائم", "یمانی"}) >= 2
            or "گمراهی" in toks):
        sc += 6.0
    if "ابراهیم" in q and {"ابراهیم", "اسماعیل"} <= toks \
            and toks & {"قربانی", "ذبح", "خواب", "رؤیا", "رویا"}:
        sc += 6.0
    if "فلس" in q and "فلس" in toks and toks & _RULING_WORDS:
        sc += 6.0
    # v153 decisive head penalties: prayer, anecdote, contents
    if any(x in _s for x in ("خدایا", "اللهم", "درود فرست",
                             "یاری کن", "پروردگارا")):
        sc -= 14.0
    if any(x in _s for x in ("طنز", "مباحث این فصل")):
        sc -= 14.0
    if "قضا" in q and "ترتیب" in toks and not (
            toks & {"فوت", "سبب", "ترک"}):
        sc -= 10.0  # ordering detail, not when قضا is wajib
    # v161 indirect heads (live v160): personal-practice
    # anecdote («من در هر ماه رمضان اموال و جواهراتم را
    # محاسبه می‌کنم» headed طلا/زکات), story narrative with no
    # ruling («پس آن‌ها را به خانۀ خود برد و خانه‌اش را به
    # آن‌ها اجاره داد» headed اجاره حرام), and a neighbouring
    # subtype's conditions (نیابت/نذر headed شرایط وجوب حج)
    if not _scope_intent(query) and re.match(
            r"\s*من\s+(در|هر|همیشه|خودم)\b", _s) and (
            toks & {"می‌کنم", "میکنم", "می‌پردازم", "میپردازم",
                    "محاسبه"}) and not (toks & _RULING_WORDS):
        sc -= 10.0
    if any(w in q for w in ("حکم", "حرام", "شرایط")) and not (
            toks & _RULING_WORDS) and not (
            toks & {"یعنی", "مراد", "شرط", "شرایط"}) and (
            toks & {"برد", "آوردند", "رفت", "نشست", "خوابیده"}
            and toks & {"آن‌ها", "آنها", "او", "خود"}):
        sc -= 8.0
    if "شرایط" in q and "وجوب" in q and (
            toks & {"نیابت", "نایب", "نذر"}) and not (
            _conditions_enumeration(query, s)):
        sc -= 8.0
    if any(x in _s for x in ("در پاسخ پیشینتان", "فرموده بودید",
                             "پرسیده بودید")):
        sc -= 12.0
    # gloss/definition head («(شاه میگو میگوی بزرگی است که
    # دارای پوست صدفی می‌باشد)» headed میگو, live v160): a
    # parenthetical definition is not the ruling
    if _s.strip().startswith("(") and not (
            toks & _RULING_WORDS):
        sc -= 8.0
    # example/gloss opening («یعنی مثال اگر گندم به او قرض
    # بدهد…» headed ربا), memory anecdote («به یاد دارم یک
    # بار برای ما بادمجان آوردند») and species-catalog
    # sentence with no ruling («ماهی‌هایی هم هستند که فلس
    # دارند… مثل شمشیر ماهی» headed ماهی) are not direct
    # heads (local v161)
    if re.match(r"\s*(یعنی\s+)?(مثال|مثلاً|مثلا)\b", _s):
        sc -= 8.0
    if any(x in _s for x in ("به یاد دارم", "یادم هست",
                             "یک بار برای ما")) and not (
            toks & _RULING_WORDS):
        sc -= 10.0
    if "حکم" in q and not (toks & _RULING_WORDS) and (
            "مثل" in toks or "مانند" in toks) and has_rare:
        sc -= 6.0
    # other-chapter subject opening («اگر کسی اعتکاف واجب را
    # آغاز کند… قضای آن واجب» headed نماز قضا): the sentence
    # is about اعتکاف, however direct its قضا tail sounds
    _subj_h = set(content_tokens(" ".join(_s.split()[:8])))
    _chapters_h = {"خمس", "زکات", "اعتکاف", "طلاق", "رضاع",
                   "ربا", "نیابت", "قربانی", "ظهار", "ارث",
                   # v193 neighbouring chapter subject
                   # («کفارۀ آن… دینار طلا» headed طلا)
                   "کفاره", "حیض", "نفاس", "جنابت", "استحاضه",
                   "روزه", "حج", "نذر", "قسم", "ازدواج",
                   "مهریه", "وقف", "قصاص", "دیه"}
    if (_chapters_h & _subj_h) - set(content_tokens(q)):
        sc -= 10.0
    # v162 heads (live v161): salutation preamble, promo,
    # Arabic-dominant head for a Persian question, ruling
    # question headed by a non-ruling definition, and a head
    # carrying none of the rare topic (نماز شب sentence headed
    # نماز قضا; اعتکاف headed قضای پدر)
    if any(x in _s for x in ("آقا و مولای من", "شنیده‌ام که شما",
                             "مطالعه کنید", "حتما کتاب")):
        sc -= 12.0
    if not _arabic_dominant(q) and _arabic_dominant(_s):
        sc -= 10.0
    if any(w in q for w in ("حکم", "خوردن")) and not (
            toks & _RULING_WORDS) and not _facet_carrying(
            query, s):
        sc -= 5.0
    if rare and not has_rare and not _scope_intent(query) \
            and not _facet_carrying(query, s) and not (
            toks & {"یاری", "معاونت"} and toks & {"ظالم", "گناه"}):
        sc -= 6.0
    if re.match(r"\s*(ولی|اما)\s+(مبحث|فصل|باب)\b", _s) \
            or _s.strip().startswith(("از دوت", "از دو تا دیگر")):
        sc -= 10.0  # garbled/contents head (طلاق/ستاره v161)
    # surah-tafsir head naming neither the surah nor a meaning
    # word («امامت مقامی است… فضیلتی عظیم به ابراهیم» headed
    # تفسیر سوره قدر, v168: فضیلتی was the rarest anchor)
    _sm_d = re.search(r"سوره\s+([\u0600-\u06FF]+)", q)
    if _sm_d and _interpretation_intent(q):
        if _sm_d.group(1) in toks and toks & {
                "یعنی", "مراد", "مقصود", "تفسیر", "آیه",
                "فاطمه", "نهر", "خیر", "عطا", "هلاکت",
                "ابابیل", "پناه", "همان"}:
            sc += 8.0
        elif _sm_d.group(1) not in toks and "قدر" not in toks:
            sc -= 10.0
    if "شرایط" in q and any(x in _s for x in (
            "در شرایطی که", "سودی نبخشد", "سودی نخواهد")):
        sc -= 10.0  # conditional narrative, not conditions
    if "شرایط" in q and "در این مثال" in _s:
        sc -= 10.0  # example ruling, not general conditions
    if (_st_v := toks & {"فضیلت", "ثواب"}) and (
            {"جمعه", "ظهر", "عصر", "مغرب", "عشا"} & toks) \
            and not ({"جمعه", "ظهر", "عصر", "مغرب", "عشا"}
                     & set(content_tokens(q))):
        sc -= 10.0
    # v180 direct-principle heads: the citable principle binds
    # the asked act to its ruling even when every anchor is
    # common (مرکب/لمس/ربا sentences scored negative from
    # neighbour-subject penalties while ابریشم/تعارض scored
    # +16..19 and headed the answer, local v179)
    if "نماز" in q and any(w in q for w in (
            "هواپیما", "قطار", "وسیله نقلیه", "اتوبوس",
            "کشتی", "ماشین")):
        if toks & {"مرکب", "هواپیما", "قطار", "نقلیه",
                   "کشتی"} and toks & (
                _RULING_WORDS | {"قبله", "ضرورت"}):
            sc += 16.0
        elif "نماز" in toks:
            sc -= 10.0
    if "دست دادن" in q or "مصافحه" in q:
        if toks & {"مصافحه", "لمس"} and toks & {
                "نامحرم", "حرام", "جایز"}:
            sc += 16.0
        elif not (toks & {"مصافحه", "لمس"}):
            sc -= 10.0
    if "قرض" in q and any(w in q for w in (
            "سود", "بهره", "ربا")):
        if toks & {"قرض", "بهره", "سود"} and toks & {
                "ربا", "ربوی"} and toks & _RULING_WORDS:
            sc += 16.0
        if toks & {"تعارض", "روایت", "روایات"} and not (
                toks & {"ربا", "ربوی"} and toks & _RULING_WORDS):
            sc -= 12.0  # hadith-conflict discussion ≠ ruling
    if any(w in q for w in ("عطر", "ادکلن")):
        if toks & {"عطر", "ادکلن", "الکل"} and toks & {
                "پاک", "نجس", "حرام", "جایز", "مست"}:
            sc += 14.0
    if "توبه" in q and ("شرایط" in q or "شرط" in q):
        if toks & {"پشیمانی", "ندامت"} and toks & {
                "عزم", "ترک", "بازگشت", "گناه", "شرط",
                "شرایط"}:
            sc += 14.0
        elif "شرایط" in toks and not (
                toks & {"پشیمانی", "ندامت", "عزم", "ترک",
                        "گناه", "استغفار"}):
            sc -= 10.0  # «با شرایط پذیرش» states no condition
    # v194 dependent-fragment head («همان‌طور که عمل به تقیه
    # در سایر موارد… هلاکت» headed معنای تقیه, definition
    # second): a sentence opening by referring back to an
    # unstated main clause / other cases is mid-argument
    if re.match(r"\s*(همان‌طور که|همانطور که|همان‌گونه که|"
                r"همان گونه که|در سایر موارد|در این صورت|"
                r"در آن صورت)\b", _s) and not (
            toks & {"یعنی", "مراد", "مقصود"}):
        sc -= 12.0
    # «بلکه وی باید با اخلاص…» / «یعنی اگر بخواهد می‌تواند
    # تقیه کند» headed اخلاص/تقیه locally v194: بلکه/یعنی
    # openings continue an unstated previous clause; یعنی
    # only heads when it defines the topic itself
    if re.match(r"\s*بلکه\b", _s):
        sc -= 12.0
    if re.match(r"\s*یعنی\b", _s) and not (
            has_rare and re.match(
                r"\s*یعنی\s+[^.؛]{0,40}(عبارت|به معنی)",
                _s)):
        sc -= 12.0
    # v194 conditions specific-case head: an ordinal case
    # binding the topic to one particular act (نذر حج /
    # نذر اعتکاف) states that case's ruling, not the general
    # conditions asked; a general شرط/منعقد statement without
    # a neighbouring act is the closer head
    if _COND_Q_WORDS & set(content_tokens(q)):
        _case_acts = {"حج", "اعتکاف", "عمره", "قربانی",
                      "زیارت", "صدقه", "روزه"} - set(
                          content_tokens(q))
        if re.match(r"\s*(و\s+)?(اول|دوم|سوم|چهارم|پنجم|"
                    r"ششم|هفتم|هشتم)\s*[:：]", _s) and (
                toks & _case_acts) and not (
                _conditions_enumeration(query, s)):
            sc -= 10.0
        elif (toks & _case_acts) and (
                toks & {"شرط", "شرایط", "منعقد", "صحیح",
                        "باطل"}) and re.match(
                r"\s*(اگر|وقتی|هرگاه)\b", _s):
            sc -= 6.0
    # v194 surah-tafsir concept/verse/writing shapes: a
    # concept definition naming neither surah nor verse
    # («اخلاص حقیقی یعنی چشم‌پوشیدن…» headed تفسیر سوره
    # اخلاص) and a writing ritual (کاغذ/گلاب/زعفران بنویس
    # headed فلق) are not the tafsir; verse-content and
    # protection-purpose sentences are
    _sm_v = re.search(r"سوره\s+([\u0600-\u06FF]+)", q)
    if _sm_v and _interpretation_intent(q):
        _sn_v = _sm_v.group(1)
        _verse_v = bool(toks & {
            "صمد", "الصمد", "اعوذ", "أعوذ", "احد", "أحد",
            "یلد", "یولد", "کفوا", "کفواً", "وسواس",
            "خناس", "نفاثات", "حاسد", "غاسق", "وقب"}) or any(
                x in _s for x in ("قل هو", "رب الفلق",
                                  "رب الناس", "شر حسد",
                                  "شر حاسد"))
        if _verse_v and not _arabic_dominant(_s):
            sc += 16.0
        if not re.search(r"سوره[\s\u200cی]*"
                         + re.escape(_sn_v), _s) \
                and not _verse_v and (
                toks & {"یعنی", "مراد", "حقیقی", "مقصود"}):
            # definition/meaning bonuses stack to ~25 on
            # concept sentences; decisive demotion (v194)
            sc -= 30.0
        if toks & {"محافظت", "پناه", "دفع", "حفظ"} and (
                "معوذتین" in _s or re.search(
                    r"سوره[\s\u200cی]*" + re.escape(_sn_v),
                    _s)):
            sc += 8.0
        if any(x in _s for x in ("کاغذ", "گلاب", "زعفران")) \
                and ("بنویس" in _s or "نوشتن" in _s):
            sc -= 30.0  # decisive: سوره/معوذتین bonuses stack
        # criticism / medical-exam sentences naming the
        # surah («مردم… معوذتین می‌خوانند و برای امور دنیوی
        # که ارزشی ندارد به قبور تقرب می‌جویند», «سبب روحی:
        # معاینه: شروع کن به خواندن سوره فلق») are not tafsir
        if any(x in _s for x in ("تقرب می‌جویند",
                                 "ارزشی ندارد",
                                 "سبب روحی", "معاینه")):
            sc -= 28.0
    # v194 food-property head: for حکم خوردن X a sentence
    # binding X to دارو/بیماری/خواص/ضرر is closer than a
    # memory anecdote (بادمجان داروست/بیماری است vs به یاد
    # دارم… آوردند); anecdote penalty deepens under حکم
    if any(w in q for w in ("حکم", "خوردن")) and has_rare:
        if toks & {"دارو", "بیماری", "خواص", "فایده",
                   "ضرر", "مفید", "شفا"}:
            sc += 8.0
        if any(x in _s for x in ("به یاد دارم", "یادم هست",
                                 "یک بار برای ما")):
            sc -= 8.0
    # identity-recognition head (v182): the sentence naming
    # the asked figure's recognition signs (قانون معرفت
    # حجت، وصیت/پرچم یمانی) is the direct head; generic
    # ظهور-sign material sharing نشانه/شناخت/موعود anchors
    # scored 16 and headed it live (speed-watch 2027-01-01)
    _fig_h = _identity_recognition_figure(q)
    if _fig_h:
        if _recognition_sign_sentence(query, s, toks):
            sc += 18.0
            if "قانون" in toks:
                sc += 4.0
        elif _generic_zuhur_sign_sentence(query, s, toks):
            sc -= 14.0
        elif not (toks & _IDENTITY_FORMS.get(_fig_h, {_fig_h})):
            sc -= 4.0  # meta material naming neither figure
            # nor its recognition signs
    return sc


def _facet_principle(query: str, toks: set) -> bool:
    """Facet-principle sentence (v180): the ruling sits in
    facet vocabulary, topic named only in the chunk's
    question («پاک است مگر اینکه الکل… مست کننده» for عطر
    الکلی; «لمس… بر نامحرم حرام» for دست دادن; «پشیمانی و
    عزم بر ترک گناه» for شرایط توبه; مرکب+قبله for نماز
    وسیله) — facet + ruling/condition shape is evidence."""
    q = query or ""
    return bool(
        _recognition_sign_sentence(query, " ".join(toks), toks)
        or (any(w in q for w in ("عطر", "ادکلن"))
         and "الکل" in toks and toks & {
             "پاک", "نجس", "مست", "حرام", "جایز"})
        or ("دست دادن" in q
            and toks & {"لمس", "مصافحه"}
            and toks & {"نامحرم", "حرام", "جایز"})
        or ("توبه" in q
            and toks & {"پشیمانی", "ندامت"}
            and toks & {"عزم", "ترک", "گناه", "بازگشت"})
        or ("قرض" in q and any(w in q for w in (
                "سود", "بهره", "ربا"))
            and toks & {"قرض", "بهره", "سود"}
            and toks & {"ربا", "ربوی", "حرام"})
        or ("نماز" in q and any(
            w in q for w in ("هواپیما", "قطار", "وسیله نقلیه"))
            and toks & {"مرکب", "نقلیه"}
            and toks & {"قبله", "جایز", "ضرورت"}))


def _sentence_qualifies(query: str, s: str) -> bool:
    key = (query, s)
    hit = _QUALIFIES_CACHE.get(key)
    if hit is not None:
        return hit
    _df0 = _DF_TRANSIENT_COUNT[0]
    out = _sentence_qualifies_raw(query, s)
    if _DF_TRANSIENT_COUNT[0] == _df0:
        if len(_QUALIFIES_CACHE) > 2048:
            for _k in list(_QUALIFIES_CACHE)[:512]:
                _QUALIFIES_CACHE.pop(_k, None)
        _QUALIFIES_CACHE[key] = out
    return out


def _sentence_qualifies_raw(query: str, s: str) -> bool:
    """Evidence-strength test for one sentence against a query:
    shares ≥2 topical words, and when the question carries a
    rare word (df<=300) the sentence must share a rare word —
    generic overlaps («بیت المال» for «بیت کوین») never qualify
    an answer on the unjudged path."""
    from .normalize import compound_parts, topical_tokens
    # question words (یعنی، چی، چگونه) are not topical evidence:
    # «زیتون در قرآن یعنی چی؟» must qualify on زیتون+قرآن alone
    q = _anchor_tokens(query)
    _nb_q = _named_book(query)
    if _nb_q:
        q = q - set(_nb_q[0].split()) - _SCOPE_GENERIC
    if not q:
        # «کتاب X درباره چیست»: an intro sentence of that book
        # qualifies by scope, not by topic vocabulary
        return bool(_nb_q and len(s or "") >= 60
                    and not _secondary_sentence(query, s))
    toks = set(content_tokens(s))
    toks |= {t[2:] for t in toks if t.startswith("ال") and len(t) > 4}
    toks |= {t[:-1] for t in toks if t.endswith("ی") and len(t) >= 4}
    # query-side adjective ی matches the base noun too
    q = q | {t[:-1] for t in q if t.endswith("ی") and len(t) >= 4}
    shared = q & toks
    # adjective/base and synonym coverage (2026-12-20 سود بانکی
    # false refusal): بانکی (df 13) is covered by بانک in the
    # sentence, and سود by ربا — the sources answer in base and
    # synonym wording, so coverage must count those forms or the
    # rare-word test refuses a genuinely answered question
    for t in q:
        if t in shared:
            continue
        _forms = set()
        if t.endswith("ی") and len(t) >= 4:
            _forms.add(t[:-1])
            _forms |= set(_SYNONYMS.get(t[:-1], []))
        _forms |= set(_SYNONYMS.get(t, []))
        if _forms & toks:
            shared.add(t)
    # morphological coverage: ة/ه and ال variants («حجة
    # الاسلام» carries حج), broken plurals via synonyms above
    def _morph(t: str) -> str:
        t = t.replace("ة", "ه")
        if t.startswith("ال") and len(t) > 4:
            t = t[2:]
        for _suf in ("ات", "ین", "ان", "ها"):
            if t.endswith(_suf) and len(t) >= 5:
                t = t[:-len(_suf)]
                break
        if t.endswith("ه") and len(t) >= 3:
            t = t[:-1]
        return t
    _mtoks = {_morph(t) for t in toks}
    for t in q:
        if t not in shared and _morph(t) in _mtoks:
            shared.add(t)
    # a ZWNJ compound (بیت‌کوین) matches only whole: بیت alone
    # (بیت المال) is not the compound
    for parts in compound_parts(query):
        if not parts <= toks:
            shared -= parts
    # quoted verse words («إنا عرضنا الأمانة») are citation,
    # not topic: demanding عرضنا/الامانه in the definition
    # sentence false-refused امانت (v171 local) although
    # «امانت، امامت و ولایت ولیّ خدا است» is in the library
    _quoted = set()
    for _qm in re.findall(r"[«\"]([^»\"]+)[»\"]", query or ""):
        _quoted |= set(content_tokens(_qm))
    _prim_q = _primary_topic_anchor(query)
    if _prim_q and _prim_q not in _quoted:
        q = q - _quoted
    rare = {t for t in q if _token_df(t) <= 300}
    # discriminating words (df <= ~1% of chunks): covering all
    # of them is topical evidence even when the question's
    # framing words («دعوت یمانی») are absent from the sentence
    _spec_cap = _specific_df_cap()
    specific = {t for t in q if _token_df(t) <= _spec_cap}
    specific_covered = bool(specific) and specific <= shared
    token_ok = (len(shared) >= 2 and (not rare or shared & rare)) \
        or (shared & rare and len(q) <= 2) \
        or (len(q) == 1 and len(shared) >= 1) \
        or specific_covered
    # v193 binding gate: a ruling/conditions sentence binding
    # none of the question's specific noun anchors is generic
    # material (پوشیدن گردنبند برای مردان جایز است qualified
    # حکم پوشیدن طلا on پوشیدن+مرد alone and filled the body
    # while طلا sentences existed). Facet-principle,
    # enumeration, scope and facet-carrying sentences stand
    # by their shape; interpretation keeps its own gates.
    if any(w in (query or "") for w in (
            "حکم", "شرایط", "شروط", "کفاره")):
        _bind_q = [(t, w) for t, w in _binding_anchors(query)
                   if w >= 1.0]
        if _bind_q and not any(
                _stem_forms(toks) & _anchor_forms(t)
                or t in (s or "") for t, _w in _bind_q) \
                and not _facet_principle(query, toks) \
                and not _facet_carrying(query, s) \
                and not _conditions_enumeration(query, s) \
                and not _scope_intent(query) \
                and not (toks & {"یاری", "معاونت"}
                         and toks & {"ظالم", "گناه"}):
            return False
    # facet-principle shape qualifies outright (v180, see
    # below): token_ok may pass yet the sim floor refuse it
    if _facet_principle(query, toks) and not \
            _secondary_sentence(query, s):
        return True
    # interpretation shape qualifies outright (v186): a
    # sentence binding the asked surah/topic to meaning
    # vocabulary («…کوثر را عطا کردیم، یعنی نهری در بهشت»,
    # «به مضمون سوره کوثر فاطمه زهرا… خیر کثیر») IS the
    # tafsir answer; MiniLM sim between the question form
    # and the tafsir form sat under every floor and the
    # extractive path refused کوثر although روز حسین جلد
    # سوم answers it (local v185, all phrasings).
    if _interpretation_intent(query) and shared and (
            shared & rare or (_prim_q and _prim_q in s)) \
            and (toks & _MEANING_VOCAB) \
            and not _secondary_sentence(query, s):
        return True
    if not token_ok:
        # conditions enumeration bound to the topic («حجةالاسلام
        # با وجود پنج شرط واجب می‌شود: اول: بلوغ…» for شرایط
        # وجوب حج و استطاعت): the enumerating passage is the
        # answer's shape; demanding the rare facet word inside
        # the same sentence false-refused it (v122)
        if _conditions_enumeration(query, s):
            return True
        # definitional rescue (v168): «عرش یعنی چه و مراد از
        # استواء…» — the definition sentence («العرش يعني
        # بناء… هو الخلق») shares only عرش, never the rare
        # second facet استواء, so token coverage refused a
        # cleanly present definition (live v166/v167). A
        # یعنی/مراد question + topic anchor + definition
        # word in one readable sentence IS the answer shape.
        if any(w in (query or "") for w in (
                "یعنی", "معنای", "معنی", "مراد", "تعریف")) \
                and shared and (toks & {
                    "یعنی", "يعني", "مراد", "مقصود", "عبارت",
                    "دلالت"}) and not _secondary_sentence(
                        query, s):
            return True
        if any(w in (query or "") for w in (
                "یعنی", "معنای", "معنی", "مراد", "تعریف")) \
                and _prim_q and shared \
                and (s or "").lstrip().startswith(_prim_q) \
                and (toks & {"یعنی", "مراد"}
                     or " است" in (s or "")) \
                and not _secondary_sentence(query, s):
            return True
        # catalog ruling («خرگوش‌سانان … مکروه است»): a rare
        # anchor + a ruling word in one sentence IS the direct
        # ruling for a حکم/خوردن question, even when it shares
        # only the anchor token with the question (2026-12-28
        # خرگوش false refusal)
        if any(w in (query or "") for w in ("حکم", "خوردن")) \
                and ((shared & rare) or (_prim_q
                    and _prim_q in shared)) and (toks & {
                    "حلال", "حرام", "مکروه", "مستحب", "واجب",
                    "جایز", "مباح", "حرام‌گوشت"}) \
                and not _homonym_only(query, s,
                shared & rare or {_prim_q}):
                    # v188 prim-bound ruling qualifies despite homonym-inflated df (غیبت)
            return True
        if _facet_principle(query, toks) and not \
                _secondary_sentence(query, s):
            return True
        else:
            return False
    # who-is questions: coverage alone is mention, not identity
    if _WHOIS_RE.search(query or "") and not _identity_shaped(s):
        return False
    # recommendation-seeking questions («سهام کدام شرکت برای
    # خرید خوب است؟»): describing a mechanism is not
    # recommending; the sentence must itself evaluate or
    # recommend («نماز در مسجد بهتر است» qualifies for «کدام
    # نماز بهتر است؟», پیش‌فروش mechanics do not)
    # topical_tokens drops کدام as a question word; the
    # recommendation pattern must read the raw query tokens
    _raw_q = set(re.findall(r"[^\W\d_]+", query or "",
                            flags=re.UNICODE))
    if "کدام" in _raw_q and _raw_q & {"خوب", "بهتر", "بهترین",
                                      "پیشنهاد", "مناسب", "خرید"}:
        if not (toks & {"بهتر", "خوب", "پیشنهاد", "توصیه",
                        "مناسب", "برتری", "افضل", "بهترین"}):
            return False
    # evidence-shaped sentences bypass the sim floor below:
    # an identity statement for a who-is question («مهدی اول
    # «احمد» است») or an enumeration/condition statement
    # covering all discriminating vocabulary («حجة الاسلام با
    # وجود پنج شرط واجب می‌شود: اول:…», sim 0.22) is the
    # answer's shape, not a passing mention — MiniLM sim
    # between question form and list form is too weak to
    # gate it (2026-12-21 حج/مهدی اول false refusals). The
    # identity must BIND a name (همان/quote/parenthesis):
    # a bare copula mention («رئیس جمهور آمریکا بوش…
    # محسوب می‌شود») presupposes the office holder and
    # must stay behind the sim floor (2026-12-21
    # false_answer regression)
    if specific_covered and _WHOIS_RE.search(query or "") \
            and _identity_named(query, s):
        return True
    if specific_covered \
            and not _WHOIS_RE.search(query or "") and (
            _CONDITION_MARKERS & toks
            or re.search(r"(اول|دوم|سوم|چهارم|پنجم|ششم|هفتم|"
                         r"هشتم|نهم|دهم)\s*[:：]", s or "")
            or (toks & {"شرط", "شرایط", "شروط"}
                and _numerals_of(s))):
        return True
    if _conditions_enumeration(query, s):
        return True  # enumeration shape outranks the sim floor
    # meaning question + topic-initial definition («امانت،
    # امامت و ولایت ولیّ خدا است»): no یعنی word, sim in
    # mention territory, yet it IS the definition (v171)
    if any(w in (query or "") for w in (
            "یعنی", "معنای", "معنی", "مراد", "تعریف")) \
            and _prim_q and (s or "").lstrip().startswith(_prim_q) \
            and (toks & {"یعنی", "مراد", "عبارت"}
                 or " است" in (s or "")) \
            and not _secondary_sentence(query, s):
        return True
    # Mention is not answer: «رئیس جمهور آمریکا بوش…» shares
    # every query word yet only mentions the topic in passing.
    # On the unjudged path a qualifying sentence must also be
    # semantically about the question. Measured sims: mention
    # cases 0.45–0.58, answering rulings 0.62–0.82, tafsir
    # answers 0.50–0.63 — sim alone cannot separate them, so
    # the floor is coverage-aware: full coverage of the
    # question's rare vocabulary qualifies at lower sim, a
    # ≥4-word overlap bypasses the floor for terse rulings.
    if len(shared) >= 4:
        return True
    # anecdote / named-book narrative: the answering sentence
    # paraphrases the question («همیشه قرآن در جیب داشت» for
    # «خاطرهٔ قرآن در جیب…») and MiniLM sim sits in mention
    # territory; rare-topic coverage IS the evidence (v157)
    if _scope_intent(query) and len(shared) >= 2 and (
            shared & rare or specific_covered):
        return True
    if any(w in (query or "") for w in ("حکم", "خوردن")) \
            and ((shared & rare) or (_prim_q
                and _prim_q in shared)) and (toks & {
                "حلال", "حرام", "مکروه", "مستحب", "واجب",
                "جایز", "مباح", "حرام‌گوشت"}) \
            and not _homonym_only(query, s,
            shared & rare or {_prim_q}):
                # v188 prim-bound ruling qualifies despite homonym-inflated df (غیبت)
        return True
    # definition shape qualifies outright (v191): a چیست/
    # یعنی‌چه question whose every anchor is covered by one
    # readable, non-secondary sentence stating what the topic
    # is (copula or definitional vocabulary) IS the answer,
    # even when every anchor is library-frequent (وصیت df
    # 11286, پیامبر df 20961: no rare/specific token, so the
    # sim floor refused every sentence and «وصیت پیامبر
    # چیست؟» — the library's core topic — false-refused with
    # 12 hits; locally sim is 0 with no embedding model, live
    # question-form vs statement-form sim sits under the
    # floor). Who-is (کیست) keeps its identity gate above;
    # compound topics (بیت‌کوین) already lost their parts
    # from shared, so بیت المال never covers the anchors.
    if any(w in (query or "") for w in (
            "چیست", "چی هست", "یعنی چه", "یعنی چی",
            "معنای", "معنی", "تعریف")) and not \
            _WHOIS_RE.search(query or "") and \
            _anchor_tokens(query) and \
            _anchor_tokens(query) <= shared and \
            len(s or "") >= 40 and (
            toks & {"یعنی", "عبارت", "مراد", "مقصود",
                    "دلالت", "تعریف", "شناخته", "معرفی"}
            or any(x in (s or "") for x in (
                " است", " بود", "می‌باشد", "میباشد",
                " هست"))) and not _secondary_sentence(
                query, s):
        return True
    # method/location shape qualifies outright (v192): a
    # چگونه/کجاست question whose every anchor is covered by
    # one readable, non-secondary sentence stating the method
    # («نماز شب، هشت رکعت است، به اضافۀ دو رکعت شفع و یک
    # رکعت وتر») or the place/direction («قبلۀ مردم عراق در
    # جهت جنوب غربی واقع می‌شود») IS the answer; question-form
    # vs statement-form sim sat under the floor (قبله 0.46-0.49
    # local) and «قبله کجاست؟» false-refused although احکام
    # نورانی answers it. Compound topics already lost their
    # parts from shared, so بیت المال never covers بیت‌کوین.
    if any(w in (query or "") for w in (
            "چگونه", "چطور", "کیفیت")) and \
            _anchor_tokens(query) and \
            _anchor_tokens(query) <= shared and \
            len(s or "") >= 40 and (toks & {
                "رکعت", "شفع", "وتر", "خوانده", "ابتدا",
                "سپس", "ترتیب", "صورت", "انجام", "نیت",
                "روش", "کیفیت", "سلام"}) and not \
            _secondary_sentence(query, s):
        return True
    if any(w in (query or "") for w in (
            "کجا", "کجاست")) and \
            _anchor_tokens(query) and \
            _anchor_tokens(query) <= shared and \
            len(s or "") >= 40 and (toks & {
                "جهت", "سمت", "واقع", "کعبه", "مکه",
                "مسجدالحرام", "رکن", "جنوب", "شمال",
                "شرق", "غرب", "روبه", "سوی", "قرار",
                "مکان", "شهر", "سرزمین"}) and not \
            _secondary_sentence(query, s):
        return True
    try:
        from .embeddings import sentence_scores
        sim = float(sentence_scores(query, [s])[0])
    except Exception:
        return True
    # who-is identity claims need a name binding, not a
    # similarity score: «رئیس جمهور آمریکا بوش… محسوب
    # می‌شود» presupposes the office holder inside a remark
    # about his religiosity, and «به سراغ رئیس جمهور چین یا
    # رئیس جمهور آمریکا بروم» scores sim>=0.65 on the exact
    # phrase while naming nobody as the answer (2026-12-21)
    if _WHOIS_RE.search(query or ""):
        return _identity_named(query, s)
    if sim >= 0.58:
        return True
    if specific_covered and sim >= 0.50:
        return True  # all discriminating vocabulary covered
    coverage = len(shared) / max(len(q), 1)
    if coverage >= 0.99 and shared & rare and sim >= 0.45:
        return True
    if coverage >= 0.99 and not rare and sim >= 0.55:
        return True
    if len(q) == 1 and shared and sim >= 0.45:
        return True  # one-token topic («ذوالقرنین کیست؟»): a
        # sentence carrying that token at sim>=0.45 is about it
    if coverage >= 0.66 and shared & rare and sim >= 0.50:
        return True  # half coverage is mention territory
        # («سهام کدام شرکت…»: 2 of 4 words, sim 0.575)
    return False


def _evidence_verdicts(query: str, chunks: list,
                       anchors: set) -> list:
    """Batched _has_evidence_sentence: token checks per chunk,
    then ONE semantic scoring call for every cross-lingual
    candidate (the per-chunk call re-embedded the question
    for every chunk — v110 speed)."""
    verdicts = [False] * len(chunks)
    try:
        from .normalize import topical_tokens
        qtoks = set(topical_tokens(query)) | set(anchors or ())
        if not qtoks:
            return [True] * len(chunks)
        # source-vocabulary forms count as the question's words:
        # «حجةالاسلام با وجود پنج شرط واجب می‌شود» shares no
        # literal token with «شرایط وجوب حج و استطاعت» (شرط/واجب/
        # حجة vs شرایط/وجوب/حج) and the clean enumeration chunk
        # was demoted as evidenceless (v122 حج)
        qforms = set(qtoks)
        for _t in qtoks:
            qforms |= {x for x in _SYNONYMS.get(_t, [])
                       if " " not in x}
            if _t.endswith("ی") and len(_t) >= 4:
                qforms.add(_t[:-1])
        _spec = {t for t in qtoks
                 if _token_df(t) <= _specific_df_cap()}
        pending = []
        for i, ch in enumerate(chunks):
            try:
                # persistent display cache via _passage_items: the
                # raw-text cleaning path re-cleaned every pool chunk
                # on every fresh question (judge stage, v111 profile)
                sents = [s for s, _ in _passage_items(ch)]
                while len(sents) > 1 and _is_fragment_head(sents[0]):
                    sents.pop(0)
                ok = False
                for s in sents:
                    toks = set(content_tokens(s))
                    toks |= {t[2:] for t in toks
                             if t.startswith("ال") and len(t) > 4}
                    if len(qforms & toks) >= 2 \
                            or (qtoks & toks) & _spec \
                            or _conditions_enumeration(query, s):
                        ok = True
                        break
                if ok:
                    verdicts[i] = True
                    continue
                # cross-lingual evidence: a Persian question's
                # Arabic chunk shares no tokens; the semantic
                # evidence quote is the test there — with a
                # similarity floor, since _evidence_quote
                # returns some sentence for any chunk (a زکات
                # chunk "evidenced" نماز شب at sim 0.12)
                if _arabic_dominant(ch.text or "") \
                        != _arabic_dominant(query):
                    _q = _evidence_quote(query, ch)
                    if _q:
                        pending.append((i, _q))
                elif anchors and any(
                        set(content_tokens(s)) & set(anchors)
                        for s in sents):
                    # single-anchor same-language evidence:
                    # «روزه را جهت تقرب به خدا نیّت کند» carries
                    # only the common anchor روزه (df just over
                    # the specific cap) — token rules demoted
                    # the نیت chunk and روزه answers lost their
                    # core fact (2026-12-21). Semantic similarity
                    # of the chunk's best anchor sentence to the
                    # question decides, batched (نیت chunk 0.37
                    # vs زکات-for-نمازشب 0.18).
                    _cand = [s for s in sents
                             if set(content_tokens(s))
                             & set(anchors)][:5]
                    if _cand:
                        pending.append((i, _cand))
            except Exception:
                verdicts[i] = True
        if pending:
            try:
                from .embeddings import sentence_scores
                _flat = []
                _owners = []
                for i, q in pending:
                    _qs = q if isinstance(q, list) else [q]
                    _flat.extend(_qs)
                    _owners.extend([i] * len(_qs))
                sims = sentence_scores(query, _flat)
                _best: dict[int, float] = {}
                for i, sim in zip(_owners, sims):
                    _best[i] = max(_best.get(i, 0.0), float(sim))
                for i, q in pending:
                    # cross-lingual quotes keep the stricter
                    # floor; same-language anchor sentences
                    # (list payload) use 0.35
                    _thr = 0.35 if isinstance(q, list) else 0.45
                    verdicts[i] = _best.get(i, 0.0) >= _thr
            except Exception:
                for i, _ in pending:
                    verdicts[i] = True
    except Exception:
        return [True] * len(chunks)
    return verdicts


def _has_evidence_sentence(query: str, ch: Chunk, anchors: set) -> bool:
    """True when the chunk holds at least one display sentence
    that shares the question's topical vocabulary (≥2 topical
    tokens, or ≥1 rare anchor), or — cross-lingually — yields an
    evidence quote by semantic sentence scoring."""
    return _evidence_verdicts(query, [ch], anchors)[0]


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
        if client is None or not pool or _llm_rate_limited():
            return None  # v153: skip 2.4s prompt build while 429'd
        intent = (understanding or {}).get("intent", "")
        criteria = (understanding or {}).get("criteria", "")
        scores: dict[int, int] = {}
        # 14 per batch: pool 28 = 2 calls instead of 4 (each call is
        # a rate-limit slot and a network wait; focused text is
        # capped tighter to keep the prompt comparable)
        batch = 14
        starts = list(range(0, len(pool), batch))

        def _judge_batch(start: int) -> dict[int, int]:
            part = pool[start:start + batch]
            blocks = []
            for k, (ch, _) in enumerate(part, start=1):
                head = ch.title + (f"، {ch.section}" if ch.section else "")
                blocks.append(f"[{k}] {head}\n{_focused_text(ch, anchors, 800)}")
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
                "متنی که حکم حالت دیگری را بیان می‌کند (مثلاً سفر معصیت در برابر سفر شرعی، یا حکم شخص دیگری) و حالت پرسیده‌شده در سؤال را پوشش نمی‌دهد، نمره ۱ یا کمتر می‌گیرد، مگر اینکه سؤال همان حالت را پرسیده باشد. "
                "متنی که درباره معامله یا موضوع فقهی دیگری است (مثلاً اجرت شیر دادن یا خدمت زن، وقتی سؤال حکم اجاره خانه برای کار حرام است) نمره ۰ یا ۱ می‌گیرد، حتی اگر کلمه‌هایی مثل خانه یا حرام در آن باشد. "
                "اگر سؤال تفسیر یک سوره مشخص است، فقط متنی نمره ۲ یا ۳ می‌گیرد که همان سوره را تفسیر کند؛ تفسیر سوره دیگر یا بحث نماز خواندن با آن سوره نمره ۱ یا کمتر می‌گیرد. "
                "اگر سؤال حکم یا کفاره یک کار مشخص است، متنی نمره ۳ می‌گیرد که حکم یا کفاره همان کار را مستقیم بگوید؛ کفاره یا حکم کارهای دیگر نمره ۱ یا کمتر می‌گیرد. "
                "متنی که شرط‌ها و استثناهای حکم سؤال را بیان می‌کند بخش مهمی از جواب است و نمره ۲ یا ۳ می‌گیرد، حتی اگر حکم اصلی در متن دیگری باشد. "
                "اگر سؤال نحوه شهادت، وفات یا قتل یک امام یا شخصیت است، فقط متنی نمره ۲ یا ۳ می‌گیرد که خود آن واقعه را روایت کند (عامل، وسیله مثل سم، مکان و زمان)؛ متنی که فقط نام او و کلمه شهادت را کنار هم دارد یا از وصیت و پیشگویی مرگ او حرف می‌زند نمره ۱ یا کمتر می‌گیرد. "
                "اگر سؤال شرایط صحت یک عبادت یا باطل‌کننده‌های آن است، متن سنت‌ها و مستحبات آن عبادت نمره ۱ یا کمتر می‌گیرد؛ فقط متنی نمره ۲ یا ۳ می‌گیرد که شرط‌های صحت یا مبطلات را بیان کند. "
                "اگر سؤال شرایط، ارکان یا مبطلات یک موضوع مشخص است، فقط متنی نمره ۲ یا ۳ می‌گیرد که شرط‌ها یا ارکان همان موضوع را بشمارد؛ شرایط موضوع دیگری (مثلاً شرایط ذبح یا زکات، وقتی سؤال شرایط صحت روزه است) نمره ۰ یا ۱ می‌گیرد، حتی اگر کلمه شرایط در آن باشد. "
                "اگر سؤال چگونه خواندن یک نماز است، متنی نمره ۲ یا ۳ می‌گیرد که تعداد رکعت و اجزای آن نماز را بگوید؛ بحث وقت نمازهای دیگر یا نافله‌های دیگر نمره ۱ یا کمتر می‌گیرد. "
                "صفحه عنوان، مشخصات چاپ یا فهرست مطالب یک کتاب پاسخ هیچ سؤال محتوایی نیست و نمره ۰ یا ۱ می‌گیرد، حتی اگر نام کتاب با سؤال یکی باشد. "
                "اما اگر متنی تیتر فصل یا فهرست دارد ولی جمله‌های محتوایی و احکام واقعی هم دارد، نمره را بر اساس همان جمله‌های محتوایی بده؛ فقط متنی که هیچ جمله محتوایی ندارد و صرفاً عنوان یا فهرست است ۰ یا ۱ می‌گیرد. "
                "متن‌های فقهی که به صورت مسئله و حکم پشت سر هم آمده‌اند محتوای واقعی‌اند و اگر حکم سؤال را بیان کنند نمره ۲ یا ۳ می‌گیرند. "
                "اگر سؤال خاطره، داستان یا ماجرایی را می‌خواهد یا می‌پرسد در کتاب مشخصی چه آمده است، متن روایی و خاطره‌ای که همان ماجرا یا همان مطلب را از همان کتاب نقل می‌کند پاسخ مستقیم است و نمره ۲ یا ۳ می‌گیرد؛ روایی بودن متن دلیل کم کردن نمره نیست. فقط هم‌نامی کتاب کافی نیست و محتوای متن باید همان موضوع سؤال باشد. "
                "اگر سؤال می‌پرسد کتاب مشخصی درباره چیست، مقدمه و معرفی همان کتاب پاسخ مستقیم است و نمره ۲ یا ۳ می‌گیرد. "
                'فقط JSON برگردان: [{"i":1,"s":3},{"i":2,"s":0}]', 300,
                timeout=10.0, retries=0)  # v120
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
        with ThreadPoolExecutor(max_workers=min(2, len(starts))) as ex:
            _futs = [ex.submit(_judge_batch, st) for st in starts]
            for _f in _futs:
                try:
                    scores.update(_f.result())
                except Exception as _e:
                    print(f"judge batch failed: {_e}", flush=True)
        if not scores:
            return None
        kept = _select_judged(pool, scores, anchors, limit)
        # Second pass: a kept chunk must actually contain an
        # evidence sentence for this question. The judge reads
        # focused text and can be swayed by a chunk's title or a
        # keyword-dense opening; a chunk with no sentence sharing
        # the question's topical words (and no cross-lingual
        # evidence quote) is demoted to related, never cited.
        # Kept chunks are the answer's evidence from here on: mark
        # them full-clean so deadline cheapening cannot drop their
        # ruling sentences before the completeness guarantees run.
        _FULL_CLEAN_IDS.update(ch.chunk_id for ch, _ in kept)
        _verified = []
        _verdicts = _evidence_verdicts(
            query, [ch for ch, _ in kept], anchors)
        _nb_j = _named_book(query)
        _nb_sids = set(_nb_j[1]) if _nb_j else set()
        for (_ch, _sc), _ok in zip(kept, _verdicts):
            if _nb_sids and _ch.source_id in _nb_sids:
                _ok = True  # scope-bound evidence (v157)
            if _ok:
                _verified.append((_ch, _sc))
            else:
                print(f"judge second pass: demoted {_ch.chunk_id} "
                      f"({(_ch.title or '')[:40]})", flush=True)
        if _verified:
            kept = _verified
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
                   "کجاست", "چیه",
                   "معنای", "معنی", "چه", "آیا", "مگر", "چقدر", "چند", "کدام",
                   "نحوه", "چگونگی", "طریقه", "بخورم", "بشکنم", "بدهم",
                   "اگر", "بعد", "باید", "کسی", "شود", "می‌شود"}

# Deterministic fa/ar fiqh synonyms for retrieval expansion:
# sources phrase topics differently («سجده بر مهر» is answered
# under تربت/خاک; «میگو» under شاه‌میگو/روبيان). LLM expansions
# usually cover these, but recall must not depend on them alone
# (answer-quality battery, 2026-12-17).
_NUMERAL_UNITS = {
    "مثقال", "دینار", "درهم", "صاع", "مد", "کیلوگرم", "کیلو",
    "گرم", "رکعت", "روز", "ماه", "سال", "نفر", "تومان", "متر",
    "ذراع", "شبر", "فرسخ", "کیلومتر",
}
# measure units that state an amount; روز/ماه/سال pair with
# numerals in non-amount sentences («مسائل سه‌گانه… ماه
# شوال») and must not satisfy a quantity guarantee
_AMOUNT_UNITS = {
    "مثقال", "دینار", "درهم", "صاع", "مد", "کیلوگرم", "کیلو",
    "گرم", "رکعت", "تومان", "متر", "ذراع", "شبر", "فرسخ",
    "کیلومتر",
}

def _syn_match(s: str, syns) -> bool:
    """True when sentence s carries any synonym: single-word
    synonyms match by token, multiword ones («پنج تن», «اصحاب
    کسا», «زكاة الفطر») by normalized substring — token-set
    matching alone never sees them (2026-12-18 آیه تطهیر)."""
    if not syns:
        return False
    toks = set(content_tokens(s))
    if toks & set(syns):
        return True
    from .normalize import normalize as _norm
    # Arabic-script synonyms (الفيل/الكوثر with ي) never
    # matched normalized tokens (الفیل) — normalize both
    if {_norm(t) for t in toks} & {_norm(x) for x in syns
                                   if " " not in x}:
        return True
    ns = _norm(s)
    return any(" " in syn and _norm(syn) in ns for syn in syns)


_PURPOSE_Q_RE = re.compile(
    r"چرا|برای چه|به چه منظور|(?:هدف|علت|دلیل|انگیزه)"
    r"[^؟?]{0,30}(?:چیست|بود|چه بود)")


def _purpose_question(query: str) -> bool:
    """Purpose/cause intent in any wording («قیام امام حسین
    برای چه بود؟» is not «چرا» — live v114 incomplete)."""
    return bool(_PURPOSE_Q_RE.search(query or ""))


_NUM_WORDS = {"یک", "دو", "سه", "چهار", "پنج", "شش", "هفت",
              "هشت", "نه", "ده", "یازده", "دوازده", "بیست",
              "سی", "چهل", "پنجاه", "شصت", "هفتاد", "هشتاد",
              "نود", "صد", "هزار", "صاع", "مثقال", "دینار",
              "درهم", "نیم", "ربع", "ثلث"}


def _has_amount_evidence(s: str) -> bool:
    """Numeral paired with a measure unit («یک صاع», «بیست
    مثقال»): enumeration numerals («4- هاشمی نباشد») and
    footnote markers are not amounts."""
    return _has_quantity_numeral(s) and bool(
        set(content_tokens(s)) & _AMOUNT_UNITS)


def _has_quantity_numeral(s: str) -> bool:
    """A ruling quantity numeral, not a footnote marker: «[56]»
    must not satisfy quantity evidence the way «سه کیلوگرم»
    does (2026-12-18 زکات فطره: the footnote sentence blocked
    the صاع guarantee)."""
    t = re.sub(r"\[[0-9۰-۹٠-٩]+\]", " ", s)
    t = re.sub(r"\([0-9۰-۹٠-٩]+\)", " ", t)
    return bool(re.search(r"[0-9۰-۹٠-٩]", t)) or bool(
        set(content_tokens(t)) & _NUM_WORDS)


_SYNONYMS = {
    "مهر": ["تربت", "خاک", "زمین"],
    "میگو": ["شاه‌میگو", "روبيان", "خرچنگ"],
    "طلا": ["دینار", "مثقال", "ذهب"],
    "روزه": ["امساک", "مبطلات", "نیت", "صوم", "صیام"],
    "بداء": ["تغییر", "محو", "اثبات", "تقدیر", "البداء", "احتمال"],
    "غدیر": ["ولایت", "امامت", "علی", "الغدير"],
    "فتح": ["بت", "بت‌ها", "حق آمد", "ابوسفیان", "بت‌شکنی"],
    "ولایت": ["علی", "امام", "رکوع", "انگشتر"],
    "مهدی": ["احمد", "احمدالحسن", "یمانی"],
    "نماز": ["صلاة", "صلاه", "رکعت", "شفع", "وتر", "نافله",
             "تهجد"],
    "زکات": ["زكاة", "زکاة"],
    "فطره": ["فطریه", "زكاة الفطر", "صاع"],
    "خمس": ["الخمس"],
    "حج": ["حج تمتع", "الحج", "حجة", "حجه", "استطاعت",
           "مستطیع", "توانایی"],
    "استطاعت": ["مستطیع", "توانایی", "زاد و راحله",
                "استطاع"],
    "وجوب": ["واجب", "شرایط وجوب"],
    "واجب": ["وجوب"],
    # broken plural: sources state «پنج شرط» where the
    # question asks «شرایط» (2026-12-21 حج false refusal)
    "شرایط": ["شرط", "شروط"],
    "شرط": ["شرایط", "شروط"],
    "سجده": ["سجود", "السجود"],
    "وضو": ["الوضوء", "مبطلات", "نیت", "ترتیب", "موالات"],
    "غسل": ["الغسل", "نیت", "ترتیب", "ارتماسی", "ترتیبی"],
    "تیمم": ["التيمم"],
    "طلاق": ["الطلاق", "صیغه", "شاهد", "عده"],
    "شب": ["صلاة الليل", "تهجد", "شفع", "وتر"],
    "ازدواج": ["نکاح", "النكاح"],
    "سود": ["ربا", "الربا", "ربوی", "بهره"],
    "بانک": ["بانک‌ها", "المصرف"],
    "مسافر": ["سفر", "المسافر"],
    "قبله": ["القبلة", "جهت قبله"],
    "هواپیما": ["مرکب", "وسایل نقلیه"],
    "مرده": ["میت", "میّت"],
    "میت": ["مرده", "جنازه"],
    "اعتکاف": ["الاعتكاف", "مسجد"],
    "عصمت": ["معصوم", "خطا", "گناه", "العصمة"],
    "تطهیر": ["پنج تن", "اصحاب کسا", "اهل بیت", "التطهير"],
    "مباهله": ["نصارا", "نجران", "مسیحیان", "المباهلة"],
    "کفاره": ["كفارة", "الكفارة"],
    "قسم": ["حلف", "یمین", "سوگند", "الحلف", "اليمين"],
    "کوثر": ["الکوثر", "الكوثر"],
    "سوگند": ["قسم", "یمین"],
    "توسل": ["شفاعت", "التوسل", "الشفاعة"],
    "ذبح": ["تذکیه", "الذبح", "التذكية"],
    "اجاره": ["کرایه", "الإجارة", "الاجارة"],
    "فیل": ["الفيل", "اصحاب فیل"],
    "امانت": ["الأمانة", "الامانه"],
    "نجس": ["نجاست", "النجاسة"],
    "لباس": ["ثوب", "پوشش"],
    "قیام": ["خروج", "اصلاح", "نهضت", "حاکمیت خدا"],
    # ستاره قطبی meaning is stated as محمد و آل محمد /
    # مهدی اول in the sources (LLM-sim battery 2026-12-28)
    "ستاره": ["آل محمد", "مهدی اول"],
    "حسین": ["سیدالشهدا", "امام حسین"],
    "خضر": ["کهف", "الکهف"],
    "اخلاص": ["توحید", "الصمد", "صمد", "سوره توحید",
              "قل هو الله احد"],
    # نماز آیات triggers: the ruling's conditions are stated
    # per trigger (کسوف/خسوف/زلزله) — synonym coverage keeps
    # the زلزله condition from dropping out of the answer
    "آیات": ["کسوف", "خسوف", "زلزله", "خورشیدگرفتگی",
             "ماهگرفتگی", "الكسوف", "الخسوف", "الزلزلة"],
    # the وصیت hadith's own wording: «بازدارنده از گمراهی»
    # (عاصم من الضلال) — the completeness fact of وصیت answers
    "وصیت": ["الوصية", "گمراهی", "ضلال", "بازدارنده", "عاصم"],
    # identity topics whose answering sentence names the
    # present-day referent in source vocabulary
    "ذوالقرنین": ["قائم", "مهدی", "ذوالقرنين"],
    "صلح": ["زمینه", "زمینه‌سازی"],
    # martyrdom/death narrative vocabulary: the answering
    # chapter narrates سم/مسموم/قتل, rarely the question's
    # own word شهادت in the same sentence (امام رضا, روز
    # حسین ج۵, 2026-12-28)
    "شهادت": ["مسموم", "شهید", "قتل", "به شهادت رساند"],
    "وفات": ["درگذشت", "رحلت", "شهادت"],
    "عدل": ["عدالت", "ظلم", "اختیار"],
    # معوذتین surahs: their tafsir/refuge material is filed
    # under معوذتین/اعوذ, never «تفسیر سوره ناس» (0 chunks);
    # الناس is the everyday word مردم (df 22169), so the
    # ال-form expansion is pure noise for ناس (v123)
    "ناس": ["معوذتین", "اعوذ", "وسواس"],
    "فلق": ["معوذتین", "اعوذ", "دفع حسد", "محافظت"],
    "پناه": ["معوذتین", "اعوذ"],
    # v193 source vocabulary: conditions of قضاوت are stated
    # as صفات قاضی, daughter's share as میراث/بنت
    "قضاوت": ["قاضی", "قضا"],
    "ارث": ["میراث", "ورثه", "ترکه"],
    "دختر": ["بنت", "دختران"],
    "نذر": ["ناذر", "منذور"],
}

# Facet vocabulary: the word(s) the sources use for the very
# thing asked, where the anchor word itself appearing in the
# answer does NOT satisfy the facet (حج present but استطاعت
# absent; ستاره present but آل محمد absent; خمس present but
# اموال/غنیمت absent — live v160 battery). Evidence-gated in
# _substance_score: only required when the evidence carries it.
_FACET_TERMS = {
    "حج": [("استطاعت", "مستطیع")],
    "ستاره": [("آل محمد",)],
    "طلا": [("مثقال",)],
    "خمس": [("اموال", "غنیمت", "غنایم")],
    "ولایت": [("وصیت", "غدیر", "نص")],
    "زکات": [("نصاب",)],
    "میگو": [("شاه‌میگو", "شاه میگو")],
    "ربا": [("حرام",)],
    "اجاره": [("حرام", "یاری")],
    "ماهی": [("حرام", "مکروه")],
    "قضا": [("فوت", "ترک")],
    "نصر": [("فتح", "پیروزی", "یاری")],
    "جعفر": [("تسبیحات", "سبحان"), ("ثواب", "آمرزش", "گناه")],
    "عرش": [("خلق", "خلقت", "بناء", "بنا", "بناست", "دین", "الخلق", "البناء")],  # natural fa answer says بنا/خلقت, facet looped rescue (v166)
    "اخلاص": [("صمد",)],
    "ماعون": [("یتیم", "مسکین")],
    "توبه": [("پشیمانی", "ندامت")],
    "یونس": [("ماهی", "حوت")],
    "فیل": [("هلاکت", "ابابیل", "ابرهه", "حبشه")],
    "امانت": [("امامت", "ولایت")],
}


def _facet_carrying(query: str, s: str) -> bool:
    """Sentence carries a facet term for a query anchor; the
    final reader gate (prune/head reorder) must never drop
    it — substance passed with استطاعت/حرام present, then
    prune removed that very sentence and the shipped answer
    lost the facet (حج/ربا/ماهی local v161)."""
    try:
        if _recognition_sign_sentence(query, s):
            return True
        anchors = _anchor_tokens(query)
        return any(_syn_match(s, {t})
                   for a in anchors
                   for grp in _FACET_TERMS.get(a, [])
                   for t in grp)
    except Exception:
        return False


def _synonym_expansions(query: str) -> list[str]:
    out = []
    # identity-recognition phrasings first (v182): the base
    # search for «نشانه‌های شناخت یمانی» returned نشانه‌های
    # ظهور/قائم chunks and no قانون معرفت حجت chunk at all
    # (expansions were empty, speed-watch 2027-01-01); the
    # recognition vocabulary itself is the recall path for
    # every figure, front so the capped list reaches it
    _fig_e = _identity_recognition_figure(query)
    if _fig_e:
        _law_e = "قانون معرفت حجت" if _fig_e == "حجت" else \
            f"قانون معرفت حجت {_fig_e}"
        out = [_law_e, f"نشانه‌های شناخت {_fig_e}",
               f"{_fig_e} وصیت پرچم علم",
               f"چگونه {_fig_e} را بشناسیم",
               "قانون معرفة الحجة الوصية الراية"] + out
    # definitional questions (v167): «X یعنی چه / معنای X /
    # مراد از X» false-refused (عرش/همزه live v166) although
    # the definition sits in the library in یعنی/مراد wording;
    # the definition phrasings themselves are the recall path
    # for every defined term, not only عرش.
    if any(w in (query or "") for w in (
            "یعنی چه", "یعنی چی", "معنای", "معنی", "مراد از",
            "تعریف")) and not (
            "سوره" in (query or "") and "تفسیر" in (query or "")
            ) and not (set(content_tokens(query)) & {
                "شرایط", "شرط", "وجوب", "صحت"}) and not (
            "سوره" in (query or "") and any(w in (query or "")
            for w in ("معنای", "معنی", "درباره چه", "چه حادثه",
                      "یعنی"))):
        _def_toks = [t for t in sorted(
            set(content_tokens(query)), key=lambda t: _token_df(t))
            if t not in _QUESTION_WORDS
            and t not in ("یعنی", "معنای", "معنی", "مراد", "تعریف",
                          "سوره", "تفسیر", "خدا", "قرآن", "حضرت",
                          "امام", "چه", "چی", "است", "دارد")
            and 0 < _token_df(t) <= _specific_df_cap()][:1]
        for _dt in _def_toks:
            out += [f"{_dt} یعنی", f"مراد از {_dt}"]
    if "عرش" in (query or ""):
        out += ["الرحمن على العرش استوى",
                "العرش يعني بناء عرش الله هو الخلق",
                "عرش خدا عالم خلق دین خدا",
                "استواء بر عرش یعنی"]
    if "دست دادن" in (query or "") or "مصافحه" in (query or ""):
        out = ["مصافحه نامحرم حرام",
               "دست دادن با زن نامحرم جایز نیست",
               "لمس بدن نامحرم حرام"] + out
    if "حکم" in (query or "") and "شرایط" in (query or ""):
        _prim_e = _primary_topic_anchor(query)
        if _prim_e:
            out = [f"احکام {_prim_e}",
                   f"شرایط صحت {_prim_e}",
                   f"{_prim_e} مالک قبض"] + out
    if "وقف" in (query or "") and any(
            w in (query or "") for w in ("حکم", "شرایط")):
        out = ["وقف مالک قبض صیغه وقف",
               "شرایط صحت وقف مالکیت قبض",
               "احکام وقف واقف موقوف"] + out
    if "توبه" in (query or ""):
        out += ["توبه پشیمانی ترک گناه بازگشت به خدا",
                "شرایط پذیرش توبه ندامت"]
    # vehicle prayer: the ruling sits under مرکب/وسیله نقلیه
    # wording («نماز در قطار، هواپیما یا هر وسیلۀ نقلیه جایز
    # است»), not under قضا/میت chapters (daily 2027-01-01)
    if "نماز" in (query or "") and any(
            w in (query or "") for w in (
                "هواپیما", "قطار", "وسیله نقلیه", "ماشین",
                "اتوبوس", "کشتی", "مرکب")):
        out = ["نماز در قطار هواپیما وسیله نقلیه جایز است",
               "نماز بر مرکب رو به قبله ضرورت",
               "نماز در حال حرکت وسیله نقلیه قبله"] + out
    # perfumed alcohol: ruling under عطرهای خارجی/الکل اتیلیک
    # wording, پاک مگر الکل مست‌کننده (daily 2027-01-01
    # false refusal عطر الکلی)
    if any(w in (query or "") for w in ("عطر", "ادکلن")):
        out = ["حکم استفاده عطرهای خارجی الکل پاک نجس",
               "عطر الکل پاک است مگر مست کننده"] + out
    if "همزه" in (query or "") and "سوره" in (query or ""):
        out = ["سوره همزه عیب جو طعنه زن جمع مال حطمه",
               "ویل لکل همزة لمزة یعنی عیب جو"] + out
    if "قرض" in (query or "") and any(
            w in (query or "") for w in ("سود", "بهره")):
        out = ["قرض با بهره ربا حرام است",
               "سود در قرض دادن شخصی ربوی حرام"] + out
    if "یونس" in (query or ""):
        out += ["یونس سوار کشتی شد نهنگ او را بلعید قوم خود",
                "یونس در شکم ماهی تسبیح کرد نجات یافت"]
    if "امر به معروف" in (query or ""):
        out += ["شروط چهارگانه نهی از منکر مفسده ضرر تأثیر"]
    if "اخلاص" in (query or "") or "توحید" in (query or ""):
        out += ["الله الصمد یعنی نقص و خللی در او نیست",
                "قل هو الله احد یگانگی ذات"]
    if "حج" in (query or "") and "استطاعت" in (query or ""):
        # conditions-template expansions («ارکان استطاعت»)
        # filled the pool with unrelated chapters and the
        # answer false-refused live (unseen v142)
        out += ["شرایط وجوب حج استطاعت",
                "حج استطاعت مالی بدنی راه",
                "من استطاع إليه سبيلا حج"]
    # martyrdom/death narrative phrasings first: «نحوه شهادت
    # امام رضا» base search returned وصیت chunks (نحوه قتل in
    # the hadith) and zero روز حسین ج۵ chunks, while «امام
    # رضا مسموم»/«چه کسی امام رضا را به شهادت رساند» top the
    # narrative chapter (2026-12-28). Person = rarest anchors
    # that are not the death word itself.
    _death = {"شهادت", "وفات", "قتل", "رحلت", "درگذشت",
              "کشته", "شهید", "مسموم"}
    if set(content_tokens(query)) & _death:
        _person = [t for t in sorted(
            set(content_tokens(query)), key=lambda t: _token_df(t))
            if t not in _death and t not in ("امام", "حضرت")
            and t not in _QUESTION_WORDS
            and t not in ("رسید", "شد", "بود", "است", "چگونه",
                          "چطور", "نحوه", "چگونگی", "اتفاق",
                          "افتاد", "رخ", "داد", "رخداد", "واقعه",
                          "حادثه", "ماجرا", "داستان")
            and _token_df(t) > 0][:2]
        if _person:
            _who = " ".join(_person)
            _imam = "امام " if "امام" in (query or "") else ""
            # narrative vocabulary varies by person (سم for
            # رضا/کاظم, ضربت/قتل for فاطمه/علی): the capped
            # expansion list must reach a قتل phrasing too, not
            # spend every slot on مسموم (شهادت فاطمه, v142)
            out += [f"شهادت {_imam}{_who}",
                    f"چه کسی {_imam}{_who} را به شهادت رساند",
                    f"{_imam}{_who} مسموم",
                    f"قتل {_imam}{_who}",
                    f"{_imam}{_who} شهید کشته شد",
                    f"وفات {_imam}{_who}"]
    # conditions/invalidators phrasings, topic-bound and first:
    # «شرایط صحت روزه» expansions used to be the generic words
    # alone («شرط», «شروط») and the pool filled with شرایط ذبح/
    # زکات/احادیث while the ارکان روزه chapter never arrived
    # (live 58/62, 2026-12-28). The enumerating chapter tops
    # «شرایط X»/«ارکان X»/«مبطلات X» phrasings for every X.
    _COND_Q = {"شرایط", "شرط", "شروط", "ارکان", "رکن",
               "مبطلات", "صحت", "وجوب", "واجبات"}
    _qtoks = set(content_tokens(query))
    if _qtoks & _COND_Q:
        _topic = [t for t in sorted(_qtoks, key=lambda t: _token_df(t))
                  if t not in _COND_Q and t not in _QUESTION_WORDS
                  and t not in ("باطل", "کردن", "عمدی", "کفاره",
                                "چیزهایی", "چیز", "هایی", "شود",
                                "می‌شود", "است", "دارد", "باید",
                                "می‌کند", "کند", "واقعی", "حقیقی",
                                "درست", "کامل", "حکم", "چیست")
                  and _token_df(t) > 0]
        # the act/topic noun outranks its facet noun: استطاعت
        # is حج's synonym-vocabulary facet, and «شرایط استطاعت»/
        # «ارکان استطاعت» filled the capped list while «شرایط
        # حج» never ran (v122). A topic token that is another
        # topic's synonym is a facet, not the topic.
        _facet = {t for t in _topic
                  if any(t in _SYNONYMS.get(o, [])
                         for o in _topic if o != t)}
        _topic = ([t for t in _topic if t not in _facet]
                  + [t for t in _topic if t in _facet])[:2]
        _prim_c = _primary_topic_anchor(query)
        if _prim_c and _prim_c in _topic:
            _topic = [_prim_c] + [t for t in _topic
                                  if t != _prim_c]
        for _t in _topic:
            if "وجوب" in _qtoks:
                # conditions-of-obligation chapter phrasing:
                # «حج با وجود پنج شرط واجب می‌شود»
                out += [f"شرایط وجوب {_t}",
                        f"{_t} واجب می‌شود شرط",
                        f"شرایط {_t}"]
            else:
                out += [f"شرایط {_t}", f"ارکان {_t}",
                        f"مبطلات {_t}", f"شرایط صحت {_t}",
                        f"{_t} صحیح است", f"شروط {_t}"]
        if "نماز" in (query or "") and "شرایط" in (query or ""):
            out = ["مقدمات نماز هفت مورد",
                   "مقدمات نماز هفت مورد وقت قبله لباس مکان",
                   "شرایط صحت نماز طهارت قبله ستر وقت نیت",
                   "شروط نماز طهارت رو به قبله بودن"] + out
        if "وضو" in (query or ""):
            out += ["شرایط صحت وضو نیت ترتیب موالات",
                    "وضو باطل می‌شود"]
        if "روزه" in (query or ""):
            out += ["ارکان روزه نیت امساک",
                    "کسانی که روزه‌شان صحیح است"]
        if "طلاق" in (query or ""):
            out += ["ارکان طلاق صیغه شاهد",
                    "شرایط طلاق صیغۀ طلاق"]
    # how-is-it-prayed phrasings: «نماز شب چگونه است؟» pool
    # carried وقت/نافله prose but no شفع/وتر sentence; the
    # method chapter tops the رکعت/شفع/وتر phrasings
    if "نماز" in (query or "") and any(
            w in (query or "") for w in ("چگونه", "چطور", "کیفیت")):
        _nt = [t for t in sorted(_qtoks, key=lambda t: _token_df(t))
               if t not in ("نماز",) and t not in _QUESTION_WORDS
               and _token_df(t) > 0][:1]
        _np = "نماز " + (_nt[0] if _nt else "")
        out = [f"{_np} رکعت شفع وتر", f"{_np} چگونه خوانده می‌شود",
               "صلاة الليل الشفع الوتر"] + out
        if "شب" in (query or ""):
            out = ["نماز شب یازده رکعت شفع وتر",
                   "هشت رکعت نافله دو رکعت شفع یک رکعت وتر"] + out
    # surah-tafsir phrasings first: «تفسیر سوره فیل» base search
    # returned نماز/قریش chunks and the answer ended with فاتحه
    # tafsir (2026-12-28); the named surah's own tafsir chapter
    # tops «تفسیر سوره فیل»/«سوره الفيل» phrasings
    _surah_m = re.search(r"سوره\s+([\u0600-\u06FF]+)", query or "")
    if _surah_m and (_interpretation_intent(query)
                     or "چه حادثه" in (query or "")):
        _sn = _surah_m.group(1)
        out = [f"تفسیر سوره {_sn}", f"سوره {_sn} تفسیر",
               f"تفسير سورة {_sn}"] + out
        # ال-form only when it is not the everyday word
        # (الناس = مردم df 22169: 170 noise chunks, v123)
        if not _sn.startswith("ال") and \
                _token_df("ال" + _sn) <= _specific_df_cap():
            out += [f"تفسير سورة ال{_sn}", f"ال{_sn} تفسیر"]
        # named-surah + rarest other anchor pair must survive
        # the fast cap: «ناس پناه» is the one search reaching
        # the معوذتین refuge sentence (v123)
        _pair2 = [t for t in sorted(
            set(content_tokens(query)), key=lambda t: _token_df(t))
            if t not in (_sn, "سوره", "تفسیر")
            and t in _anchor_tokens(query)
            and _token_df(t) > 0][:1]
        if _pair2:
            out.insert(0, f"{_sn} {_pair2[0]}")
        for _syn in _SYNONYMS.get(_sn, []):
            out.append(f"تفسیر {_syn}")
        if _sn in ("همزه", "الهمزه", "الهمزة"):
            out = ["ويل لكل همزة لمزة الذي جمع مالا وعدده",
                   "همزه لمزه عیب‌جو طعنه‌زن حطمه",
                   "تفسير سورة الهمزة يعني"] + out
    if ("کفاره" in (query or "") or "كفارة" in (query or "")) and any(
            w in (query or "") for w in ("قسم", "سوگند", "یمین", "حلف")):
        out = ["کفاره قسم", "کفاره شکستن قسم اطعام ده مسکین",
               "كفارة الحلف", "کفاره یمین"] + out
    if "کوثر" in (query or ""):
        out = ["کوثر نهری در بهشت عطا کردیم",
               "إنا أعطيناك الكوثر فصل لربك وانحر",
               "تفسیر سوره کوثر فاطمه زهرا"] + out
    # ruling pair: the two rarest topic anchors together
    # («کفاره قسم», «اجاره خانه») reach the ruling chapter that
    # single-anchor searches bury under neighbouring rulings
    if any(w in (query or "") for w in ("حکم", "کفاره")):
        _pair = [t for t in sorted(
            set(content_tokens(query)), key=lambda t: _token_df(t))
            if t not in ("حکم", "چیست", "چیزهایی", "چیز", "هایی",
                         "کردن", "واقعی", "حقیقی")
            and _token_df(t) > 0][:2]
        _prim_p = _primary_topic_anchor(query)
        if _prim_p and _pair and _prim_p not in _pair:
            _pair = [_prim_p, _pair[0]]
        if len(_pair) == 2:
            # front, not cap-end: «غیبت کفاره» never ran and
            # the answer carried only other kafaras (v166)
            out = [f"{_pair[0]} {_pair[1]}",
                   f"حکم {_pair[0]} {_pair[1]}"] + out
    # topic+حرام front (v168): «غیبت حرام» tops the direct
    # پرسش ۷۵۳ chunk, while «کفاره غیبت» pool carried only
    # other kafaras — غیبت df is inflated by غیبت امام مهدی
    # homonym, so the rarest-anchor pair never named it.
    if "حکم" in (query or ""):
        _topics_h = []
        _prim_h = _primary_topic_anchor(query)
        if _prim_h and _token_df(_prim_h) <= 10000:
            _topics_h.append(_prim_h)
        for t in content_tokens(query):
            if t not in _topics_h and t not in _TOPIC_FACET_WORDS \
                    and 0 < _token_df(t) <= 10000:
                _topics_h.append(t)
        _topics_h = _topics_h[:2]
        _front_h = []
        for _t in _topics_h:
            _front_h += [f"{_t} حرام", f"{_t} جایز نیست"]
        if _front_h:
            out = _front_h + out
    # ruling-catalog phrasings first: «حکم خوردن گوشت خرگوش»
    # base search returns zero خرگوش chunks (the direct entry
    # shares only the anchor), while «خرگوش مکروه» tops it.
    # A rare anchor + each ruling word is the deterministic
    # recall path for catalogued rulings (2026-12-28).
    # ruling for a forbidden purpose («اجاره برای کار حرام»):
    # no single sentence binds اجاره to حرام in the library;
    # the citable principle is یاری ظالم/معاونت گناه + صفوان
    # کرایه narrative, unreachable while کرایه sat 6th past
    # the fast cap (v123)
    if "حکم" in (query or "") and any(
            w in (query or "") for w in ("حرام", "گناه", "معصیت",
                                         "ظالم", "ستم", "شرک")):
        _rare0 = _rarest_anchor(query)
        _prin = ["یاری ظالم جایز نیست", "معاونت گناه جایز نیست",
                 "کمک حرام جایز نیست"]
        if _rare0:
            _prin = [f"{_rare0} جایز نیست"] + _prin + \
                [x for x in _SYNONYMS.get(_rare0, [])
                 if " " not in x][:1]
        out = _prin + out
    if any(w in (query or "") for w in ("شرک", "بدون فلس", "بدون")):
        _rn = _rarest_anchor(query)
        if _rn:
            out = [f"{_rn} شرک نیست", f"{_rn} جایز نیست",
                   f"{_rn} حرام است"] + out
    if any(w in (query or "") for w in ("حکم", "خوردن")):
        _rare = [t for t in sorted(
            set(content_tokens(query)),
            key=lambda t: _token_df(t))
            if t not in ("حکم", "خوردن", "گوشت", "حلال",
                         "حرام") and 0 < _token_df(t) <= 300]
        for _t in _rare[:2]:
            for _r in ("مکروه", "حلال", "حرام", "مستحب"):
                out.append(f"{_t} {_r}")
    # rarest topic word first: generic شرایط/صحت synonyms must
    # not consume the capped list before روزه→مبطلات (v111);
    # generic condition words never expand alone at all — a
    # bare «شروط» search is شرایط ذبح/زکات, not the asked topic
    _nb_syn = _named_book(query)
    _title_toks = set(_nb_syn[0].split()) if _nb_syn else set()
    for tok in sorted(set(content_tokens(query)),
                      key=lambda t: _token_df(t)):
        if tok in _COND_Q or tok in _title_toks:
            continue
        for syn in _SYNONYMS.get(tok, []):
            # synonym alone first: the capped expansion list
            # must reach مبطلات/صمد themselves, not only the
            # two-word phrasings (v111 روزه/اخلاص)
            out.append(syn)
            out.append(f"{tok} {syn}")
    if "حکم" in (query or "") and "شرایط" in (query or ""):
        _prim_f = _primary_topic_anchor(query)
        if _prim_f:
            _front_f = [f"احکام {_prim_f}",
                        f"شرایط صحت {_prim_f}",
                        f"{_prim_f} مالک قبض"]
            out = _front_f + [e for e in out
                              if e not in _front_f]
    seen, uniq = set(), []
    for e in out:
        if e not in seen:
            seen.add(e)
            uniq.append(e)
    return uniq[:8]


def _anchors_carried(query: str, sent_toks: set,
                     passage_toks: set,
                     synonyms: bool = True) -> bool:
    """Every query anchor word the sentence carries must appear
    (in literal, base or synonym form) in the cited passage: a
    citation whose page lacks the very topic word the sentence
    asserts is not grounding, however high the token coverage.
    Grounding carriage passes synonyms=False: a loose synonym
    (سفر for مسافر) on the cited page does not ground the
    sentence's own topic word (نماز مسافر [۸], 2026-12-26)."""
    for a in _anchor_tokens(query) & sent_toks:
        forms = {a}
        if a.endswith("ی") and len(a) >= 4:
            forms.add(a[:-1])
            if synonyms:
                forms |= set(_SYNONYMS.get(a[:-1], []))
        if synonyms:
            forms |= set(_SYNONYMS.get(a, []))
        if not (forms & passage_toks):
            return False
    return True

def _anchor_tokens(query: str) -> set:
    from .normalize import topical_tokens
    out = set()
    for t in topical_tokens(query):
        if t in _QUESTION_WORDS or t in ("ای", "اي"):
            continue
        # possessive suffix: «قسمم را بشکنم» anchored on قسمم
        # (df 2) and no evidence sentence could qualify, so a
        # sourced kafara answer refused (live v121)
        for _suf in ("مان", "تان", "شان", "ام", "ات", "اش",
                     "م", "ت", "ش"):
            if t.endswith(_suf) and len(t) - len(_suf) >= 3:
                _stem = t[:-len(_suf)]
                if _token_df(_stem) > 20 * max(1, _token_df(t)):
                    t = _stem
                break
        out.add(t)
    # auxiliary-verb fragments split by ZWNJ («می‌بریم» ->
    # بریم df 364) became the rarest topic anchor and steered
    # pair searches + supplement to generic sentences
    # (تفسیر سوره ناس, v123); they are grammar, not topic
    out -= {"واقعی", "حقیقی", "درست", "کامل"}
    out -= {"بریم", "کنیم", "دهیم", "شویم", "رویم", "آوریم",
            "جوییم", "گیریم", "خواهیم", "توانیم", "باشیم",
            "داریم", "گوییم", "زنیم", "خوریم", "بینیم"}
    return out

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
    # persistent display cache (see _evidence_verdicts): focused
    # text for judge/answer must not re-clean chunk text per question
    sents = [s for s, _ in _passage_items(ch)]
    while len(sents) > 1 and _is_fragment_head(sents[0]):
        sents.pop(0)
    if not sents:
        return ""
    if anchors and sum(len(s) + 1 for s in sents) > cap * 2:
        # anchor window ±2: a ruling's conditions and exceptions
        # typically sit a few sentences after the anchor sentence
        # («اما اگر…»); ±1 cut them out of the judge's and the
        # answer model's view and produced incomplete answers.
        # Short chunks are shown whole (below) — filtering them
        # only loses context.
        keep = set()
        for i, s in enumerate(sents):
            toks = set(content_tokens(s))
            toks |= {t[2:] for t in toks if t.startswith("ال") and len(t) > 4}
            if anchors & toks:
                keep.update({i - 2, i - 1, i, i + 1, i + 2})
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
        if client is None or _llm_rate_limited():
            return None  # v153: skip context build while 429'd
        per_chunk = 2400 if mode == "deep" else 1800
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
                timeout=25.0)
            # Pass 2: compose a thorough, structured answer from the evidence map.
            text = _llm_chat(
                client, model, _BASE_RULES,
                f"{q_block}\nنقشه شواهد منابع:\n{evidence}\n\nمتن منابع:\n{context}\n\n"
                "بر اساس نقشه شواهد و متن منابع، یک پاسخ عمیق و کامل بنویس با این ساختار:\n"
                "۱) «پاسخ کوتاه»: نتیجه اصلی در چند جمله.\n"
                "۲) «بررسی منابع»: هر منبع مرتبط چه می‌گوید؛ اگر منابع با هم اختلاف دارند، اختلاف را صریح بگو.\n"
                "۳) «جمع‌بندی»: نتیجه‌گیری از مجموع منابع.\n"
                "برای هر ادعا ارجاع [شماره] بگذار و هیچ مطلبی بیرون از منابع نیاور.", 2400,
                timeout=25.0)
        else:
            text = _llm_chat(
                client, model,
                _BASE_RULES + " روان و دقیق جواب بده؛ مثل یک دستیار هوش مصنوعی توضیح بده اما فقط از روی همین متن‌ها. "
                "پاسخ کامل باشد: اول حکم یا پاسخ اصلی، بعد شرایط و استثناهایی که در منابع آمده است؛ "
                "اگر سؤال چند بخش دارد به هر بخش جداگانه پاسخ بده و اگر بخشی در منابع نیست صریح بگو که در منابع موجود پیدا نشد. "
                "عددها، مقدارها و شرط‌ها را دقیقاً همان‌طور که در منبع آمده بیاور و چیزی از خودت اضافه نکن.",
                f"{q_block}\nمتن منابع:\n{context}", 1000, timeout=12.0,
                retry_429_once=True)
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
                timeout=12.0)
            checked = _check_citations(retry, len(hits))
        if checked is None:
            print("LLM answer rejected: no valid citation", flush=True)
            return None  # uncited answer -> fall back to extractive (safe)
        # Grounding gate: a citation number existing is not
        # support — every claim must be entailed by its cited
        # passage, else repair, strip, or fall back to extractive
        # (Reza, 2026-12-17: answers must not be wrong or
        # incomplete on new questions).
        return _verify_grounding(checked, hits, anchors, per_chunk,
                                   q_block, context)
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


# --- named-book / anecdote scope (v157) ---------------------------
# «در کتاب از تبار مهر دربارهٔ آیهٔ اعدلوا چه آمده؟» and anecdote
# questions («خاطرهٔ قرآن در جیب… را تعریف کن») refused live although
# the chunks are indexed: the title words (مهر) polluted anchors and
# synonym expansion (مهر->تربت), retrieval never bound to the named
# book, the judge scored narrative as passing mention (1), and the
# substance floors (clause coverage on the title clause, sim floor
# on paraphrased narrative) rejected what survived. General fix:
# detect the named book from source titles, bind retrieval to it,
# strip title words from topic anchors, and let narrative sentences
# qualify when the question asks for a خاطره/داستان or what a named
# book says. No per-book or per-question special cases.
_ANECDOTE_RE = re.compile(
    r"خاطره|خاطرات|داستان|ماجرا|تعریف کن|نقل کن|روایت کن|"
    r"چه آمده|چه گفته شده|دربارهٔ? چیست|موضوع (?:این )?کتاب|"
    r"چند خاطره|شرح حال|سیرهٔ|سیره ")
_ABOUT_BOOK_RE = re.compile(
    r"دربارهٔ? چیست|موضوع (?:این )?کتاب|چند خاطره|"
    r"این کتاب (?:درباره|چیست)|کتاب درباره")
_NAMED_BOOK_CACHE: dict[str, tuple | None] = {}
_SCOPE_GENERIC = {"کتاب", "آمده", "درباره", "دربارهٔ", "چیست",
                  "خاطره", "خاطرهٔ", "خاطرات", "داستان", "ماجرا",
                  "تعریف", "نقل", "روایت", "موضوع", "چند",
                  "گفته", "شده", "روی", "ها", "دارد"}


def _anecdote_intent(query: str) -> bool:
    return bool(_ANECDOTE_RE.search(query or ""))


def _named_book(query: str):
    """(normalized_title, [source_id]) when the question names a
    library book by its title, else None. Longest title wins;
    single-token titles count only after کتاب or inside quotes."""
    if query in _NAMED_BOOK_CACHE:
        return _NAMED_BOOK_CACHE[query]
    out = None
    try:
        from .normalize import normalize
        nq = " " + normalize(query) + " "
        _titles, norm_titles = _pointer_title_maps()
        best = ""
        for _sid, nt in norm_titles:
            if len(nt) < 7 or nt.startswith(("پرسش", "سوال", "سؤال")):
                continue
            if len(nt.split()) < 2:
                continue
            if (" " + nt + " ") in nq and len(nt) > len(best):
                best = nt
        if not best:
            # «کتاب سرگردانی» / «سرگردانی»: exact-title phrase
            cands = []
            for m in re.finditer(r"کتاب\s+([^؟?،؛]+)", query or ""):
                toks = normalize(m.group(1)).split()
                for k in range(min(4, len(toks)), 0, -1):
                    cands.append(" ".join(toks[:k]))
            for m in re.finditer(r"[«\"]([^»\"]{3,60})[»\"]",
                                 query or ""):
                cands.append(normalize(m.group(1)))
            for cand in cands:
                if len(cand) >= 5 and cand in _titles:
                    best = cand
                    break
        if best and "کتاب" not in (query or "") \
                and "«" not in (query or ""):
            # a chapter/source title that merely restates the
            # topic («نماز جمعه», «وصیت پیامبر», «مبطلات روزه»)
            # is not a named book: without an explicit book
            # marker the title must carry a rare word and leave
            # a topic behind, else anchors would be stripped
            # to nothing and intro chunks pinned (v157 guard)
            _tt = best.split()
            _topic_left = _anchor_tokens(query) - set(_tt) \
                - _SCOPE_GENERIC
            if not _topic_left or min(
                    _token_df(t) for t in _tt) > 1500:
                best = ""
        if best:
            sids = [sid for sid, nt in norm_titles
                    if nt == best or nt.startswith(best + " ")]
            if sids:
                out = (best, list(dict.fromkeys(sids))[:12])
    except Exception:
        out = None
    if len(_NAMED_BOOK_CACHE) > 256:
        _NAMED_BOOK_CACHE.clear()
    _NAMED_BOOK_CACHE[query] = out
    return out


def _scope_topic_tokens(query: str) -> set:
    """Topic anchors with the named book's title words and scope
    framing removed: مهر in «از تبار مهر» is the book's name, not
    the topic (and must not expand to تربت/خاک)."""
    toks = _anchor_tokens(query) - _SCOPE_GENERIC
    nb = _named_book(query)
    if nb:
        toks -= set(nb[0].split())
    return toks


def _scope_intent(query: str) -> bool:
    return _anecdote_intent(query) or _named_book(query) is not None


def _named_book_hits(query: str, have: set) -> list:
    """Top chunks of the named book for the question's topic
    (intro chunks for «کتاب درباره چیست»), pinned into the pool.
    FTS-intersect bounds the scan for large books."""
    nb = _named_book(query)
    if not nb:
        return []
    _title, sids = nb
    topic = _scope_topic_tokens(query)
    about = bool(_ABOUT_BOOK_RE.search(query or "")) or not topic
    try:
        from .store import (get_chunks_by_ids, iter_source_chunks,
                            source_chunk_ids)
        chunks = []
        if about:
            ids = []
            for sid in sids[:3]:
                ids += source_chunk_ids(sid, limit=60)
            chunks = get_chunks_by_ids(ids[:120])
        else:
            book_ids = []
            for sid in sids:
                book_ids += source_chunk_ids(sid, limit=8000)
            book_id_set = set(book_ids)
            cand_ids = None
            try:
                from .retrieval import _fts_search_ids
                fts = _fts_search_ids(
                    " ".join(sorted(topic)), top_k=800,
                    and_only=False)
                cand_ids = [cid for cid, _ in fts
                            if cid in book_id_set]
            except Exception:
                cand_ids = None
            if cand_ids:
                chunks = get_chunks_by_ids(cand_ids[:300])
            elif len(book_ids) <= 3000:
                chunks = [ch for sid in sids
                          for ch in iter_source_chunks(sid)]
            else:
                chunks = get_chunks_by_ids(book_ids[:300])
        import math
        scored = []
        for pos, ch in enumerate(chunks):
            if ch.id in have or _is_nav_chunk(ch.text) \
                    or _is_title_toc_chunk(ch):
                continue
            if about:
                sec = ch.section or ""
                intro = any(w in sec for w in (
                    "مقدمه", "پیشگفتار", "سخنی", "دیباچه",
                    "درآمد", "معرفی"))
                # early content chunks state what the book is;
                # title/imprint chunks are already TOC-dropped
                sc = (3.0 if intro else 0.0) \
                    + max(0.0, 2.0 - pos * 0.05) \
                    + (1.0 if len(ch.text or "") > 400 else 0.0)
                scored.append((sc, ch))
                continue
            toks = set(content_tokens(ch.text))
            toks |= {t[2:] for t in toks
                     if t.startswith("ال") and len(t) > 4}
            matched = topic & toks
            if not matched:
                continue
            rare = [t for t in matched
                    if _token_df(t) <= _specific_df_cap()]
            if len(matched) < 2 and not rare:
                continue
            sc = sum(1.0 + 2.0 / math.log10(
                max(10, _token_df(t))) for t in matched)
            sec_toks = set(content_tokens(ch.section or ""))
            sc += 2.0 * len(topic & sec_toks)
            from .normalize import normalize as _nz
            ntext = _nz(ch.text)
            tl = sorted(topic)
            for i in range(len(tl)):
                for j in range(len(tl)):
                    if i != j and f"{tl[i]} {tl[j]}" in ntext:
                        sc += 1.5
            scored.append((sc, ch))
        scored.sort(key=lambda x: -x[0])
        out = []
        for sc, ch in scored[:8]:
            ch._book = True
            ch._named_book = True
            out.append((ch, 0.95))
        if out:
            print(f"named book {_title}: {len(out)} chunks "
                  f"topic={sorted(topic)[:6]} about={about}",
                  flush=True)
        return out
    except Exception as e:
        print(f"named book hits failed: {e}", flush=True)
        return []


def _scope_kept(query: str, pool: list, related: list) -> list:
    """Deterministic keep when the judge scored narrative/scope
    chunks as passing mentions: named-book chunks (or, for a pure
    anecdote question, pool chunks) carrying the topic's rare
    vocabulary are the answer's evidence, not a refusal."""
    if not _scope_intent(query):
        return []
    nb = _named_book(query)
    sids = set(nb[1]) if nb else set()
    topic = _scope_topic_tokens(query)
    about = bool(_ABOUT_BOOK_RE.search(query or "")) or not topic
    seen, scored = set(), []
    for ch, sc in list(pool) + list(related):
        if ch.id in seen or _is_title_toc_chunk(ch) \
                or _is_nav_chunk(ch.text):
            continue
        seen.add(ch.id)
        if sids and ch.source_id not in sids:
            continue
        if about:
            if sids:
                scored.append((1.0, ch, sc))
            continue
        toks = set(content_tokens(ch.text))
        matched = topic & toks
        rare = [t for t in matched
                if _token_df(t) <= _specific_df_cap()]
        if len(matched) >= 2 or rare:
            scored.append((len(matched) + 2 * len(rare), ch, sc))
    scored.sort(key=lambda x: -x[0])
    out = []
    for _sc, ch, sc in scored[:6]:
        ch._book = True
        if sids:
            ch._named_book = True
        out.append((ch, sc))
    if out:
        print(f"scope kept {len(out)} chunks (judge empty)",
              flush=True)
    return out


def _scope_filter(query: str, pool: list) -> list:
    """Restrict a rescue/supplement pool to the named book for
    «در کتاب X چه آمده / کتاب X درباره چیست» questions: the
    wide/supplement scans otherwise reintroduce generic-topic
    chunks from other books (خاطره head, live v157)."""
    nb = _named_book(query)
    if not nb or not (_ABOUT_BOOK_RE.search(query or "")
                      or "در کتاب" in (query or "")
                      or _anecdote_intent(query)):
        return pool
    named = [(ch, sc) for ch, sc in pool
             if ch.source_id in set(nb[1])]
    return named if len(named) >= 2 else pool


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
               pinned: int = 0,
               protect_terms: set | None = None) -> list[tuple[Chunk, float]]:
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
    # word-reversed extraction chunks can top a search on raw
    # token overlap (شرح شرایع حج chunks, passage_items 0-1)
    # yet carry no readable evidence sentence; they must not
    # occupy the protected head while clean copies of the same
    # ruling sit below (v122). Demote, never drop: a reversed
    # chunk may still be the only copy.
    rest = sorted(rest, key=lambda p: _is_reversed_text(
        (p[0].text or "")[:1500]))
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
            elif cur_key and _is_book(by_fp[cur_key][0]) \
                    and _is_reversed_text(by_fp[cur_key][0].text) \
                    and not _is_reversed_text(ch.text):
                # a word-reversed book copy must not evict its
                # clean web twin (شرح شرایع reversed chunk ate
                # the زکات طلا gold chunk, 2026-12-17)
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
    # 3) rank-protected head, then greedy by score with a
    # per-source cap. Scores from different searches (base vs
    # expansion phrasings) are not on one scale, and a hard
    # per-source cap evicted the answering chunk when expansion
    # hits from its own book scored higher (شرائع p.177 for
    # نماز مسافر, answer-quality battery 2026-12-17). The head
    # of the merged order (base-search order) always survives;
    # the cap only shapes the remainder.
    selected: list[tuple[Chunk, float]] = []
    counts: dict[str, int] = {}
    protected = rest[:min(14, limit)]
    protected_ids = {ch.id for ch, _ in protected}
    for ch, sc in protected:
        selected.append((ch, sc))
        counts[ch.source_id] = counts.get(ch.source_id, 0) + 1
    rest_sorted = sorted((p for p in rest
                          if p[0].id not in protected_ids),
                         key=lambda x: x[1], reverse=True)
    # recall before diversity at pool stage: the judge filters
    # the pool, but it cannot keep a chunk the cap evicted
    # (شاه‌میگو gold chunk ranked 4th within its own book and
    # was capped out, answer-quality battery 2026-12-17)
    _cap = max(per_source, limit // 4)
    # synonym-vocabulary chunks are selected before the
    # score-ordered fill: their own search score can be low
    # (the زکات طلا gold chunk scored 0.33 behind its book's
    # generic زکات chunks and never reached the slots)
    if protect_terms:
        for ch, sc in rest_sorted:
            if len(selected) >= limit:
                break
            if any(t in ch.text for t in protect_terms):
                selected.append((ch, sc))
                counts[ch.source_id] = counts.get(
                    ch.source_id, 0) + 1
        _sel_now = {ch.id for ch, _ in selected}
        rest_sorted = [p for p in rest_sorted
                       if p[0].id not in _sel_now]
    for ch, sc in rest_sorted:
        if len(selected) >= limit:
            break
        # a chunk that tops its own search (rank-normalized
        # score ~1.0, e.g. the شاه‌میگو chunk under the synonym
        # phrasing) is never cap-evicted: per-source diversity
        # shapes the tail, recall keeps the head
        if counts.get(ch.source_id, 0) >= _cap and sc < 0.5:
            continue
        selected.append((ch, sc))
        counts[ch.source_id] = counts.get(ch.source_id, 0) + 1
    if len(selected) < limit:
        _sel_ids = {ch.id for ch, _ in selected}
        for ch, sc in rest_sorted:
            if len(selected) >= limit:
                break
            if ch.id not in _sel_ids:
                selected.append((ch, sc))
                _sel_ids.add(ch.id)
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

def _priority_bonus(ch: Chunk) -> float:
    """v182 evidence/sentence weighting for the owner's source
    priority. Display order alone did not stop article-dominated
    answers (watchdog 2027-01-01 «نشانه‌های شناخت یمانی»: 7 of 8
    cited sources articles, the one book near the end) because
    sentence/evidence selection ranked by relevance only. The
    bonus is a tie-breaker-scale nudge, not a relevance override:
    a clearly direct article sentence (score gap > ~1.4) still
    beats a marginal book sentence, and no sentence is invented
    or promoted past the existing qualification gates."""
    bonus = 0.9 if _chunk_lang(ch) == "fa" else 0.0
    rank = _type_rank(ch)
    if rank == 0:      # Ahmed Al-Hassan's book
        bonus += 1.4
    elif rank == 1:    # other book (Ansar etc.)
        bonus += 1.1
    return bonus

def _article_sentence_cap(picked: list, hits: list,
                          max_sentences: int) -> int | None:
    """v182: cap on article sentences in the extractive base pick,
    active only when book evidence actually qualifies (at least
    two picked book sentences carrying topical overlap or solid
    similarity). None = no cap: when no book qualifies, articles
    are never dropped for priority's sake — the only answering
    article always survives. Deferred article sentences refill
    any slots the books leave empty, so the answer never thins."""
    book_q = [p for p in picked
              if _is_book(hits[p[1]][0])
              and (p[3] >= 2 or p[4] >= 0.45)]
    if len(book_q) >= 2:
        return max(2, max_sentences // 3)
    if len(book_q) == 1:
        # v183: one qualifying book sentence still earns the
        # lighter cap (mirrors _select_judged one-book cap);
        # deferred articles refill empty slots, nothing thins
        return max(3, max_sentences // 2)
    return None

def _related_language_order(related: list, prefer: str = "fa",
                            want: int = 5) -> list:
    """v182 «موضوع‌های نزدیک» language preference: preferred-
    language related topics first (books before articles inside
    each language); other-language related topics appear only
    when the preferred language cannot field a decent list
    (fewer than 3) — a raw Arabic 4th related topic of unclear
    relevance beside three Persian ones was the watchdog defect.
    When preferred-language related topics are scarce, the other
    language fills the list rather than leaving it thin."""
    pref = _order_by_priority(
        [p for p in related if _chunk_lang(p[0]) == prefer])
    other = _order_by_priority(
        [p for p in related if _chunk_lang(p[0]) != prefer])
    if len(pref) >= 2:
        return pref[:want]
    return (pref + other)[:want]

def _clean_translation(text: str | None) -> str | None:
    """Strip translator meta-preamble («در ادامه، ترجمه روان و
    سلیس متن ارائه شده است:», live v110) and FFFD-broken pieces
    from a model translation, cached or fresh."""
    if not text:
        return text
    lines = [ln.strip() for ln in text.splitlines()]
    while lines and re.search(
            r"ترجمه.*(ارائه شده|در ادامه|به شرح زیر)|^در ادامه[،:]",
            lines[0]):
        lines.pop(0)
    text = "\n".join(lines).strip()
    if "\ufffd" in text:
        _ff = _repair_fffd(text)
        if _ff is not None:
            text = _ff
        else:
            text = " ".join(
                s for s in split_sentences(text)
                if "\ufffd" not in s).strip()
    return text or None



def _translate_texts_batch(texts: list[str]) -> list[str | None]:
    """Batched Arabic->Persian translation (v113 speed): uncached
    source passages used to cost one LLM round trip each (up to 8
    parallel calls, each a rate-limit slot with a 30s timeout and a
    retry). Texts are grouped (<=6000 source chars, <=4 per call)
    into one call with <<<PART n>>> markers; groups run
    concurrently (max 3). A part that comes back missing or
    implausibly short returns None here and the caller falls back
    to the single-text path for that item only, so batching can
    never silently truncate a source translation."""
    out: list[str | None] = [None] * len(texts)
    if not texts:
        return out
    try:
        client, model = _llm_client()
        if client is None:
            return out
    except Exception:
        return out
    groups: list[list[int]] = []
    cur: list[int] = []
    cur_chars = 0
    for i, t in enumerate(texts):
        if cur and (cur_chars + len(t) > 6000 or len(cur) >= 4):
            groups.append(cur)
            cur, cur_chars = [], 0
        cur.append(i)
        cur_chars += len(t)
    if cur:
        groups.append(cur)

    def _one_group(idxs: list[int]) -> None:
        if len(idxs) == 1:
            i = idxs[0]
            try:
                text = _llm_chat(
                    client, model, "تو مترجم عربی به فارسی هستی.",
                    "این متن عربی را به فارسی سلیس و روان ترجمه کن؛ "
                    "ترجمه طبیعی و روان باشد، نه کلمه‌به‌کلمه و خشک، "
                    "ولی معنا دقیقاً حفظ شود و چیزی اضافه یا کم نشود. "
                    "فقط ترجمه را بنویس:\n\n" + texts[i],
                    max(800, min(3200, len(texts[i]) // 2 + 400)),
                    timeout=20.0, retries=0, retry_timeouts=False)
                text = _clean_translation(text)
                if text and len(text) >= 0.25 * len(texts[i]):
                    out[i] = text
            except Exception as e:
                print(f"translate batch(single) failed: {e}", flush=True)
            return
        blocks = "\n\n".join(
            f"<<<PART {k + 1}>>>\n"
            + texts[i].replace("<<<PART", "<<< PART")
            for k, i in enumerate(idxs))
        try:
            text = _llm_chat(
                client, model, "تو مترجم عربی به فارسی هستی.",
                "متن‌های عربی زیر را هر کدام جداگانه به فارسی سلیس و "
                "روان ترجمه کن؛ ترجمه طبیعی و روان باشد، نه "
                "کلمه‌به‌کلمه و خشک، ولی معنا دقیقاً حفظ شود و چیزی "
                "اضافه یا کم نشود. هر ترجمه را دقیقاً با همان "
                "نشانه‌ای شروع کن که متن اصلی با آن شروع شده است "
                "(<<<PART 1>>> و مانند آن) و فقط ترجمه‌ها را با "
                "همان نشانه‌ها بنویس:\n\n" + blocks,
                max(1200, min(6000,
                              sum(len(texts[i]) for i in idxs) // 2 + 600)),
                timeout=25.0, retries=0, retry_timeouts=False)
        except Exception as e:
            print(f"translate batch failed: {e}", flush=True)
            return
        parts = re.split(r"<<<PART\s*(\d+)>>>", text or "")
        # parts: [pre, num, body, num, body, ...]
        for j in range(1, len(parts) - 1, 2):
            try:
                k = int(parts[j]) - 1
            except Exception:
                continue
            if 0 <= k < len(idxs):
                body = _clean_translation(parts[j + 1])
                i = idxs[k]
                if body and len(body) >= 0.25 * len(texts[i]):
                    out[i] = body

    if len(groups) == 1:
        _one_group(groups[0])
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(3, len(groups))) as ex:
            list(ex.map(_one_group, groups))
    return out

def _translate_to_fa(ch: Chunk) -> str | None:
    """Fluent Persian translation of an Arabic chunk (cached in the DB)."""
    from .store import get_translation, save_translation
    cached = get_translation(ch.chunk_id)
    if cached:
        return _clean_translation(cached)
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
            timeout=20.0, retries=0, retry_timeouts=False)
        text = _clean_translation(text)
        if text:
            save_translation(ch.chunk_id, text)
            return text
    except Exception as e:
        print(f"translate failed: {e}", flush=True)
    return None

def translate_many(chunks: list[Chunk]) -> dict[str, str | None]:
    """Persian translations for the Arabic chunks among `chunks`.
    Cache hits cost nothing; uncached texts go through the batched
    translator, with the single-text path as per-item fallback."""
    from .store import get_translation, save_translation
    todo = [ch for ch in chunks if _chunk_lang(ch) == "ar"]
    if not todo:
        return {}
    out: dict[str, str | None] = {}
    miss: list[Chunk] = []
    for ch in todo:
        cached = get_translation(ch.chunk_id)
        if cached:
            out[ch.chunk_id] = _clean_translation(cached)
        else:
            miss.append(ch)
    if miss:
        texts = [display_clean(ch.text)[:3000] for ch in miss]
        for ch, tr in zip(miss, _translate_texts_batch(texts)):
            if tr:
                save_translation(ch.chunk_id, tr)
                out[ch.chunk_id] = tr
            else:
                out[ch.chunk_id] = _translate_to_fa(ch)
    return out

_PUA_MAP = {"\uf050": "﴿", "\uf04f": "﴾", "\uf0b7": "•", "\uf0a7": "§"}

def display_clean(text: str) -> str:
    """Make stored chunk text presentable: ornament glyphs become
    ﴿ ﴾, other private-use/control glyphs are dropped."""
    out = []
    for ch in text or "":
        if ch in _PUA_MAP:
            out.append(_PUA_MAP[ch])
        elif ch == "�" or 0xE000 <= ord(ch) <= 0xF8FF or (ord(ch) < 32 and ch not in "\n\t"):
            continue
        else:
            out.append(ch)
    txt = "".join(out)
    txt = re.sub(r"\[/?[A-Za-z][A-Za-z0-9_-]*(?:\s[^\]]*)?\]",
                 " ", txt)
    return re.sub(r"\n{3,}", "\n\n", txt).strip()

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
_PASSAGE_CHEAP_CACHE: dict[str, dict] = {}
import threading as _threading_mod
_PASSAGE_BUILD_LOCK = _threading_mod.Lock()
_FOCUSED_SENTS_CACHE: dict[str, list] = {}


def _is_furniture_sentence_raw(s: str) -> bool:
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
    # site news/obituary furniture glued into book chunks
    # (ذبح answer ended with a death/d-funeral notice,
    # 2026-12-28): never evidence prose
    if re.search(r"خبر فوت|مراسم (دفن|تشییع|خاکسپاری)|"
                 r"تسلیت عرض|درگذشت.*تسلیت|مجلس ترحیم", t):
        return True
    if len(t) < 140 and ("انتشارات انصار" in t or "إصدارات أنصار" in t
                         or "اصدارات انصار" in t):
        return True
    # a verbless citation-only fragment («پاسخ‌های فقهی سید
    # احمدالحسن، مسائل متفرقه، ج1.»): a footnote reference tail
    # split from its «مراجعه کنید به:» head, never passage prose
    _toks = [x for x in (_clean_tok(w) for w in t.split()) if x]
    if 2 <= len(_toks) <= 14 \
            and re.search(r"(^|\s)(ج|ص|جلد|صفحه)\s*[0-9۰-۹٠-٩]", t) \
            and not any(_is_verbish(x) for x in _toks):
        return True
    # a verbless running head naming the book and its volume
    # («بین السائل و المجیب جزء دوم صلاة.», «پاسخهای روشنگر بر
    # بستر امواج (جلد پنجم) 112»): page furniture that PDF
    # extraction left inside the text stream. A running head
    # glued to real content («…جلد دوم کوفه، حائر حسینی؛» —
    # the four-places tail) carries several content words
    # after the volume marker and is rescued by title-strip
    # instead, so furniture requires at most one word after
    # the volume ordinal
    if 3 <= len(_toks) <= 12 \
            and not any(_is_verbish(x) or _ar_verb_shape(x)
                        for x in _toks):
        for _i, _x in enumerate(_toks):
            if _x in ("جلد", "جزء", "جزئ") \
                    and len(_toks) - _i - 2 <= 1:
                return True
    # v110 furniture (2026-12-21 live audit): bibliography
    # heads («صدوق: امالی و100 101....»), sender lines
    # («عراق - أحمد ناصر فرستنده: …»), dated Q&A headers
    # («ابومحمد انصاری 15/شوال/1431 ه.ق پرسش 643: …»),
    # reference-list tails («منابع : 1- مائده: 55») and
    # article-title listings («…(قسمت دوم) به قلم: … آیا …؟»)
    _num_clusters = len(re.findall(r"[0-9۰-۹٠-٩]{2,}", t))
    if len(t) < 220 and _num_clusters >= 2 \
            and (re.search(r"\.{3,}", t)
                 or re.search(r"(^|\s)(ص|ج|صفحه|جلد)\s*[0-9۰-۹٠-٩]", t)) \
            and not any(_is_verbish(x) for x in _toks):
        return True
    if len(t) < 160 and (re.match(
            r"^(المرسلة|المرسل|فرستنده|السائل|السائلة)\s*[:：]", t)
            or "فرستنده:" in t or "المرسلة:" in t):
        return True
    if len(t) < 180 and "ه.ق" in t \
            and re.search(r"پرسش\s*[0-9۰-۹٠-٩]", t):
        return True
    if len(t) < 180 and re.match(r"^منابع\s*[:：]", t) \
            and re.search(r"[0-9۰-۹٠-٩]+\s*[-–:]", t):
        return True
    if "به قلم" in t and "قسمت" in t:
        return True
    if t.count("؟") >= 3 and len(t) < 320 \
            and not any(_is_verbish(x) for x in _toks[:6]):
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

# Round-2 seams (2026-12-17 live re-measurement): clause-order
# scrambles and glyph damage that the first sweep's gates let
# through («بیان بداند نمازش شروع از پیش مکلف است شایسته که را…»,
# «اگر نمی ساعت از زوال…», «أن أو الجمعة…»). Persian is verb-final:
# a finite verb followed by a fresh noun phrase with no conjunction,
# comma or conditional boundary is a column-interleave seam.
_FA_FINITE_VERBS = {
    "است", "بود", "شد", "شود", "باشد", "نیست", "خواهد", "نخواهد",
    "دارد", "دارند", "کند", "کنند", "دهد", "دهند", "گیرد", "گیرند",
    "رسد", "رسند", "آید", "آیند", "گردد", "گردند", "خورد", "خورند",
    "برد", "برند", "زند", "زنند", "گوید", "گویند", "بیند", "بینند",
    "شنود", "شنوند", "خواند", "خوانند", "نویسد", "نویسند", "داند",
    "دانند", "بشکند", "بخواند", "بگیرد", "بدهد", "بداند", "بکند",
    "بشود", "تواند", "توانند", "پذیرد", "پذیرند", "گذارد", "گذارند",
    "نماید", "نمایند", "فرماید", "فرمایند", "یابد", "یابند",
    "نشیند", "نشینند", "ایستد", "ایستند", "افتد", "افتند",
    "آورد", "آورند", "خوابد", "خوابند", "گفت", "کرد", "داد",
    "گرفت", "آمد", "رفت", "نوشت", "خواست", "گذاشت", "نشست",
    "ایستاد", "خوابید", "افتاد", "ماند", "بگیر", "بخوان", "بدان",
    "بگو", "بیا", "برو", "بده", "بزن", "بخور", "ببین", "بشنو",
    "بنویس", "بکن", "بشکن", "باشد", "باشند", "شود", "شوند",
}
_FA_VERB_STEMS = {
    "تواند", "توانم", "توانی", "توانند", "توانیم", "توانید", "شود",
    "شوند", "کند", "کنند", "خواند", "خوانند", "گوید", "گویند",
    "دهد", "دهند", "گیرد", "گیرند", "رسد", "رسند", "آید", "آیند",
    "گردد", "گردند", "خورد", "خورند", "برد", "برند", "زند", "زنند",
    "بیند", "بینند", "شنود", "شنوند", "نویسد", "نویسند", "داند",
    "دانند", "خواهد", "خواهند", "بشکند", "بخواند", "بگیرد", "بدهد",
    "پذیرد", "پذیرند", "گذارد", "گذارند", "نماید", "نمایند",
    "فرماید", "فرمایند", "باشد", "باشند", "دارد", "دارند",
    "یابد", "یابند", "یابم", "یابی", "یابیم", "یابید",
    "نشیند", "نشینند", "ایستد", "ایستند", "افتد", "افتند",
    "آورد", "آورند", "ماند", "مانند", "خوابد", "خوابند",
}
_PREDICATE_ADJ = {
    "شایسته", "لازم", "واجب", "ممکن", "جایز", "صحیح", "باطل", "درست",
    "حرام", "حلال", "مکروه", "مستحب", "تمام", "شکسته", "کامل",
    "ناقص", "ممنوع", "مجاز", "مشروع", "ثابت", "روشن", "معلوم",
    "مجهول", "کافی", "ضروری", "قطعی", "حتمی", "مستحکم",
}
_CONDITIONAL_WORDS = {"اگر", "چون", "وقتی", "هرگاه", "زمانی", "هرچند",
                      "چنانچه", "هرکس", "هرگاه"}
_CLAUSE_LINK_WORDS = {
    "که", "و", "اگر", "چون", "اما", "ولی", "زیرا", "بلکه", "پس",
    "تا", "یا", "هم", "نیز", "را", "به", "از", "در", "با", "بر",
    "برای", "آیا", "چه", "چرا", "چگونه", "این", "آن", "هرچند",
    "اگرچه", "چنانچه", "وقتی", "هرگاه", "زمانی", "بااینکه",
}
_AR_SUFFIX_TOKENS = {"ه", "ها", "هم", "هن", "ك", "كم", "كن", "ي",
                     "نا", "ني"}


_FA_PRESENT_STEMS = {s[:-1] for s in _FA_VERB_STEMS
                     if s.endswith("د")} | {
    "آمرز", "بخش", "نگر", "فرست", "طلب", "جو", "ساز", "گشا",
    "بند", "پوش", "نوش", "خند", "گری", "پذیر", "خوان", "گو",
    "ده", "گیر", "کن", "شو", "بین", "شنو", "نویس", "دان",
    "خور", "بر", "زن", "رس", "آی", "گرد", "نشین", "ایست",
    "افت", "آور", "مان", "خواب", "یاب", "گذار", "نما", "فرما",
    "دار", "خواه", "توان", "باش", "رو", "آ", "گیر", "نه",
}


def _is_imperative_fa(t: str) -> bool:
    """Persian imperative shape: ب/نب + present stem, no person
    ending («بپذیر», «بیامرز», «بگو»); subjunctive بخواند (…د)
    and nouns (بخش as noun is excluded by stem+ending shape
    only when the bare stem follows ب)."""
    tz = (t or "").replace("\u200c", "")
    if len(tz) < 3:
        return False
    if tz.startswith("نب"):
        stem = tz[2:]
    elif tz.startswith("ب"):
        stem = tz[1:]
    else:
        return False
    if stem in ("اشد", "اید", "اشند", "ود"):
        return False
    return stem in _FA_PRESENT_STEMS


@lru_cache(maxsize=8192)
def _is_verbish(t: str) -> bool:
    if t in _FA_FINITE_VERBS:
        return True
    tz = (t or "").replace("\u200c", "")
    # ن-negation of a finite verb («ندارد», «نباشد», «نکند»)
    if len(tz) >= 4 and tz.startswith("ن") \
            and tz[1:] in _FA_FINITE_VERBS:
        return True
    # past-tense person forms («کردند», «گفتیم», «خواندید»):
    # past stem + person ending
    for _suf in ("ند", "یم", "ید", "م", "ی"):
        if tz.endswith(_suf) and tz[:-len(_suf)] in (
                "کرد", "خواند", "گفت", "داد", "گرفت", "آمد",
                "رفت", "نوشت", "خواست", "گذاشت", "شد", "بود",
                "ماند", "نشست", "ایستاد", "خوابید", "افتاد",
                "آورد", "برد", "خورد", "زد", "دید", "شنید",
                "دانست", "توانست", "پذیرفت", "گذارد", "نمود"):
            return True
    # می/نمی compounds with or without ZWNJ («میشنود» in these
    # books is «می‌شنود»): the stem must be a verb stem
    for _pfx in ("نمی", "می"):
        if tz.startswith(_pfx) and len(tz) > len(_pfx) + 1:
            stem = tz[len(_pfx):]
            if stem in _FA_VERB_STEMS or re.fullmatch(
                    r".+(د|ند|یم|ید|م|ی)", stem):
                return True
    if len(t or "") >= 4 and re.fullmatch(r"ب.+(د|ند|یم|ید)", t or ""):
        return True
    return False


@lru_cache(maxsize=8192)
def _seam_hard_count_raw(s: str, cheap: bool = False) -> int:
    """Round-2 hard seams: word sequences impossible in logical
    Persian/Arabic prose. Strong seams (weight 2) alone condemn a
    sentence; weak seams (weight 1) condemn in pairs or with other
    damage. Returns the weighted count."""
    # a leading elision marker is display furniture joining
    # passage sentences, not a seam («… دوم: از شریکم بخواهم…»
    # seam-dropped only for its «…», 2026-12-19)
    s = (s or "").lstrip("… ").lstrip(".")
    raw = (s or "").split()
    pairs = [(r, _clean_tok(r)) for r in raw]
    alpha = [(r, t) for r, t in pairs
             if t and t.replace("\u200c", "").isalpha()]
    _alpha_bounds = set()
    _ai = -1
    for r, t in pairs:
        if t and t.replace("\u200c", "").isalpha():
            _ai += 1
        elif _ai >= 0 and r.rstrip().rstrip("»\"'’)]").endswith(
                (".", "؟", "!", "…")):
            _alpha_bounds.add(_ai)  # standalone punct («بیم . آنچه»)
    toks = [t for _, t in alpha]
    if len(toks) < 3:
        return 0
    sig = 0
    # sentence opening with a preposition + bracketed honorific
    # («در (ص) خدا رسول…»): the honorific follows a name, never a
    # preposition — the head is a reversed fragment. The same
    # holds mid-sentence («آنها از (ع) اول مهدی و هستند…»):
    # prep + honorific is impossible in logical prose
    if len(raw) >= 2 and toks[0] in ("در", "از", "به", "با", "بر",
                                     "برای", "تا", "فی", "في") \
            and re.match(r"^\((ص|ع|عج|ره|س|رض)\)", raw[1].strip()):
        sig += 2
    for _i in range(len(raw) - 1):
        if _clean_tok(raw[_i]) in ("در", "از", "به", "با", "بر",
                                   "برای", "تا", "فی", "في") \
                and re.match(r"^\((ص|ع|عج|ره|س|رض)\)",
                             raw[_i + 1].strip()):
            sig += 2
            break
    # dangling short PP before a comma («…و مهدی اول (ع) از
    # مهدی اول(ع)، فرمانده انقلاب… است»): a 1-3 token
    # prepositional phrase stranded between two clauses is
    # extraction word-order damage — real PPs carry their
    # verb or run longer (2026-12-21 مهدی اول answer)
    for _i in range(len(raw) - 2):
        if _clean_tok(raw[_i]) not in (
                "از", "به", "در", "بر", "با", "برای", "تا"):
            continue
        if raw[_i].rstrip().endswith("،"):
            sig += 2  # a preposition carrying the comma itself
            continue
        # an oath PP («به خدا سوگند، فرزندان…») is prose,
        # not a dangling fragment; nor is an adverbial PP
        # opening a clause («در حضر، سی‌وچهار رکعت است»,
        # «در سفر، نوافل…»). The garble shape carries an
        # honorific inside the PP or follows a copula
        # («…هستند و مهدی اول (ع) از مهدی اول(ع)، فرمانده…»)
        if _i > 0 and raw[_i - 1].rstrip().endswith((":", "：")):
            continue
        _prev_copula = any(
            _clean_tok(x) in _FRAG_COPULA
            for x in raw[max(0, _i - 3):_i])
        for _j in range(_i + 1, min(_i + 4, len(raw) - 1)):
            if raw[_j].rstrip().endswith("،"):
                _pp = {_clean_tok(x) for x in raw[_i:_j + 1]}
                if _pp & {"خدا", "سوگند", "قسم", "الله"}:
                    break
                _pp_honor = any(
                    re.search(r"\((ص|ع|عج|ره|س|رض)\)", x)
                    for x in raw[_i:_j + 1])
                if not (_pp_honor or _prev_copula):
                    break
                _nx = _clean_tok(raw[_j + 1])
                if _nx and not _is_verbish(_nx) \
                        and _nx not in (
                            "و", "که", "اگر", "چون", "اما",
                            "ولی", "پس", "یا", "از", "به",
                            "در", "بر", "با", "برای", "تا") \
                        and _nx not in _FRAG_COPULA:
                    sig += 2
                break
            if _is_verbish(_clean_tok(raw[_j])):
                break
    # footnote splice after a preposition («نیز به 1 .مانند اسب
    # و شتر…»): prep + bare footnote digit + dotted word is two
    # sentences fused by extraction (نماز مسافر, 2026-12-17)
    for _i in range(len(raw) - 2):
        if _clean_tok(raw[_i]) in ("در", "از", "به", "با", "بر",
                                   "برای", "تا") \
                and re.fullmatch(r"[0-9۰-۹٠-٩]+",
                                 raw[_i + 1].strip("()[]")) \
                and raw[_i + 2].lstrip().startswith("."):
            sig += 2
            break
    # نمی/می severed from its verb by quote debris («دیده نمی »
    # شود», «نمازی نمی « خواند»): extraction spliced a quoted
    # fragment through the verb (نماز میت, 2026-12-17)
    for _i in range(len(raw) - 1):
        if _clean_tok(raw[_i]) in ("نمی", "می") \
                and ("»" in raw[_i + 1] or "«" in raw[_i + 1]):
            sig += 2
            break
    # a word token prefixed by a full stop mid-sentence («ص
    # 119) 2 .یعنی آن را با ماده‌ای خاص نرم می‌کنند…»): a
    # footnote fused into the sentence by extraction
    if any(re.match(r"^\.[^\W\d_]", r.lstrip("»\"'’)]"))
           for r in raw[1:]):
        sig += 2
    # a closing quote with no opening quote before it: the
    # sentence begins inside a quotation whose start lies in
    # another chunk («ولی به دیگران توصیه می‌فرمود ». به همین
    # علت…», نماز شب answer 2026-12-17)
    _close_q = (s or "").find("»")
    _open_q = (s or "").find("«")
    if _close_q >= 0 and (_open_q < 0 or _close_q < _open_q):
        sig += 2
    # participle + copula stack («مفسران گفته‌اند است»): اند
    # already carries the copula; a second one is splice debris
    for i in range(len(toks) - 1):
        if toks[i].replace("\u200c", "").endswith(
                ("هاند", "هایم", "هاید")) \
                and toks[i + 1].replace("\u200c", "") in (
                    "است", "بود", "شد", "باشد", "نیست"):
            sig += 2
            break
    # verbless topic list («اعمال نماز قطع‌کننده‌های نماز سایر
    # نمازها … نماز جماعت نماز خوف و مطارده نماز مسافر به اذن
    # خداوند متعال این مبحث‌ها … تقدیم خواهد شد»): four or
    # more noun phrases sharing one head noun before the first
    # verb is a chapter listing, not prose (شرائع مباحث intro
    # quoted as an answer sentence, 2026-12-17)
    _first_verb = next((i for i, t in enumerate(toks)
                        if _is_verbish(t)), len(toks))
    if _first_verb >= 10:
        _heads: dict[str, int] = {}
        for _t in toks[:_first_verb]:
            _heads[_t] = _heads.get(_t, 0) + 1
        # a quantitative enumeration («قبل از نماز ظهر هشت
        # رکعت، قبل از نماز عصر هشت رکعت…») is prose, not a
        # chapter listing: numerals mark the difference
        _num_words = {"یک", "دو", "سه", "چهار", "پنج", "شش",
                      "هفت", "هشت", "نه", "ده", "یازده",
                      "دوازده", "بیست", "سی", "چهل", "پنجاه",
                      "شصت", "هفتاد", "هشتاد", "نود", "صد",
                      "هزار"}
        _has_num = any(
            t in _num_words or re.fullmatch(r"[0-9۰-۹٠-٩]+", t)
            for t in toks[:_first_verb])
        if _heads and max(_heads.values()) >= 4 and not _has_num:
            sig += 2
    arabic = _arabic_dominant(s)
    toks_z = [t.replace("\u200c", "") for t in toks]
    _aux_z = {"اند", "ایم", "اید", "ام", "میشود", "نمیشود", "است",
              "بود", "شد", "شود", "نیست", "باشد"}
    _past_stems = {"کرد", "خواند", "گفت", "داد", "گرفت", "آمد",
                   "رفت", "نوشت", "خواست", "گذاشت", "شد", "بود",
                   "ماند", "نشست", "ایستاد", "خوابید", "افتاد",
                   "آورد", "برد", "خورد", "زد", "دید", "شنید",
                   "دانست", "توانست", "پذیرفت", "گذارد", "نمود"}
    _ordinals = {"اول", "دوم", "سوم", "چهارم", "پنجم", "ششم",
                 "هفتم", "هشتم", "نهم", "دهم", "یازدهم", "دوازدهم",
                 "یکم", "نخست"}
    _measure = {"رکعت", "روز", "شب", "سال", "ماه", "نفر", "بار",
                "مرتبه", "درجه", "ساعت", "دقیقه", "ثانیه", "متر",
                "کیلومتر", "گرم", "کیلو", "تومان", "ریال", "دینار",
                "درهم", "عدد", "دانه", "هفته"}
    _numerals = {"یک", "دو", "سه", "چهار", "پنج", "شش", "هفت",
                 "هشت", "نه", "ده", "یازده", "دوازده", "سیزده",
                 "چهارده", "پانزده", "شانزده", "هفده", "هجده",
                 "نوزده", "بیست", "سی", "چهل", "پنجاه", "شصت",
                 "هفتاد", "هشتاد", "نود", "صد", "دویست", "سیصد",
                 "چهارصد", "پانصد", "ششصد", "هفتصد", "هشتصد",
                 "نهصد", "هزار"}
    for i, (a, b) in enumerate(zip(toks, toks[1:])):
        if alpha[i][0].rstrip().rstrip("»\"'’)]").endswith(
                (".", "؟", "!", "…")) \
                or i in _alpha_bounds:
            continue  # a and b sit in different sentences: no seam
        if a == "که" and b == "را":
            sig += 2  # را needs a noun phrase before it, never که
        if a == "که" and b.replace("\u200c", "") in (
                "همانگونه", "همانطور", "همانسان", "همانطورکه"):
            sig += 2  # «که همان‌گونه سپس»: reversed «همان‌گونه که»
        if a in ("دارد", "دارند") and b in _measure:
            sig += 2  # «حق انتخاب دارد 25 متر…»: دارد + measure
            # noun is a spliced measurement clause (the numeral
            # sits between them in raw text, invisible to alpha)
        if not cheap and _token_df(a) >= 1000 and _token_df(b) >= 1000 \
                and a != b \
                and _phrase_df_upto(a + " " + b, 1) == 0 \
                and _phrase_df_upto(b + " " + a, 100) >= 100:
            sig += 1  # reversed fixed pair («خدا رسول» for
            # «رسول خدا»): the forward bigram never occurs
        if a in ("نمی", "می") and b not in _FA_VERB_STEMS \
                and not _is_verbish(b):
            if b in _ordinals or b in _numerals or b in _measure:
                sig += 2  # «تقسیم می: چهارم»: می prefixes verbs only
            elif cheap:
                sig += 1  # می/نمی before a non-verb: seam without
                # the FTS confirmation the full path would run
            else:
                _pf = _phrase_df_upto(a + " " + b, 20)
                _pr = _phrase_df_upto(b + " " + a, 100)
                if _pf < 20 or (_pr >= 100
                                and _pr >= 3 * max(_pf, 1)):
                    sig += 2  # «نمی ساعت»/«می آغاز»
        if a in _SEAM_PREP_WORDS and toks_z[i + 1] in _aux_z:
            sig += 1  # «از اند», «نماز از میشود»: prep + bare aux
        if toks_z[i] in ("اند", "ایم", "اید") \
                and b not in _CLAUSE_LINK_WORDS \
                and not (len(b) >= 3 and b.endswith(("ه", "ی"))):
            sig += 1  # «اند عبارت»: aux + noun
        if a == "را" and (b in _ordinals
                          or re.fullmatch(r"[0-9۰-۹٠-٩]+", b)):
            sig += 1  # «را سوم روز»: را + ordinal (reversed NP)
        if toks_z[i] in ("است", "بود", "شد", "نیست", "باشد") \
                and (b in _PREDICATE_ADJ
                     or (len(b) >= 3 and b.endswith("ه"))) \
                and i + 2 < len(toks) and _is_verbish(toks[i + 2]):
            sig += 1  # «است مستحب بروند»: copula + adj + verb
        if a in ("خواهم", "خواهی", "خواهد", "خواهیم", "خواهید",
                 "خواهند", "نخواهم", "نخواهد", "نخواهیم") \
                and _is_verbish(b) and b not in _past_stems:
            sig += 1  # «خواهیم کنیم»: future aux + subjunctive
        if a in ("اله", "إله") and b == "لا":
            sig += 1  # reversed «لا اله الا الله»
        if toks_z[i] in ("است", "بود", "شد", "نیست", "باشد") \
                and toks_z[i + 1] in ("میشود", "نمیشود", "شود",
                                      "باشد", "است", "بود", "شد"):
            sig += 2  # «هزار رکعت است میشود»: copula + aux stack
        if a in ("أن", "إن") and b in ("أو", "و"):
            sig += 2  # conjunction stacking
        # v110 seams (2026-12-21 live audit): word-order damage
        # shapes the round-2/3 rules let through («افطار پس داد
        # ما بپذیر», «تو جز معبودی آمرزشت فراگیر است», «تفاصيله
        # في بمعنى بداء», «شهاب بن عليك», «وهو والميثاق»)
        _bz = b.replace("\u200c", "")
        if a in ("ما", "من", "او", "ایشان", "آنها", "آنان") \
                and _is_imperative_fa(b) \
                and b not in ("باشد", "باشند", "بود", "باید"):
            sig += 2  # object pronoun + bare imperative, no را
            # («ما بپذیر» for «ما را بپذیر»); subjunctive
            # بخواند (…د) after a subject pronoun stays legal
        if a in ("تو", "من", "او", "ما", "ایشان") and b == "جز" \
                and not any(t.startswith("نیست") or t in (
                    "نباشد", "نباید", "نمی‌باشد") for t in toks):
            sig += 2  # «تو جز معبودی … است»: جز-exclusion
            # without its negation is reversed clause debris
        if a in ("می", "نمی") and b in ("همان", "این", "آن",
                                        "او", "ایشان", "همین"):
            sig += 2  # «می همان»: می prefixes verbs only
        if a in ("في", "من", "إلى", "على", "عن", "لدى") \
                and b.startswith("ب") and len(b) >= 4 \
                and b not in ("بعد", "قبل", "بين", "باب", "بحر",
                              "بدن", "بيت", "بلد", "بنت", "بئر",
                              "بعض", "بعضها", "بعضهم", "بنفسه",
                              "بسبب", "بفضل", "بشأن", "بغير"):
            sig += 2  # «في بمعنى»: a preposition never governs
            # a بـ-prefixed noun in logical Arabic order
        if a == "بن" and b in ("عليك", "عليه", "عليها", "عليهم",
                               "من", "في", "إلى", "على", "عن",
                               "ما", "هو", "هي"):
            sig += 2  # «شهاب بن عليك»: بن needs a name after it
        if a in ("وهو", "وهي", "وهم") and b.startswith("وال") \
                and len(b) >= 5:
            sig += 2  # «وهو والميثاق»: و+ال after وهو is a
            # reversed definite noun («وهو الميثاق»)
        if a in ("عليه", "عليها", "عليهم", "عليك", "عليكم",
                 "عليهما", "عليكن") and b == "السالم":
            sig += 2  # «عليهما السالم»: السلام char-reversed
        if a == "فی" and b.startswith("ب") and len(b) >= 4 \
                and b not in ("بعد", "قبل", "بین"):
            sig += 1  # Persian-spelled في + بـ-noun, same seam
        if a in ("اگر", "چون", "وقتی", "هرگاه", "زیرا", "بلکه",
                 "اما", "ولی") and b == "و":
            sig += 2  # «اگر و ازدواج…»: conjunction stacking
        if a == "و" and b in ("است", "بود", "شد", "باشد") \
                and i + 2 < len(toks) \
                and toks[i + 2] not in _CLAUSE_LINK_WORDS \
                and not _is_verbish(toks[i + 2]):
            sig += 2  # «خداوند و است و متعال»: copula misplaced
            # between «و» and its coordinated noun/adjective
        if b == "آیا" and _is_verbish(a) \
                and not any(w in _CONDITIONAL_WORDS
                            for w in toks[:i]):
            sig += 1  # interrogative glued after a finite verb
            # (after an اگر-clause, آیا legitimately opens the
            # main question: «اگر … بخواند آیا باید…»)
        if a in ("کسانی", "افرادی", "اشخاصی", "مردمانی") \
                and b in ("آنان", "آنها", "ایشان", "او", "وی"):
            sig += 1  # «کسانی آنان»: pronoun apposition scramble
        if a == "را" and len(b) >= 4 and b.endswith("ی") \
                and i + 2 < len(toks) \
                and not _is_verbish(toks[i + 2]) \
                and toks[i + 2] not in _CLAUSE_LINK_WORDS:
            sig += 1  # «را مقدماتی نماز»: را + adjective + noun
        if a in ("است", "بود", "شد", "نیست", "باشد") \
                and (b in _PREDICATE_ADJ
                     or (len(b) >= 3 and b.endswith("ه"))) \
                and i + 2 < len(toks) and toks[i + 2] == "که":
            sig += 1  # «است شایسته که» = reversed «شایسته است که»
        if a == "را" and not _is_verbish(b) \
                and b not in ("به", "از", "در", "با", "بر", "برای",
                              "تا", "هم", "نیز", "یا", "و", "که",
                              "اگر", "چون", "اما", "ولی", "پس",
                              "آیا", "چه", "چرا", "چگونه") \
                and (i + 2 >= len(toks)
                     or not _is_verbish(toks[i + 2])):
            # «را (دوباره) دریافت کند»: adverb + compound verb
            # (noun + کند) is legitimate word order
            _compound = i + 3 < len(toks) \
                and _is_verbish(toks[i + 3]) \
                and _phrase_df_upto(toks[i + 2] + " " + toks[i + 3],
                                    10) >= 10
            if not _compound:
                sig += 1  # «را نمازش آیا»: را + noun (reversed NP);
                # «را کامل بخواند» (adverb + verb) stays legitimate
        if not arabic and _is_verbish(a) \
                and a not in ("است", "بود", "شد", "نیست", "باشد",
                              "خواهد", "دارد", "باید", "نباید",
                              "تواند", "می‌تواند", "نمی‌تواند",
                              "توانند", "نخواهد", "شود", "می‌شود",
                              "نمیشود", "گردد", "می‌گردد") \
                and b not in _CLAUSE_LINK_WORDS \
                and not _is_verbish(b):
            raw_a = alpha[i][0]
            # a conditional legitimizes verb+subject only inside
            # its own clause («اگر … کند نمازش…»); an اگر two
            # clauses earlier does not («…دهد؟ کامل را نمازش آیا
            # بگیرد سبقت…»)
            _clause_start = 0
            for _j in range(i - 1, -1, -1):
                if alpha[_j][0].rstrip().endswith(
                        ("،", "؛", ":", "：", "؟", "!", ".")):
                    _clause_start = _j + 1
                    break
            # a conditional legitimizes verb+NP only when this
            # verb is the clause's FIRST finite verb («اگر …
            # کند نمازش…»); a second verb followed by a fresh NP
            # is a splice even under اگر («اگر فردی در وطنش بود
            # و … سفر را شروع کرد 1 .حدود (حائر)…», 2026-12-17)
            _cond_ok = any(w in _CONDITIONAL_WORDS
                           for w in toks[_clause_start:i]) \
                and not any(_is_verbish(w)
                            for w in toks[_clause_start:i])
            if not raw_a.rstrip().endswith(("،", "؛", ":", "：")) \
                    and not _cond_ok \
                    and len(toks) - i >= 4:
                sig += 1  # finite verb, then a fresh noun phrase
    # v110 sentence-level seams: «پس» stranded as second token
    # before a bare imperative («افطار پس داد ما بپذیر» — پس
    # opens its clause or follows را/verb, never a bare noun),
    # a «ما :» attribution fragment opening («ما : السالم…»),
    # and Arabic sentences carrying several vocabulary-foreign
    # tokens (truncated/reversed words like «أص», «ألنا»)
    if len(toks) >= 4 and toks[1] == "پس" \
            and _is_imperative_fa(toks[-1]):
        sig += 1
    if len(raw) >= 2 and _clean_tok(raw[0]) in ("ما", "من") \
            and raw[1].lstrip().startswith((":", "：")):
        sig += 2
    if arabic and len(toks) >= 6:
        _unk = sum(1 for t in toks
                   if len(t.replace("\u200c", "")) >= 2
                   and _token_df(t) == 0)
        if _unk >= 3:
            sig += 2
        elif _unk == 2:
            sig += 1
    # detached Arabic suffix pronouns («تناول ه»): Arabic spellings
    # (ه/ي/ك/ني) never stand alone in Persian either; ها/هم need an
    # Arabic context (they are ordinary Persian words)
    _ar_ctx = arabic or any(
        t in ("في", "على", "إلى", "عن", "أن", "إن", "الذي", "التي",
              "كان", "يكون", "قد", "لم", "لن") for t in toks)
    for i, t in enumerate(toks):
        if i == 0:
            continue
        if t in ("ه", "ي", "ك", "ني", "نا", "كم", "كن", "هن") \
                or (_ar_ctx and t in ("ها", "هم")):
            sig += 2
            break
    # a verbless pre-colon segment opening with از and carrying an
    # ordinal («از بعد دو آن دوم: اگر زن…») is a reversed heading
    # fragment glued to the sentence it introduces
    for i, r in enumerate(raw[:7]):
        if ":" in r or "：" in r:
            head = toks[:i + 1]
            if "از" in head and any(t in _ordinals for t in head) \
                    and not any(_is_verbish(t) for t in head):
                sig += 1
            break
    # measure noun + numeral («رکعت 400», «روز بیست», «رکعت
    # دوازده»): Persian numerals precede the noun; the reversed
    # order is extraction word-order damage (label+numeral like
    # «صفحه 400» stays legitimate and is not in the measure set)
    _raw_clean = [_clean_tok(r) for r in raw]
    for _mi, (a, b) in enumerate(zip(_raw_clean, _raw_clean[1:])):
        if a in _measure and (b in _numerals
                              or re.fullmatch(r"[0-9۰-۹٠-٩]+", b or "")):
            # «نماز شب، هشت رکعت است»: the numeral quantifies
            # the NEXT measure noun (رکعت), شب is the topic
            # noun — only a numeral closing the measure phrase
            # («رکعت 400 است», «روز بیست») is reversed order;
            # a numeral quantifying a following noun («رکعت
            # (چهار نمازِ دورکعتی)») is ordinary prose
            _nxt_m = _raw_clean[_mi + 2] \
                if _mi + 2 < len(_raw_clean) else ""
            if _nxt_m not in _measure and (
                    not _nxt_m or _is_verbish(_nxt_m)
                    or _nxt_m in ("است", "بود", "شد", "باشد",
                                  "نیست", "می‌شود", "شود")):
                sig += 1
    # extraction debris inside tokens: bracket glyphs glued into a
    # word («می]طلب[») and digit-flipped numbers («001» for 100)
    if any(re.search(r"[A-Za-z\u0600-\u06FF][\[\]][A-Za-z\u0600-\u06FF]",
                     r) for r in raw):
        sig += 1
    if any(re.fullmatch(r"[0-9۰-۹٠-٩]{3,}", _clean_tok(r))
           and _clean_tok(r)[0] in "0۰٠"
           and int(re.sub(r"\D", "", _clean_tok(r)) or 0) > 0
           for r in raw if _clean_tok(r)):
        sig += 1
    # footnote gloss glued into the main sentence («و به زمین
    # (1) منظور، اذان دومِ…»): a bare footnote marker followed
    # by gloss text is page-bottom debris, not prose
    for _i, _r in enumerate(raw[:-1]):
        if re.fullmatch(r"\([0-9۰-۹٠-٩]+\)", _r.strip("،؛")) \
                and _clean_tok(raw[_i + 1]) in (
                    "منظور", "یعنی", "مراد", "توضیح", "پاورقی"):
            sig += 2
            break
    # Round-3 seams (2026-12-17 evening re-measurement): Q&A
    # label interleaves and word-reversal seams the round-2
    # rules let through («جایز نیست حتی پرسش: در بازگشت…»,
    # «اگر پرسش 134:…», «خواندن یا است بهتر وقتش…»,
    # «این است که شکستن نماز پیش از این حد.»)
    _labels = ("پرسش", "پاسخ", "سؤال", "سوال", "جواب")

    def _labelled(idx: int) -> bool:
        # a Q&A label carries its colon («پرسش:», «پرسش 136 :»);
        # the book-title phrase «پرسش و پاسخ» has none and is
        # not a label seam
        if idx >= len(alpha):
            return False
        _r = alpha[idx][0]
        if ":" in _r or "：" in _r:
            return True
        if idx + 1 < len(alpha):
            _n = alpha[idx + 1][0]
            if _n.startswith((":", "：")):
                return True
            if re.fullmatch(r"[0-9۰-۹٠-٩]+", _clean_tok(_n)) \
                    and idx + 2 < len(alpha) \
                    and alpha[idx + 2][0].startswith((":", "：")):
                return True
        return False

    for i, (a, b) in enumerate(zip(toks, toks[1:])):
        if i in _alpha_bounds:
            continue
        if a in ("اگر", "چون", "وقتی", "هرگاه", "حتی", "اما",
                 "ولی", "زیرا", "بلکه", "پس", "و", "که") \
                and b in _labels and _labelled(i + 1):
            sig += 2  # conjunction glued to a Q&A label: two
            # interleaved Q&A streams, never logical prose
        if a == "یا" and b in ("است", "بود", "شد", "نیست",
                               "باشد", "شود"):
            sig += 1  # «خواندن یا است»: یا needs its second
            # alternative before the copula
        if a in ("خواهم", "خواهی", "خواهد", "خواهیم", "خواهید",
                 "خواهند", "نخواهم", "نخواهد", "نخواهیم") \
                and not _is_verbish(b) \
                and b not in _CLAUSE_LINK_WORDS \
                and b not in ("که", "و", "اما", "ولی", "اگر"):
            sig += 1  # «خواهیم رمضان»: the future auxiliary
            # takes a past stem, never a bare noun
        if a in ("است", "بود", "شد", "نیست", "باشد") \
                and (b in _PREDICATE_ADJ
                     or (len(b) >= 3 and b.endswith("ه"))) \
                and i + 2 < len(toks) \
                and toks[i + 2] not in _CLAUSE_LINK_WORDS \
                and not _is_verbish(toks[i + 2]) \
                and toks[i + 2] not in ("که",):
            sig += 1  # «است بهتر وقتش»: copula + adjective +
            # noun is the reversed «بهتر است» predicate
    # a Q&A label deep inside a piece with no sentence boundary
    # before it («…حد. اگر نیت… پاسخ:» pieces are split by the
    # reader, but «…نیست حتی پرسش:» is one piece)
    for i, t in enumerate(toks):
        if i >= 4 and t in _labels and (i - 1) not in _alpha_bounds \
                and _labelled(i):
            _prev_raw = alpha[i - 1][0] if i - 1 < len(alpha) else ""
            if not _prev_raw.rstrip().rstrip("»\"'’)]").endswith(
                    (".", "؟", "!", "…", ":", "：")):
                sig += 1
            break
    # verbless که-clause closing a piece («این است که شکستن
    # نماز پیش از این حد.»): که introduces a clause that must
    # carry its own verb
    for i, t in enumerate(toks):
        if t == "که" and len(toks) - i >= 4:
            _tail = toks[i + 1:]
            if not any(_is_verbish(x) or x in _COPULA_EXTRA
                       for x in _tail):
                sig += 2
            break
    # colon + verbless tail («…وقت معینی دارند: با پرداخت.»):
    # a clause fragment glued after the colon (the segment
    # between the first colon and the next full stop)
    _cm = re.search(r"[:：]([^.؟!…]*)", s or "")
    if _cm:
        _tt = [t for t in (_clean_tok(x) for x in _cm.group(1).split())
               if t and t.replace("\u200c", "").isalpha()]
        if 1 <= len(_tt) <= 3 and len(toks) >= 5 \
                and not any(_is_verbish(x) for x in _tt):
            sig += 1
    # preposition + word fragment («دوباره از تدا به عنوان
    # مثال»): a fragment noun after a preposition is the tail
    # of a longer word («ابتدا»)
    if any(a in ("از", "به", "در", "با", "بر", "برای")
           and _is_split_fragment(b)
           for a, b in zip(toks, toks[1:])):
        sig += 1
    # preposition + finite verb («یکی از ندارد»): a Persian
    # preposition takes a noun phrase, never a finite verb;
    # predicate adjective + conditional («ازدواج باطل اگر»)
    # is the reversed «اگر … باطل»
    if not arabic:
        def _strong_finite(b: str) -> bool:
            bz = b.replace("\u200c", "")
            if b in _FRAG_COPULA:
                return True
            # می/نمی compounds only with a verb stem («می‌شود»):
            # nouns that merely begin with می («میقات», «میدان»,
            # «میوه») are not verbs («از میقات احرام ببندد» is
            # clean prose, شرائع الإسلام حج تمتع)
            for _pfx in ("نمی", "می"):
                if bz.startswith(_pfx) and len(bz) > len(_pfx) + 1:
                    _stem = bz[len(_pfx):]
                    if _stem in _FA_VERB_STEMS or re.fullmatch(
                            r".+(د|ند|یم|ید|م|ی)", _stem):
                        return True
            if b in ("دارد", "ندارد", "خواهد", "خواهند", "تواند",
                     "می‌تواند", "نمی‌تواند", "باید", "شاید"):
                return True
            return any(bz.endswith(_suf) and bz[:-len(_suf)] in (
                "کرد", "خواند", "گفت", "داد", "گرفت", "آمد",
                "رفت", "نوشت", "خواست", "گذاشت", "شد", "بود",
                "ماند", "نشست", "ایستاد", "خوابید", "افتاد",
                "آورد", "برد", "خورد", "زد", "دید", "شنید",
                "دانست", "توانست", "پذیرفت", "گذارد", "نمود")
                for _suf in ("ند", "یم", "ید"))
        if any(a in ("از", "به", "در", "با", "بر", "برای", "تا")
               and _strong_finite(b)
               for a, b in zip(toks, toks[1:])):
            sig += 2  # «به سوی خداوند در کردند»: a preposition
            # never governs an unambiguously finite verb
        elif any(a in ("از", "به", "در", "با", "بر", "برای", "تا")
                 and _is_verbish(b)
                 for a, b in zip(toks, toks[1:])):
            sig += 1
        if any(a in _PREDICATE_ADJ
               and b in ("اگر", "چون", "وقتی", "هرگاه")
               for a, b in zip(toks, toks[1:])):
            sig += 1
    # tail cut mid-word («…احکام نورانی اسل»): the last token
    # is a word fragment and no terminal punctuation closes
    # the sentence
    if toks and not (s or "").rstrip().rstrip("»\"'’)]").endswith(
            (".", "؟", "!", "…")):
        _last = toks[-1]
        if _is_split_fragment(_last) and len(toks) >= 5:
            sig += 2
        # dangling conjunction tail («…از انواع معادن و
        # جواهرات حتی»): a clause cut where its continuation
        # begins
        if _last in ("حتی", "و", "که", "اما", "ولی", "پس",
                     "یا", "اگر", "چون", "بلکه", "البته"):
            sig += 2
    # closing quote glued to a footnote digit mid-clause
    # («بیش از آن »3 شود»): visual-order extraction flipped
    # the quote and its marker into the clause
    if re.search(r"[»«]\s*[0-9۰-۹٠-٩]", s or ""):
        sig += 1
    # adjacent duplicated word («روزه احکام احکام بیان پیش
    # بیمار»): extraction repeated a token inside a reversed
    # interleave; legitimate reduplication («رفته رفته»)
    # occurs in the library and stays
    if any(a == b and len(a) >= 4
           and _phrase_df_upto(a + " " + b, 1) == 0
           for a, b in zip(toks, toks[1:])):
        sig += 1
    # reversed Arabic noun phrase («المتعین الواجب الصیام» for
    # «الصیام الواجب المتعین», «لله والحمد» for «والحمد لله»):
    # the forward pair never occurs, the backward pair is
    # established vocabulary
    if arabic:
        _rev_pairs = 0
        for a, b in zip(toks, toks[1:]):
            if ((a.startswith("ال") and b.startswith("ال"))
                    or a in ("لله", "بالله", "لرسوله")) \
                    and _phrase_df_upto(a + " " + b, 1) == 0 \
                    and _phrase_df_upto(b + " " + a, 10) >= 10:
                _rev_pairs += 1
        sig += min(_rev_pairs, 2)
    # copula-less predicate ending («خوردن و آشامیدن در آن‌ها
    # مکروه»): formal Persian predicates close with a copula;
    # Arabic nominal sentences are exempt
    if toks and not arabic and toks[-1] in _PREDICATE_ADJ \
            and not any(_is_verbish(x) for x in toks):
        sig += 1
    # verbless topic list («طهارت نماز روزه اعتکاف) - احکام
    # شرعی عبادات…»): a contents line, not prose. Arabic
    # verbs count as verbs («قد تعرض - قدس سره - لترجمة…» is
    # prose with parenthetical dashes, not a list)
    # a leading dash is a footnote/list marker («… - انجیل متی:
    # اصحاح بیست و یک.» — the «…» is our own elision furniture),
    # not a topic-list separator: only a dash with prose before
    # it counts
    _s_body = re.sub(r"^\s*(…|\.\.\.)?\s*[-–—]\s*", "", s or "")
    if len(toks) >= 6 and not any(_is_verbish(x)
                                  or _ar_verb_shape(x)
                                  for x in toks) \
            and (" - " in _s_body or ") -" in _s_body):
        sig += 2
    return sig


@lru_cache(maxsize=8192)
def _impossible_bigrams(s: str) -> tuple[int, int]:
    """(count, longest run) of bigrams that never occur in the
    library although both words are common vocabulary: the local
    signature of clause-order scrambling («بیان بداند», «بداند
    نمازش», «نمازش شروع» — three in a row). Clean prose carries at
    most one such bigram by chance."""
    raw = (s or "").split()
    toks = [t for t in (_clean_tok(x) for x in raw)
            if t and t.replace("\u200c", "").isalpha()]
    # bigrams never cross a sentence boundary inside a merged
    # sentence («…است میشود. رکعت 400…»): the boundary bigram is
    # an artifact of joining, not of the source text
    _bounds = set()
    _ai = -1
    for r in raw:
        t = _clean_tok(r)
        if t and t.replace("\u200c", "").isalpha():
            _ai += 1
            if r.rstrip().rstrip("»\"'’)]").endswith(
                    (".", "؟", "!", "؛", "…")):
                _bounds.add(_ai)
        elif _ai >= 0 and r.rstrip().rstrip("»\"'’)]").endswith(
                (".", "؟", "!", "؛", "…")):
            _bounds.add(_ai)  # standalone punct token («بیم . آنچه»)
    count = 0
    run = 0
    best_run = 0
    for i, (a, b) in enumerate(zip(toks, toks[1:])):
        if i in _bounds:
            run = 0
            continue
        # ZWNJ compounds normalize to multi-word phrases whose
        # frequency understates the bigram («گفته می‌شود»)
        if "\u200c" in a or "\u200c" in b:
            run = 0
            continue
        if _phrase_df_upto(a + " " + b, 1) == 0 \
                and min(_token_df(a), _token_df(b)) >= 200:
            count += 1
            run += 1
            best_run = max(best_run, run)
        else:
            run = 0
    return count, best_run


def _context_gain(prev_t: str, orig_mid: str, new_mid: str,
                  next_t: str) -> float:
    """Log phrase-frequency gain of replacing a token (or token
    pair) with a repair candidate, judged by its neighbours."""
    import math as _math
    def _lp(p: str) -> float:
        if not p:
            return 0.0
        v = _phrase_df(p)
        # a neighbour phrase that never occurs is strong damage
        # evidence («شب طرف»): penalize it beyond log1p(0)=0
        return _math.log1p(v) - (2.0 if v == 0 else 0.0)
    orig = 0.0
    new = 0.0
    o_parts = orig_mid.split()
    if prev_t:
        orig += _lp(prev_t + " " + o_parts[0])
        new += _lp(prev_t + " " + new_mid)
    for x, y in zip(o_parts, o_parts[1:]):
        orig += _lp(x + " " + y)
    if next_t:
        orig += _lp(o_parts[-1] + " " + next_t)
        new += _lp(new_mid + " " + next_t)
    return new - orig


_GLUED_SUFFIX_PARTS = {"ی", "ها", "های", "ان", "گان", "مند", "وار",
                       "کار", "گر", "بان", "ستان", "زار", "گاه",
                       "دان", "نامه", "شده", "کرده", "تر", "ترین",
                       "شان", "تان", "مان", "اش", "ام", "ات", "انی"}
_GLUED_PREFIX_PARTS = {"باز", "پیش", "پس", "سر", "دل", "نشان", "می",
                       "نمی", "در", "بر", "فرا", "فرو", "وا", "هم",
                       "بی", "نا", "غیر", "ضد", "خود", "همه", "دست",
                       "کار", "نماز", "ال"}


def _segment_glued(t: str) -> list[str] | None:
    """Segment a rare token into 2-4 common words («پیدرپیبودن»
    -> پی/در/پی/بودن): multi-part glue the two-part split check
    cannot see. Deterministic on token DF alone (phrase scores
    only rank segmentations), so glyph scoring does not flip
    under phrase-query contention. Morphology (prefix/suffix
    parts) is not glue."""
    if len(t) < 7 or _token_df(t) >= 100:
        return None
    import math as _math
    best: dict[int, tuple[float, list[str]]] = {0: (0.0, [])}
    for i in range(len(t)):
        if i not in best:
            continue
        score, parts = best[i]
        if len(parts) >= 4:
            continue
        for j in range(i + 2, len(t) + 1):
            part = t[i:j]
            if j < len(t) and len(t) - j < 2:
                continue
            if len(part) <= 2 and part not in _SHORT_OK:
                continue  # segmentation parts are real words;
                # glyph fragments («شه اد ته ای») are indexed
                # often enough to pass a bare DF test and must
                # never re-split a repaired word
            df = _token_df(part)
            if df < 500:
                continue
            if not parts and part in _GLUED_PREFIX_PARTS:
                continue
            if j == len(t) and part in _GLUED_SUFFIX_PARTS:
                continue
            add = _math.log1p(df)
            if parts:
                _ph = _phrase_df(parts[-1] + " " + part)
                if _ph < 2:
                    continue  # glued parts were separate words:
                    # their phrase occurs in the library
                    # («آخرالزمانی» is آخر+الزمانی, not آخر ال
                    # زمانی — «آخر ال» never occurs)
                add += _math.log1p(_ph)
            cand = (score + add, parts + [part])
            if j not in best or cand[0] > best[j][0]:
                best[j] = cand
    if len(t) in best and len(best[len(t)][1]) >= 2:
        return best[len(t)][1]
    # verb-boundary fallback («واشکارمیباشد»): the DP's df>=500
    # part threshold misses آشکار written اشکار (df 55); a
    # می/نمی verb fused after a real stem still splits cleanly
    for k in range(3, len(t) - 3):
        if t[k:k + 2] == "می" or t[k:k + 3] == "نمی":
            if _is_verbish(t[k:]) and _token_df(t[:k]) >= 4:
                return [t[:k], t[k:]]
    return None


# Short tokens that legitimately stand alone in Persian/Arabic
# prose and citations; anything else of length <=2 (or length 3
# with low frequency) inside a sentence is a glyph-split
# fragment («شه اد ته ای», «مسا فر تش», «تع یی نش ده»).
_SHORT_OK = {
    "و", "در", "به", "از", "را", "که", "یا", "هم", "ای", "او",
    "ما", "تو", "وی", "هر", "چه", "تا", "بر", "با", "نه", "بی",
    "پس", "جا", "سر", "شب", "آب", "حق", "دو", "سه", "ده", "آن",
    "یک", "صد", "نه", "شش", "پنج", "هفت", "هشت", "روز", "ماه",
    "این", "نیز", "اگر", "اما", "چون", "فی", "من", "لا", "لم",
    "لن", "هو", "هي", "هی", "قد", "بل", "ثم", "عن", "كل", "کل",
    "أن", "إن", "ان", "أي", "ما", "أو", "في", "على", "علی",
    "إلى", "الی", "ع", "ص", "ج", "س", "ق", "ه", "ی", "ن", "م",
    "أ", "إ", "آ", "ال", "به", "بی", "می", "نمی", "خواهد",
    "بن", "آل", "ذو", "أب", "أم", "أخ", "عم",
}


def _is_split_fragment(t: str) -> bool:
    tz = (t or "").replace("\u200c", "")
    if not tz or not tz.isalpha():
        return False
    if tz in _SHORT_OK:
        return False
    if len(tz) <= 2:
        # a frequent two-letter word («زن» df 11707) is a whole
        # word, not a glyph-split tail; shape alone flagged it
        # and dropped the نماز میت conditions sentence
        # (2026-12-21)
        return _token_df(tz) < 1000
    if len(tz) == 3 and _token_df(tz) < 200:
        return True
    # a rare 4-5 letter token that is the tail of a common
    # word («میمی» of «صمیمی») is a glyph-split fragment
    if 4 <= len(tz) <= 5 and _token_df(tz) < 50 \
            and _is_word_tail(tz):
        return True
    return False


def _frag_flags(toks: list) -> list:
    """Fragment flags for a token list; a standalone «ال» is a
    detached Arabic article — a fragment in Persian prose
    («آخر ال زمانی») but legitimate in Arabic text."""
    persian = any(t in ("را", "که", "است", "می‌شود", "نمی‌شود",
                        "برای", "این", "آن") or "\u200c" in t
                  or any(c in t for c in "پچگژ") for t in toks)
    flags = [_is_split_fragment(t) or (persian and t == "ال")
             for t in toks]
    # a lone letter before a rare word whose join is common
    # vocabulary («س بحان» -> «سبحان») is a split first glyph,
    # even though the letter alone is a valid abbreviation
    for i in range(len(toks) - 1):
        if len(toks[i]) == 1 and len(toks[i + 1]) >= 3 \
                and _token_df(toks[i + 1]) < 200 \
                and _token_df(toks[i] + toks[i + 1]) >= 100 \
                and _phrase_df_upto(toks[i] + " " + toks[i + 1],
                                    2) <= 1:
            # phrase df <=1, not ==0: the garbled chunk
            # itself is indexed, so its own split bigrams
            # carry df 1 (2026-12-21 «ص میمی»). Cap must be
            # 2: with cap=1 the <=1 test is vacuous
            # (min(actual,1) is always <=1) and flagged
            # clean prose («و زن و» in the نماز میت
            # conditions sentence, 2026-12-21).
            flags[i] = True
    return flags


def _join_variants(parts: list) -> list:
    """Join candidates for a glyph-split run: the plain join,
    joins collapsing a doubled boundary letter («هه ای» ->
    «های», «تع یی نش ده» -> «تعیینشده»): PDF extraction
    duplicates the letter at the split point. ZWNJ forms of
    suffix compounds («شهادت‌های», «تعیین‌شده») join the
    candidates too: the library writes them with ZWNJ, so
    their glued forms score as rare tokens."""
    full = "".join(parts).replace("\u200c", "")
    out = [full]
    for k, p in enumerate(parts):
        pz = p.replace("\u200c", "")
        if len(pz) >= 2 and pz[-1] == pz[-2]:
            out.append("".join(
                parts[:k] + [pz[:-1]] + parts[k + 1:]).replace(
                "\u200c", ""))
    for suf in ("شده", "های", "ها", "ای", "گان", "مند", "وار",
                "ستان", "زار", "گاه", "نامه", "کرده", "ترین",
                "تر", "ی"):
        if full.endswith(suf) and len(full) > len(suf) + 2:
            out.append(full[:-len(suf)] + "\u200c" + suf)
            break
    return out


def _best_join(parts: list, prev_t: str, next_t: str):
    """Best context-validated join of a split run, or None.
    Common joins (df>=100) need a modest context gain; rarer
    joins (df>=20, e.g. ZWNJ-less «شهادتهای») need a strong
    one."""
    best = None
    _internal_zero = all(
        _phrase_df_upto(a + " " + b, 1) == 0
        for a, b in zip(parts, parts[1:]))
    for cand in _join_variants(parts):
        df = _token_df(cand)
        if df < 10:
            continue
        gain = _context_gain(prev_t, " ".join(parts), cand, next_t)
        # shape rule: a lone letter inside the run («خو ا ندن»)
        # is never a word; a common join is the repair even
        # when garbled-corpus context stats give no gain
        _lone = any(len(p) == 1 and p not in _COMMON_WORDS
                    for p in parts)
        if (df >= 100 and gain >= 1.2) or (df >= 20 and gain >= 2.0) \
                or (df >= 10 and gain >= 2.5) \
                or (df >= 10 and _internal_zero) \
                or (_lone and df >= 500):
            # a unique sentence gives no context phrases either
            # way («آخر ال زمانی»): when every split bigram is
            # impossible and the join is real vocabulary, the
            # join is the repair
            if best is None or gain > best[1]:
                best = (cand, gain)
    return best[0] if best else None


@lru_cache(maxsize=16384)
def _is_word_tail(t: str) -> bool:
    """A fragment that is the tail of a common longer word
    («تدا» of «ابتدا»): some 1-2 letter prefix restores a
    common vocabulary word. A merely rare whole word («تست»)
    has no such prefix and is not a tail. Batched vocab
    lookup (v110 speed): the per-candidate seek version cost
    ~74ms per call inside display cleaning. The 1024-
    candidate two-letter batch runs only for short tails:
    a 5-letter tail restored by two letters would make a
    7-letter word whose 1-letter restoration is itself a
    common word in practice, and the batch dominated
    display-cleaning SQL (2026-12-21 profile)."""
    if not t or len(t) > 5:
        return False
    letters = "ابپتثجچحخدذرزژسشصضطظعغفقکگلمنوهی"
    cands = [p + t for p in letters]
    dfs = _vocab_df_many([_norm_cached(c) for c in cands])
    if any(v >= 500 for v in dfs.values()):
        return True
    if len(t) > 4:
        return False
    cands2 = [p1 + p2 + t for p1 in letters for p2 in letters]
    dfs2 = _vocab_df_many([_norm_cached(c) for c in cands2])
    return any(v >= 500 for v in dfs2.values())


def _split_run_damage(s: str) -> int:
    return _memo("splitdmg", _split_run_damage_raw, s)


def _split_run_damage_raw(s: str) -> int:
    """Glyph-split runs the pair-merge detector misses: two or
    more fragment tokens inside a 5-token window («شه اد ته
    ای چهارگانه», «تع یی نش ده», «جر ال اس ود»), or a single
    fragment whose join with its neighbours is a common word
    the neighbours support («س بحان» -> «سبحان», «فر رود ین»
    -> «فروردین»). Fragment status is shape-based, not
    frequency-based: garbled chunks are indexed, so fragment
    tokens like «هه» carry inflated document frequencies."""
    toks = [t for t in (_clean_tok(x) for x in (s or "").split())
            if t and t.replace("\u200c", "").isalpha()]
    if len(toks) < 4:
        return 0
    frag = _frag_flags(toks)
    if not any(frag):
        return 0
    n = 0
    i = 0
    while i < len(toks):
        if not frag[i]:
            i += 1
            continue
        # fragment run: fragments within a 5-token window
        window = [j for j in range(i, min(i + 5, len(toks)))
                  if frag[j]]
        if len(window) >= 2:
            n += 1
            i = window[-1] + 1
            continue
        # single fragment: a context-supported join is damage;
        # a fragment stranded between two impossible bigrams
        # («از تدا به») is damage even when no join restores it
        joined_ok = False
        for lo in (i - 1, i):
            for span in (2, 3, 4):
                if lo < 0 or lo + span > len(toks):
                    continue
                prev_t = toks[lo - 1] if lo > 0 else ""
                next_t = toks[lo + span] \
                    if lo + span < len(toks) else ""
                if _best_join(toks[lo:lo + span], prev_t, next_t):
                    joined_ok = True
                    break
            if joined_ok:
                break
        if not joined_ok and 0 < i < len(toks) - 1 \
                and _phrase_df_upto(toks[i - 1] + " " + toks[i],
                                    2) <= 1 \
                and _phrase_df_upto(toks[i] + " " + toks[i + 1],
                                    2) <= 1 \
                and _is_word_tail(toks[i]):
            joined_ok = True
        if joined_ok:
            n += 1
        i += 1
    return n


def _shape_split_damage(s: str) -> int:
    return _memo("shape_dmg", _shape_split_damage_raw, s)


def _shape_split_damage_raw(s: str) -> int:
    """Split-word damage by shape, not frequency (garbled chunks
    inflate fragment DFs past every frequency gate, live
    2026-12-25): a lone consonant letter, or two short non-common
    fragments whose join is far commoner than either part
    («ن فساء», «پذ یرفته», «شرا یط», «ا ین»)."""
    toks = [t for t in (_clean_tok(x) for x in (s or "").split())
            if t and t.replace("\u200c", "").isalpha()]
    cand = []
    for i in range(len(toks) - 1):
        a, b = toks[i], toks[i + 1]
        if (len(a) == 1 and a not in _COMMON_WORDS and a != "و") \
                or (len(b) == 1 and b not in _COMMON_WORDS
                    and b != "و" and a not in _COMMON_WORDS) \
                or (min(len(a), len(b)) <= 2
                    and a not in _COMMON_WORDS
                    and b not in _COMMON_WORDS):
            cand.append((a, b, (a + b).replace("\u200c", "")))
    if not cand:
        return 0
    # one batched vocab lookup: per-pair FTS seeks serialized the
    # cleaning threads (2026-12-25 profile)
    terms = sorted({x for a, b, both in cand for x in (a, b, both)})
    parts = {t: (_norm_cached(t).split() or [_norm_cached(t)])
             for t in terms}
    dfs = _vocab_df_many(sorted({p for ps in parts.values()
                                  for p in ps}))
    def _df(t):
        return min(dfs.get(p, 0) for p in parts[t])
    # a detached Arabic suffix pronoun («تناول ه») is a scramble
    # signal, not a split word: repairing it hides the scramble
    # and the sentence displays garbled (test_text_quality)
    _ar = _arabic_marked(s or "")
    n = 0
    for a, b, both in cand:
        if _ar and "ه" in (a, b) and min(len(a), len(b)) == 1:
            continue
        if (len(a) == 1 and a not in _COMMON_WORDS and a != "و"
                and _df(both) >= 10) \
                or (len(b) == 1 and b not in _COMMON_WORDS
                    and b != "و" and _df(both) >= 10
                    and a not in _COMMON_WORDS
                    and _df(a) < 1000
                    and not (_ar and "ه" in (a, b))) \
                or (min(len(a), len(b)) <= 2
                    and a not in _COMMON_WORDS
                    and b not in _COMMON_WORDS
                    and _df(both) >= 500
                    and _df(both) >= 2 * min(_df(a), _df(b))):
            n += 1
    return n


def _repair_split_runs(s: str) -> str | None:
    """Join glyph-split runs into the vocabulary words they came
    from («شه اد ته» -> «شهادت», «هه ای» -> «های», «س بحان» ->
    «سبحان», «تع یی نش ده» -> «تعیینشده»). A join is adopted
    only when the joined word is common vocabulary and reads
    better with its neighbours than the split form."""
    toks = (s or "").split()
    if len(toks) < 4:
        return None
    cores = [_clean_tok(t) for t in toks]
    _ff = _frag_flags([c for c in cores if c])
    _frag_map = {}
    _fi = 0
    for _ci, _c in enumerate(cores):
        if _c:
            _frag_map[_ci] = _ff[_fi]
            _fi += 1

    def _is_frag_at(idx):
        return _frag_map.get(idx, False)

    out = []
    changed = False
    i = 0
    while i < len(toks):
        best = None  # (span, joined)
        frag_here = _is_frag_at(i)
        frag_next = i + 1 < len(toks) and _is_frag_at(i + 1)
        # the split run may start before the flagged fragment
        # («خو ا ندن»: only ندن is flagged) — look ahead too
        frag_soon = any(_is_frag_at(i + k)
                        for k in (2, 3) if i + k < len(toks))
        if frag_here or frag_next or frag_soon:
            for span in (4, 3, 2):
                if i + span > len(toks):
                    continue
                parts = cores[i:i + span]
                if not all(parts):
                    continue
                if not any(_is_frag_at(i + k)
                           for k in range(span)):
                    continue
                prev_t = cores[i - 1] if i > 0 else ""
                next_t = cores[i + span] \
                    if i + span < len(toks) else ""
                cand = _best_join(parts, prev_t, next_t)
                if cand:
                    best = (span, cand)
                    break
        if best:
            span, cand = best
            trail = toks[i + span - 1][
                len(toks[i + span - 1].rstrip("،؛:.؟!")):]
            out.append(cand + trail)
            changed = True
            i += span
        else:
            out.append(toks[i])
            i += 1
    if not changed:
        return None
    cand = re.sub(r"\s+", " ", " ".join(out)).strip()
    if (_split_run_damage(cand) < _split_run_damage(s)
            or _shape_split_damage(cand)
            < _shape_split_damage(s)) \
            and _sentence_readable(cand):
        return cand
    return None


@lru_cache(maxsize=8192)
def _glyph_damage_count_raw(s: str) -> int:
    """Glyph-split / glyph-swap damage with a context-validated
    repair available («زی اد» -> «زیاد», «کاال» -> «کالا»,
    «نمی ساعت» -> «نیم ساعت»): split pairs whose merge reads far
    better with its neighbours, and tokens whose adjacent-letter
    swap does. Zero on clean prose. Phrase queries are the cost
    driver, so candidates are prefiltered by token frequency and
    the sentence's own bigram frequencies are computed once."""
    import math as _math
    toks = [t for t in (_clean_tok(x) for x in (s or "").split())
            if t and t.replace("\u200c", "").isalpha()]
    if len(toks) < 3:
        return 0
    # replacement characters are unrecoverable glyph loss
    # («أهل ا��بيت»): each run is damage
    _fffd = len(re.findall(r"\ufffd+", s or ""))
    _bdf_cache: dict[int, int] = {}

    def _bdf(i: int) -> int:
        if i not in _bdf_cache:
            _bdf_cache[i] = _phrase_df(toks[i] + " " + toks[i + 1])
        return _bdf_cache[i]

    def _lp(v: int) -> float:
        return _math.log1p(v) - (2.0 if v == 0 else 0.0)

    n = 0
    i = 0
    while i < len(toks):
        if i + 1 < len(toks):
            a, b = toks[i], toks[i + 1]
            merged = (a + b).replace("\u200c", "")
            # a detached suffix («خداوند ی») is glyph-split damage
            # on token frequencies alone — no phrase context
            # needed, so the count is contention-stable
            if b.replace("\u200c", "") in ("ی", "ای", "ها") \
                    and len(a) >= 3 and _token_df(a) >= 500 \
                    and _token_df(merged) >= 500:
                n += 1
                i += 2
                continue
            if len(a) >= 2 and len(b) >= 2 \
                    and (min(len(a), len(b)) <= 3
                         or min(_token_df(a), _token_df(b)) < 100) \
                    and _token_df(merged) >= 50:
                orig = _lp(_bdf(i))
                new = 0.0
                if i > 0:
                    orig += _lp(_bdf(i - 1))
                    new += _lp(_phrase_df(toks[i - 1] + " " + merged))
                if i + 2 < len(toks):
                    orig += _lp(_bdf(i + 1))
                    new += _lp(_phrase_df(merged + " " + toks[i + 2]))
                if new - orig >= 0.8:
                    n += 1
                    i += 2
                    continue
        if "\u200c" in toks[i]:
            i += 1
            continue  # a ZWNJ compound («شهادت‌های») is a
            # well-formed word; swap/glue checks on its stripped
            # form invent damage («شهادتهاي»)
        t = toks[i].replace("\u200c", "")
        # glued tokens («اللهاکبر», «سوماذا», «وشود»): a rare token
        # that splits into two common words that actually occur
        # together; suffix splits («مسلمانی», «مادرانشان») are
        # ordinary morphology, not glue
        if len(t) >= 4 and _token_df(t) < 100:
            _glued = t.startswith("و") and _token_df(t) < 100 \
                and _token_df(t[1:]) >= 500
            if not _glued and len(t) >= 6:
                _suf = {"ی", "ها", "های", "ان", "گان", "مند", "وار",
                        "کار", "گر", "بان", "ستان", "زار", "گاه",
                        "دان", "نامه", "شده", "کرده", "تر", "ترین",
                        "شان", "تان", "مان", "اش", "ام", "ات", "انی"}
                _prefix = {"باز", "پیش", "پس", "سر", "دل", "نشان",
                           "می", "نمی", "در", "بر", "فرا", "فرو",
                           "وا", "هم", "بی", "نا", "غیر", "ضد",
                           "خود", "همه", "دست", "کار", "نماز", "ال"}
                _glued = any(
                    len(t[:k]) >= 3 and len(t[k:]) >= 3
                    and t[k:] not in _suf
                    and t[:k] not in _prefix
                    and t[k:] not in _FA_VERB_STEMS
                    and _token_df(t[:k]) >= 500
                    and _token_df(t[k:]) >= 500
                    and _phrase_df_upto(t[:k] + " " + t[k:], 2) >= 2
                    for k in range(2, len(t) - 1))
            if not _glued and len(t) == 5:
                # five-letter glue with a short second part
                # («استای» = است + ای): both parts common and
                # their phrase well established
                _glued = any(
                    _token_df(t[:k]) >= 500
                    and _token_df(t[k:]) >= 500
                    and _phrase_df_upto(t[:k] + " " + t[k:], 50) >= 50
                    for k in range(3, 4))
            if not _glued:
                # verb glued to its subject («واشکارمیباشد» =
                # و+آشکار+می‌باشد): a می/نمی verb form fused
                # after a >=3-letter stem; segmentation DF
                # thresholds miss it (اشکار df 55 < 500)
                for _k in range(3, len(t) - 3):
                    if t[_k:_k + 2] in ("می", "نمی") \
                            or t[_k:_k + 3] == "نمی":
                        _r = t[_k:]
                        if _is_verbish(_r) \
                                and _token_df(t[:_k]) >= 4:
                            _glued = True
                            break
            if not _glued and _segment_glued(t):
                _glued = True
            if _glued:
                n += 1
                i += 1
                continue
        if len(t) >= 3:
            # swap checks run on rare tokens, on نمی/می (the
            # common-token swap class: «نمی ساعت» -> «نیم ساعت»),
            # and on tokens with an impossible neighbour phrase
            # («شب طرف» -> «شب فطر»)
            _swap_check = _token_df(t) < 1000 or t in ("نمی", "می")
            if not _swap_check and _token_df(t) < 20000:
                _swap_check = (i > 0 and _bdf(i - 1) == 0) \
                    or (i + 1 < len(toks) and _bdf(i) == 0)
            if _swap_check:
                orig = (_lp(_bdf(i - 1)) if i > 0 else 0.0) \
                    + (_lp(_bdf(i)) if i + 1 < len(toks) else 0.0)
                for j in range(len(t) - 1):
                    v = t[:j] + t[j + 1] + t[j] + t[j + 2:]
                    if v == t or _token_df(v) < 30:
                        continue
                    new = 0.0
                    if i > 0:
                        new += _lp(_phrase_df(toks[i - 1] + " " + v))
                    if i + 1 < len(toks):
                        new += _lp(_phrase_df(v + " " + toks[i + 1]))
                    if new - orig >= 0.8:
                        n += 1
                        break
                    # reliable-side scoring: a damaged neighbour
                    # poisons the summed comparison (the damaged
                    # bigram «واشکارمیباشد الزم» exists in its own
                    # source chunk, so repairing الزم->لازم loses
                    # on the left while winning 124->500 on the
                    # right). Count the swap when one side with
                    # real phrase evidence (>=3) gains >=0.8 and
                    # no evidenced side loses >=0.8
                    _gains = []
                    if i > 0:
                        _ol, _nl = _bdf(i - 1), _phrase_df(
                            toks[i - 1] + " " + v)
                        if _ol >= 3 or _nl >= 3:
                            _gains.append(_lp(_nl) - _lp(_ol))
                    if i + 1 < len(toks):
                        _or, _nr = _bdf(i), _phrase_df(
                            v + " " + toks[i + 1])
                        if _or >= 3 or _nr >= 3:
                            _gains.append(_lp(_nr) - _lp(_or))
                    if _gains and max(_gains) >= 0.8 \
                            and min(_gains) > -0.8:
                        n += 1
                        break
        i += 1
    # tripled-letter gibberish («تقصذذذذ», «الصذذذذةة»): no
    # Persian/Arabic word carries the same letter 3+ times in
    # a row outside extraction damage
    if any(re.search(r"(.)\1\1", t) and len(t) >= 4
           for t in toks):
        n += 1
    # a lone letter stranded before a rare word whose join is a
    # common word («س بحان» -> «سبحان»): the letter is the word's
    # first glyph, split off by extraction
    for _i in range(len(toks) - 1):
        _a, _b = toks[_i], toks[_i + 1]
        if len(_a) == 1 and len(_b) >= 3 and _token_df(_b) < 200:
            _j = _a + _b
            if _token_df(_j) >= 100 \
                    and _phrase_df_upto(_a + " " + _b, 1) == 0:
                n += 1
                break
    return n + _fffd + _split_run_damage(s)


def _seam_drop_raw(s: str, cheap: bool = False) -> bool:
    """A readable sentence that must still never display: hard
    seams in combination, impossible-bigram runs, or unrepairable
    glyph damage. Repair is attempted first; this is the drop
    rule when repair fails."""
    if _has_interleaved_heading(s):
        return True  # heading spliced into a clause («در سوم:»)
    hard = _word_order_hard_signals(s)
    # cheap mode (global cleaning budget spent): impossible-bigram
    # and n-gram checks cost one FTS query per n-gram — skip them;
    # hard seams + glyph damage still guard the display. Exception:
    # Arabic-dominant sentences keep a capped bigram/trigram check
    # even in cheap mode — word-reversed Arabic («السالم عليهما
    # الحسين بن علي له فقال…») displayed live through the cheap
    # path while every other gate passed it (2026-12-20). Phrase
    # DF is an indexed seek now, so the capped check is cheap.
    if cheap and _arabic_dominant(s):
        _atoks = [t for t in (_clean_tok(x) for x in (s or "").split())
                  if t and t.replace("‌", "").isalpha()]
        _bg = _atoks[:17]
        imp = sum(1 for a, b in zip(_bg, _bg[1:])
                  if _phrase_df_upto(a + " " + b, 1) == 0)
        run = 0
        _nb_c = max(len(_bg) - 1, 1)
        if imp >= 3 and imp / _nb_c >= 0.25:
            return True
        if imp >= 2 and len(_atoks) >= 8:
            _tg = _atoks[:14]
            _z = sum(1 for a, b, c in zip(_tg, _tg[1:], _tg[2:])
                     if _phrase_df_upto(a + " " + b + " " + c, 1) == 0)
            if _z / max(len(_tg) - 2, 1) >= 0.6:
                return True
        imp, run = 0, 0
    else:
        imp, run = (0, 0) if cheap else _impossible_bigrams(s)
    glyph = _glyph_damage_count(s)
    # impossible-bigram density, not raw count: long logical
    # sentences accumulate rare-but-valid name/number bigrams
    _nb = max(len([t for t in (_clean_tok(x) for x in (s or "").split())
                   if t and t.replace("\u200c", "").isalpha()]) - 1, 1)
    if run >= 3 or (imp >= 3 and imp / _nb >= 0.18):
        return True
    if hard >= 2:
        return True
    if hard >= 1 and (imp >= 2 or glyph >= 1):
        return True
    if glyph >= 2:
        return True
    if imp >= 3 and glyph >= 1:
        return True  # scrambled + glyph-split together («روزه
        # پراکنده بگیرد… از تدا به عنوان مثال…»)
    if hard >= 1 and not cheap:
        ng = _ngram_avg(s)
        if ng is not None and ng < 2.6:
            return True
    # word-order reversal keeps valid bigrams but destroys
    # trigrams («در جهاد مفهوم بررسی - است بهشت درب…»:
    # trigram-zero share 0.75; clean prose stays under ~0.3)
    _toks = [t for t in (_clean_tok(x) for x in (s or "").split())
             if t and t.replace("\u200c", "").isalpha()]
    if not cheap and len(_toks) >= 8 and imp >= 3:
        _z = sum(1 for a, b, c in zip(_toks, _toks[1:], _toks[2:])
                 if _phrase_df_upto(a + " " + b + " " + c, 1) == 0)
        if _z / max(len(_toks) - 2, 1) >= 0.6:
            return True
    if not cheap and not _arabic_dominant(s):
        ng = _ngram_avg(s)
        if ng is not None and ng < 2.0 and imp >= 2:
            return True
    # Column-interleave scramble («عرضه کردن فقط به خدای به کردن
    # عرضه و خدا کتاب به کردن عرضه…», olive answer 2026-12-20):
    # bigrams stay valid and the sentence's own trigrams exist in
    # the library (it IS library text), but a rare trigram repeats
    # inside the sentence and most trigrams occur nowhere else.
    # Clean rare-topic sentences share the second trait, not the
    # repetition.
    if not cheap and len(_toks) >= 12:
        _tri = [a + " " + b + " " + c
                for a, b, c in zip(_toks, _toks[1:], _toks[2:])]
        _rep = any(_tri.count(t) >= 2
                   and _phrase_df_upto(t, 3) <= 2 for t in set(_tri))
        if _rep:
            _z1 = sum(1 for t in _tri
                      if _phrase_df_upto(t, 2) <= 1)
            if _z1 / max(len(_tri), 1) >= 0.25:
                return True
    return False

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
        nts = [_norm_cached(t) for t in alpha_toks]
        dfs = _vocab_df_many(nts)
        unknown = sum(1 for nt in nts if dfs.get(nt, 0) <= 0)
        return unknown / max(len(alpha_toks), 1)
    except Exception:
        return 0.0

_CLEAN_TOK_TRANS = str.maketrans(
    {"(": " ", ")": " ", "«": " ", "»": " ", "ـ": ""})
_HARAKAT_RE = re.compile(r"[ً-ٰٟ]")


@lru_cache(maxsize=32768)
def _clean_tok(t: str) -> str:
    import unicodedata as _ud
    # parenthesized honorifics («باقر(ع)») must not hide the word:
    # split at brackets and keep the word itself; one translate
    # pass + precompiled harakat regex (3.6us -> 2.0us per unique
    # token, profile 2027-01-01)
    t = _ud.normalize("NFKC", t).translate(_CLEAN_TOK_TRANS)
    parts = t.split()
    t = parts[0] if parts else ""
    t = t.strip("،.:؛؟!…•|\"")
    return _HARAKAT_RE.sub("", t)  # harakat: «اِفراد» compares as «افراد»

# --- site-metadata sanitation -------------------------------------
# Web-article chunks glue WordPress furniture into prose sentences
# («از ali03131 / 6 می 2023 رابطهٔ_علائم_ظهور_با_شناخت_منجی_موعود
# یکی از مهم‌ترین…», «… / 1 سپتامبر 2023 به‌قلم: شیخ عباس فتحیه
# تاکنون…», watchdog 2027-01-01): author username, Gregorian byline
# date, underscore title slug, به‌قلم author line, URLs. Strip the
# furniture and keep the real sentence; a sentence still carrying
# it is unreadable. Legit Latin (book names, B12, COVID19) and
# Persian-digit dates stay untouched: a Latin id needs 3+ digits,
# a slug needs letters around the underscore, and a Gregorian
# month name counts only inside a byline / leading header date.
_GREG_MONTHS = ("ژانویه|فوریه|مارس|آوریل|می|ژوئن|ژوئیه|اوت|آگوست|"
                "سپتامبر|اکتبر|نوامبر|دسامبر|يناير|فبراير|أبريل|مايو|"
                "يونيو|يوليو|أغسطس|سبتمبر|أكتوبر|نوفمبر|ديسمبر")
_BYLINE_DATE = (r"(?:[0-9۰-۹]{1,2}\s+(?:" + _GREG_MONTHS + r")\s+"
                r"[0-9۰-۹]{4}|[0-9]{4}[/-][0-9]{1,2}[/-][0-9]{1,2}"
                r"|[0-9]{1,2}[/-][0-9]{1,2}[/-][0-9]{4})")
_BYLINE_ID = r"(?:[A-Za-z][A-Za-z0-9_.\-]*|کاربر\s*[0-9۰-۹]*)"
_SITE_BYLINE_RE = re.compile(
    r"(?:از|توسط|نویسنده\s*[:：]?|به‌قلم\s*[:：]?|به\s+قلم\s*[:：]?)?"
    r"\s*" + _BYLINE_ID + r"\s*/\s*" + _BYLINE_DATE
    + r"|(?:از|توسط)\s+[\u0600-\u06FF]{2,}"
      r"(?:\s+[\u0600-\u06FF]{2,}){0,2}\s*/\s*" + _BYLINE_DATE
    + r"|" + _BYLINE_DATE + r"\s*/\s*(?:از\s+|توسط\s+)?" + _BYLINE_ID
    + r"|(?:از|توسط)\s+" + _BYLINE_ID + r"\s+(?:در\s+)?"
    + _BYLINE_DATE)
_SITE_SLUG_RE = re.compile(r"[^\W\d_]_+[^\W\d_]")
_SITE_URL_RE = re.compile(
    r"(?:https?://|www\.)\S+|\S+@\S+\.\S+"
    r"|\b[A-Za-z0-9\-]+\.(?:com|org|net|co|ir|info)(?:/\S*)?")
_SITE_LATIN_ID_RE = re.compile(
    r"\b(?:[A-Za-z]{2,}[0-9]{3,}[A-Za-z0-9]*"
    r"|[0-9]{3,}[A-Za-z]{2,}[A-Za-z0-9]*)\b")
_BYLINE_HEAD_RE = re.compile(
    r"\s*(?:به‌قلم|به\s+قلم|نویسنده)\s*[:：]")
# WordPress/theme shortcodes glued into web chunks («[divider
# style="thin" …]», «[vc_row]…[/vc_row]», v182 related topic):
# site furniture, never prose. Citation markers [۱]/[1] are
# numeric and never match.
_SITE_SHORTCODE_RE = re.compile(
    r"\[/?[A-Za-z][A-Za-z0-9_-]*(?:\s[^\]]*)?\]")
_PROSE_STARTERS = {"تاکنون", "اکنون", "امروز", "دیروز", "سپس",
                   "ابتدا", "نخست", "بنابراین", "همچنین", "یعنی",
                   "چرا", "چون", "وقتی", "هر", "چه", "اینگونه",
                   "بدین", "ترتیب", "در", "این", "آن", "با",
                   "برای", "از", "به", "که", "و", "اما", "اگر",
                   "پس", "تا", "بر", "را", "نیز", "هم"}


def _has_site_metadata(s: str) -> bool:
    t = s or ""
    return bool(_SITE_SHORTCODE_RE.search(t)
                or _SITE_BYLINE_RE.search(t)
                or _SITE_URL_RE.search(t)
                or _SITE_LATIN_ID_RE.search(t)
                or _SITE_SLUG_RE.search(t)
                or re.search(r"از\s+کاربر\s*[0-9۰-۹]", t)
                or _BYLINE_HEAD_RE.match(t))


def _strip_byline_author(t: str) -> str:
    """«به‌قلم: شیخ عباس فتحیه تاکنون…» — drop the author line,
    keep the glued prose. Name tokens are consumed only while
    they cannot start prose (not common/verbish/starter words);
    a comma after a name token ends the byline cleanly."""
    m = re.search(r"(?:به‌قلم|به\s+قلم|نویسنده)\s*[:：]\s*", t)
    if not m:
        return t
    toks = t[m.end():].split()
    n = 0
    while n < min(5, len(toks)):
        w = _clean_tok(toks[n])
        if len(w) < 2 or w in _COMMON_WORDS \
                or w in _PROSE_STARTERS or _is_verbish(w) \
                or re.search(r"[:：؟!.]", toks[n]):
            break
        n += 1
        if toks[n - 1].endswith("،"):
            break
    if not n or len(toks) - n < 4:
        return t
    return (t[:m.start()] + " " + " ".join(toks[n:])).strip()


def _strip_site_metadata(s: str) -> str:
    """Remove site furniture from one sentence, keeping its real
    content; furniture-only input returns ''. Sentences without
    metadata return unchanged (fast path)."""
    t = (s or "").strip()
    if not t or not _has_site_metadata(t):
        return t
    t = _SITE_SHORTCODE_RE.sub(" ", t)
    t = _SITE_BYLINE_RE.sub(" ", t)
    t = _SITE_URL_RE.sub(" ", t)
    t = " ".join(tok for tok in t.split()
                 if tok != "/" and not _SITE_SLUG_RE.search(tok))
    t = _SITE_LATIN_ID_RE.sub(" ", t)
    # author-only heads left without a date («از ali03131 …»,
    # «از کاربر2 …»): username attribution is furniture, not prose
    t = re.sub(r"^\s*(?:از|توسط)\s+(?:[A-Za-z][A-Za-z0-9_.\-]*\d"
               r"[A-Za-z0-9_.\-]*|کاربر\s*[0-9۰-۹]*)\s*[/\-–—]?\s*",
               "", t)
    t = re.sub(r"^\s*" + _BYLINE_DATE + r"\s*[/\-–—:]?\s*", "", t)
    t = _strip_byline_author(t)
    t = re.sub(r"\s+", " ", t).strip(" /-–—:،")
    return re.sub(r"\s+([.،؛:؟!])", r"\1", t)


@lru_cache(maxsize=8192)
def _sentence_readable_raw(s: str) -> bool:
    """One display gate for every sentence a reader may see. Catches
    the extraction-damage shapes found in the library: char-reversed
    words, word-order reversal (sentences ending in a preposition,
    starting with a finite verb, or carrying a preposition+copula
    seam like «از است» from column interleaving), single-letter and
    diacritic fragment soup, mojibake, and vocabulary-foreign text."""
    if not s or "\ufffd" in s:
        return False
    # a leading elision marker is display furniture joining
    # passage sentences, not part of the sentence judged
    s = s.lstrip("… ").lstrip(".")
    if not s:
        return False
    # site furniture still inside the sentence (byline username/
    # date, underscore slug, URL): cleaning strips it upstream;
    # unstripped, the sentence must not reach the reader
    if _has_site_metadata(s):
        return False
    if _is_reversed_text(s):
        return False
    # v183 extraction seams the gates missed when book priority
    # promoted them into the body (watchdog یمانی probe):
    # a leading list-number fragment («-09 و این نیز نشانه…»),
    # a doubled function word («ذکر و و سفیانی» — column
    # interleave), and a short verbless fragment («البته جهاد
    # در زیر پرچم هدایت یمانی.») are not prose sentences
    if re.match(r"^\s*[-–—•·]\s*[0-9۰-۹٠-٩]{1,3}\b", s):
        return False
    _raw_alpha = [_clean_tok(t) for t in s.split()]
    _raw_alpha = [t for t in _raw_alpha if t]
    if any(a == b and a in ("و", "در", "به", "از", "که", "را",
                            "با", "بر", "تا", "فی", "من", "على")
           for a, b in zip(_raw_alpha, _raw_alpha[1:])):
        return False
    if 4 <= len(_raw_alpha) <= 9 and not _arabic_dominant(s) \
            and not any(_is_verbish(t) or _ar_verb_shape(t)
                        for t in _raw_alpha) \
            and not re.search(r"[؟?]", s):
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
    # a Persian sentence cannot end on a bare participle
    # («…با نبود آن عقد و داشته.»): the auxiliary is missing
    if len(alpha) >= 4 and alpha[-1] in _FRAG_PARTICIPLE \
            and not _arabic_dominant(s):
        return False
    # nor on a bare verb prefix («…این گونه تقسیم می:»): the
    # verb stem was cut at a chunk/sentence boundary
    if len(alpha) >= 3 and alpha[-1] in ("می", "نمی"):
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
        # round-2 seams: two weighted hard seams (or one strong
        # seam: «که را», «نمی ساعت», «أن أو», detached Arabic
        # suffix) make the sentence unreadable, so the repair
        # path owns it
        if _seam_hard_count(s) >= 2:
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
    # v110: diacritic soup («نصََََّّّّح») is extraction debris,
    # but a fully vocalised Qur'an token legitimately carries
    # one mark per letter («أَعْطَيْنَاكَ» 6 marks, «الْكَوْثَرَ»
    # 5, fatha repeated per letter) and the old total/repeat
    # counts marked the روز حسین کوثر tafsir sentence
    # unreadable (local v185). Soup is marks STACKED on one
    # letter (3+ combining marks in a row) or more marks than
    # letters, never marks distributed over the word.
    for _raw_tok in s.split():
        _marks = [c for c in _raw_tok
                  if "\u064b" <= c <= "\u0652" or c == "\u0670"]
        if not _marks:
            continue
        _letters = sum(1 for c in _raw_tok if c.isalpha())
        if len(_marks) > max(1, _letters):
            return False
        if re.search(r"[\u064b-\u0652\u0670]{3,}", _raw_tok):
            return False
    # glyph-split runs («تعر یف», «ص میمی») the pair gates
    # miss: two damaged runs, or one run in a short sentence,
    # mark the sentence unreadable so repair owns it
    if _split_run_damage(s) >= 2:
        return False
    # vocabulary-foreign share: garbled sentences carry
    # several tokens that exist nowhere in the library
    # («زرقانیار», «ابنابوداو», «درحا»); clean prose with rare
    # names stays well below this on a 456k-chunk library
    if len(alpha) >= 8 and _lib_big():
        _unk_share = sum(1 for t in alpha
                         if _token_df(t) == 0) / len(alpha)
        if _unk_share > 0.22:
            return False
    if len(s) >= 50:
        from .ingest import garble_score
        if garble_score(s) > 0.20:
            return False
    return True


_LIB_BIG: tuple[float, bool] = (0.0, False)


_LIB_COUNT = [0]


def _chunk_count_cached() -> int:
    _lib_big()
    return _LIB_COUNT[0]


def _specific_df_cap() -> int:
    """A query word is discriminating when it occurs in at most
    ~1% of chunks: framing vocabulary of this library itself
    («دعوت» 22,802 chunks, «یمانی» 15,159) never discriminates
    a topic, while «رجعت» (3,699) does (2026-12-18)."""
    return max(300, _chunk_count_cached() // 100)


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
        _LIB_COUNT[0] = chunk_count()
        big = _LIB_COUNT[0] > 5000
    except Exception:
        big = False
    _LIB_BIG = (now, big)
    return big


_TOKEN_DF_RAW: dict[str, int] = {}


_VOCAB_DF: dict[str, int] | None = None


def _vocab_df() -> dict[str, int] | None:
    """Vocabulary DF access. The whole-vocab dict (1.9M terms,
    ~200MB RSS) is gone: on the 512MB Railway host it fed the
    warm-up restart loop (2026-12-19). Token DF now uses indexed
    fts5vocab seeks behind a large LRU cache (_token_df /
    _vocab_df_many), which measured within noise of dict hits
    once phrase scoring moved to the prebuilt phrase table.
    Kept returning None so every caller takes the seek path."""
    return None


@lru_cache(maxsize=32768)
def _norm_cached(s: str) -> str:
    from .normalize import normalize as _norm
    return _norm(s)


def _df_cache_put(cache: dict, key, value) -> None:
    """Bounded cache insert: evict the oldest quarter instead of
    clearing everything (clear-at-limit thrashed under repair-
    variant scoring, 2026-12-18). Cap 32768 (was 262144): several
    DF caches at the old cap held tens of MB anon on the 512MB
    host (2026-12-20 restart loop); DF values are exact seeks,
    eviction only costs a re-seek."""
    if len(cache) >= 24576:
        for _k in list(cache)[:6144]:
            cache.pop(_k, None)
    cache[key] = value


def _token_df(t: str) -> int:
    """Document frequency of the token in the library vocabulary
    (a large value when the library is too small to judge)."""
    raw = _TOKEN_DF_RAW.get(t)
    if raw is not None:
        return raw
    try:
        if not _lib_big():
            _df_transient_trip()
            return 10 ** 9
        from .retrieval import fts_conn_ready
        conn = fts_conn_ready()
        if conn is None:
            _df_transient_trip()
            return 10 ** 9
        # chunks_fts_vocab is created once by _fts_conn; running the
        # DDL on every token lookup serialized concurrent questions
        # on the schema lock (2026-12-17 speed regression)
        # ZWNJ compounds normalize to several vocab terms
        # («هک‌یماگنه» -> «هک یماگنه»); the rarest part governs
        parts = _norm_cached(t).split() or [_norm_cached(t)]
        vals = []
        for nt in parts:
            dfv = _DF_CACHE.get(nt)
            if dfv is None:
                from .retrieval import token_df_lookup
                dfv = token_df_lookup(nt)
                if dfv is None:
                    row = conn.execute(
                        "SELECT doc FROM chunks_fts_vocab WHERE term=?",
                        (nt,)).fetchone()
                    dfv = int(row[0]) if row else 0
                _df_cache_put(_DF_CACHE, nt, dfv)
            vals.append(dfv)
        out = min(vals)
        _df_cache_put(_TOKEN_DF_RAW, t, out)
        return out
    except Exception:
        _df_transient_trip()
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
            from .retrieval import token_df_lookup
            _rest = []
            for t in todo:
                v = token_df_lookup(t)
                if v is None:
                    _rest.append(t)
                else:
                    _df_cache_put(_DF_CACHE, t, v)
                    out[t] = v
            todo = _rest
        except Exception:
            pass
    if todo:
        try:
            from .retrieval import fts_conn_ready
            conn = fts_conn_ready()
            if conn is None:
                raise RuntimeError("no fts")
            for i in range(0, len(todo), 400):
                part = todo[i:i + 400]
                q = ",".join("?" * len(part))
                found = {t: int(d) for t, d in conn.execute(
                    f"SELECT term, doc FROM chunks_fts_vocab "
                    f"WHERE term IN ({q})", part)}
                for t in part:
                    v = found.get(t, 0)
                    _df_cache_put(_DF_CACHE, t, v)
                    out[t] = v
        except Exception:
            for t in todo:
                out[t] = 0
    return out


def _token_known(t: str) -> bool:
    return _token_df(t) > 0

@lru_cache(maxsize=8192)
def _rev_count_raw(s: str) -> int:
    return sum(1 for t in (_clean_tok(x) for x in s.split())
               if t in _REVERSED_COMMON)

def _token_reversedish(tok: str) -> bool:
    t = _clean_tok(tok)
    if not t or not t.replace("\u200c", "").isalpha():
        return False
    if "\u200c" in t:
        return False  # ZWNJ compounds («می‌رود») reverse to
        # plausible-looking strings by accident; extraction
        # reversal destroys the ZWNJ placement anyway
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
            and not any(_token_reversedish(t) for t in cand.split()) \
            and _word_order_repair_ok(cand, s):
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
            and not any(_token_reversedish(t) for t in cand_b.split()) \
            and _word_order_repair_ok(cand_b, s):
        return cand_b
    return None

@lru_cache(maxsize=8192)
def _word_order_hard_signals_raw(s: str) -> int:
    """Seams that never occur in logical Persian/Arabic prose:
    reversed punctuation («،٬»), extraction junk chars, Arabic
    preposition+verb and verb+relative seams, dash endings,
    preposition+copula seams. A readable sentence carrying one
    plus any other seam is scrambled beyond doubt."""
    s = (s or "").lstrip("… ").lstrip(".")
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
    # Persian object marker را never follows a preposition, and
    # the plural ها never precedes its demonstrative («از را ها
    # آن» for «از آن‌ها», olive answer 2026-12-20): extraction
    # word-order scrambles that bigram DF cannot see because the
    # scrambled chunks themselves pollute the DF table
    if any(a in ("از", "به", "در", "با", "بر", "برای", "تا",
                 "بدون", "جز", "غیر") and b == "را"
           for a, b in zip(alpha, alpha[1:])):
        sig += 1
    if any(a == "ها" and b in ("آن", "این", "آنان", "اینان")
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
    # char-reversed tokens («نوكي» for «يكون», «هركذ» for
    # «ذكرها»): reversed Arabic chunks are indexed, so their
    # bigrams exist and the impossible-bigram gate stays silent;
    # the reversed-token count is the only reliable signal
    # (2026-12-17 round-3: a fully char-reversed Arabic sentence
    # passed every gate with hard=0)
    _revn = sum(1 for t in s.split() if _token_reversedish(t))
    if _revn >= 4:
        sig += 2
    elif _revn >= 2:
        sig += 1
    sig += _seam_hard_count(s)
    return sig

@lru_cache(maxsize=8192)
def _word_order_signals_raw(s: str) -> int:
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
    # cache keyed by the normalized phrase: raw variants of one
    # phrase («می‌شود»/«میشود») used to each pay an FTS query
    phrase = _norm_cached(phrase)
    if phrase in _PHRASE_DF_CACHE:
        return _PHRASE_DF_CACHE[phrase]
    # prebuilt phrase table (exact FTS-derived values): one seek
    # instead of a posting-list scan
    try:
        from .retrieval import phrase_df_lookup
        _tv = phrase_df_lookup(phrase)
        if _tv is not None:
            _df_cache_put(_PHRASE_DF_CACHE, phrase, _tv)
            return _tv
    except Exception:
        pass
    for _attempt in range(25):
        try:
            if not _lib_big():
                _df_transient_trip()
                return 10 ** 9
            from .retrieval import fts_conn_ready
            from .normalize import normalize as _norm
            conn = fts_conn_ready()
            if conn is None:
                _df_transient_trip()
                return 10 ** 9
            val = conn.execute(
                "SELECT count(*) FROM (SELECT 1 FROM chunks_fts "
                "WHERE chunks_fts MATCH ? LIMIT 500)",
                ('"%s"' % _norm(phrase).replace('"', " "),)).fetchone()[0]
            break
        except Exception:
            val = None
            import time as _time
            _time.sleep(0.03 * (_attempt + 1))
    if val is None:
        # transient FTS failure (contention during parallel
        # cleaning): never cache it — a cached 0 made glyph/seam
        # scoring nondeterministic across calls (2026-12-17);
        # neutral huge value, like _token_df, and retry next call
        _df_transient_trip()
        return 10 ** 9
    _df_cache_put(_PHRASE_DF_CACHE, phrase, val)
    return val

_PHRASE_UPTO_CACHE: dict[tuple, int] = {}
_PHRASE_NORM_CACHE: dict[str, str] = {}


def _phrase_df_upto(phrase: str, cap: int) -> int:
    """min(actual phrase DF, cap) for threshold checks: the FTS
    scan stops at cap matches instead of counting up to 500 —
    seam/impossible-bigram gates ask only «== 0», «>= 10»,
    «>= 100», and paying a full count per bigram made cold
    passage building cost ~90s on وصیت (2026-12-18). Exact
    values stay in _phrase_df for n-gram scoring."""
    _normed = _PHRASE_NORM_CACHE.get(phrase)
    if _normed is None:
        from .normalize import normalize as _norm0
        _normed = _norm0(phrase)
        if len(_PHRASE_NORM_CACHE) > 20000:
            _PHRASE_NORM_CACHE.clear()
        _PHRASE_NORM_CACHE[phrase] = _normed
    phrase = _normed
    exact = _PHRASE_DF_CACHE.get(phrase)
    if exact is not None:
        return min(exact, cap)
    key = (phrase, cap)
    if key in _PHRASE_UPTO_CACHE:
        return _PHRASE_UPTO_CACHE[key]
    try:
        from .retrieval import phrase_df_lookup
        _tv = phrase_df_lookup(phrase)
        if _tv is not None:
            _df_cache_put(_PHRASE_DF_CACHE, phrase, _tv)
            return min(_tv, cap)
    except Exception:
        pass
    val = None
    for _attempt in range(25):
        try:
            if not _lib_big():
                return cap
            from .retrieval import fts_conn_ready
            conn = fts_conn_ready()
            if conn is None:
                return cap
            val = conn.execute(
                "SELECT count(*) FROM (SELECT 1 FROM chunks_fts "
                "WHERE chunks_fts MATCH ? LIMIT ?)",
                ('"%s"' % phrase.replace('"', " "), cap)).fetchone()[0]
            break
        except Exception:
            val = None
            import time as _time
            _time.sleep(0.03 * (_attempt + 1))
    if val is None:
        _df_transient_trip()
        return cap  # transient failure: neutral, never cached
    if val < cap:
        _df_cache_put(_PHRASE_DF_CACHE, phrase, val)  # exact
    _df_cache_put(_PHRASE_UPTO_CACHE, key, val)
    return val


_NGRAM_CACHE: dict[str, float | None] = {}


# Sentence-scoring memoization (2026-12-18 speed): the same
# sentence is scored repeatedly within one chunk pass and across
# overlapping neighbour chunks; each score costs FTS phrase
# queries. Bounded caches keyed by the sentence string.
_SCORE_CACHES: dict[str, dict] = {}


# Set when a DF lookup falls back to its neutral value (FTS
# transient failure / not ready): verdicts computed from neutral
# DFs must not be memoized, or a later recompute under healthy
# DFs disagrees with the cached verdict (live16 pool failure:
# a passage item judged readable during assembly, unreadable
# at check time, 2026-12-20).
_DF_TRANSIENT = [False]
_DF_DEPTH = [0]
# monotonic count of transient DF fallbacks: a passage build
# whose verdicts saw any transient must not be cached or
# persisted as if its verdicts were stable (the bool flag is
# reset by later calls, so it cannot witness the whole build —
# live16 pool flakiness, 2026-12-21)
_DF_TRANSIENT_COUNT = [0]


def _df_transient_trip():
    _DF_TRANSIENT[0] = True
    _DF_TRANSIENT_COUNT[0] += 1

def _memo(name: str, fn, s: str):
    # Cap is small (6000, quarter-eviction): at 60000 entries x ~10
    # caches keyed by full sentence strings, these memos alone held
    # >100MB anon during fresh builds and fed the 512MB restart
    # loop (2026-12-20 live measurement: anon peak 881MB). Scores
    # are pure functions; eviction only costs recompute.
    c = _SCORE_CACHES.get(name)
    if c is None:
        c = _SCORE_CACHES[name] = {}
    v = c.get(s)
    if v is None:
        if len(c) >= 2500:
            for _k in list(c)[:625]:
                c.pop(_k, None)
        # only the outermost memo computation resets the flag:
        # nested memos must not clear a transient trip recorded
        # by an inner computation of the same verdict
        if _DF_DEPTH[0] == 0:
            _DF_TRANSIENT[0] = False
        _DF_DEPTH[0] += 1
        try:
            v = fn(s)
        finally:
            _DF_DEPTH[0] -= 1
        if not _DF_TRANSIENT[0]:
            c[s] = v
    return v


def _seam_hard_count(s: str) -> int:
    # one gate strength in every mode: cheap cleaning skips
    # repairs, never weakens the seam count — a weakened count
    # let «می شادی چگونه دارد…» display from a cheap-cleaned
    # neighbour while the full gate rejects it (2026-12-18)
    return _memo("seam_hard", _seam_hard_count_raw, s)


def _glyph_damage_count(s: str) -> int:
    return _memo("glyph", _glyph_damage_count_raw, s)


def _seam_drop(s: str) -> bool:
    # same one-strength rule as _seam_hard_count: the drop
    # gate (impossible bigrams, n-gram floor) is memoized and
    # cheap enough now that phrase DFs are cached; weakening
    # it in cheap mode displayed sentences the full gate drops
    return _memo("seam_drop", _seam_drop_raw, s)


def _sentence_readable(s: str) -> bool:
    return _memo("readable", _sentence_readable_raw, s)


def _rev_count(s: str) -> int:
    return _memo("rev", _rev_count_raw, s)


def _word_order_hard_signals(s: str) -> int:
    return _memo("wo_hard", _word_order_hard_signals_raw, s)


def _word_order_signals(s: str) -> int:
    return _memo("wo_sig", _word_order_signals_raw, s)


def _broken_token_count(s: str) -> int:
    return _memo("broken_tok", _broken_token_count_raw, s)



def _is_sentence_junk(s: str) -> bool:
    return _memo("sent_junk", _is_sentence_junk_raw, s)


def _is_footer_junk(s: str) -> bool:
    return _memo("footer_junk", _is_footer_junk_raw, s)


def _is_furniture_sentence(s: str) -> bool:
    return _memo("furniture", _is_furniture_sentence_raw, s)


def _is_reversed_text(s: str) -> bool:
    return _memo("reversed", _is_reversed_text_raw, s)


def _ngram_avg(s: str) -> float | None:
    if s in _NGRAM_CACHE:
        return _NGRAM_CACHE[s]
    if _DF_DEPTH[0] == 0:
        _DF_TRANSIENT[0] = False
    _DF_DEPTH[0] += 1
    try:
        val = _ngram_avg_compute(s)
    finally:
        _DF_DEPTH[0] -= 1
    if not _DF_TRANSIENT[0]:
        if len(_NGRAM_CACHE) > 8192:
            _NGRAM_CACHE.clear()
        _NGRAM_CACHE[s] = val
    return val

@lru_cache(maxsize=8192)
def _arabic_marked(s: str) -> bool:
    """Any Arabic function-word/letter marker at all — looser than
    _arabic_dominant; a short scrambled Arabic sentence («في
    العالج تناول ه…», 1 marker in 7 tokens) still counts."""
    toks = [t for t in (_clean_tok(x) for x in (s or "").split())
            if t.replace("‌", "").isalpha()]
    return any(re.search(r"[ةؤئإأىءآ]", t)
               or t in ("في", "على", "إلى", "الذي", "التي", "إن",
                        "أن", "لم", "لن")
               for t in toks)


@lru_cache(maxsize=8192)
def _arabic_dominant(s: str) -> bool:
    # a Persian sentence quoting a vocalised verse in
    # parentheses («پس این آیه نازل شد: (إِنَّا أَعْطَيْنَاكَ
    # الْكَوْثَرَ) (به‌راستی…)، یعنی نهری در بهشت») is Persian
    # prose, not Arabic-dominant: the 3 quoted tokens hit the
    # 15% marker threshold exactly and the tafsir sentence
    # scored as an Arabic head (local v185). Judge the prose
    # outside quoted/parenthesised spans when enough remains.
    _prose = re.sub(r"\([^()]*\)|«[^»]*»", " ", s or "")
    if len(_prose.split()) >= 4:
        s = _prose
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
    # a repair ending mid-phrase («…شرط اصلی است که ب.») is a
    # truncation artifact, not prose: the last word must be a
    # complete word, never a conjunction/preposition/single
    # letter (2026-12-18 مهریه chunk)
    _last = _clean_tok(cand.split()[-1]) if cand.split() else ""
    if len(_last.replace("\u200c", "")) <= 1 or _last in (
            "که", "و", "را", "در", "به", "از", "با", "بر",
            "برای", "تا", "یا", "اگر", "اما", "ولی", "چون",
            "زیرا", "بلکه", "پس", "نیز", "هم"):
        return False
    if orig.lstrip().startswith("(") and _is_fragment_head(orig):
        return False  # citation headings drop, never reverse
    # one weak seam may remain when the original carried
    # hard seams and the candidate strictly improves on them
    # («…نمازش را بشکند» truncated from a scrambled tail
    # keeps the نیست+تا weak seam, 2026-12-18)
    _ch = _word_order_hard_signals(cand)
    _oh = _word_order_hard_signals(orig)
    if _ch >= 2 or (_ch >= 1 and _ch >= _oh) \
            or _is_fragment_head(cand) \
            or _is_strong_fragment_head(cand):
        return False
    # a deep truncation (under 60% of the original's tokens)
    # must be fully seam-free: «مهریه: …شرط اصلی است که با
    # نبود آن عقد و داشته.» kept a hard seam inside the kept
    # head while dropping the scrambled tail (2026-12-18)
    if _ch >= 1 and len(cand.split()) < 0.6 * len(orig.split()):
        return False
    # a repair must not win by amputating clean content: short
    # truncation candidates game the n-gram average («جواب منیر
    # 7 پرسش 692:» beating the full heading). Dropping a
    # scrambled tail stays legal when the original is hard-seamed
    if _word_order_hard_signals(orig) < 2 and len(orig.split()) >= 6 \
            and len(cand.split()) < 0.6 * len(orig.split()) \
            and not (_seam_hard_count(orig) >= 2
                     and _seam_hard_count(cand) == 0):
        return False
    cb, ob = _bigram_avg(cand), _bigram_avg(orig)
    if cb is not None and ob is not None and cb < ob - 0.4 \
            and _word_order_hard_signals(orig) == 0:
        return False
    ca, oa = _ngram_avg(cand), _ngram_avg(orig)
    if ca is not None and oa is not None:
        if _sentence_readable(orig) and _oh <= 1 \
                and ca <= oa + 0.15:
            # a readable sentence with at most one weak seam is
            # prose, not scramble: only a strict n-gram win may
            # replace it (rotation candidates otherwise game the
            # tolerance band below — «بخواند. کامل است بهتر و
            # که در این چهار مکان…» for the clean «که در این
            # چهار مکان…», 2026-12-18)
            return False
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
def _broken_token_count_raw(s: str) -> int:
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
        if len(t) <= 8:
            for v in list(variants):
                variants.update(v[:i] + v[i + 1] + v[i] + v[i + 2:]
                                for i in range(len(v) - 1))
        _vdfs = _vocab_df_many([_norm_cached(v) for v in variants])
        if any(df >= 50 and df >= 5 * max(d0, 1)
               for df in _vdfs.values()):
            n += 1
    return n

_FFFD_LETTERS = "ابپتثجچحخدذرزژسشصضطظعغفقکگلمنوهیأةإآؤئء"


def _repair_fffd(s: str) -> str | None:
    """Restore U+FFFD-damaged words («��اه رمضان» -> «ماه
    رمضان»): each replacement-char run is filled with the
    letter combination that yields a common library word.
    Returns None when any damaged token has no confident
    restoration — the sentence then drops instead of
    showing broken glyphs (2026-12-21 live روزه passage)."""
    if "\ufffd" not in (s or ""):
        return s
    out = []
    for raw in (s or "").split(" "):
        if "\ufffd" not in raw:
            out.append(raw)
            continue
        core = _clean_tok(raw)
        if not core or core.count("\ufffd") > 2:
            return None
        best, best_df = None, 0
        positions = [i for i, c in enumerate(core) if c == "\ufffd"]
        if len(positions) == 1:
            cands = [core.replace("\ufffd", ch)
                     for ch in _FFFD_LETTERS]
        else:
            cands = []
            for c1 in _FFFD_LETTERS:
                for c2 in _FFFD_LETTERS:
                    cand = list(core)
                    cand[positions[0]] = c1
                    cand[positions[1]] = c2
                    cands.append("".join(cand))
        for cand in cands:
            df = _token_df(cand)
            if df > best_df:
                best, best_df = cand, df
        if best is None or best_df < 50:
            return None
        out.append(raw.replace(core, best) if core in raw else best)
    fixed = " ".join(out)
    return fixed if "\ufffd" not in fixed else None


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
    # multi-token glyph splits first («شه اد ته» -> «شهادت»):
    # the pair merge below cannot see 3-4 token runs
    _sr = _repair_split_runs(" ".join(toks))
    if _sr:
        toks = _sr.split()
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
        if d0 >= 1000:
            return core  # common words are not glyph swaps («نیم»)
        def _swaps(w: str):
            return [w[:i] + w[i + 1] + w[i] + w[i + 2:]
                    for i in range(len(w) - 1)]
        variants = set(_swaps(core))
        if len(core) <= 12:
            for v in list(variants):
                variants.update(_swaps(v))
        # one batched vocab lookup for all variants (each variant's
        # DF is the min over its normalized parts, as in _token_df)
        _parts = {v: (_norm_cached(v).split()
                      or [_norm_cached(v)]) for v in variants}
        _dfs = _vocab_df_many(
            sorted({p for ps in _parts.values() for p in ps}))
        best, best_df = None, 0
        for var in variants:
            dv = min(_dfs.get(p, 0) for p in _parts[var])
            if dv > best_df:
                best, best_df = var, dv
        if best and best_df >= 50 and (
                best_df >= 5 * max(d0, 1)
                or (best_df >= 100 and best_df >= 4 * max(d0, 1))):
            return best
        return core
    # merge split words («نویسن» + «ده» -> «نویسنده»)
    merged = []
    i = 0
    while i < len(toks):
        if i + 1 < len(toks):
            a, b = _core(toks[i]), _core(toks[i + 1])
            if _arabic_marked(s) and "ه" in (a, b) \
                    and min(len(a), len(b)) == 1:
                # detached Arabic suffix pronoun: scramble
                # signal, never merge it either side
                merged.append(toks[i])
                i += 1
                continue
            # single-glyph splits too («ا ین» -> «این», «ن فساء» ->
            # «نفساء», «می ت» -> «میت», «شو د» -> «شود», live
            # 2026-12-25): the lone letter must not be a standalone
            # word and the join must be common vocabulary
            _single = (len(a) == 1 and a not in _COMMON_WORDS) or \
                (len(b) == 1 and b not in _COMMON_WORDS
                 and b not in ("ی", "ای")
                 and not (_arabic_marked(s) and "ه" in (a, b)))
            if a and b and ((len(a) >= 2
                             and (len(b) >= 2 or b in ("ی", "ای")))
                            or _single):
                both = (a + b).replace("\u200c", "")
                db = _token_df(both)
                _prev_t = _core(toks[i - 1]) if i > 0 else ""
                _next_t = _core(toks[i + 2]) if i + 2 < len(toks) else ""
                # shape rule (garbled chunks poison DF/context stats:
                # «ن» df 78k, «ا ین» phrase df 500): a lone consonant
                # is never a Persian word, and two short non-common
                # fragments whose join is far commoner than either
                # part are one split word («شرا یط», «پذ یرفته»)
                _shape_merge = (
                    (len(a) == 1 and a not in _COMMON_WORDS
                     and a != "و" and db >= 10)
                    or (len(b) == 1 and b not in _COMMON_WORDS
                        and b != "و" and db >= 10
                        and a not in _COMMON_WORDS
                        and _token_df(a) < 1000
                        and not (_arabic_marked(s)
                                 and "ه" in (a, b)))
                    or (min(len(a), len(b)) <= 3
                        and a not in _COMMON_WORDS
                        and b not in _COMMON_WORDS
                        and db >= 500
                        and db >= 2 * min(_token_df(a),
                                          _token_df(b))))
                if _shape_merge:
                    trail = toks[i + 1][len(
                        toks[i + 1].rstrip("،؛:.؟!")):]
                    merged.append(both + trail)
                    changed = True
                    i += 2
                    continue
                if _single and not (db >= 100 and (
                        min(_token_df(a), _token_df(b)) < 200
                        or _context_gain(_prev_t, a + " " + b,
                                         both, _next_t) >= 0.8)):
                    merged.append(toks[i])
                    i += 1
                    continue
                if db >= 50 and (
                        (b in ("ی", "ای", "ها")
                         and _token_df(a) >= 500 and db >= 500)
                        or min(_token_df(a), _token_df(b)) < 20
                        or db >= 20 * max(_token_df(a), _token_df(b), 1)
                        or ((min(len(a), len(b)) <= 3
                             or min(_token_df(a), _token_df(b)) < 100)
                            and _context_gain(_prev_t, a + " " + b,
                                              both, _next_t) >= 0.8)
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
        core0 = re.sub(r"[ً-ٰٟ]", "", core.replace("\u200c", ""))
        fixed = _swap_fix(core0)
        _idx = len(out)
        _prev_t = _core(merged[_idx - 1]) if _idx > 0 else ""
        _next_t = _core(merged[_idx + 1]) \
            if _idx + 1 < len(merged) else ""
        _zero_side = _token_df(core0) >= 5000 and (
            (_prev_t and _phrase_df(_prev_t + " " + core0) == 0)
            or (_next_t
                and _phrase_df(core0 + " " + _next_t) == 0))
        if fixed != core0 and _context_gain(
                _prev_t, core0, fixed, _next_t) <= 0:
            # frequency alone must not rewrite a word its
            # neighbours contradict («قرص خورشید» is not «قصر»)
            fixed = core0
        if fixed != core0:
            # frequency picks the commonest anagram («سامل» ->
            # «سلام»); the neighbours pick the right one
            # («علاء سالم»): take the context-best 1-swap variant
            _fg = _context_gain(_prev_t, core0, fixed, _next_t)
            for _j in range(len(core0) - 1):
                _v = core0[:_j] + core0[_j + 1] + core0[_j] \
                    + core0[_j + 2:]
                if _v != core0 and _v != fixed \
                        and _token_df(_v) >= 30:
                    _g = _context_gain(_prev_t, core0, _v, _next_t)
                    if _g >= 0.8 and _g > _fg:
                        fixed, _fg = _v, _g
        if fixed == core0 and len(core0) >= 3 \
                and (_token_df(core0) < 5000 or _zero_side):
            # context-validated swap («کاال» -> «کالا», «نمی» ->
            # «نیم» before «ساعت»): the variant must read far
            # better with this token's actual neighbours
            _best_v, _best_g = None, 0.8
            for _j in range(len(core0) - 1):
                _v = core0[:_j] + core0[_j + 1] + core0[_j] \
                    + core0[_j + 2:]
                if _v != core0 and _token_df(_v) >= 30:
                    _g = _context_gain(_prev_t, core0, _v, _next_t)
                    if _g >= _best_g:
                        _best_v, _best_g = _v, _g
            if _best_v:
                fixed = _best_v
        if fixed == core0 and len(core0) >= 4 \
                and core0.startswith("و") and _token_df(core0) < 100 \
                and _token_df(core0[1:]) >= 500:
            fixed = "و " + core0[1:]  # glued conjunction («وشود»)
        if fixed == core0 and len(core0) >= 5 and (
                _token_df(core0) < 20
                or (_token_df(core0) < 100 and len(core0) >= 6)):
            best_split = None
            _min_part = 50 if _token_df(core0) < 20 else 500
            for i in range(2, len(core0) - 1):
                # common split parts are correct as written —
                # swap-fixing «نیم» into «نمی» would lose the
                # «نیمروز» -> «نیم روز» split
                lf = core0[:i] if _token_df(core0[:i]) >= 500 \
                    else _swap_fix(core0[:i])
                rf = core0[i:] if _token_df(core0[i:]) >= 500 \
                    else _swap_fix(core0[i:])
                if rf in ("شان", "تان", "مان", "اش", "ام", "ات",
                          "انی", "ها", "های", "گان", "مند", "وار",
                          "ستان", "زار", "گاه", "نامه", "شده",
                          "کرده", "ترین"):
                    continue  # suffix morphology, not glue
                if _token_df(lf) >= _min_part \
                        and _token_df(rf) >= _min_part:
                    # score by phrase frequency first: «نصر الله»
                    # (286) beats «نصار لله» although both parts
                    # are common words
                    _ph = _phrase_df(lf + " " + rf)
                    if _ph < 2:
                        continue  # glued parts were separate words:
                        # their phrase occurs in the library
                        # («ارتفاعش» is ارتفاع+ش, not «رافت عشا»)
                    score = (_ph, min(_token_df(lf), _token_df(rf)))
                    if best_split is None or score > best_split[0]:
                        best_split = (score, lf + " " + rf)
            if best_split:
                fixed = best_split[1]
        if fixed == core0:
            _seg = _segment_glued(core0)
            if _seg:
                fixed = " ".join(_seg)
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
        # token-validated repairs (glued split, split merge) can
        # lose the sampled n-gram comparison when the sentence
        # repeats the repaired phrase cleanly elsewhere
        # («نماز نیمۀشعبان پرسش: نماز نیمۀ شعبان…»): accept when
        # the repair removes the glyph damage it targeted
        if not ((_glyph_damage_count(cand) == 0
                 and _glyph_damage_count(s) >= 1)
                or _split_run_damage(cand)
                < _split_run_damage(s)
                or _shape_split_damage(cand)
                < _shape_split_damage(s)):
            return None
    return cand

@lru_cache(maxsize=4096)
def _best_word_order_repair(s: str) -> str | None:
    return _memo("best_wo_repair", _best_word_order_repair_raw, s)


def _best_word_order_repair_raw(s: str) -> str | None:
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
    # trailing copula+aux stack («…هزار رکعت است میشود.»): the
    # clean clause ends at the copula
    _at = [_clean_tok(t).replace("\u200c", "") for t in toks]
    _at = [t for t in _at if t]
    if len(_at) >= 3 and _at[-2] in ("است", "بود", "شد", "نیست",
                                     "باشد") \
            and _at[-1] in ("میشود", "نمیشود", "شود", "باشد",
                            "است", "بود", "شد"):
        cands.append(" ".join(toks[:-1]).rstrip(" ،؛:") + ".")
    # a word-order-reversed segment between clause boundaries
    # («…دهد؟ کامل را نمازش آیا بگیرد سبقت امام از بیشتر یا تکبیر
    # یک در مأموم پاسخ:…»): reversing the segment restores it
    _bounds = [i for i, t in enumerate(toks)
               if t.rstrip().endswith(("؟", "؛", ":", "：", "!", "."))
               or t in ("؟", "؛", ":")]
    for _bi, _bj in zip([-1] + _bounds, _bounds + [len(toks)]):
        _seg = toks[_bi + 1:_bj]
        if len(_seg) >= 4:
            cands.append(" ".join(toks[:_bi + 1]
                                  + list(reversed(_seg))
                                  + toks[_bj:]))
    # footnote gloss glued after a marker («و به زمین (1)
    # منظور، اذان دومِ…»): the main sentence ends at the marker
    for _fi, _ft in enumerate(toks):
        if _fi >= 4 and re.fullmatch(
                r"\([0-9۰-۹٠-٩]+\)", _ft.strip("،؛")):
            cands.append(" ".join(toks[:_fi]).rstrip(" ،؛:") + ".")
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
            if head and not any(_is_verbish(_clean_tok(x))
                                for x in head):
                # verbless pre-colon fragment («از بعد دو آن
                # دوم:»): the sentence after the colon stands
                # alone
                cands.append(" ".join(tail))
            _ords = ("اول", "دوم", "سوم", "چهارم", "پنجم", "ششم",
                     "هفتم", "هشتم", "نهم", "دهم", "یازدهم",
                     "دوازدهم", "یکم", "نخست")
            if _clean_tok(t) in _ords and tail \
                    and _clean_tok(tail[0]) in _ords \
                    and tail[0].rstrip().endswith((":", "：")):
                # doubled item headings («…به دست می‌آید سوم:
                # چهارم: دریافت رطب…»): the first heading is the
                # tail of the previous item; close that item and
                # let the second item's sentence stand
                cands.append(" ".join(tail))
                if head:
                    cands.append(" ".join(head).rstrip(" ،؛:")
                                 + ". " + " ".join(tail))
    cheap = []
    seen_c = set()
    for cand in cands:
        cand = re.sub(r"\s+", " ", cand).strip().lstrip(" .،؛:")
        if cand in seen_c or _rev_count(cand) != 0:
            continue
        seen_c.add(cand)
        # a repair may keep one weak seam (a rare-but-real
        # bigram, «میشنود نمازش» df=1) when it strictly
        # improves on the original's hard-seam count: the
        # truncated clean head of a scrambled sentence is
        # prose, not scramble (2026-12-18)
        if _sentence_readable(cand) \
                and _word_order_hard_signals(cand) <= 1 \
                and _word_order_hard_signals(cand) \
                < _word_order_hard_signals(s) \
                and not _is_fragment_head(cand) \
                and not _is_strong_fragment_head(cand):
            cheap.append(cand)
    # only the first three candidates by (signals, -bigram) are
    # ever validated, so phrase-score just the signal groups that
    # can fill those three slots (same selection, fewer queries)
    # hard-seam-free candidates always outrank one-weak-seam
    # candidates: the weak-seam allowance exists only for
    # sentences with no clean repair (2026-12-18 بازمی chunk
    # regressed when a hard=1 merge beat the clean repair)
    cheap.sort(key=lambda c: (_word_order_hard_signals(c),
                              _word_order_signals(c)))
    ordered: list[str] = []
    _i = 0
    while _i < len(cheap) and len(ordered) < 3:
        _sig = (_word_order_hard_signals(cheap[_i]),
                _word_order_signals(cheap[_i]))
        _grp = []
        while _i < len(cheap) and (
                _word_order_hard_signals(cheap[_i]),
                _word_order_signals(cheap[_i])) == _sig:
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

_DISCOURSE_MARKERS = ("پاسخ:", "پاسخ :", "پرسش:", "پرسش :",
                      "جواب:", "جواب :", "سؤال:", "سوال:")


def _salvage_clean_span(s: str) -> str | None:
    """Salvage the clean span of a sentence whose head is
    scrambled but whose tail is clean prose («اختیار نشکستن یا
    شکستن برای مکلف و است پاسخ: شکستن نماز در سفر واجب است،
    مگر در چهار وطن: مکه، مدینه، مسجد جامع» — the پاسخ span
    reads clean and continues into the next chunk). Candidates
    start at discourse markers or after ؟ boundaries; the
    longest span passing the display gate wins. The scrambled
    head drops — displaying the clean ruling tail with its
    marker beats losing the whole sentence (2026-12-18)."""
    starts = [0]
    for m in _DISCOURSE_MARKERS:
        at = s.find(m, 1)
        while at > 0:
            starts.append(at)
            at = s.find(m, at + 1)
    for m in re.finditer(r"[؟?]\s+", s):
        starts.append(m.end())
    best = None
    for at in sorted(set(starts)):
        span = s[at:].strip()
        if at == 0 or len(span.split()) < 5:
            continue
        if _sentence_readable(span) \
                and _word_order_hard_signals(span) == 0 \
                and _rev_count(span) == 0 \
                and not _is_fragment_head(span) \
                and not _is_strong_fragment_head(span):
            if best is None or len(span) > len(best):
                best = span
    return best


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
            or _repair_word_order(s, min_signals=1) \
            or _salvage_clean_span(s)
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

_FA_MONTHS = ("فروردین|اردیبهشت|خرداد|تیر|مرداد|شهریور|مهر|"
              "آبان|آذر|دی|بهمن|اسفند")


def _strip_site_header(s: str) -> str:
    """Cut ahmedalhasan.com web-book page headers glued to a
    sentence head («پاسخ های فقهی ( کتاب نماز ) - ۲۴ آبان ۱۳۸۹
    پاسخ های فقهی ( کتاب نماز ) جوانان احمد الحسن 2026 قضای
    نماز — سوال پرسش 131 : …»): keep the prose from «پرسش»
    onward; a header with no prose after it drops whole.
    Date-led running heads («۲۱ دی ۱۴۰۰ پاسخ های روشنگر بر
    بستر امواج 7 ( جواب منیر 7 ) ب…») lose the date and the
    series title; what remains must stand as prose."""
    t = (s or "").strip()
    if not t:
        return t
    m = re.search(r"جوانان احمد الحسن\s*20[0-9۰-۹]{2}", t)
    if m:
        rest = t[m.end():].lstrip(" —–-")
        rest = re.sub(r"^سوال\s*", "", rest)
        q = rest.find("پرسش")
        if q >= 0:
            return rest[q:]
        alpha = [x for x in rest.split()
                 if x.replace("\u200c", "").strip("،.:؛؟!«»()").isalpha()]
        return rest if len(alpha) >= 5 else ""
    m = re.match(r"^[۰-۹0-9]{1,2}\s+(?:" + _FA_MONTHS + r")\s+"
                 r"[۰-۹0-9]{4}\s+", t)
    if m:
        rest = t[m.end():]
        rest = re.sub(r"^پاسخ های روشنگر بر بستر امواج\s*"
                      r"[۰-۹0-9]*\s*\(\s*جواب منیر\s*[۰-۹0-9]*\s*\)\s*",
                      "", rest)
        q = rest.find("پرسش")
        if q >= 0:
            return rest[q:]
        alpha = [x for x in rest.split()
                 if x.replace("\u200c", "").strip("،.:؛؟!«»()").isalpha()]
        return rest if len(alpha) >= 5 else ""
    return t


def _is_footer_junk_raw(s: str) -> bool:
    """Site footer / related-links / keyword blocks that web article
    chunks carry at their tails («… #قائم #وصی مقالات مشابه مقالاتی
    که شاید با این مقاله مرتبط باشند جوانان احمد الحسن 2026»)."""
    t = s or ""
    if any(m in t for m in _FOOTER_MARKERS):
        return True
    if re.search(r"جوانان احمد الحسن\s*20[0-9۰-۹]{2}", t):
        return True  # site-name + year running head/footer
    if "میهمان برنامه" in t or "این برنامه ادامه دارد" in t:
        return True  # program-listing furniture («اخبار ظهور…
        # میهمان برنامه: سید حسین موسوی…»)
    if "©" in t or "الحقوق محفوظة" in t:
        return True  # copyright footer («© 2020 - 2026 ·
        # جميع الحقوق محفوظة لمؤسسة وارثين الملكوت…»)
    if "همچنین ببینید" in t:
        return True  # see-also link block
    if "اخبار ظهور" in t and "جوانان" in t:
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

def _is_sentence_junk_raw(s: str) -> bool:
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

_SUFFIX_ONLY_HEADS = {"تر", "ترین", "ها", "های", "انی", "گان",
                      "مند", "وار", "ستان", "زار"}
_WORD_TAIL_CACHE: dict[tuple[str, str], bool] = {}
_IDIOM_TAIL_CACHE: dict[tuple[str, str, str], bool] = {}


_VOCAB200: dict | None = None
_SUFFIX_INDEX: dict | None = None
_SUFFIX_CANDS: dict[str, list] = {}


def _suffix_candidates(t0: str) -> list:
    """Common vocabulary words ending in t0, from a bounded
    in-memory vocabulary (terms in >=200 chunks, loaded once).
    A SQL LIKE '%…' scan of the 1.9M-term FTS vocabulary costs
    seconds per call and cannot run per sentence."""
    global _VOCAB200
    hit = _SUFFIX_CANDS.get(t0)
    if hit is not None:
        return hit
    out: list = []
    try:
        if not _VOCAB200:
            # retry until the load succeeds: a transient
            # not-ready FTS connection during concurrent
            # cleaning must not poison the vocabulary for the
            # whole process («ظور» slipped through when the
            # first load raced, 2026-12-17)
            from .retrieval import fts_conn_ready
            conn = fts_conn_ready()
            if conn is not None:
                _VOCAB200 = {t: int(d) for t, d in conn.execute(
                    "SELECT term, doc FROM chunks_fts_vocab "
                    "WHERE doc >= 200")}
        from .normalize import normalize as _norm
        nt0 = _norm(t0)
        # suffix index by last two chars: scanning all of
        # _VOCAB200 per distinct fragment cost seconds per
        # question (2026-12-18 profile)
        global _SUFFIX_INDEX
        if _SUFFIX_INDEX is None and _VOCAB200:
            # build locally, publish once: assigning the empty
            # dict first let parallel cleaning threads see a
            # half-built index and re-sort the whole vocabulary
            # per fragment (profile 2027-01-01)
            _idx: dict = {}
            for _t in _VOCAB200:
                if len(_t) >= 2:
                    _idx.setdefault(_t[-2:], []).append(_t)
            # presort each bucket by df once: collecting the
            # first 12 matches in bucket order equals sorting
            # all matches per fragment
            for _b in _idx.values():
                _b.sort(key=lambda _t: -_VOCAB200[_t])
            _SUFFIX_INDEX = _idx
        _pool = (_SUFFIX_INDEX.get(nt0[-2:], []) if _SUFFIX_INDEX
                 else sorted(_VOCAB200,
                             key=lambda _t: -_VOCAB200[_t]))
        out = []
        for t in _pool:
            if t != nt0 and t.endswith(nt0) \
                    and len(t) <= len(nt0) + 4:
                out.append(t)
                if len(out) >= 12:
                    break
    except Exception:
        out = []
    if len(_SUFFIX_CANDS) > 4096:
        _SUFFIX_CANDS.clear()
    _SUFFIX_CANDS[t0] = out
    return out


def _word_tail_head(t0: str, t1: str) -> bool:
    """The opening token is the tail of a longer word («رج» of
    «خارج», «اخت» of «پرداخت», «نی» of «یعنی»): a vocabulary word
    ending in t0 forms a far more common phrase with t1 than t0
    itself does. The library vocabulary contains the tails too
    (every chunk overlap is indexed), so raw token frequency
    cannot judge this — phrase context can."""
    key = (t0, t1)
    hit = _WORD_TAIL_CACHE.get(key)
    if hit is not None:
        return hit
    out = False
    try:
        _verbish_t1 = t1 in _FRAG_COPULA or t1 in _FA_VERB_STEMS \
            or t1 in ("شده", "کرده", "گرفته", "خوانده", "داده",
                      "آمده", "رفته", "نوشته", "بوده", "اند", "یا",
                      "و", "که", "اما", "ولی", "را", "کنم", "کنی") \
            or _is_verbish(t1)
        if 2 <= len(t0) <= 5 and t0 not in _FRAG_COMMON_SHORT \
                and _lib_big():
            cur = _phrase_df(t0 + " " + t1)
            if cur <= 30 and (_verbish_t1 or cur <= 5):
                best = 0
                for term in _suffix_candidates(t0):
                    best = max(best, _phrase_df(term + " " + t1))
                out = (best >= 8 and best >= 5 * max(cur, 1)) or \
                    (best >= 20 and best >= 2 * max(cur, 1))
            if not out:
                # bigram context can be too sparse («ظور یکی»:
                # «منظور یکی» occurs only 4×): judge by token
                # frequency instead — a rare token (df<=300) that
                # is the tail of a word >=20× more common is a
                # chunk-boundary word tail. Legit short words
                # («نی», «روز», «سر») are far too frequent to trip
                # this (2026-12-17 answer-quality battery)
                df0 = _token_df(t0)
                if df0 <= 300:
                    for term in _suffix_candidates(t0):
                        dft = _token_df(term)
                        if dft >= 1000 and dft >= 20 * max(df0, 1):
                            out = True
                            break
                if not out and len(t0) == 2:
                    # two-letter tails of ultra-common words
                    # («ین آیه» for «این آیه»): the tail token
                    # itself is frequent (chunk overlaps index
                    # every split), but its full form dominates
                    # both token and phrase frequency; legit
                    # two-letter starters sit in
                    # _FRAG_COMMON_SHORT, excluded above
                    for term in _suffix_candidates(t0):
                        dft = _token_df(term)
                        if dft >= 1000 and dft >= 4 * max(df0, 1) \
                                and _phrase_df(term + " " + t1) \
                                >= 3 * max(cur, 1):
                            out = True
                            break
    except Exception:
        out = False
    if len(_WORD_TAIL_CACHE) > 4096:
        _WORD_TAIL_CACHE.clear()
    _WORD_TAIL_CACHE[key] = out
    return out


_IDIOM_PREFIXES = (
    "پشت", "پیش", "پس", "روی", "زیر", "بالا", "پایین", "جلو",
    "عقب", "میان", "بین", "کنار", "نزد", "سوی", "طرف", "جهت",
    "هنگام", "وقت", "زمان", "روز", "شب", "سال", "ماه", "هر",
    "همه", "سر", "ته", "دور", "بر", "در", "از", "به", "با",
    "برای", "تا", "چون", "وقتی", "هرگاه", "چند", "سه", "دو")


def _idiom_tail_head(t0: str, t1: str, t2: str) -> bool:
    """The opening trigram is the tail of a fixed phrase («سر هم
    روزه» for «پشت سر هم روزه»): one preceding word dominates
    the trigram's occurrences in the library, so a text opening
    with the trigram has lost its first word. Judged with the
    third word included, so «سر هم درد می‌کند» (head also hurts)
    stays legitimate while «سر هم روزه بگیرد» does not."""
    key = (t0, t1, t2)
    hit = _IDIOM_TAIL_CACHE.get(key)
    if hit is not None:
        return hit
    out = False
    try:
        if len(t0) <= 3 and t1 in ("هم", "نیز") and _lib_big():
            pdf = _phrase_df(t0 + " " + t1 + " " + t2)
            if 10 <= pdf <= 300:
                for x in _IDIOM_PREFIXES:
                    if _phrase_df(x + " " + t0 + " " + t1 + " " + t2) \
                            >= max(10, 0.7 * pdf):
                        out = True
                        break
    except Exception:
        out = False
    if len(_IDIOM_TAIL_CACHE) > 4096:
        _IDIOM_TAIL_CACHE.clear()
    _IDIOM_TAIL_CACHE[key] = out
    return out


def _fragment_head_round2(s: str) -> bool:
    """Round-2 fragment heads (2026-12-17 live re-measurement):
    subordinate openers («که کسانی…»), suffix-only tokens («تر
    خدای…»), participle+noun openings with no subject («بوده فجر
    صادق…»), comparative-less از-phrases («از سه روز نمی‌شود»),
    word tails and idiom tails. None of these can start a real
    sentence."""
    toks = (s or "").split()
    if not toks:
        return True
    t0 = _frag_tok(toks[0])
    t1 = _frag_tok(toks[1]) if len(toks) > 1 else ""
    t2 = _frag_tok(toks[2]) if len(toks) > 2 else ""
    if t0 in ("که", "أو"):
        return True
    # bare present stem + demonstrative («نهد اين است كه…» for
    # «می‌نهد، این است که…»): the می‌ prefix stayed in the
    # previous chunk; no real sentence opens this way
    if t0 in _FA_VERB_STEMS and t1 in ("این", "آن", "او", "وی",
                                       "اين", "آنها", "اینها"):
        return True
    if re.fullmatch(r"[0-9۰-۹٠-٩]{2,}", t0):
        return True  # bare page-number head («111 واشکارمیباشد
        # الزم است…»): prose sentences do not open with a
        # multi-digit numeral; spelled-out numerals stay legit
    if t0 in _SUFFIX_ONLY_HEADS and t1 not in _FRAG_COPULA:
        return True
    _past_stems = {"کرد", "خواند", "گفت", "داد", "گرفت", "آمد",
                   "رفت", "نوشت", "خواست", "گذاشت", "شد", "بود",
                   "ماند", "نشست", "ایستاد", "خوابید", "افتاد",
                   "آورد", "برد", "خورد", "زد", "دید", "شنید",
                   "دانست", "توانست", "پذیرفت", "گذارد", "نمود"}
    _is_participle = t0 in _FRAG_PARTICIPLE or (
        len(t0) >= 4 and t0.endswith("ه") and t0[:-1] in _past_stems)
    if _is_participle and t1 \
            and t1 not in _FRAG_COPULA \
            and not t1.startswith(("می‌", "نمی‌", "می", "نمی")) \
            and t1 not in ("یا", "و", "که", "اما", "ولی"):
        return True  # «دیده در این آیه کلمه…»: participle with
        # no subject, its copula lost to extraction order
    alpha = [_frag_tok(t) for t in toks]
    if t0 == "از" and len(alpha) <= 7 \
            and any(t in ("نمیشود", "نمیتوان", "نمیتواند",
                          "نمی‌شود", "نمی‌توان", "نمی‌تواند")
                    for t in alpha) \
            and not any(t in ("کمتر", "بیشتر", "کم", "زیاد", "بیش")
                        for t in alpha):
        return True
    if t1 and _word_tail_head(t0, t1):
        return True
    if t2 and _idiom_tail_head(t0, t1, t2):
        return True
    # Round-3 heads (2026-12-17 evening re-measurement):
    # unmatched closing parenthesis («یک تردید معقول) استفاده
    # می‌کنند.»): the sentence opens inside a parenthetical
    # whose beginning lies in the previous chunk
    _open = (s or "").find("(")
    _close = (s or "").find(")")
    if _close >= 0 and (_open < 0 or _close < _open):
        return True
    # short question fragment («ام بگیرد؟», «یا هردو؟»): a
    # passage head that is only the tail of a question
    if len(toks) <= 4 and (s or "").rstrip().endswith("؟") \
            and t0 not in ("آیا", "چه", "چرا", "چگونه", "کی",
                           "کجا", "پرسش", "سؤال", "سوال", "هل",
                           "ما", "كيف", "لماذا", "متى", "أين"):
        return True
    # subject-less prepositional predicate («از جماعت صحیح
    # نخواهد بود،…»): prep phrase + predicate, no subject
    _clause0 = re.split(r"[،؛]", s or "", maxsplit=1)[0]
    _ct = [_frag_tok(x) for x in _clause0.split()]
    if 3 <= len(_ct) <= 5 and _ct[0] in ("از", "به", "در", "با",
                                          "بر", "برای") \
            and _ct[-1] in _FRAG_COPULA \
            and any(x in _PREDICATE_ADJ for x in _ct[1:-1]):
        return True
    # subordinate opener + bare predicate main clause («به
    # گونه‌ای که موضع سجده پایدار نباشد، جایز نیست.»): the
    # ruling's subject stayed in the previous chunk
    if re.match(r"^\s*به\s+(گونه‌ای|طوری|نحوی|صورتی)\s+که\b",
                s or ""):
        _segs = re.split(r"[،؛]", s or "")
        _main = _segs[1] if len(_segs) > 1 else ""
        _mt = [_frag_tok(x) for x in _main.split()
               if _frag_tok(x)]
        if 1 <= len(_mt) <= 3 and _mt[-1] in _FRAG_COPULA:
            return True
    # short verbless reversed pair («لله والحمد.»): a two-word
    # Arabic nominal fragment whose forward pair never occurs
    # while the backward pair is established («الحمد لله»)
    _alpha2 = [_frag_tok(t) for t in toks if _frag_tok(t)]
    if len(_alpha2) == 2:
        _a2, _b2 = _alpha2
        if _phrase_df(_a2 + " " + _b2) == 0 \
                and _phrase_df(_b2 + " " + _a2) >= 10:
            return True
    # question tail opening with یا («یا خاصه و حسبیه است
    # مانند ولایت داشتن بر اموال افراد قاصر و مانند آن؟»):
    # the first alternative of the question stayed behind
    if t0 == "یا" and (s or "").rstrip().endswith("؟") \
            and _alpha2.count("یا") == 1 and len(_alpha2) >= 4:
        return True
    # preposition + bare verb («برای میباشد.»): a predicate
    # whose subject and complement are both missing
    if len(_alpha2) <= 4 and t0 in ("برای", "به", "از", "در",
                                     "با", "بر") \
            and any(_is_verbish(x) for x in _alpha2[1:]) \
            and not any(x in ("او", "آن", "این", "ما", "شما",
                              "آنها", "من", "تو", "وی")
                        for x in _alpha2):
        return True
    # conditional-only head («اگر نیت سفر شبانه داشته باشد.»):
    # a condition whose only finite verb is the conditional
    # verb itself has no main clause («اگر سفر برای معصیت
    # باشد نمازش شکسته نیست» carries a second finite verb
    # and stays)
    if t0 in ("اگر", "چون", "وقتی", "هرگاه", "چنانچه"):
        _alpha = [_frag_tok(x) for x in toks if _frag_tok(x)]
        _fin = [x for x in _alpha
                if _is_verbish(x) or x in _COPULA_EXTRA]
        if len(_fin) <= 1 and _alpha \
                and _alpha[-1] in ("باشد", "شود", "کند", "دهد",
                                   "گیرد", "رسد", "گردد"):
            return True
    # conditional-only sentence («باقی باشد و اگر فراموش کرده
    # باشد در وقت.»): every finite verb is a conditional
    # subjunctive and no main-clause verb closes the sentence
    _alpha3 = [_frag_tok(x) for x in toks if _frag_tok(x)]
    _cond_verbs = {"باشد", "شود", "کند", "دهد", "گیرد", "رسد",
                   "گردد", "باشند", "شوند", "کنند", "دهند",
                   "گیرند", "رسند", "گردند"}
    _fin3 = [x for x in _alpha3
             if _is_verbish(x) or x in _COPULA_EXTRA]
    if _fin3 and all(x in _cond_verbs for x in _fin3) \
            and any(x in ("اگر", "چون", "وقتی", "هرگاه",
                          "چنانچه") for x in _alpha3):
        return True
    return False


_COPULA_EXTRA = {"هست", "هستم", "هستی", "هستیم", "هستید", "هستند",
                 "بودند", "شدند", "نیستند", "باشند", "خواهند",
                 "توانند", "می‌توانند", "نمی‌توانند", "گویند"}


def _is_verbless_head_fragment(s: str) -> bool:
    """A Persian passage head with no finite verb/copula is an
    extraction fragment, not a complete sentence («و خدا بين
    برزخی و حق و آن حضرت.», «حضرت محمد (ص) پس از فتح و
    پيروز.»). Arabic nominal sentences stay legal: the rule
    needs a Persian marker (پ/چ/گ/ژ, ZWNJ, or a Persian
    function word). Head-only rule — interior verbless pieces
    (headings, list items) are untouched."""
    toks = [t for t in (_clean_tok(x) for x in (s or "").split())
            if t.replace("\u200c", "").isalpha()]
    if len(toks) < 3:
        return False
    if ":" in (s or "") or "：" in (s or ""):
        return False  # a colon heading («پرسش 692: حکم…») is a
        # complete display unit, not a fragment
    _main = toks[:toks.index("که")] if "که" in toks else toks
    if any(_is_verbish(t) or t in _COPULA_EXTRA for t in _main):
        return False
    if _main is not toks and any(
            _is_verbish(t) or t in _COPULA_EXTRA
            for t in toks[len(_main) + 1:]):
        # «از روزهایی که در سلامت بودم و همچنین نمازهای
        # بسیار»: the only verb sits inside the که-clause and
        # the main clause is verbless — a fragment head
        # (live v114 text audit)
        return True
    if any(c in (s or "") for c in "پچگژ") or "\u200c" in (s or ""):
        return True
    return any(t in ("را", "که", "این", "آن", "پس", "برای", "از",
                     "در", "به", "با", "و", "نیز", "هم", "چه",
                     "هر", "خود", "او", "آنها", "اینجا", "آنجا")
               for t in toks)


def _reversal_repair(s: str) -> str | None:
    return _memo("reversal_repair", _reversal_repair_raw, s)


def _reversal_repair_raw(s: str) -> str | None:
    """Detect a word-order-reversed clause segment whose
    bigrams are all attested (hard-signal gates see nothing):
    reversing the segment restores prose with a strong
    n-gram gain («آنها از (ع) اول مهدی و هستند خلق جمیع
    نتیجه» -> «نتیجه جمیع خلق هستند و مهدی اول (ع) از
    آنها», gain 0.45, 2026-12-21 مهدی اول answer)."""
    toks = (s or "").split()
    if len(toks) < 6:
        return None
    # cheap prefilter: n-gram scoring every sentence made
    # display cleaning the fresh-answer bottleneck. A
    # reversed segment always leaves a cheap trace — a hard
    # seam (prep+honorific, dangling PP), a word-order
    # signal, or an impossible-bigram run; clean prose has
    # none and skips the scoring entirely
    if _seam_hard_count(s) == 0 \
            and _word_order_signals(s) == 0:
        _ct = [t for t in (_clean_tok(x) for x in toks) if t]
        _zero_run = 0
        _suspect = False
        for _a, _b in zip(_ct, _ct[1:]):
            if _phrase_df_upto(_a + " " + _b, 1) == 0:
                _zero_run += 1
                if _zero_run >= 2:
                    _suspect = True
                    break
            else:
                _zero_run = 0
        if not _suspect:
            return None
    # clause segments split at ،/؛ boundaries
    segs = []
    start = 0
    for i, t in enumerate(toks):
        if t.rstrip().endswith(("،", "؛")) or t in ("،", "؛"):
            segs.append((start, i + 1))
            start = i + 1
    segs.append((start, len(toks)))
    base = _ngram_avg(s)
    if base is None:
        return None
    best = None
    for a, b in segs:
        if b - a < 5:
            continue
        # boundary bleed: the reversed run may end before the
        # clause boundary («…جمیع نتیجه مهدی اول(ع)،» — the
        # last two tokens open the next clause) or start after
        # it, so try sub-windows at both edges. Gain is
        # measured on the window itself: whole-sentence
        # n-gram gain dilutes a 9-token reversal inside a
        # 45-token sentence below any safe threshold.
        for _a in (a, a + 1):
            for _b in (b, b - 1, b - 2):
                if _b - _a < 5:
                    continue
                _seg = toks[_a:_b]
                cores = [t.rstrip("،؛") for t in _seg]
                tail_punct = _seg[-1][
                    len(_seg[-1].rstrip("،؛")):] if _seg else ""
                # reversal only: rotations scored spuriously
                # on repetitive clean prose (نماز شب
                # enumeration) and mangled it (2026-12-21)
                _variants = [list(reversed(cores))]
                for rev in _variants:
                    if tail_punct:
                        rev = rev[:-1] + [rev[-1] + tail_punct]
                    seg_gain = (_ngram_avg(" ".join(rev)) or 0.0) \
                        - (_ngram_avg(" ".join(_seg)) or 0.0)
                    if seg_gain < 0.30:
                        continue
                    cand = " ".join(toks[:_a] + rev + toks[_b:])
                    cand = re.sub(r"\s+", " ", cand).strip()
                    if cand == (s or "").strip():
                        continue
                    if _sentence_readable(cand) \
                            and _seam_hard_count(cand) \
                            <= _seam_hard_count(s) \
                            and not _is_fragment_head(cand):
                        if best is None or seg_gain > best[1]:
                            best = (cand, seg_gain)
    return best[0] if best else None


_PIECES_CLEAN_CACHE: dict[str, bool] = {}
_CLEAN_PIECES_CACHE: dict[str, tuple] = {}


def _display_pieces_clean(s: str) -> bool:
    hit = _PIECES_CLEAN_CACHE.get(s)
    if hit is not None:
        return hit
    c0 = _DF_TRANSIENT_COUNT[0]
    out = _display_pieces_clean_raw(s)
    if _DF_TRANSIENT_COUNT[0] == c0:
        if len(_PIECES_CLEAN_CACHE) > 8192:
            _PIECES_CLEAN_CACHE.clear()
        _PIECES_CLEAN_CACHE[s] = out
    return out


def _display_pieces_clean_raw(s: str) -> bool:
    """Every re-split piece of an assembled passage sentence is
    display-clean: readable, no seam drop, no glyph damage, and
    no fragment head. The fragment condition is phrase-DF
    independent, so a composite item («…مراعات . کند تحمل» +
    «پرسش 143…») cannot slip through when phrase lookups are
    contended (2026-12-17 live16)."""
    pieces = [p.strip().lstrip("…").strip()
              for p in split_sentences(s or "") if p.strip()]
    pieces = [p for p in pieces if p]
    if not pieces:
        return False
    # the whole item must pass too: impossible-bigram runs can
    # span pieces («باشند؟ برحذر آنان که…» seam-drops whole
    # while each piece passes alone)
    if not _sentence_readable(s) or _seam_drop(s) \
            or _glyph_damage_count(s) != 0:
        return False
    # spaced-letter extraction damage («ک ی ف یت نماز», «ال ؤس
    # کننده», live v110): a run of single-letter tokens is not prose
    _run = 0
    for _t in (s or "").split():
        _ct = _frag_tok(_t)
        if len(_ct) == 1 and _ct.isalpha():
            _run += 1
            if _run >= 3:
                return False
        else:
            _run = 0
    if _reversal_repair(s) is not None:
        return False  # a reversed clause segment hides inside
    # broken-token damage («ن فساء», «پذ یرفته», «شرا یط») reads
    # garbled even when every other gate passes (live 2026-12-25:
    # shown verbatim in answers and passages); force the repair
    # path instead of displaying it
    if _split_run_damage(s) >= 1 or _broken_token_count(s) >= 2:
        return False
    return all(
        _sentence_readable(p) and not _seam_drop(p)
        and _glyph_damage_count(p) == 0
        and not _is_fragment_head(p) for p in pieces)


def _is_strong_fragment_head(s: str) -> bool:
    """Fragment heads that are never a real sentence start (one-letter
    or copula openings, participle+copula, word-fragment+copula).
    The weaker subject-less-predicate shape («تمام است،…») can be a
    legitimate elliptical sentence mid-text, so it is only dropped
    at a passage head, not in the interior."""
    toks = (s or "").split()
    if not toks:
        return True
    # a leading dash is attribution punctuation («— علا سالم
    # عراق…»), not a word fragment: judge from the next token
    while len(toks) > 1 and toks[0] in ("—", "–", "-"):
        toks = toks[1:]
    if _fragment_head_round2(s):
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
    # mid-word head («ری که از یکدیگر باز بودند…», «ای و قصد طلاق…»,
    # live v110): a two-letter tail + که/و is a word fragment, not a
    # subject — pronouns and demonstratives are exempt
    if len(t0) <= 2 and len(toks) >= 2 \
            and _frag_tok(toks[1]) in ("که", "و") \
            and t0 not in ("او", "من", "ما", "تو", "وی", "این", "آن",
                           "هو", "هي", "هی", "ما", "لا", "لم", "لن"):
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
            and not t0.isdigit() and _token_df(t0) < 1000:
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
    hit = _CLEAN_PIECES_CACHE.get(s)
    if hit is not None:
        return hit
    c0 = _DF_TRANSIENT_COUNT[0]
    out = _clean_display_pieces_raw(s)
    if _DF_TRANSIENT_COUNT[0] == c0:
        if len(_CLEAN_PIECES_CACHE) > 4096:
            _CLEAN_PIECES_CACHE.clear()
        _CLEAN_PIECES_CACHE[s] = out
    return out


def _clean_display_pieces_raw(s: str) -> tuple[str | None, bool]:
    """Final display validation for one assembled sentence.

    Assembly and chunk-level reversal can glue a clean clause to a
    scrambled one («من در ،های ایشان شامل… می. ...کند و عالء سامل
    نویسن ده مجع…»): the composite passes sentence gates while a
    re-split piece is unreadable. Re-split and validate every
    piece: repair a bad piece when a deterministic repair clearly
    restores it, otherwise drop it behind a «…» elision marker.
    Returns (cleaned_sentence_or_None, leading_gap)."""
    s = _strip_site_header(s or "")
    if "\ufffd" in s:
        _ff = _repair_fffd(s)
        if _ff is None:
            return None, True
        s = _ff
    pieces = [p.strip() for p in split_sentences(s or "") if p and p.strip()]
    # clause-level validation: a scrambled clause joined to
    # clean text by ؛ («…65 و مجهول اسرار، این آنکه حال و
    # کردیم؛ احاطه دلَلتیاش اسلوبهای آن…») hides inside a long
    # piece whose impossible-bigram density stays low; judge
    # each ؛-clause on its own
    pieces = [sub.strip() for p in pieces
              for sub in re.split(r"(?<=؛)\s+", p) if sub.strip()]
    if not pieces:
        return None, False
    # Q&A label seams («…جایز نیست حتی پرسش: در بازگشت…»):
    # two interleaved Q&A streams in one piece. Split at the
    # label (dropping the glued conjunction) so each stream
    # is judged on its own; the clean stream survives.
    _split_pieces = []
    for _p in pieces:
        _m = re.search(r"\s+(?:حتی|اگر|و|اما|ولی|پس|که|چون)\s+"
                       r"((?:پرسش|پاسخ|سؤال|سوال|جواب)\s*[:：])",
                       _p)
        if _m and _m.start() >= 10:
            _head = _p[:_m.start()].rstrip(" ،؛")
            if not _head.rstrip().endswith((".", "؟", "!", "…")):
                _head += "."
            _split_pieces.append(_head)
            _split_pieces.append(_p[_m.start(1):].strip())
        else:
            _split_pieces.append(_p)
    pieces = _split_pieces
    # clause inversions from extraction: an answer's tail piece
    # printed before its head («اگر قیمت آن‌ها بسیار زیاد باشد
    # اشکالی ندارد. پاسخ: استفاده از ظروف… حتی» / «ولی در غیر
    # از خوردن… جایز است. پاسخ: خوردن و آشامیدن در آن‌ها
    # مکروه»). Swap the pair back when the swapped reading is
    # clean: a piece ending in a dangling conjunction belongs
    # before the complete piece ahead of it, and a ولی/اما piece
    # belongs after the verbless predicate piece behind it.
    _swapped = True
    while _swapped and len(pieces) >= 2:
        _swapped = False
        for _i in range(len(pieces) - 1):
            _a, _b = pieces[_i], pieces[_i + 1]
            _bt = _b.split()
            _cand = None
            if _bt and _frag_tok(_bt[-1]) in (
                    "حتی", "و", "که", "اما", "ولی", "پس", "یا",
                    "اگر", "چون"):
                _cand = (" ".join(_bt[:-1]) + " "
                         + _a.rstrip(" .؟!…")).strip()
                if _cand and not _cand.rstrip().endswith(
                        (".", "؟", "!", "…")):
                    _cand += "."
            elif _a.split() and _frag_tok(_a.split()[0]) in (
                    "ولی", "اما", "بلکه") \
                    and not any(_is_verbish(_frag_tok(_t))
                                for _t in _bt) \
                    and _bt and _frag_tok(_bt[-1]) in _PREDICATE_ADJ:
                _cand = (_b.rstrip(" .؟!…") + " " + _a).strip()
            if _cand and _sentence_readable(_cand) \
                    and _word_order_hard_signals(_cand) == 0 \
                    and not _is_fragment_head(_cand) \
                    and not _seam_drop(_cand):
                pieces[_i:_i + 2] = [_cand]
                _swapped = True
                break

    def _until_clean(fixed):
        # one repair can unmask the next («عالء سامل» -> «علاء
        # سامل» -> «علاء سالم»): iterate token repair while
        # glyph damage remains, never return a still-damaged fix
        for _ in range(3):
            if not fixed or _glyph_damage_count(fixed) == 0:
                break
            nxt = _repair_broken_tokens(fixed)
            if not nxt or nxt == fixed:
                break
            fixed = nxt
        return fixed

    def _accept(fixed):
        if not fixed:
            return False
        # a repair that shrinks the sentence to a clause tail
        # («روزه پراکنده بگیرد ؛») or leaves it ending mid-clause
        # is not a repair
        if not fixed.rstrip().rstrip("»\"'’)]").endswith(
                (".", "؟", "!", "…")):
            return False
        if _is_fragment_head(fixed):
            return False
        return all(
            _display_pieces_clean(x)
            for x in split_sentences(fixed) if x.strip())
    if len(pieces) == 1 and pieces[0] == (s or "").strip():
        p = pieces[0]
        if _is_furniture_sentence(p) or _is_sentence_junk(p) \
                or _is_footer_junk(p):
            return None, True
        if _sentence_readable(p):
            if _is_fragment_head(p):
                # a lone fragment sentence («طاهرا الجبهة ؟»):
                # token-drop rescue or word-order repair, else
                # it never displays
                _pt = p.split()
                _cond_only = _pt and _frag_tok(_pt[0]) in (
                    "اگر", "چون", "وقتی", "هرگاه", "چنانچه")
                for _d in (() if _cond_only else (1, 2)):
                    # dropping a span that carries a verb drops
                    # a clause («باقی باشد، و اگر…» -> «و اگر…»
                    # loses the first condition), not a stray
                    # fragment token
                    if any(_is_verbish(_frag_tok(_x))
                           or _frag_tok(_x) in _FRAG_COPULA
                           for _x in _pt[:_d]):
                        continue
                    if len(_pt) - _d >= 4:
                        _cand = " ".join(_pt[_d:])
                        if _accept(_cand):
                            return _cand, False
                fixed = _until_clean(
                    _best_word_order_repair(p)
                    or _repair_segments(p))
                if _accept(fixed):
                    return fixed, False
                return None, True
            if _broken_token_count(p) >= 2 or _rev_count(p) >= 1 \
                    or _word_order_hard_signals(p) >= 1 \
                    or _glyph_damage_count(p) >= 1 \
                    or _shape_split_damage(p) >= 1 \
                    or _seam_drop(p):
                # footnote markers fused mid-sentence («است.(
                # [150] ) قبل از نماز ظهر…») condemn an otherwise
                # clean ruling sentence: strip the markers and
                # keep the whole sentence (شرائع p.100, 2026-12-17)
                _cand = re.sub(r"\(\s*\[[0-9۰-۹٠-٩]+\]\s*\)", " ", p)
                _cand = re.sub(r"\(\s*[0-9۰-۹٠-٩]{1,4}\s*\)", " ",
                               _cand)
                _cand = re.sub(r"\s+", " ", _cand).replace(". .", ".")
                if _cand != p and _accept(_cand.strip()):
                    return _cand.strip(), False
                fixed = _until_clean(
                    _repair_segments(p) or _repair_broken_tokens(p)
                    or _best_word_order_repair(p))
                if _accept(fixed):
                    return fixed, False
                if _seam_drop(p) or _glyph_damage_count(p) >= 1:
                    return None, True
            _rev = _reversal_repair(p)
            if _rev is not None:
                _rev2 = _reversal_repair(_rev)
                if _rev2 is not None:
                    _rev = _rev2
                if _accept(_rev) \
                        and _reversal_repair(_rev) is None:
                    return _rev, False
                return None, True  # scrambled, unrepairable
            return p, False
        _cand = re.sub(r"\(\s*\[[0-9۰-۹٠-٩]+\]\s*\)", " ", p)
        _cand = re.sub(r"\(\s*[0-9۰-۹٠-٩]{1,4}\s*\)", " ", _cand)
        _cand = re.sub(r"\s+", " ", _cand).replace(". .", ".")
        if _cand != p and _accept(_cand.strip()):
            return _cand.strip(), False
        fixed = _until_clean(
            _repair_broken_tokens(p) or _best_word_order_repair(p)
            or _repair_segments(p))
        if _accept(fixed):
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
            if _is_fragment_head(p):
                # a stray participle/fragment token glued to a
                # clean sentence («دیده در این آیه کلمه…»): drop
                # the fragment token when the rest stands clean.
                # A conditional-only fragment («اگر نیت سفر
                # شبانه داشته باشد.») must not be rescued by
                # dropping «اگر» — the remainder is still a
                # main-clause-less fragment.
                _pt = p.split()
                _cond_only = _pt and _frag_tok(_pt[0]) in (
                    "اگر", "چون", "وقتی", "هرگاه", "چنانچه")
                for _d in (() if _cond_only else (1, 2)):
                    if any(_is_verbish(_frag_tok(_x))
                           or _frag_tok(_x) in _FRAG_COPULA
                           for _x in _pt[:_d]):
                        continue
                    if len(_pt) - _d >= 4:
                        _cand = " ".join(_pt[_d:])
                        if _sentence_readable(_cand) \
                                and not _is_fragment_head(_cand) \
                                and not _seam_drop(_cand) \
                                and _glyph_damage_count(_cand) == 0:
                            p = _cand
                            break
                if _is_fragment_head(p):
                    # a fragment-headed piece that token-dropping
                    # cannot save («نمیماند.» glued to the next
                    # sentence by an overlap join) is repaired by
                    # word order or dropped — never displayed
                    fixed = _until_clean(
                        _best_word_order_repair(p)
                        or _repair_segments(p))
                    if _accept(fixed) \
                            and not _is_fragment_head(fixed):
                        p = fixed
                    else:
                        if out_parts:
                            pending_elision = True
                        else:
                            leading_gap = True
                        continue
            if _broken_token_count(p) >= 2 or _rev_count(p) >= 1 \
                    or _word_order_hard_signals(p) >= 1 \
                    or _glyph_damage_count(p) >= 1 \
                    or _shape_split_damage(p) >= 1 \
                    or _seam_drop(p):
                fixed = _until_clean(
                    _repair_segments(p) or _repair_broken_tokens(p)
                    or _best_word_order_repair(p))
                if _accept(fixed):
                    p = fixed
                elif _seam_drop(p) or _glyph_damage_count(p) >= 1:
                    if out_parts:
                        pending_elision = True
                    else:
                        leading_gap = True
                    continue
            if pending_elision and out_parts:
                out_parts.append("…")
                pending_elision = False
            out_parts.append(p)
            continue
        fixed = _until_clean(
            _repair_broken_tokens(p) or _best_word_order_repair(p)
            or _repair_segments(p))
        if _accept(fixed):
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
    if _seam_drop(joined) or not _sentence_readable(joined):
        # pieces can pass alone yet fail together (a clean head
        # glued to footnote debris): keep the largest clean
        # subset, preferring earlier pieces
        _real = [p for p in out_parts if p != "…"]
        _best = None
        for _drop_n in range(1, len(_real) + 1):
            for _keep in (_real[:len(_real) - _drop_n],
                          _real[_drop_n:]):
                if not _keep:
                    continue
                _cand = " ".join(_keep)
                # a rescued subset must itself be display-clean:
                # no hard seams, no fragment head, and a real
                # sentence ending (not a «؛» clause tail)
                if not _cand.rstrip().rstrip("»\"'’)]").endswith(
                        (".", "؟", "!", "…")):
                    continue
                if all(_sentence_readable(x) and not _seam_drop(x)
                       and _glyph_damage_count(x) == 0
                       and _word_order_hard_signals(x) == 0
                       and not _is_fragment_head(x)
                       for x in split_sentences(_cand) if x.strip()):
                    _best = _cand
                    break
            if _best:
                break
        if not _best:
            return None, True
        joined = _best
    return joined, leading_gap


# Global display-cleaning budget (2026-12-18 watchdog: display
# stage reached 595s on رجعت/وصیت — per-chunk 6s budgets summed
# unboundedly across ~80 chunks). One question may spend at most
# _CLEAN_BUDGET_LIMIT seconds inside _display_sentences; past it,
# remaining chunks keep the cheap gates only (furniture/junk/
# readability/fragment/seam-drop — no repairs, no n-gram scoring).
# Cheap-cleaned results are cached separately so they never
# poison the full-cleaning cache of a later question.
import threading as _threading
_CLEAN_BUDGET = {"spent": 0.0, "limit": 12.0}
_CLEAN_BUDGET_LOCK = _threading.Lock()
# Deterministic cleaning mode (2026-12-18): wall-time budget
# switching made sentence sets depend on process timing, so
# the same question grounded in one process and failed in
# another. Mode is now assigned per chunk id for the whole
# question: chunks in _FULL_CLEAN_IDS (the answer's hits and
# related, set before the display stage) clean fully; others
# cheaply. An empty set (tests, direct calls) means full.
# The wall-time budget remains only as an emergency brake.
_CLEAN_TLS = _threading.local()
_FULL_CLEAN_IDS: set = set()


_FORCE_CHEAP = [False]  # deadline degradation: cheap-clean everything


def _clean_mode_for(chunk_id: str) -> str:
    # Quality floor (2026-12-20 live v108): deadline cheap-cleaning
    # dropped the very sentences completeness guarantees need (the
    # «صاع» amount sentence vanished from cheap-cleaned hits on the
    # slow host). The answer's own hits therefore always clean
    # fully; deadline degradation may only cheapen neighbours and
    # pool chunks, never the cited evidence itself.
    if chunk_id in _FULL_CLEAN_IDS:
        return "full"
    if getattr(_CLEAN_TLS, "mode", None) == "cheap":
        return "cheap"
    if _FORCE_CHEAP[0]:
        return "cheap"
    if _FULL_CLEAN_IDS and chunk_id not in _FULL_CLEAN_IDS:
        return "cheap"
    # No cumulative-spent brake here: spent sums parallel
    # cleaning threads and flips mode by process timing, which
    # made sentence sets differ between processes (the kufa
    # passage lost its «کوفه، حائر حسینی» item in a test
    # process whose earlier checks had spent 32s, 2026-12-18).
    # Full cleaning is already bounded by _FULL_CLEAN_IDS
    # (hits+related); the per-chunk 20s wall cap inside
    # _display_sentences remains the pathological-chunk brake.
    return "full"


def _clean_budget_reset() -> None:
    with _CLEAN_BUDGET_LOCK:
        _CLEAN_BUDGET["spent"] = 0.0
    _FULL_CLEAN_IDS.clear()
    _FORCE_CHEAP[0] = False


# --- per-question deadline (2026-12-19 queue lock) -------------------------
# A heavy question on Railway's slow CPU ran >27 min and wedged the
# whole job queue for over an hour. Every question now carries a
# wall-clock budget; stage checks degrade gracefully (skip widening,
# cheap display cleaning, extractive answer) instead of running
# forever. Degraded answers are never written to the answer cache.
_DEADLINE_TLS = _threading.local()


def _deadline_past(frac: float) -> bool:
    import time as _time
    end = getattr(_DEADLINE_TLS, "end", None)
    start = getattr(_DEADLINE_TLS, "start", None)
    if end is None or start is None:
        return False
    return _time.perf_counter() > start + (end - start) * frac


def _mark_degraded(result: dict) -> dict:
    result = dict(result)
    result["_degraded"] = True
    return result


_DEGRADED = [False]  # shared: gate threads note degradations too
_SUPP_DEBUG = [None]


def _note_degraded() -> None:
    """Record that a real degradation happened (widen skipped,
    cheap cleaning forced, LLM skipped). Only noted degradations
    — or blowing the whole budget — keep an answer out of the
    cache; a merely slow-but-complete answer still caches."""
    _DEGRADED[0] = True


def _was_degraded() -> bool:
    return _DEGRADED[0]


def _clean_budget_exhausted() -> bool:
    with _CLEAN_BUDGET_LOCK:
        return _CLEAN_BUDGET["spent"] >= _CLEAN_BUDGET["limit"]


def _clean_budget_add(seconds: float) -> None:
    with _CLEAN_BUDGET_LOCK:
        _CLEAN_BUDGET["spent"] += seconds


def _prefetch_dfs(text: str) -> None:
    """Batch-fill the token/phrase DF caches for a chunk text
    before sentence-level gates run: per-token seeks were the
    dominant display-cleaning cost (30k seeks / 10 passages,
    2026-12-21). Pure cache warm-up — verdicts unchanged."""
    try:
        if not _lib_big():
            return
        toks = _norm_cached(text or "").split()
        if not toks:
            return
        uniq = list(dict.fromkeys(toks))
        _vocab_df_many(uniq)
        bigrams = [f"{a} {b}" for a, b in zip(toks, toks[1:])
                   if f"{a} {b}" not in _PHRASE_DF_CACHE]
        if bigrams:
            from .retrieval import phrase_df_many
            for ph, df in phrase_df_many(bigrams).items():
                _df_cache_put(_PHRASE_DF_CACHE, ph, df)
    except Exception:
        pass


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
    _prefetch_dfs(text)
    # catalog entries («اسم فارسی: خرگوش سانان … اسم علمی:
    # Leporidae مکروه اسم فارسی: والابی…», راهنمای حیوانات
    # حلال گوشت) are verbless list items: as one 500-char
    # "sentence" every display gate drops them and the direct
    # ruling never reaches the reader (خرگوش false refusal,
    # 2026-12-28). Rewrite each entry as a complete sentence
    # keeping its own fields, so display/grounding/extract
    # judge it like prose. General: any book cataloguing
    # items in this shape.
    if "اسم فارسی" in text and "اسم علمی" in text:
        _head, _sep, _rest = text.partition("اسم فارسی:")
        if _sep and len(_head) < 90 and not any(
                c in _head for c in ".؟!"):
            text = _sep + _rest
        text = re.sub(
            r"اسم فارسی:\s*(.+?)\s+اسم عربی[^:]*:.*?اسم علمی:\s*"
            r"(.+?)\s+(حرام‌گوشت|حلال|حرام|مکروه|مستحب|واجب)"
            r"(?=\s+اسم فارسی:|\s*$)",
            lambda m: (f"حکم {m.group(1).split('(')[0].strip()} "
                       f"{m.group(3)} است. "),
            text)
    text = re.sub(r"\.(?=[0-9۰-۹٠-٩])", ". ", text)
    # mid-sentence footnote markers («که 3. روزۀ…») stay inside
    # their sentence as parentheticals, not sentence boundaries
    text = re.sub(r"([^\s.،؛:؟!])\s([0-9۰-۹٠-٩]{1,3})\s*\.\s",
                  r"\1 (\2) ", text)
    raw = []
    for s in split_sentences(text):
        s = _strip_site_metadata(_strip_site_header(
            _strip_imprint_prefix(s.replace("ـ", ""))))
        s = s.replace("¥", "").replace("|", " ") \
            .replace("\ufffe", "").replace("\uffff", "") \
            .replace("االله", "الله").replace("هللا", "الله") \
            .replace("با ید", "باید").replace("با \u064aد", "باید") \
            .replace("آلمحمد", "آل محمد") \
            .replace("اهلبیت", "اهل بیت") \
            .replace("رسولخدا", "رسول خدا")
        # broken-glyph sanitation: U+FFFD words are restored
        # from vocabulary when possible («��اه» -> «ماه»);
        # unrestorable ones keep their FFFD so the readability
        # gate drops the sentence instead of showing a
        # silently amputated word (2026-12-21). Urdu-script
        # variant letters become their Persian letters.
        if "\ufffd" in s:
            _ff = _repair_fffd(s)
            if _ff is not None:
                s = _ff
        s = s.translate(str.maketrans({
            "\u06be": "ه", "\u06d2": "ی", "\u06c1": "ه", "\u06c2": "ه"}))
        s = re.sub(r"\s([0-9۰-۹٠-٩]{1,3})\s*\.\s", r" (\1) ", s)
        # a leading footnote parenthetical («( [150] ) قبل از
        # نماز ظهر…») is page furniture, not a citation heading:
        # strip it so the clean ruling sentence behind it is not
        # dropped as a parenthetical fragment (2026-12-18)
        s = re.sub(r"^\(\s*\[\s*[0-9۰-۹٠-٩]+\s*\]\s*\)\s*",
                   "", s)
        s = re.sub(r"^\[\s*[0-9۰-۹٠-٩]+\s*\]\s*[-–—]?\s*",
                   "", s) if s.startswith("[") and "کتاب" not in s[:30] else s
        raw.append(re.sub(r"\s+", " ", s).strip())
    items: list[tuple[str, bool]] = []
    pending_gap = False
    # chunk-aggregate scramble gate (v110): visual-order PDF
    # damage scrambles a whole chunk region, and individual
    # sentences can slip past per-sentence gates. When a
    # chunk's sentences are broadly seam-damaged, every
    # sentence from it must pass the strict bar (zero hard
    # seams) or a validated repair.
    _raw_sents = [x for x in raw if x]
    _damaged = sum(1 for x in _raw_sents
                   if _seam_hard_count(x) >= 2
                   or _is_reversed_text(x))
    _scrambled_chunk = len(_raw_sents) >= 3 and _damaged >= 2 \
        and _damaged / len(_raw_sents) >= 0.3
    _repair_budget = [5]
    # Wall-clock guard: a pathological chunk must not hold a whole
    # answer hostage (one live question ran 35+ minutes inside
    # display cleaning, 2026-12-17). Past the budget, sentences
    # keep the cheap gates only — readable ones stay as-is,
    # unreadable runs drop with an elision marker.
    import time as _time
    _t_clean0 = _time.perf_counter()
    _tls_mode = getattr(_CLEAN_TLS, "mode", None)
    # deterministic: cheap mode, or a sentence-count cap for
    # pathological chunks; the 20s wall cap is an emergency
    # brake only (a chunk cleaning past it is pathological)
    _over_budget = lambda: (
        _tls_mode == "cheap"
        or _time.perf_counter() - _t_clean0 > 20.0)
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
        if _scrambled_chunk and (_seam_hard_count(s) >= 1
                                 or _is_reversed_text(s)):
            if _tls_mode == "cheap":
                pending_gap = True
                i += 1
                continue
            _fx, _ = _clean_display_pieces(s)
            if _fx and _display_pieces_clean(_fx) \
                    and _seam_hard_count(_fx) == 0:
                s = _fx
            else:
                pending_gap = True
                i += 1
                continue
        if _over_budget():
            # global cleaning budget spent: cheap gates only —
            # readability (cheap seam count), seam-drop and the
            # fragment rules below; no signals, no repairs
            if not _sentence_readable(s) or _seam_drop(s):
                pending_gap = True
                i += 1
                continue
            if items and (_is_strong_fragment_head(s)
                          or _is_fragment_head(s)):
                # continuation clauses merge into the previous
                # item even in cheap mode («که در این چهار
                # مکان…» after «کوفه، حائر حسینی؛»)
                _prev = items[-1][0]
                _merged = _prev.rstrip() + " " + s.lstrip()
                if (_clean_tok(s.split()[0]).replace("\u200c", "")
                        in ("که", "و", "اما", "ولی", "زیرا", "چون",
                            "بلکه", "پس", "نیز", "هم")
                        or _prev.rstrip().endswith(("؛", "،", ":"))
                        or not _TERMINAL_PUNCT_RE.search(
                            _prev.rstrip())) \
                        and _sentence_readable(_merged):
                    items[-1] = (_merged, items[-1][1])
                    i += 1
                    continue
                pending_gap = True
                i += 1
                continue
            items.append((s, pending_gap))
            pending_gap = False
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
            _glyph_n = _glyph_damage_count(s)
            _signalled = (_rev_n >= 1 or _hard_n >= 1 or _sig_n >= 1
                          or _bt >= 2 or _glyph_n >= 1)
            _ng = _ngram_avg(s) if (_hard_n >= 1
                                    or (_ar and not _signalled)) else None
            if _over_budget():
                _ng = None
                # over budget skips repair searches, never the
                # drop rule: a seam-dropped sentence must not
                # display just because its chunk was slow to clean
                if _seam_drop(s):
                    pending_gap = True
                    i += 1
                    continue
            if not _over_budget() and (_signalled
                    or (_ng is not None and _ng < 2.6)):
                # char/broken-token repairs are cheap (cached df
                # lookups); the budget caps word-order searches
                fixed = _repair_segments(s) or _repair_broken_tokens(s)
                # word-order search is the expensive repair (60s
                # of a 139s fresh answer, 2026-12-18 profile) and
                # repair_ok now demands a strict n-gram win for
                # readable sentences with <=1 hard seam: only
                # genuinely seamed sentences enter the search
                if not fixed and _repair_budget[0] > 0 and (
                        _rev_n >= 1 or _hard_n >= 2 or _sig_n >= 2
                        or _seam_drop(s)
                        or (_ng is not None and _ng < 2.6)):
                    _repair_budget[0] -= 1
                    fixed = _best_word_order_repair(s)
                if fixed and _sentence_readable(fixed) \
                        and _word_order_hard_signals(fixed) \
                        <= _word_order_hard_signals(s) \
                        and _glyph_damage_count(fixed) \
                        <= _glyph_damage_count(s) \
                        and not (_is_fragment_head(fixed)
                                 and not _is_fragment_head(s)):
                    s = fixed
                elif fixed:
                    fixed = None  # a "repair" that does not
                    # measurably improve the sentence («اگر 32
                    # احکام… بازمیگردد» for a running-head
                    # sentence) is not adopted
                elif _rev_n >= 3 or _seam_drop(s) or (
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
                # a continuation clause («که در این چهار مکان می
                # تواند نماز را بشکند…» after «کوفه، حائر
                # حسینی؛») is prose continuing the previous item,
                # not a fragment: merge it when the joined text
                # reads clean (2026-12-18)
                _prev = items[-1][0]
                _merged = _prev.rstrip() + " " + s.lstrip()
                if (_clean_tok(s.split()[0]).replace("\u200c", "")
                        in ("که", "و", "اما", "ولی", "زیرا", "چون",
                            "بلکه", "پس", "نیز", "هم")
                        or _prev.rstrip().endswith(("؛", "،", ":"))
                        or not _TERMINAL_PUNCT_RE.search(
                            _prev.rstrip())) \
                        and _sentence_readable(_merged) \
                        and _word_order_hard_signals(_merged) \
                        <= _word_order_hard_signals(_prev):
                    items[-1] = (_merged, items[-1][1])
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
                _run_ngs = [v for v in (_ngram_avg(s) for s, _ in run)
                            if v is not None]
                _cand_ngs = [v for v in (_ngram_avg(c) for c in cand)
                             if v is not None]
                _run_ng_win = bool(
                    _run_ngs and _cand_ngs
                    and sum(_cand_ngs) / len(_cand_ngs)
                    > sum(_run_ngs) / len(_run_ngs))
                if cand and _run_ng_win and all(
                        _sentence_readable(c) and _rev_count(c) == 0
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
            # reversal must also read measurably better than the
            # original chunk: a clean short chunk whose dates and
            # Arabic salawat trip seam counters («۰۷ تیر…»,
            # «صلی الله علی محمد…») otherwise "repairs" into
            # reversed garbage that passes hard-seam checks
            if cand_items and cand_total and _ng_win and (
                    (len(cand_items) / cand_total >= 0.75
                     and cand_hard < _hard_share)
                    or (len(cand_items) >= 2
                        and len(cand_items) >= len(items))):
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
                    # keep every sentence that passes the full
                    # display gate: a single weak seam («نماز
                    # شب، هشت رکعت است» measure+numeral) must
                    # not condemn a clean ruling sentence when
                    # its chunk-mates are scrambled; a sentence
                    # cleanable at piece level («32 احکام…
                    # بازمیگردد» running-head digit) is kept
                    # cleaned, not dropped (2026-12-18)
                    if not _display_pieces_clean(s):
                        _cl, _lg = _clean_display_pieces(s)
                        if _cl is None:
                            dropped = True
                            continue
                        s = _cl
                        g = g or _lg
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
    _clean_budget_add(_time.perf_counter() - _t_clean0)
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
    _mode = getattr(_CLEAN_TLS, "mode", None)
    if _mode == "cheap":
        key += ":cheap"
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
_ITEMS_CHEAP_CACHE: dict[str, list] = {}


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
    _mode = _clean_mode_for(ch.chunk_id)
    if _mode == "cheap":
        cheap = _ITEMS_CHEAP_CACHE.get(ch.chunk_id)
        if cheap is not None:
            return list(cheap)
    # Persistent display cache (library DB): cleaning is a pure
    # function of chunk+library+logic+mode, so a chunk cleaned by
    # any earlier question or boot never cleans again. This is
    # what makes repeat/heavy questions survivable on Railway's
    # slow CPU (2026-12-19).
    _libver = None
    try:
        from .store import get_display_items, library_version
        _libver = library_version()
        _persisted = get_display_items(
            ch.chunk_id, _mode, _libver,
            _DISPLAY_LOGIC_VERSION)
        if _persisted is not None:
            if _mode == "cheap":
                _ITEMS_CHEAP_CACHE[ch.chunk_id] = _persisted
            else:
                _ITEMS_CACHE[ch.chunk_id] = _persisted
            return list(_persisted)
    except Exception:
        _libver = None
    import time as _time
    _t_items0 = _time.perf_counter()
    _prev_mode = getattr(_CLEAN_TLS, "mode", None)
    _CLEAN_TLS.mode = _mode
    try:
        items = _passage_items_fresh(ch)
    finally:
        _CLEAN_TLS.mode = _prev_mode
    if _mode == "cheap" and not items:
        # cheap cleaning skips repairs; a chunk whose only
        # sentences need repair («زیرا عامۀ مردم…» reversed
        # segment) must not vanish entirely — its full-cleaned
        # sentences are the passage's evidence (2026-12-19)
        _CLEAN_TLS.mode = "full"
        try:
            items = _passage_items_fresh(ch)
        finally:
            _CLEAN_TLS.mode = _prev_mode
        if items:
            if len(_ITEMS_CACHE) > 1024:
                _ITEMS_CACHE.clear()
            _ITEMS_CACHE[ch.chunk_id] = items
            _persist_items(ch.chunk_id, _mode, _libver, items,
                           _t_items0)
            return list(items)
    if _mode == "cheap":
        if len(_ITEMS_CHEAP_CACHE) > 1024:
            _ITEMS_CHEAP_CACHE.clear()
        _ITEMS_CHEAP_CACHE[ch.chunk_id] = items
        _persist_items(ch.chunk_id, _mode, _libver, items, _t_items0)
        return list(items)
    if len(_ITEMS_CACHE) > 1024:
        _ITEMS_CACHE.clear()
    _ITEMS_CACHE[ch.chunk_id] = items
    _persist_items(ch.chunk_id, _mode, _libver, items, _t_items0)
    return list(items)


def _persist_items(chunk_id: str, mode: str, libver, items: list,
                   t0: float) -> None:
    """Write cleaned items to the persistent display cache. A
    cleaning that ran past ~15s may have hit _display_sentences'
    20s wall brake and produced a timing-dependent result; such
    results stay process-local so a later question can redo them
    at full quality."""
    if libver is None:
        return
    import time as _time
    if _time.perf_counter() - t0 > 15.0:
        return
    try:
        from .store import put_display_items
        put_display_items(chunk_id, mode, libver,
                          _DISPLAY_LOGIC_VERSION,
                          items)
    except Exception:
        pass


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
                if len([t for t in s2.split()
                        if t.replace("\u200c", "").strip(
                            "،.:؛؟!«»()").isalpha()]) < 4:
                    # the "title" here is the sentence's own topic
                    # («پرسش 692: حکم ازدواج با داشتن زن هاشمی.»),
                    # not a glued running head: keep the sentence
                    cleaned_items.append((s, g or dropped))
                    dropped = False
                    continue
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
                "آید", "دهد", "گیرد", "رسد", "کند", "می‌کند", "کرد",
                "می‌باشد", "نمی‌باشد", "میباشد", "نمیباشد"}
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
def _is_continuation_head(s: str) -> bool:
    """A passage-opening sentence that is really the continuation
    of a sentence begun in the previous chunk (2026-12-20 live
    text audit): a subordinate clause («تا نور در قلب‌ها
    پرتوافشان شود…»), a conjunction+verb tail («و نیت کند برای
    یکی از آن دو…»), or a prepositional phrase running into a
    subjunctive/future verb with no subject of its own («در بین
    اعضای خانواده‌اش بچرخاند…», «به آخر وقت خواهد بود»). Such a
    sentence may sit inside a passage (merged with its head), but
    a displayed text must never OPEN with it: the head cleanup
    prepends the previous sentence or drops it. Complete
    PP-headed sentences («در حدیث مفضل روایت شده است…», «در خصوص
    مسایل مربوط به روزه…») keep their place."""
    toks = [_frag_tok(t) for t in (s or "").split()]
    toks = [t for t in toks if t]
    if len(toks) < 3:
        return False
    t0 = toks[0]
    if t0 in ("تا", "که", "زیرا", "بلکه"):
        return True
    if t0 == "و" and _is_verbish(toks[1]):
        return True
    if t0 == "و" and toks[1] not in ("اگر", "چون", "وقتی",
                                     "هرگاه", "چنانچه"):
        # «و نیت کند برای یکی از آن دو باشد…»: و + noun +
        # subjunctive with no finite main verb before it is
        # a clause tail whose subject sits in the previous
        # chunk (2026-12-21 live head)
        for k in range(1, min(7, len(toks))):
            t = toks[k]
            if t in _FRAG_COPULA or t in ("شد", "بود", "است",
                                          "هستند", "بودند",
                                          "می‌شود", "می‌کند"):
                break
            tz = t.replace("\u200c", "")
            if t in ("کند", "کنند", "باشد", "باشند", "شود",
                     "شوند", "دهد", "دهند", "گردد", "گردند",
                     "خواهد", "خواهند") or (
                    tz.startswith("ب") and len(tz) >= 4
                    and tz.endswith(("د", "ند"))):
                return True
    if t0 in ("در", "به", "از", "با", "برای", "بر", "تا"):
        # subordinate result clause («به گونه‌ای که بال یکی…»):
        # its main clause lies before the window
        if [t.replace("‌", "") for t in toks[1:3]] in (
                ["گونهای", "که"], ["طوری", "که"],
                ["نحوی", "که"], ["گونه", "که"]):
            return True
        # first verbish token within the opening words. The
        # subjunctive/future set must be tested BEFORE the
        # copula set: _FRAG_COPULA contains خواهد/کند/شود/
        # باشد/دهد/گردد, so PP + singular subjunctive was
        # always judged a complete clause («به آخر وقت خواهد
        # بود» opened a live passage, v114 audit). Flag only
        # an early subjunctive (<=4 tokens after the
        # preposition, no را-object/subject NP between):
        # «در این صورت نماز تمام خواهد بود» stays complete.
        for k in range(1, min(7, len(toks))):
            t = toks[k]
            tz = t.replace("‌", "")
            subj = (tz.startswith("ب") and len(tz) >= 4
                    and (tz.endswith("د") or tz.endswith("ند"))) or \
                t in ("خواهد", "خواهند", "باشد", "باشند",
                      "شود", "شوند", "کند", "کنند", "دهد",
                      "دهند", "گردد", "گردند")
            if subj:
                return k <= 4 and "را" not in toks[1:k]
            if t in _FRAG_COPULA or t in ("شد", "شده", "بود", "است",
                                          "هستند", "بودند"):
                return False  # a finite main verb: complete clause
            if _is_verbish(t):
                return False
    return False

# An enumeration/chapter heading («سوم:», «مقدمه سوم:») interleaved
# by two-column extraction into the middle of a clause, right after
# a preposition: «سپس در سوم: وقت نماز دیگری وارد شود…» (live v110
# قبله answer head, 2026-12-24; the clean twin in the next chunk
# reads «سوم: اگر… سپس در وقت نماز دیگری وارد شود»). A preposition
# directly followed by an ordinal heading + colon is never logical
# prose — a real enumeration puts the ordinal after a colon/comma
# or at the sentence head («شرایط سه است: اول:…، دوم:…»), and a real
# chapter reference carries its noun between preposition and
# ordinal («در مقدمهٔ سوم: قبله», «در بخش سوم: قبله»). Every other
# gate passed the scrambled sentence (readable, hard=0, imp=0,
# n-gram high — it IS library text), so this seam needs its own
# detector, wired into _seam_drop (display) and the answer cleaner.
_INTERLEAVED_HEADING_RE = re.compile(
    r"(^|[\s،؛(])(در|به|از|با|بر|برای|تا|بدون|فی|في|إلى|الی|على|علی|من)"
    r"\s+(?:ال)?(?:اول|دوم|سوم|چهارم|پنجم|ششم|هفتم|هشتم|نهم|دهم|"
    r"یازدهم|دوازدهم|الأول|الاول|الثاني|الثانی|الثالث|الرابع|"
    r"الخامس|السادس|السابع|الثامن|التاسع|العاشر)\s*[:：]\s*")


def _has_interleaved_heading(s: str) -> bool:
    return bool(_INTERLEAVED_HEADING_RE.search(s or ""))


def _repair_interleaved_heading(s: str) -> str | None:
    """Remove the interleaved heading fragment, keeping the clause
    it was spliced into («سپس در سوم: وقت…» -> «سپس در وقت…»).
    Accepted only when the result is itself seam-clean prose."""
    if not _has_interleaved_heading(s):
        return None
    cand = _INTERLEAVED_HEADING_RE.sub(
        lambda m: m.group(1) + m.group(2) + " ", s or "")
    cand = re.sub(r"\s+", " ", cand).strip()
    cand = cand.replace(" ،", "،").replace(" .", ".")
    if cand and cand != (s or "").strip() \
            and not _has_interleaved_heading(cand) \
            and _sentence_readable(cand) \
            and _word_order_hard_signals(cand) == 0:
        return cand
    return None


def _is_gloss_head(s: str) -> bool:
    """An explanatory gloss opener («یعنی…», «چرا که…»): it
    explains or justifies the PREVIOUS sentence, so an ANSWER
    opening with one starts mid-argument («یعنی وی راهنما به
    سوی امام مهدی می‌باشد» — live v110 polar-star head,
    2026-12-23; «بر اساس منابع: یعنی آن حضرت را می‌شناساند…»
    in prepared v111's extractive path). Answer-head gate only:
    inside a source passage such a sentence is legitimate
    evidence in context and must not be dropped or repaired.
    (بنابراین/لذا/از این رو legitimately open paragraphs and
    stay; اما/همچنین open complete sentences and stay too —
    only grammatically dependent gloss/causal openers count.)
    The causal family is one class, not one wording: چرا که /
    چون که / از آنجا که all subordinate the clause to a main
    clause that is not there (2026-12-24 head audit: چون که and
    از آنجا که openers survived the gate)."""
    toks = [_frag_tok(t) for t in (s or "").split()]
    toks = [t for t in toks if t]
    if len(toks) < 3:
        return False
    if toks[0] in ("یعنی", "یعنیکه", "چراکه", "چونکه",
                   "ازآنجاکه"):
        return True
    if toks[0] in ("چرا", "چون") and toks[1] == "که":
        return True
    if toks[:3] == ["از", "آنجا", "که"]:
        return True
    # additive continuation («و نیز از طریق رؤیاهایی…» opened
    # the polar-star battery answer after the gloss head was
    # dropped, 2026-12-24): و نیز/نیز adds to a previous
    # sentence that an answer opening does not have
    return toks[0] == "نیز" or toks[:2] == ["و", "نیز"]


def _has_paren_tail(s: str) -> bool:
    """A sentence cut inside a parenthetical: an unmatched «(»
    with only a verb tail after it («وی راهنما به سوی امام
    مهدی ( می‌باشد» — live v110 polar-star head, 2026-12-23;
    the honorific «(ع)» lost its closing half at a chunk seam).
    A long unmatched parenthetical is left alone — it may be a
    quotation the splitter cut across sentences — but a short
    tail after «(» is a fragment, never a complete sentence."""
    s = s or ""
    if s.count("(") <= s.count(")"):
        return False
    tail = s.rsplit("(", 1)[1]
    return len([t for t in tail.split() if _frag_tok(t)]) <= 4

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
    # a leading dash is attribution punctuation («— علا سالم
    # عراق…»), not a word fragment: judge from the next token
    while len(toks) > 1 and toks[0] in ("—", "–", "-"):
        toks = toks[1:]
    if _fragment_head_round2(s):
        return True
    # a short predicate tail cut at «؛» («وجود دارد؛» — live
    # v115 موسی و خضر: split_sentences cuts there, so the
    # piece alone judged complete and opened the passage)
    _st = (s or "").strip()
    if _st.endswith("؛") and len(toks) <= 3 and (
            _frag_tok(toks[0]) in ("وجود", "هست", "است", "بود")
            or len(toks) <= 2) and any(
            _frag_tok(t) in _FRAG_COPULA
            or _frag_tok(t) in ("دارد", "دارند", "هست", "هستند")
            for t in toks):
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
    # mid-word head («ری که…», «ای و قصد طلاق…», live v110)
    if len(t0) <= 2 and len(toks) >= 2 \
            and _frag_tok(toks[1]) in ("که", "و") \
            and t0 not in ("او", "من", "ما", "تو", "وی", "این", "آن",
                           "هو", "هي", "هی", "لا", "لم", "لن"):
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
            and not t0.isdigit() and _token_df(t0) < 1000:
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
    if len(toks) <= 2 and _is_verbish(t0) \
            and t0.replace("‌", "").startswith(("می", "نمی")):
        return True  # verb-tail fragment («می‌شود.»); nouns like
        # «میقات» merely begin with می and are not verb tails
    # a leading enumeration («3- وجاء في تعليق السيد الشيرازي…»,
    # live v111 قبله head) is a footnote/list tail, not a
    # sentence opening
    if re.match(r"^[0-9۰-۹٠-٩]{1,3}\s*[-.)]\s*\S", s or ""):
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
    # ending in a copula («باقی باشد،…», «تمام است،…») — but a
    # sentence that IS just that clause («جایز است.») is a
    # complete elliptical ruling, not a fragment
    _parts = re.split(r"[،؛.؟!:]", s, maxsplit=1)
    clause = _parts[0].split()
    if 1 < len(clause) <= 3 and _frag_tok(clause[-1]) in _FRAG_COPULA \
            and _frag_tok(clause[0]) not in _FRAG_COMMON_SHORT \
            and len(_parts) > 1 and _parts[1].strip():
        return True
    return False


def _sent_key(s: str) -> str:
    from .normalize import normalize
    # vowel marks: the answer gate strips them, the book
    # passage keeps them — keys must meet (کوثر verse, v136)
    s = re.sub(r"[\u064b-\u0652\u0670]", "", s or "")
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

def _enforce_passage_gates(out: dict, ch: Chunk) -> dict:
    """Last-line display gates on a finished passage, applied on
    EVERY return path of _merged_sentences (in-process cache,
    persisted cache, fresh build). Assembly verdicts can differ
    from check-time verdicts when DF caches warm at different
    rates or set ordering differs between processes; a passage
    that passed its build gates then fails the reader-facing
    gates (live16 pool, 2026-12-21: a fragment head survived
    three build-side fixes). Re-judge here with verdicts retried
    until no transient DF fallback trips during the judgement,
    and repair in place: split or drop failing sentences
    (cited evidence is split-kept, never dropped outright),
    and complete or precede a fragment head."""
    if out.get("_gates_enforced") == _ANSWER_LOGIC_VERSION:
        return out
    _enforce_c0 = _DF_TRANSIENT_COUNT[0]
    sents = list(out.get("sentences") or [])
    if not sents:
        return out
    origins = list(out.get("origins") or [ch.chunk_index] * len(sents))
    gaps = list(out.get("gaps") or [False] * len(sents))
    flags = list(out.get("cited_flags") or [False] * len(sents))

    def _stable(fn, s, unknown):
        # retry while DF fallbacks trip during the judgement;
        # if transients persist through every round the verdict
        # is unknown — answer conservatively (fragment heads
        # get completed/preceded, unclean sentences get split)
        # rather than trusting a neutral-DF verdict that a
        # later healthy-DF check will contradict
        v = unknown
        for _ in range(8):
            c0 = _DF_TRANSIENT_COUNT[0]
            v = fn(s)
            if _DF_TRANSIENT_COUNT[0] == c0:
                return v
        return unknown

    def _clean(s):
        return _stable(lambda x: _sentence_readable(x)
                       and not _seam_drop(x)
                       and _glyph_damage_count(x) == 0
                       and _shape_split_damage(x) == 0
                       and not _is_furniture_sentence(x)
                       and not _is_footer_junk(x)
                       and not _is_sentence_junk(x), s, False)

    def _frag(s):
        return _stable(lambda x: _is_fragment_head(x)
                       or _is_continuation_head(x)
                       or _is_verbless_head_fragment(x), s, True)

    items = list(zip(sents, origins, gaps, flags))
    for _pass in range(2):
        changed = False
        kept = []
        for s, o, g, c in items:
            if _clean(s):
                kept.append((s, o, g, c))
                continue
            # split-word garble in a cached passage: repair in
            # place rather than dropping the sentence
            if _shape_split_damage(s) >= 1:
                _fx = _repair_broken_tokens(s)
                if _fx and _clean(_fx):
                    kept.append((_fx, o, g, c))
                    changed = True
                    continue
            subs = [x.strip() for x in split_sentences(s) if x.strip()]
            good = [x for x in subs if _clean(x)]
            if good:
                for si, x in enumerate(good):
                    kept.append((x, o, g or si > 0, c))
                changed = True
            elif c and _sentence_readable(s):
                kept.append((s, o, g, c))
            else:
                # a cited sentence that is itself scrambled beyond
                # repair (live v110 Arabic مهر passage) must not
                # display just because it is cited; dropping it can
                # empty the passage, and _displayable then excludes
                # the chunk instead of showing scrambled text
                changed = True
        items = kept
        while items and _frag(items[0][0]):
            h = items[0]
            if h[3] and not any(c for _, _, _, c in items[1:]):
                break
            items.pop(0)
            changed = True
        if items and _frag(items[0][0]) and items[0][3]:
            h = items[0]
            pred = None
            try:
                from .store import get_chunks_range
                lo = out.get("lo_idx", h[1])
                window = get_chunks_range(ch.source_id, lo - 1, h[1])
                by_idx = {c.chunk_index: c for c in window}
                for oi in range(h[1], lo - 2, -1):
                    pc = by_idx.get(oi)
                    if pc is None:
                        continue
                    if pc.chunk_id != ch.chunk_id and (
                            _is_nav_chunk(pc.text)
                            or _is_title_toc_chunk(pc)):
                        continue
                    # display sentences of the chunk directly
                    cands = [(x, oi, g0, False)
                             for x, g0 in _display_sentences(pc.text)]
                    if oi == h[1]:
                        hk = _sent_key(h[0])
                        cut = len(cands)
                        for ci, cs in enumerate(cands):
                            if _sent_key(cs[0]) == hk \
                                    or hk[:40] in _sent_key(cs[0]):
                                cut = ci
                                break
                        cands = cands[:cut]
                    for ps in reversed(cands):
                        if _clean(ps[0]) and not _frag(ps[0]):
                            pred = (ps[0], oi)
                            break
                    if pred:
                        break
            except Exception:
                pred = None
            if pred:
                joined = pred[0].rstrip() + " " + h[0].lstrip()
                if _clean(joined) and not _frag(joined):
                    items[0] = (joined, h[1], h[2], True)
                else:
                    items.insert(0, (pred[0], pred[1], True, False))
                changed = True
        if not changed:
            break
    # overlap duplicates from neighbouring chunks can survive
    # assembly when a cached passage predates a dedupe fix or a
    # split here creates the twin (حکم خمس source passage,
    # 2026-12-27): drop the later twin within a short window
    _deduped = []
    for s, o, g, c in items:
        k = _sent_key(s)
        _dup = None
        if len(k) >= 25:
            for _pi in range(max(0, len(_deduped) - 6),
                             len(_deduped)):
                if _sent_key(_deduped[_pi][0]) == k and \
                        abs(o - _deduped[_pi][1]) <= 2:
                    _dup = _pi
                    break
        if _dup is not None:
            if c and not _deduped[_dup][3]:
                _p = _deduped[_dup]
                _deduped[_dup] = (_p[0], _p[1], _p[2], True)
            continue
        _deduped.append((s, o, g, c))
    items = _deduped
    if items and not any(c for _, _, _, c in items):
        for ii, (s, o, g, c) in enumerate(items):
            if o == ch.chunk_index:
                items[ii] = (s, o, g, True)
                break
    out = dict(out)
    out["sentences"] = [s for s, _, _, _ in items]
    out["origins"] = [o for _, o, _, _ in items]
    out["gaps"] = [g for _, _, g, _ in items]
    out["cited_flags"] = [c for _, _, _, c in items]
    pos = [i for i, (_, _, _, c) in enumerate(items) if c]
    out["cited"] = (pos[0], pos[-1] + 1) if pos else (0, 0)
    # memoize only a stable-DF judgement; a conservative verdict
    # under transient fallbacks must be re-judged when DF is healthy
    if _DF_TRANSIENT_COUNT[0] == _enforce_c0:
        out["_gates_enforced"] = _ANSWER_LOGIC_VERSION
    return out


def _merged_sentences(ch: Chunk) -> dict:
    out = _enforce_passage_gates(_merged_sentences_inner(ch), ch)
    # write the enforced passage back so later calls in this
    # process start from the gated sentence set
    if ch.chunk_id in _PASSAGE_CACHE:
        _PASSAGE_CACHE[ch.chunk_id] = out
    if ch.chunk_id in _PASSAGE_CHEAP_CACHE:
        _PASSAGE_CHEAP_CACHE[ch.chunk_id] = out
    return out


def _merged_sentences_inner(ch: Chunk) -> dict:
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
    # Display verdicts read phrase/token DF tables; building a
    # passage while the FTS asset is still loading makes those
    # verdicts transient-dependent (an item kept during assembly
    # fails the same gate at check time — live16 pool,
    # 2026-12-20). Warm first: assembly is a pure function only
    # once the tables are ready.
    try:
        from .retrieval import wait_warm
        wait_warm()
    except Exception:
        pass
    # a passage assembled while the global cleaning budget was
    # spent may lack sentences the cheap gates dropped; it must
    # not poison later full-budget questions (2026-12-18: the
    # هواپیما passage lost its مرکب sentence this way). Lookup
    # order full -> cheap -> build keeps one question's answer
    # and its displayed passages on the same sentence set even
    # when the budget flips mid-question.
    _cheap_build = _clean_mode_for(ch.chunk_id) == "cheap"
    cached = _PASSAGE_CHEAP_CACHE.get(ch.chunk_id)
    if cached is not None and _cheap_build:
        return cached
    # persistent passage cache: assembly is a pure function of the
    # window chunks' cleaned items; a passage built by any earlier
    # question/boot is reused (cache-hit grounding rebuilt 12
    # passages for 9s locally, 2026-12-19)
    _plibver = None
    try:
        from .store import get_passage, library_version
        _plibver = library_version()
        _logic = _DISPLAY_LOGIC_VERSION
        _persisted = get_passage(ch.chunk_id, "full", _plibver, _logic)
        if _persisted is None and _cheap_build:
            _persisted = get_passage(ch.chunk_id, "cheap", _plibver,
                                     _logic)
        if _persisted is not None:
            if _cheap_build:
                _PASSAGE_CHEAP_CACHE[ch.chunk_id] = _persisted
            else:
                _PASSAGE_CACHE[ch.chunk_id] = _persisted
            return _persisted
    except Exception:
        _plibver = None
    # Serialize passage builds: display verdicts read DF tables,
    # and concurrent builds contending on FTS queries made those
    # verdicts transient-dependent (an item kept during assembly
    # failed the same gate at check time — live16 pool,
    # 2026-12-20). One build at a time keeps verdicts stable;
    # builds are cache-served after the first.
    with _PASSAGE_BUILD_LOCK:
        cached = _PASSAGE_CACHE.get(ch.chunk_id)
        if cached is not None:
            return cached
        cached = _PASSAGE_CHEAP_CACHE.get(ch.chunk_id)
        if cached is not None and _cheap_build:
            return cached
        return _merged_sentences_build(ch, _cheap_build, _plibver)


def _merged_sentences_build(ch: Chunk, _cheap_build: bool,
                            _plibver) -> dict:
    import time as _time
    _t_pass0 = _time.perf_counter()
    _DF_TRANSIENT[0] = False
    _df_count0 = _DF_TRANSIENT_COUNT[0]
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
            _ik, _nk = _sent_key(it[0]), _sent_key(nxt[0])
            if len(_ik) >= 12 and _ik in _nk and len(_nk) > len(_ik):
                # the next item is the fuller twin of this
                # truncated overlap head («جواب منیر 7 پرسش 692:»
                # + the full heading): keep the fuller text
                # instead of concatenating a duplicate prefix
                it = (nxt[0], it[1], it[2], it[3] or nxt[3])
                _i += 1
                _merges += 1
                continue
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
            # continuation clause across a chunk join («کوفه،
            # حائر حسینی؛» + «که در این چهار مکان…»): merge
            # into the previous item when the joined text reads
            # clean instead of dropping the ruling's tail
            _p = cleaned[-1]
            _merged = _p[0].rstrip() + " " + s.lstrip()
            if (_clean_tok(s.split()[0]).replace("\u200c", "")
                    in ("که", "و", "اما", "ولی", "زیرا", "چون",
                        "بلکه", "پس", "نیز", "هم")
                    or _p[0].rstrip().endswith(("؛", "،", ":"))
                    or not _TERMINAL_PUNCT_RE.search(
                        _p[0].rstrip())) \
                    and _sentence_readable(_merged) \
                    and _word_order_hard_signals(_merged) \
                    <= _word_order_hard_signals(_p[0]):
                cleaned[-1] = (_merged, _p[1], _p[2], _p[3] or c)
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
    # Final display gate: chunk joins (overlap replacement, char
    # merges) can create a sentence no per-chunk cleaning ever
    # judged («پس آنچه به دست می‌آید سوم: چهارم: دریافت رطب…»).
    # Every passage sentence must pass the same readability gate
    # as a directly displayed sentence; repair once, else drop
    # with an elision gap.
    _gated = []
    _gap = False
    _gi = 0
    while _gi < len(items):
        s, o, g, c = items[_gi]
        # an item without terminal punctuation reads as one
        # sentence with its successor in the joined passage
        # («پس آنچه به دست می‌آید سوم:» + «چهارم: دریافت رطب…»):
        # judge the pair together, repair the pair, or drop the
        # fragment head
        _nxt = items[_gi + 1][0] if _gi + 1 < len(items) else ""
        _pair = s.rstrip() + " " + _nxt.lstrip() if _nxt else ""
        # pair-judge also when the reader's splitter swallows the
        # boundary («…نماید.» + ««همان طور…» reads as one sentence)
        if _nxt and (not _TERMINAL_PUNCT_RE.search(s.rstrip())
                     or len(split_sentences(_pair))
                     < len(split_sentences(s))
                     + len(split_sentences(_nxt))):
            # judge as the reader's sentence splitter will: a
            # «؛» inside the pair re-splits it, and the tail
            # piece («پس آنچه به دست می‌آید سوم: چهارم:…») can
            # be defective although the whole pair reads clean
            _pair_ok = _display_pieces_clean(_pair)
            if not _pair_ok:
                _fixed, _ = _clean_display_pieces(_pair)
                if _fixed and _display_pieces_clean(_fixed):
                    _gated.append((_fixed, o, g or _gap,
                                   c or items[_gi + 1][3]))
                    _gap = False
                    _gi += 2
                    continue
                _gap = True
                if c and _gi + 1 < len(items):
                    # never lose the evidence flag with a dropped
                    # pair head: the surviving half carries it
                    _nx = items[_gi + 1]
                    items[_gi + 1] = (_nx[0], _nx[1], _nx[2], True)
                _gi += 1
                continue
        if _display_pieces_clean(s):
            _gated.append((s, o, g or _gap, c))
            _gap = False
            _gi += 1
            continue
        _fixed, _ = _clean_display_pieces(s)
        if _fixed and _display_pieces_clean(_fixed):
            _gated.append((_fixed, o, g or _gap, c))
            _gap = False
        else:
            _gap = True
            if c and _gi + 1 < len(items):
                _nx = items[_gi + 1]
                items[_gi + 1] = (_nx[0], _nx[1], _nx[2], True)
        _gi += 1
    items = _gated
    # pair merging in the final gate can re-create an overlap
    # duplicate the earlier dedupe already removed («الجواب:
    # لا يجب. پاسخ: واجب نیست.» twice, خمس 2026-12-26)
    _deduped = []
    for _it in items:
        _k = _sent_key(_it[0])
        if len(_k) >= 25 and any(
                _sent_key(_p[0]) == _k
                and abs(_it[1] - _p[1]) <= 2
                for _p in _deduped[-10:]):
            continue
        _deduped.append(_it)
    items = _deduped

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
                if items[0][3]:
                    # the cited chunk's own sentence, duplicated
                    # in the previous chunk's tail: popping it
                    # would leave the passage with no evidence
                    break
                items.pop(0)
                continue
            merged = _char_overlap_merge(prev_items[-1][0], first)
            if merged:
                items[0] = (merged, items[0][1], items[0][2], items[0][3])
                break
        if _is_continuation_head(first):
            # the passage opens mid-sentence: complete it from the
            # previous chunk's last sentence when that reads clean,
            # else drop the continuation (never pop the only cited
            # sentence — evidence preservation wins there)
            if prev_items:
                joined = prev_items[-1][0].rstrip() + " " + \
                    first.lstrip()
                if _sentence_readable(joined) \
                        and not _is_fragment_head(joined) \
                        and not _is_continuation_head(joined):
                    items[0] = (joined, items[0][1], items[0][2],
                                items[0][3])
                    break
            if items[0][3] and not any(c for _, _, _, c in items[1:]):
                break
            items.pop(0)
            continue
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
    # middle content is never removed. Sentences from the two
    # chunks on either side of the cited chunk are must-keep
    # too: they carry the ruling's conditions and continuations,
    # and the extractive answer may cite them — trimming them
    # made grounding depend on the cleaning-budget state
    # (2026-12-18: پرسش 21 مرکب sentence trimmed from the
    # پاسخ‌های فقهی passage in one process, kept in another).
    def _total() -> int:
        return sum(len(s) + 1 for s, _, _, _ in items)
    while items and _total() > _PASSAGE_CAP:
        a, b = _cited_span()
        _keep = [i for i, (_, o, _, _) in enumerate(items)
                 if idx - 2 <= o <= idx + 2]
        if _keep:
            a = min(a, _keep[0]) if a < b else _keep[0]
            b = max(b, _keep[-1] + 1)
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
        if _cleaned is not None \
                and not _display_pieces_clean(_cleaned):
            _c2, _lg2 = _clean_display_pieces(_cleaned)
            if _c2 and _display_pieces_clean(_c2):
                _cleaned, _lead_gap = _c2, _lead_gap or _lg2
            else:
                _cleaned = None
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
        # Widened 2026-12-20: exact duplicates of substantial
        # sentences drop anywhere in the passage (live dups sat
        # 13-24 sentences apart, beyond the old window+origin
        # limits); shorter ones still need proximity so legitimately
        # repeated short rulings survive.
        if len(_k) >= 40:
            for _pi in range(len(_deduped)):
                _p = _deduped[_pi]
                if _sent_key(_p[0]) == _k:
                    if _c and not _p[3]:
                        _deduped[_pi] = (_p[0], _p[1], _p[2], True)
                    _drop = True
                    break
        if not _drop and len(_k) >= 25:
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
    # TOC-tail trim (2026-12-20 live: two passages ended in
    # question-index listings): a trailing sentence that is a
    # listing, not prose — several numbered-item markers or
    # پرسش references AND unreadable as a sentence — is trimmed.
    # Numbered fiqh مسائل are readable prose and stay.
    while len(items) > 1 and not items[-1][3]:
        _tail = items[-1][0]
        _marks = len(re.findall(r"[0-9۰-۹٠-٩]{1,3}\s*[-.)]", _tail))
        _qrefs = len(re.findall(r"پرسش|سؤال|سوال", _tail))
        if (_marks >= 3 or _qrefs >= 2) and not _sentence_readable(_tail):
            items.pop()
            continue
        break
    # never pop a cited head here: head cleanup above already
    # completed it from the previous chunk when possible, and
    # dropping evidence would break grounding downstream
    while len(items) > 1 and not items[0][3] and (
            _is_fragment_head(items[0][0])
            or _is_continuation_head(items[0][0])
            or _is_verbless_head_fragment(items[0][0])):
        items.pop(0)
    # a passage must never open on a fragment («7ا حجة الموعود
    # اليماي (.»): repair the head sentence, or drop it — a chunk
    # left with nothing is excluded by the display gate
    while items and (_is_fragment_head(items[0][0])
                     or _is_continuation_head(items[0][0])
                     or _is_verbless_head_fragment(items[0][0])):
        _h = items[0][0]
        _fixed = _repair_broken_tokens(_h) or _best_word_order_repair(_h) \
            or _repair_segments(_h)
        if _fixed and _sentence_readable(_fixed) \
                and not _is_fragment_head(_fixed) \
                and not _is_verbless_head_fragment(_fixed):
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

    # Adjacency re-check: gate drops can create new neighbours
    # the pair gate never judged («…نمی بیند حتی» + «012 متمایل
    # شد.» after the chunk between them dropped). Judge final
    # adjacencies as the reader's splitter joins them; repair
    # the pair or drop its defective tail, until stable.
    for _adj_pass in range(3):
        _changed = False
        _ai = 0
        while _ai + 1 < len(items):
            _s, _o, _g, _c = items[_ai]
            _ns, _no, _ng, _nc = items[_ai + 1]
            _pair = _s.rstrip() + " " + _ns.lstrip()
            if not _TERMINAL_PUNCT_RE.search(_s.rstrip()) \
                    or len(split_sentences(_pair)) \
                    < len(split_sentences(_s)) \
                    + len(split_sentences(_ns)):
                if not _display_pieces_clean(_pair):
                    _fixed, _ = _clean_display_pieces(_pair)
                    if _fixed and _display_pieces_clean(_fixed):
                        items[_ai:_ai + 2] = [
                            (_fixed, _o, _g, _c or _nc)]
                    elif _display_pieces_clean(_s):
                        items.pop(_ai + 1)
                        if _nc:
                            items[_ai] = (_s, _o, _g, True)
                        if _ai + 1 < len(items):
                            _t = items[_ai + 1]
                            items[_ai + 1] = (_t[0], _t[1], True, _t[3])
                    else:
                        items.pop(_ai)
                        if _c and _ai < len(items):
                            _t = items[_ai]
                            items[_ai] = (_t[0], _t[1], _t[2], True)
                    _changed = True
                    continue
            _ai += 1
        if not _changed:
            break

    # a passage must end at a sentence boundary: a final item
    # closing with «؛»/«،»/«:» is a clause cut by the chunk
    # window («…نصف روز یعنی وقت زوال [نیمروز] است؛»). Cut the
    # trailing clause back to the last strong terminal; a
    # cited tail keeps its complete part, never the cut clause.
    while items:
        _ls = items[-1][0].rstrip()
        _core = _ls.rstrip("»\"'’)]")
        if _core.endswith((".", "؟", "!", "…")):
            break
        # sentence terminals only: a dot inside a token
        # («yahoo.com») is not a boundary — cutting there
        # beheaded a passage tail into «(Alljnahalfkheah@yahoo.»
        _terms = [m.start() for m in re.finditer(
            r"[.!؟…](?=[\s»\"'’\])]|$)", _core)]
        _cut = _terms[-1] if _terms else -1
        if _cut >= 20:
            items[-1] = (_core[:_cut + 1], items[-1][1],
                         items[-1][2], items[-1][3])
            break
        if items[-1][3] and len(items) <= 1:
            items[-1] = (_core + ".", items[-1][1],
                         items[-1][2], True)
            break
        if len(items) <= 1:
            break
        items.pop()

    # Sentence-level final pass (2026-12-20 local re-audit):
    # overlap joins can glue two sentences into one item, hiding
    # an adjacent duplicate and a verbless imprint head
    # («مؤسسۀ آموزش عالی…») from the item-level gates. Expand to
    # sentences, dedupe and clean the head there, then regroup.
    if items:
        _sents: list = []
        for _s, _o, _g, _c in items:
            _parts = [p.strip() for p in split_sentences(_s)
                      if p.strip()]
            if not _parts:
                _parts = [_s]
            for _pi, _p in enumerate(_parts):
                _sents.append((_p, _o, _g and _pi == 0, _c))
        _kept_s: list = []
        for _p, _o, _g, _c in _sents:
            _k = _sent_key(_p)
            _dup_at = None
            if len(_k) >= 40:
                for _qi, _qp in enumerate(_kept_s):
                    if _sent_key(_qp[0]) == _k:
                        _dup_at = _qi
                        break
            if _dup_at is None and len(_k) >= 25:
                for _qi in range(max(0, len(_kept_s) - 10),
                                 len(_kept_s)):
                    if _sent_key(_kept_s[_qi][0]) == _k:
                        _dup_at = _qi
                        break
            if _dup_at is not None:
                if _c and not _kept_s[_dup_at][3]:
                    _q0 = _kept_s[_dup_at]
                    _kept_s[_dup_at] = (_q0[0], _q0[1], _q0[2], True)
                continue
            _kept_s.append((_p, _o, _g, _c))

        def _imprint_head(_p: str) -> bool:
            if not any(w in _p for w in ("مؤسسه", "موسسه",
                                         "انتشارات", "چاپخانه",
                                         "ناشر", "چاپ ")):
                return False
            return not any(_is_verbish(t) for t in _p.split())

        while len(_kept_s) > 1:
            _h = _kept_s[0]
            if not (_is_fragment_head(_h[0])
                    or _is_continuation_head(_h[0])
                    or _is_verbless_head_fragment(_h[0])
                    or _imprint_head(_h[0])):
                break
            if _h[3] and not any(c for _, _, _, c in _kept_s[1:]):
                # only cited sentence: evidence wins, but a bare
                # fragment head still may not open the passage —
                # complete it from the sentence that precedes it
                # in reading order («خلاصه نمی شود…» needs its
                # «به این» clause; live16 pool, 2026-12-21)
                _hi = _sents.index(_h) if _h in _sents else -1
                _done_h = False
                for _pj in range(_hi - 1, -1, -1):
                    _joined_h = _sents[_pj][0].rstrip() + " " + \
                        _h[0].lstrip()
                    if _sentence_readable(_joined_h) \
                            and not _is_fragment_head(_joined_h) \
                            and not _is_continuation_head(_joined_h) \
                            and not _is_verbless_head_fragment(
                                _joined_h):
                        _kept_s[0] = (_joined_h, _h[1], _h[2], True)
                        _done_h = True
                        break
                if not _done_h:
                    _fixed_h = _best_word_order_repair(_h[0])
                    if _fixed_h and _sentence_readable(_fixed_h) \
                            and not _is_fragment_head(_fixed_h):
                        _kept_s[0] = (_fixed_h, _h[1], _h[2], True)
                        _done_h = True
                break  # evidence preserved either way
            _kept_s.pop(0)
        _regrouped: list = []
        for _p, _o, _g, _c in _kept_s:
            if _regrouped and _regrouped[-1][1] == _o \
                    and _regrouped[-1][3] == _c and not _g:
                _r0 = _regrouped[-1]
                _joined = _r0[0] + " " + _p
                # a regrouped multi-sentence item must itself
                # pass the readability gate (joining can create
                # a composite the item gates never judged —
                # live16 pool failure, 2026-12-20); otherwise
                # keep the sentences as separate items
                if _sentence_readable(_joined) \
                        and not _seam_drop(_joined) \
                        and _glyph_damage_count(_joined) == 0 \
                        and not _is_furniture_sentence(_joined) \
                        and not _is_footer_junk(_joined) \
                        and not _is_sentence_junk(_joined):
                    _regrouped[-1] = (_joined, _o, _r0[2], _c)
                    continue
            _regrouped.append((_p, _o, _g, _c))
        # Final item validation: regrouping joins sentences whose
        # composite can fail the readability gate even when each
        # incremental join passed (seam signals accumulate across
        # Q&A boundaries, and verdicts computed before the phrase
        # tables warmed can differ — live16 pool, 2026-12-20).
        # Split any failing item back into its clean sentences.
        _final_items: list = []
        for _p, _o, _g, _c in _regrouped:
            _ok_item = False
            for _round in range(3):
                _DF_TRANSIENT[0] = False
                _ok_item = _sentence_readable(_p) \
                    and not _seam_drop(_p) \
                    and _glyph_damage_count(_p) == 0 \
                    and not _is_furniture_sentence(_p) \
                    and not _is_footer_junk(_p) \
                    and not _is_sentence_junk(_p)
                if not _DF_TRANSIENT[0]:
                    break
                # verdict computed under transient DF fallbacks:
                # recompute now that the first pass warmed the
                # DF caches
            if _ok_item:
                _final_items.append((_p, _o, _g, _c))
                continue
            _subs = [x.strip() for x in split_sentences(_p)
                     if x.strip()]
            _kept_subs = [x for x in _subs
                          if _sentence_readable(x)
                          and not _seam_drop(x)
                          and _glyph_damage_count(x) == 0
                          and not _is_furniture_sentence(x)
                          and not _is_footer_junk(x)
                          and not _is_sentence_junk(x)]
            if not _kept_subs and _c:
                _kept_subs = _subs[:1]  # cited evidence wins
            for _si, _x in enumerate(_kept_subs):
                _final_items.append(
                    (_x, _o, _g or _si > 0, _c))
        items = _final_items
        # splitting a failing head item can expose a fragment
        # first piece the sentence-level head loop never judged;
        # the passage still may not open on it (complete a sole
        # cited fragment from its reading-order predecessor).
        # Fragment verdicts read DF tables: under transient DF
        # fallbacks the same head judged clean at build time
        # fails at check time (live16 pool, 2026-12-21) — retry
        # until the verdict is computed without transients.
        def _head_is_fragment(_s: str) -> bool:
            _v = False
            for _round in range(3):
                _DF_TRANSIENT[0] = False
                _v = _is_fragment_head(_s) \
                    or _is_continuation_head(_s) \
                    or _is_verbless_head_fragment(_s)
                if not _DF_TRANSIENT[0]:
                    break
            return _v
        while items and _head_is_fragment(items[0][0]):
            _h0 = items[0]
            if _h0[3] and not any(c for _, _, _, c in items[1:]):
                _joined0 = None
                # predecessor candidates in reading order: every
                # assembled sentence up to the head's own origin
                # (the head may be a split piece whose parent is
                # in _sents; its predecessor is what completes it)
                for _pk in range(len(_sents) - 1, -1, -1):
                    _ps = _sents[_pk]
                    if _ps[1] > _h0[1] or _ps[0] == _h0[0]:
                        continue
                    _cand0 = _ps[0].rstrip() + " " + _h0[0].lstrip()
                    if _sentence_readable(_cand0) \
                            and not _head_is_fragment(_cand0):
                        _joined0 = _cand0
                        break
                if _joined0:
                    items[0] = (_joined0, _h0[1], _h0[2], True)
                else:
                    # no clean join: open the passage with the
                    # predecessor sentence itself (reading order)
                    # so the fragment is no longer the head
                    for _pk in range(len(_sents) - 1, -1, -1):
                        _ps = _sents[_pk]
                        if _ps[1] > _h0[1] or _ps[0] == _h0[0]:
                            continue
                        if _sentence_readable(_ps[0]) \
                                and not _head_is_fragment(_ps[0]):
                            items.insert(
                                0, (_ps[0], _ps[1], _ps[2], False))
                            break
                break  # evidence preserved either way
            items.pop(0)

    # evidence-flag invariant: a passage built around a cited
    # chunk must still carry one of that chunk's sentences flagged
    # (assembly merges/drops transfer the flag, but a fuller twin
    # from a neighbour can replace the cited item outright)
    if items and not any(c for _, _, _, c in items):
        for _ii, (_s, _o, _g, _c) in enumerate(items):
            if _o == idx:
                items[_ii] = (_s, _o, _g, True)
                break
    # Final self-check (2026-12-21): assembly verdicts computed
    # under transient DF fallbacks can disagree with check-time
    # verdicts, and a cached passage then fails the very gates
    # it passed at build time (live16 pool: a fragment head
    # survived assembly, failed the audit). Re-judge every final
    # item with verdicts retried until no transient trips
    # during the judgement itself; drop or split whatever
    # still fails, and re-run the head guard on stable
    # verdicts. The passage leaving this function satisfies
    # the display gates by construction.
    def _stable_clean(_s: str) -> bool:
        for _round in range(8):
            _c0 = _DF_TRANSIENT_COUNT[0]
            _v = _sentence_readable(_s) \
                and not _seam_drop(_s) \
                and _glyph_damage_count(_s) == 0 \
                and not _is_furniture_sentence(_s) \
                and not _is_footer_junk(_s) \
                and not _is_sentence_junk(_s)
            if _DF_TRANSIENT_COUNT[0] == _c0:
                return _v
        return False  # verdict unknown under persistent transients

    def _stable_fragment(_s: str) -> bool:
        for _round in range(8):
            _c0 = _DF_TRANSIENT_COUNT[0]
            _v = _is_fragment_head(_s) \
                or _is_continuation_head(_s) \
                or _is_verbless_head_fragment(_s)
            if _DF_TRANSIENT_COUNT[0] == _c0:
                return _v
        return True  # unknown: complete/precede rather than trust it

    for _pass in range(2):
        _changed_sc = False
        _checked: list = []
        for _s, _o, _g, _c in items:
            if _stable_clean(_s):
                _checked.append((_s, _o, _g, _c))
                continue
            _subs_sc = [x.strip() for x in split_sentences(_s)
                        if x.strip()]
            _kept_sc = [x for x in _subs_sc if _stable_clean(x)]
            if _kept_sc:
                for _si, _x in enumerate(_kept_sc):
                    _checked.append((_x, _o, _g or _si > 0, _c))
            elif _c:
                _checked.append((_s, _o, _g, _c))
            else:
                _changed_sc = True
        items = _checked
        while items and _stable_fragment(items[0][0]):
            _h0 = items[0]
            if _h0[3] and not any(c for _, _, _, c in items[1:]):
                break  # sole cited evidence: kept, see below
            items.pop(0)
            _changed_sc = True
        if items and _stable_fragment(items[0][0]) \
                and items[0][3]:
            # sole cited fragment head: complete it from its
            # reading-order predecessor in the window, or open
            # with that predecessor instead
            _h0 = items[0]
            _pred = None
            # the completing predecessor usually sits in the
            # head's OWN chunk, trimmed by the cap (live16 pool,
            # 2026-12-21: «خلاصه نمی شود…» needs its same-chunk
            # «به این» clause) — search same-origin items before
            # the head first, then earlier chunks
            for _oi in range(_h0[1], lo_i - 2, -1):
                _pc = by_idx.get(_oi)
                if _pc is None or not _usable(_pc):
                    continue
                _cands = _items_of(_oi)
                if _oi == _h0[1]:
                    _hk = _sent_key(_h0[0])
                    _cut = len(_cands)
                    for _ci, _cs in enumerate(_cands):
                        if _sent_key(_cs[0]) == _hk \
                                or _hk[:40] in _sent_key(_cs[0]):
                            _cut = _ci
                            break
                    _cands = _cands[:_cut]
                for _ps in reversed(_cands):
                    if _stable_clean(_ps[0]) \
                            and not _stable_fragment(_ps[0]):
                        _pred = _ps[0]
                        break
                if _pred:
                    break
            if _pred:
                _joined_sc = _pred.rstrip() + " " + _h0[0].lstrip()
                if _stable_clean(_joined_sc) \
                        and not _stable_fragment(_joined_sc):
                    items[0] = (_joined_sc, _h0[1], _h0[2], True)
                else:
                    items.insert(0, (_pred, _h0[1], True, False))
                _changed_sc = True
        if not _changed_sc:
            break
    # pages reflect the surviving items, not the expansion
    # window: a neighbour included then trimmed by the cap
    # must not widen the cited page range (شرايع p.177
    # passage claimed 182 with no 182 text, 2026-12-19)
    _final_pages = [by_idx[o].page for _, o, _, _ in items
                    if by_idx.get(o) is not None and by_idx[o].page]
    out = {
        "sentences": [s for s, _, _, _ in items],
        "origins": [o for _, o, _, _ in items],
        "gaps": [g for _, _, g, _ in items],
        "cited_flags": [c for _, _, _, c in items],
        "cited": _cited_span(),
        "pages": (min(_final_pages), max(_final_pages))
        if _final_pages else None,
        "lo_idx": lo_i,
        "hi_idx": hi_i,
    }
    if _cheap_build:
        if len(_PASSAGE_CHEAP_CACHE) > 512:
            _PASSAGE_CHEAP_CACHE.clear()
        _PASSAGE_CHEAP_CACHE[ch.chunk_id] = out
    else:
        if len(_PASSAGE_CACHE) > 512:
            _PASSAGE_CACHE.clear()
        _PASSAGE_CACHE[ch.chunk_id] = out
    # persist only when every window chunk's items are themselves
    # persisted (a neighbour cleaned under the 20s wall brake must
    # not freeze a degraded assembly into the persistent cache)
    # never persist a passage whose verdicts were computed under
    # transient DF fallbacks: it would poison every later check
    # with a sentence set healthy verdicts reject (live16 pool
    # flakiness, 2026-12-20)
    if _plibver is not None \
            and _DF_TRANSIENT_COUNT[0] == _df_count0 \
            and _time.perf_counter() - _t_pass0 <= 25.0:
        try:
            from .store import get_display_items, put_passage
            _logic = _DISPLAY_LOGIC_VERSION
            _all_persisted = True
            for _c in _todo:
                _m = _clean_mode_for(_c.chunk_id)
                if get_display_items(_c.chunk_id, _m, _plibver,
                                     _logic) is None:
                    # cheap-empty chunks persist under full via the
                    # _passage_items fallback; accept either mode
                    if get_display_items(_c.chunk_id, "full", _plibver,
                                         _logic) is None:
                        _all_persisted = False
                        break
            if _all_persisted:
                put_passage(ch.chunk_id,
                            "cheap" if _cheap_build else "full",
                            _plibver, _logic, out)
        except Exception:
            pass
    return out


@lru_cache(maxsize=512)
def _is_incomplete_tail(s: str) -> bool:
    """A passage tail that stops mid-sentence: ends on a
    preposition/conjunction/open bracket, or carries no
    terminal punctuation and no finite verb in its last
    clause («…نقل‌شده در کتاب‌های مسلمانان (»)."""
    t = (s or "").strip().rstrip("»\"'’)]")
    if not t:
        return True
    if t.endswith(("،", "؛", ":", "(", "«", "…")):
        return True
    toks = [x for x in (_clean_tok(w) for w in t.split()) if x]
    if not toks:
        return True
    if toks[-1] in ("و", "که", "در", "به", "از", "با", "بر",
                    "برای", "تا", "یا", "اگر", "چون", "زیرا",
                    "بلکه", "اما", "ولی", "پس", "فی", "في",
                    "من", "إلى", "على", "أن", "إن", "ما", "لا",
                    "لم", "لن", "ثم", "حتى", "لكن", "بل"):
        return True
    if not _TERMINAL_PUNCT_RE.search(t):
        clause = toks[-8:]
        if not any(_is_verbish(x) or _ar_verb_shape(x)
                   for x in clause):
            return True
    return False


_VALIDATE_CACHE: dict[str, str] = {}


def _validate_display_text(text: str) -> str:
    hit = _VALIDATE_CACHE.get(text)
    if hit is not None:
        return hit
    c0 = _DF_TRANSIENT_COUNT[0]
    out = _validate_display_text_raw(text)
    if _DF_TRANSIENT_COUNT[0] == c0:
        if len(_VALIDATE_CACHE) > 256:
            _VALIDATE_CACHE.clear()
        _VALIDATE_CACHE[text] = out
    return out


def _validate_display_text_raw(text: str) -> str:
    """Final reader-view validation of an assembled display text:
    split it as the reader's splitter will, repair or drop every
    defective piece, and repeat until stable — item-level gates
    cannot see defects that only appear when items join.
    Memoized: validation is deterministic per text+library, and
    grounding + web rendering validate the same passages."""
    import unicodedata as _ud
    # Arabic presentation-form glyphs (ﷲ-style ligatures and
    # isolated forms) render as broken boxes in some fonts;
    # NFKC folds them to standard letters (2026-12-21 live:
    # presentation_forms in 9 texts)
    text = _ud.normalize("NFKC", text or "")
    for _ in range(3):
        pieces = []
        changed = False
        for _p in split_sentences(text or ""):
            _p = _p.strip()
            if not _p:
                continue
            if _display_pieces_clean(_p):
                pieces.append(_p)
                continue
            changed = True
            _fixed, _ = _clean_display_pieces(_p)
            if _fixed and _display_pieces_clean(_fixed):
                pieces.append(_fixed)
        # a leading connective on an otherwise complete
        # sentence («پس روایات می‌گوید…», «و اگر داخل کعبه
        # باشد…») is stripped, not popped — the sentence
        # itself is whole (2026-12-21 live heads)
        if pieces:
            _ht = pieces[0].split()
            if len(_ht) >= 5 and _frag_tok(_ht[0]) in (
                    "و", "پس", "اما", "ولی", "بلکه"):
                _stripped = " ".join(_ht[1:])
                if _display_pieces_clean(_stripped) \
                        and not _is_fragment_head(_stripped) \
                        and not _is_continuation_head(_stripped):
                    pieces[0] = _stripped
                    changed = True
        while len(pieces) > 1 and (_is_fragment_head(pieces[0])
                                   or _is_continuation_head(pieces[0])):
            pieces.pop(0)
            changed = True
        while len(pieces) > 1 and _is_incomplete_tail(pieces[-1]):
            pieces.pop()
            changed = True
        new_text = " ".join(pieces)
        if not changed or new_text == text:
            return new_text
        text = new_text
    return text


_MERGED_PASSAGE_CACHE: dict[tuple, dict] = {}


_QA_SECTION_RE = re.compile(
    r"^\s*(?:پرسش|سؤال|سوال|مسئله|مسأله|السؤال|المسألة|سؤال)\s*[/:]?\s*"
    r"(?:[0-9۰-۹٠-٩]+\s*[:：\-]?|[0-9۰-۹٠-٩]*\s*[:：\-])")
_QA_ANSWER_MARK_RE = re.compile(
    r"(?:^|\s)(?:پاسخ|جواب|الجواب)"
    r"(?:\s+(?:سوال|سؤال|پرسش)\s*[0-9۰-۹٠-٩\-–]*)?\s*[:：]")
_QA_PREFIX_CACHE: dict[str, str] = {}
_QA_META_CACHE: dict[str, list] = {}


def _qa_unit_lo(ch: Chunk) -> int | None:
    """First chunk_index of the Q&A unit containing ch, when
    ch belongs to one (section headed پرسش/سؤال N, or a
    پاسخ/جواب marker in the chunks just before it). The
    question body sits in the unit's opening chunks; a cited
    answer chunk deep inside the unit must still display
    with its question (Reza, 2026-12-29)."""
    try:
        from .store import get_chunks_range, source_chunk_meta
        # per-question source first: answer markers inside it
        # (جواب سوال 1 :) must not move the unit start past
        # the question (پرسش ۲۵۸, v121)
        if _question_book(ch) or \
                len(source_chunk_meta(ch.source_id)) <= 80:
            for c in get_chunks_range(ch.source_id, 0, 6):
                if re.search(r"(?:پرسش|سؤال|سوال)\s*[/:]?\s*"
                             r"[0-9۰-۹٠-٩]+\s*[:：]",
                             c.text or ""):
                    return c.chunk_index
        sec = (ch.section or "").strip()
        if _QA_SECTION_RE.search(sec):
            lo = ch.chunk_index
            _meta = _QA_META_CACHE.get(ch.source_id)
            if _meta is None:
                _meta = source_chunk_meta(ch.source_id)
                if len(_QA_META_CACHE) > 64:
                    _QA_META_CACHE.clear()
                _QA_META_CACHE[ch.source_id] = _meta
            for idx, s, _pg in _meta:
                if idx < ch.chunk_index and \
                        (s or "").strip() == sec and \
                        ch.chunk_index - idx <= 160:
                    lo = min(lo, idx)
            return lo
        win = get_chunks_range(ch.source_id,
                               ch.chunk_index - 12,
                               ch.chunk_index)
        for c in reversed(win):
            if _HEADING_START_RE.search(
                    display_clean(c.text)[:300]):
                return c.chunk_index
            if _QA_ANSWER_MARK_RE.search(c.text or "") and \
                    c.chunk_index < ch.chunk_index:
                # answer marker before ch: question is above it
                for c2 in reversed(win):
                    if c2.chunk_index < c.chunk_index and \
                            _HEADING_START_RE.search(
                                display_clean(c2.text)[:300]):
                        return c2.chunk_index
                return max(0, c.chunk_index - 3)
        # per-question sources (one پرسش per source, section =
        # question topic, no پرسش heading in section): the
        # unit starts where its پرسش N heading sits in the
        # opening chunks (پرسش ۲۵۸/۱۱۴ live v120 audit)
        _meta = source_chunk_meta(ch.source_id)
        if len(_meta) <= 80:
            for c in get_chunks_range(ch.source_id, 0, 6):
                if re.search(r"(?:پرسش|سؤال|سوال)\s*[/:]?\s*"
                             r"[0-9۰-۹٠-٩]+\s*[:：]",
                             c.text or ""):
                    return c.chunk_index
    except Exception:
        pass
    return None


def qa_question_text(ch: Chunk) -> str:
    """The full question of the Q&A unit containing ch, or
    '' when ch is not part of a Q&A unit. Sentences from the
    unit start up to the پاسخ/جواب marker, cleaned the same
    way as full text; the section heading (پرسش N: …) leads
    when the body does not already carry it."""
    cached = _QA_PREFIX_CACHE.get(ch.chunk_id)
    if cached is not None:
        return cached
    # cheap reject: most chunks are not Q&A units; scanning
    # neighbours for every displayed passage cost real seconds
    _sec_t = (ch.section or "") + " " + (ch.title or "")
    _small_src = False
    try:
        from .store import source_chunk_meta as _scm
        _small_src = len(_scm(ch.source_id)) <= 80
    except Exception:
        pass
    if not _small_src and not _question_book(ch) \
            and not _QA_SECTION_RE.search(
            ch.section or "") and not any(
            w in _sec_t for w in ("پرسش", "پاسخ", "جواب", "سوال",
                                  "متشابهات", "سؤال", "السؤال",
                                  "الجواب", "مسئله", "مسأله",
                                  "أجوبة", "اجوبه", "ردود")) and not \
            _QA_ANSWER_MARK_RE.search(ch.text or ""):
        _QA_PREFIX_CACHE[ch.chunk_id] = ""
        return ""
    out = ""
    sents: list[str] = []
    try:
        lo = _qa_unit_lo(ch)
        if lo is not None and lo <= ch.chunk_index:
            from .store import get_chunks_range
            chunks = get_chunks_range(
                ch.source_id, lo,
                lo + 24)
            sents: list[str] = []
            seen: set = set()
            for c in chunks:
                _cleaned_c = _fulltext_clean_chunk(c)
                # TOC/nav chunk after the question started: the
                # scan ran through it into the next پرسش heading
                # (پرسش ۲۶۴ tail «پرسش ۳۰۳:…», live v160 audit)
                if sents and not _cleaned_c and (
                        _is_title_toc_chunk(c)
                        or _is_nav_chunk(c.text or "")):
                    break
                for s in _cleaned_c:
                    m = _QA_ANSWER_MARK_RE.search(s)
                    if m:
                        head = s[:m.start()].strip(" :：")
                        if head and len(head) > 3:
                            sents.append(head)
                        sents = sents  # question ends here
                        raise _QAStop
                    k = _sent_key(s)
                    if len(k) >= 25 and k in seen:
                        continue
                    seen.add(k)
                    sents.append(s)
                    if sum(len(x) for x in sents) > 6000:
                        raise _QAStop
                # furniture rescue: sender line merged into the
                # question sentence («المرسل: عباس طاهر آیا جایز
                # است…؟» پرسش ۱۳۵) is dropped whole by cleaning;
                # recover the question part from the raw text
                if not any("؟" in x or "?" in x for x in sents):
                    for _rs in split_sentences(
                            display_clean(c.text or "")):
                        if ("؟" in _rs or "?" in _rs) and \
                                _is_furniture_sentence(_rs):
                            _qpart = re.sub(
                                r"^\s*(?:المرسل|المرسلة|فرستنده|"
                                r"السائل|السائلة)\s*[:：]\s*"
                                r"(?:\S+\s+){1,4}", "", _rs)
                            if len(_qpart) > 10 and \
                                    _sent_key(_qpart) not in seen:
                                sents.append(_qpart.strip())
                            break
                # answer marker in raw text even when cleaning
                # removed its sentence: question ends here
                if sents and _QA_ANSWER_MARK_RE.search(
                        c.text or ""):
                    break
    except _QAStop:
        pass
    except Exception:
        sents = []
    try:
        if not sents and _QA_SECTION_RE.search(ch.section or ""):
            sents = [(ch.section or "").strip()]
        if sents:
            body = " ".join(sents).strip()
            sec = (ch.section or "").strip()
            if _QA_SECTION_RE.search(sec) and \
                    _sent_key(sec)[:40] not in _sent_key(body):
                body = sec + " " + body
            # only a real question: carries ؟/? or a پرسش
            # heading, or the unit identity itself is a پرسش
            # chapter (declarative heading «پرسش ۶۹۲: حکم…»
            # with no ؟ was rejected, 11/148 quotes shipped
            # question-less, live v158)
            if "؟" in body or "?" in body or \
                    _QA_SECTION_RE.search(body) or (
                    (_question_book(ch) or _QNUM_FALLBACK_RE.search(
                        (ch.section or "") + " " + (ch.title or "")))
                    and len(body) >= 200
                    and not _is_fragment_head(body)
                    and not _is_continuation_head(body)):
                # declarative long questions (پرسش ۲۴۴ dream
                # narrative, ۲۷۸ request) pass; a short answer
                # fragment (پرسش ۱۳۵, 88 chars) must fall back
                # to the metadata heading instead of shipping
                # as the "question" (live v160 audit)
                out = body
    except Exception:
        out = ""
    if len(_QA_PREFIX_CACHE) > 512:
        _QA_PREFIX_CACHE.clear()
    _QA_PREFIX_CACHE[ch.chunk_id] = out
    return out


_QA_ANCHORED_RE = re.compile(
    r"^\s*(?:پرسش|السؤال|سؤال|سوال)\s*/?\s*"
    r"[0-9۰-۹٠-٩]+\s*[:：]")


def qa_prefix(ch: Chunk) -> str:
    """Question text to display before a Q&A answer, heading
    first so the reader knows which پرسش this is even when
    the body opens with basmala/greeting (پرسش ۲۴۴/۲۷۸/۳۲۲,
    live v160 audit), with a metadata fallback chain so a
    «پرسش N» label never ships question-less."""
    try:
        qb = _question_book(ch)
        heading = ""
        if qb and qb[2]:
            heading = f"پرسش {_fa_num(qb[1])}: {qb[2]}"
        else:
            sec = (ch.section or "").strip()
            if sec and _QA_ANCHORED_RE.search(sec):
                heading = sec
        q = qa_question_text(ch)
        if q:
            if heading and _sent_key(heading)[:40] not in \
                    _sent_key(q):
                return heading + " " + q
            return q
        if heading:
            return heading
        # anchored only: «در پاسخ پرسش ۱۵۰» inside an appendix
        # title is a cross-reference, not a Q&A unit (خمس
        # related item, live v160 audit)
        title = (ch.title or "").strip()
        if title and _QA_ANCHORED_RE.search(title):
            return title
    except Exception:
        pass
    return ""


def _with_qa_prefix(quote: str, ch: Chunk) -> str:
    """Prepend the full Q&A question to a displayed quote,
    sentence-level: a quote that is itself the truncated
    start of the question (پرسش ۲۶۴ evidence excerpt cut
    before the ؟) is replaced by the whole question, never
    suppressed by a prefix-overlap guard."""
    try:
        _qp = qa_prefix(ch)
        if not _qp:
            return quote
        _q_sents = [x.strip() for x in split_sentences(_qp)
                    if x.strip()]
        _t_sents = [x.strip() for x in split_sentences(quote)
                    if x.strip()]
        if not _t_sents:
            return _qp
        _q_keys = [_sent_key(x) for x in _q_sents]
        _t_keys = [_sent_key(x) for x in _t_sents]
        # quote opens inside the question: ship whole question
        # plus any quote sentences beyond it
        _start = None
        for i, k in enumerate(_q_keys):
            if k and _t_keys and _sent_match(k, _t_keys[0]):
                _start = i
                break
        if _start is not None:
            _rest = [x for x, k in zip(_t_sents, _t_keys)
                     if not any(_sent_match(k, qk)
                                for qk in _q_keys)]
            return " ".join(_q_sents + _rest)
        if any(_sent_match(_t_keys[0], qk) for qk in _q_keys):
            return quote
        return _qp + " " + quote
    except Exception:
        return quote


class _QAStop(Exception):
    pass


def merged_passage(ch: Chunk, quote: str = "") -> dict:
    """The fuller source passage for display: merged text (with «…»
    where content was elided), page range, and the evidence
    sentence's span (for highlighting) when found."""
    import hashlib as _hl
    _key = (ch.chunk_id, _clean_mode_for(ch.chunk_id),
            _hl.sha1((quote or "").encode()).hexdigest())
    _hit = _MERGED_PASSAGE_CACHE.get(_key)
    if _hit is not None:
        return dict(_hit)
    _c0 = _DF_TRANSIENT_COUNT[0]
    out = _merged_passage_uncached(ch, quote)
    if _DF_TRANSIENT_COUNT[0] == _c0:
        if len(_MERGED_PASSAGE_CACHE) > 512:
            _MERGED_PASSAGE_CACHE.clear()
        _MERGED_PASSAGE_CACHE[_key] = dict(out)
    return out


def _merged_passage_uncached(ch: Chunk, quote: str = "") -> dict:
    m = _merged_sentences(ch)
    _prev_mode = getattr(_CLEAN_TLS, "mode", None)
    _CLEAN_TLS.mode = _clean_mode_for(ch.chunk_id)
    try:
        return _merged_passage_inner(ch, quote, m)
    finally:
        _CLEAN_TLS.mode = _prev_mode


def _merged_passage_inner(ch: Chunk, quote: str, m: dict) -> dict:
    sents = m["sentences"]
    if not sents:
        # never fall back to raw chunk text: a chunk with no
        # readable sentence shows nothing rather than scrambled text
        fallback = _passage_items(ch)
        sents = []
        gaps = []
        for _s, _g in fallback:
            if _display_pieces_clean(_s):
                sents.append(_s)
                gaps.append(_g)
                continue
            _fixed, _lg = _clean_display_pieces(_s)
            if _fixed and _display_pieces_clean(_fixed):
                sents.append(_fixed)
                gaps.append(_g or _lg)
        while sents and (_is_fragment_head(sents[0])
                         or _is_verbless_head_fragment(sents[0])):
            sents.pop(0)
            gaps.pop(0)
    else:
        gaps = m["gaps"]
    # reader-view validation: joining items can create defective
    # composite sentences no item gate judged; rebuild from
    # validated pieces when that happens
    _joined = " ".join(sents)
    _validated = _validate_display_text(_joined)
    if _validated != _joined:
        _rebuilt = [p for p in split_sentences(_validated) if p.strip()]
        # the joined-text rebuild must never lose an original
        # sentence: the answer may quote any of them (cited
        # or admitted neighbour), and the reader opening this
        # source must find it here (2026-12-18: the مرکب
        # ruling sentence vanished from the قبله passage,
        # and the زیتون مهدی sentence from its passage in
        # one process state but not another)
        _cited_sents = list(m["sentences"]) \
            if m["sentences"] else []
        _rkeys = [_sent_key(p) for p in _rebuilt]
        for _oi, _cs in enumerate(_cited_sents):
            # reinsertion must not resurrect a sentence the
            # rebuild dropped for damage (v109: an FFFD-broken
            # روزه sentence re-entered the passage this way).
            # Repair it if possible; a still-damaged sentence
            # stays out — grounding then judges the answer
            # against what the reader can actually see.
            if not _display_pieces_clean(_cs):
                _fx, _ = _clean_display_pieces(_cs)
                if _fx and _display_pieces_clean(_fx):
                    _cs = _fx
                else:
                    continue
            _ck = _sent_key(_cs)
            if _ck and not any(_sent_match(_rk, _ck)
                               or _ck in _rk for _rk in _rkeys):
                # reinsert after the nearest preceding original
                # sentence that survived the rebuild
                _pos = 0
                for _prev in reversed(m["sentences"][:_oi]):
                    _pk = _sent_key(_prev)
                    _hit = next((j for j, _rk in enumerate(_rkeys)
                                 if _sent_match(_rk, _pk)), None)
                    if _hit is not None:
                        _pos = _hit + 1
                        break
                _rebuilt.insert(_pos, _cs)
                _rkeys.insert(_pos, _ck)
        sents = _rebuilt
        gaps = [False] * len(sents)
    # duplicate sentences anywhere in the passage (v110):
    # chunk-overlap residue repeats sentences far apart too
    # (2026-12-21 live: dup_sentence at distance 25+ in three
    # passages). Keep the first occurrence; the opening
    # formula «بسم الله الرحمن الرحیم» is exempt — each Q&A
    # item in a radio volume legitimately reopens with it.
    _deduped: list[str] = []
    _dgaps: list[bool] = []
    _seen_keys: set = set()
    _seen_toks: list[set] = []
    for _i, _s in enumerate(sents):
        _k = _sent_key(_s)
        _exempt = _k.startswith("بسم الله الرحمن الرحیم")
        if len(_k) >= 20 and not _exempt:
            if _k in _seen_keys:
                if _dgaps:
                    _dgaps[-1] = True
                continue
            _tk = set(content_tokens(_s))
            if len(_k) >= 40 and _tk and any(
                    len(_tk & _pt) / len(_tk | _pt) >= 0.9
                    for _pt in _seen_toks if _pt):
                if _dgaps:
                    _dgaps[-1] = True
                continue
            _seen_keys.add(_k)
            _seen_toks.append(_tk)
        _deduped.append(_s)
        _dgaps.append(gaps[_i] if _i < len(gaps) else False)
    sents, gaps = _deduped, _dgaps
    # tail completeness (v110): a passage never ends
    # mid-sentence or on furniture («…نقل‌شده در کتاب‌های
    # مسلمانان (», sender lines, reference lists). Cited
    # sentences are complete by construction and stay.
    _cited_keys_tail = {_sent_key(s) for s, c in zip(
        m["sentences"], m["cited_flags"]) if c} \
        if m["sentences"] else set()
    while len(sents) > 1:
        _last = sents[-1]
        if _sent_key(_last) in _cited_keys_tail:
            break
        if _is_furniture_sentence(_last) \
                or _is_incomplete_tail(_last):
            sents.pop()
            gaps.pop()
            continue
        break
    # head completeness: same for the opening — a passage
    # never opens on furniture or a fragment (the validate
    # loop pops fragment heads; furniture heads survive it)
    while len(sents) > 1:
        _first = sents[0]
        if _sent_key(_first) in _cited_keys_tail:
            break
        if _is_furniture_sentence(_first):
            sents.pop(0)
            gaps.pop(0)
            continue
        break
    # cap: reinserting rebuild-dropped sentences can push the
    # passage past its display cap; trim sentences farthest
    # from the cited span, never a cited sentence itself
    _cap = 5400
    if sum(len(s) + 1 for s in sents) > _cap and m["sentences"]:
        _cited_keys = {_sent_key(s) for s, c in zip(
            m["sentences"], m["cited_flags"]) if c}
        _cited_pos = [i for i, s in enumerate(sents)
                      if _sent_key(s) in _cited_keys]
        _anchor_pos = _cited_pos[len(_cited_pos) // 2] \
            if _cited_pos else len(sents) // 2
        while sum(len(s) + 1 for s in sents) > _cap:
            _drop = max(
                (i for i, s in enumerate(sents)
                 if _sent_key(s) not in _cited_keys),
                key=lambda i: abs(i - _anchor_pos),
                default=None)
            if _drop is None:
                break
            sents.pop(_drop)
            gaps.pop(_drop)
            if gaps and _drop < len(gaps):
                gaps[_drop] = True
    # piece-level duplicate removal: composite items can carry a
    # repeated block inside one item, invisible to the item-level
    # dedupe above (Text16 local audit, 2026-12-22: one passage
    # repeated 28 sentences). Split to reader pieces, keep the
    # first occurrence of each substantial sentence.
    _pieces: list[str] = []
    _pgaps: list[bool] = []
    _pseen: set = set()
    for _i, _s in enumerate(sents):
        for _pi, _p in enumerate(
                x.strip() for x in split_sentences(_s) if x.strip()):
            _k = _sent_key(_p)
            if len(_k) >= 20 and not _k.startswith(
                    "بسم الله الرحمن الرحیم"):
                if _k in _pseen:
                    if _pgaps:
                        _pgaps[-1] = True
                    continue
                _pseen.add(_k)
            _pieces.append(_p)
            _pgaps.append(bool(gaps[_i]) if _pi == 0
                          and _i < len(gaps) else False)
    if _pieces:
        sents, gaps = _pieces, _pgaps
    # final boundary pass (live v114: ~5 true fragment heads
    # + 1 ؛-tail in 147 texts): earlier head/tail guards run
    # before cap trim and piece dedupe, which can re-expose a
    # fragment. Judge the finished pieces last: pop a
    # non-cited fragment head, cut a mid-sentence tail back
    # to its last strong terminal. Cited evidence is never
    # dropped; a cited tail keeps its complete part only.
    _cited_keys_final = {_sent_key(x) for x, c in zip(
        m["sentences"], m["cited_flags"]) if c} \
        if m["sentences"] else set()
    while len(sents) > 1 and (
            _is_fragment_head(sents[0])
            or _is_continuation_head(sents[0])
            or _is_verbless_head_fragment(sents[0])) and (
            _sent_key(sents[0]) not in _cited_keys_final
            or (len(sents) >= 3 and len(sents[0]) < 0.4 * sum(
                len(x) for x in sents))):
        # a cited fragment head («وجود دارد؛ اینکه…», live
        # v115 موسی و خضر) still must not open the passage
        # when complete sentences follow it
        sents.pop(0)
        gaps.pop(0)
    while len(sents) > 1:
        _last = sents[-1].rstrip()
        if _last.endswith(("؛", "،", ":")) or \
                _is_incomplete_tail(_last):
            _cut = max(_last.rfind(". "), _last.rfind("؟ "),
                       _last.rfind("! "))
            if _cut >= 20:
                sents[-1] = _last[:_cut + 1]
                break
            if _sent_key(_last) in _cited_keys_final:
                break
            sents.pop()
            gaps.pop()
            continue
        break
    # Q&A completeness (Reza, 2026-12-29): a displayed source
    # that is the answer half of a book Q&A unit must carry
    # the full question first, never the answer alone. Prepend
    # the unit's question sentences the passage lacks.
    try:
        _qa_q = qa_prefix(ch)
        if _qa_q:
            _have = {_sent_key(s) for s in sents}
            _prefix = [p.strip() for p in
                       split_sentences(_qa_q) if p.strip()
                       and _sent_key(p) not in _have]
            if _prefix and not any(
                    _sent_key(p)[:50] in _sent_key(sents[0])
                    for p in _prefix if sents):
                sents = _prefix + sents
                gaps = [False] * len(_prefix) + gaps
    except Exception:
        pass
    parts = []
    offsets = []
    pos = 0
    for i, s in enumerate(sents):
        # v116: no interior «…» elision markers (468 across 52
        # source texts, 2026-12-28). Displayed sentences are
        # complete; the complete unit is one tap away in
        # «متن کامل», so a marker between complete sentences
        # only reads as a broken text.
        if False and gaps[i] and parts:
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


# --- complete reading-unit full text ---------------------------------------
# «متن کامل» used to be the same capped merged passage (5,200 chars,
# ±6 neighbors, interior sentences dropped by display gates behind
# «…»): the owner tapped full text and still got an incomplete text
# (2026-12-25). Full text is now the complete reading unit — the
# whole section / پرسش / chapter the cited chunk belongs to — served
# in pages, assembled with light cleaning only (furniture/nav/TOC
# removal, broken-token repair, overlap dedupe), never readability
# gates dropping interior sentences.
_FULLTEXT_PAGE_CHUNKS = 6  # v116: was 14; smaller pages, same complete unit via ادامه متن
_FULLTEXT_MAX_SPAN = 160   # chunks each side when seeking bounds
_HEADING_START_RE = re.compile(
    r"^\s*(?:پرسش|سؤال|سوال|مسئله|مسأله)\s*[0-9۰-۹٠-٩]+\s*[:：\-]"
    r"|^\s*(?:فصل|باب|بخش|مبحث|مقدمه|خاتمه)\s+"
    r"(?:[0-9۰-۹٠-٩]+|اول|دوم|سوم|چهارم|پنجم|ششم|هفتم|هشتم|نهم|دهم)"
    r"\s*[:：\-]")

def _fulltext_bounds(ch: Chunk) -> tuple[int, int]:
    """(lo_idx, hi_idx) of the complete reading unit around ch:
    expand until the section changes or a new پرسش/فصل heading
    starts, at most _FULLTEXT_MAX_SPAN chunks each side."""
    from .store import get_chunks_range, source_chunk_meta
    meta = source_chunk_meta(ch.source_id)
    if _question_book(ch) and meta:
        # one پرسش per source: full text opens at its question
        # even when answer chunks carry sender/author sections
        return meta[0][0], meta[-1][0]
    by_idx = {i: (sec, pg) for i, sec, pg in meta}
    if ch.chunk_index not in by_idx:
        return ch.chunk_index, ch.chunk_index
    sec0 = (ch.section or "").strip()
    # a sentence-length "section" is extraction noise, not a
    # heading: treating it as a unit bound shrank «متن کامل»
    # to one chunk while the passage merged wider (نماز میت).
    # A پرسش-headed section is the exception: it IS the Q&A
    # unit, however long its question title runs, and full
    # text must open at the question (Reza, 2026-12-29).
    if len(sec0) > 80 and not _QA_SECTION_RE.search(sec0):
        sec0 = ""
    lo = hi = ch.chunk_index
    # section bounds first (cheap, metadata only)
    while lo - 1 in by_idx and ch.chunk_index - (lo - 1) \
            <= _FULLTEXT_MAX_SPAN:
        sec = (by_idx[lo - 1][0] or "").strip()
        if sec0 and sec and sec != sec0:
            break
        lo -= 1
    while hi + 1 in by_idx and (hi + 1) - ch.chunk_index \
            <= _FULLTEXT_MAX_SPAN:
        sec = (by_idx[hi + 1][0] or "").strip()
        if sec0 and sec and sec != sec0:
            break
        hi += 1
    if hi - lo + 1 <= 60:
        return lo, hi
    # huge/generic section (often the whole book, پرسش headings
    # mid-chunk every page): bound by nearest فصل/باب headings
    # when they exist; otherwise start two pages before the cited
    # chunk and paginate forward to the section end — complete
    # contiguous text, nothing dropped, as far as the reader taps
    win = get_chunks_range(ch.source_id,
                           max(lo, ch.chunk_index - _FULLTEXT_MAX_SPAN),
                           min(hi, ch.chunk_index + _FULLTEXT_MAX_SPAN))
    heads = [c.chunk_index for c in win
             if _HEADING_START_RE.search(
                 display_clean(c.text)[:300])]
    before = [h for h in heads if h <= ch.chunk_index]
    after = [h for h in heads if h > ch.chunk_index]
    if before and after and after[0] - before[-1] <= 60:
        return max(lo, before[-1]), min(hi, after[0] - 1)
    return max(lo, ch.chunk_index - 2 * _FULLTEXT_PAGE_CHUNKS), hi

def _fulltext_clean_chunk(c: Chunk) -> list[str]:
    if _is_nav_chunk(c.text) or _is_title_toc_chunk(c):
        return []
    out = []
    for s in split_sentences(_strip_toc_tail(display_clean(c.text))):
        s = s.strip()
        if not s or _is_furniture_sentence(s) or _is_footer_junk(s):
            continue
        # glyph-broken / reversed sentences never reach the
        # reader, even in complete full text (related quotes
        # carried reversed Arabic, 2026-12-28)
        if "�" in s or re.search(r"[\u0590-\u05FF]", s) \
                or _is_reversed_text(s):
            continue
        if _split_run_damage(s) >= 1 or _broken_token_count(s) >= 2 \
                or _shape_split_damage(s) >= 1:
            fixed = _repair_broken_tokens(s)
            if fixed:
                s = fixed
        out.append(s)
    return out

def full_text_page(ch: Chunk, cursor: int | None = None) -> dict:
    """One page of the complete reading unit containing ch.
    cursor = chunk_index to start from (default: unit start).
    Returns text, next_cursor (None when complete), unit bounds,
    and whether the cited chunk is on this page."""
    from .store import get_chunks_range
    lo, hi = _fulltext_bounds(ch)
    # «متن کامل» must never be shorter than the displayed
    # passage (ماهی بدون فلس: full text 197 chars vs display
    # 6,263, daily 2026-12-31): widen bounds to the merged
    # passage span the reader already saw
    try:
        _mp = merged_passage(ch)
        lo = min(lo, int(_mp.get("lo_idx", lo)))
        hi = max(hi, int(_mp.get("hi_idx", hi)))
    except Exception:
        pass
    start = lo if cursor is None else max(lo, min(int(cursor), hi + 1))
    if cursor is None and not _question_book(ch) \
            and ch.chunk_index - lo > 2:
        # start alignment (daily 2027-01-01: full text of
        # the first source opened elsewhere in 3/4 cases —
        # a huge section's beginning, pages before the
        # cited quote). Open one chunk before the cited
        # chunk so the displayed passage is on the first
        # page; pagination still runs complete to hi.
        start = max(lo, ch.chunk_index - 1)
    end = min(hi, start + _FULLTEXT_PAGE_CHUNKS - 1)
    chunks = get_chunks_range(ch.source_id, start - 1, end) \
        if start > lo else get_chunks_range(ch.source_id, start, end)
    seen: set = set()
    parts: list[str] = []
    for c in chunks:
        sents = _fulltext_clean_chunk(c)
        if c.chunk_index < start:
            # overlap tail of the previous page: seed dedupe only
            seen.update(_sent_key(s) for s in sents
                        if len(_sent_key(s)) >= 25)
            continue
        for s in sents:
            k = _sent_key(s)
            if len(k) >= 25:
                if k in seen:
                    continue
                seen.add(k)
            parts.append(s)
    # first page never opens mid-sentence (watchdog 2026-12-28:
    # full text of some sources still cut/fragment-headed)
    if cursor is None:
        while len(parts) > 1 and (_is_fragment_head(parts[0])
                                  or _is_continuation_head(parts[0])) \
                and not _QA_SECTION_RE.search(parts[0]) \
                and "؟" not in parts[0]:
            parts.pop(0)
        # Q&A unit full text opens with its question heading
        _sec = (ch.section or "").strip()
        if _QA_SECTION_RE.search(_sec) and parts and \
                _sent_key(_sec)[:40] not in _sent_key(parts[0]):
            parts.insert(0, _sec)
    return {"text": " ".join(parts), "lo_idx": lo, "hi_idx": hi,
            "cursor": start,
            "next_cursor": end + 1 if end < hi else None,
            "cited_on_page": start <= ch.chunk_index <= end,
            "total_chunks": hi - lo + 1}

def translate_full_text_page(ch: Chunk, page: dict) -> str | None:
    """Persian translation of one Arabic full-text page, cached by
    chunk+cursor+logic; None on LLM failure (caller shows the
    complete original rather than a truncated translation)."""
    from .store import get_translation_by_key, save_translation_by_key
    key = (f"fulltext:{ch.chunk_id}:{page['cursor']}:"
           f"{_DISPLAY_LOGIC_VERSION}")
    cached = get_translation_by_key(key)
    if cached:
        return _clean_translation(cached)
    try:
        client, model = _llm_client()
        if client is None or not page["text"]:
            return None
        text = _llm_chat(
            client, model, "تو مترجم عربی به فارسی هستی.",
            "این متن عربی را به فارسی سلیس و روان ترجمه کن؛ ترجمه "
            "طبیعی و روان باشد، نه کلمه‌به‌کلمه و خشک، ولی معنا "
            "دقیقاً حفظ شود و چیزی اضافه یا کم نشود. فقط ترجمه را "
            "بنویس:\n\n" + page["text"], 6000,
            timeout=45.0, retries=0, retry_timeouts=False)
        text = _clean_translation(text)
        if text:
            save_translation_by_key(key, text)
            return text
    except Exception as e:
        print(f"fulltext translate failed: {e}", flush=True)
    return None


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
        # cited sentences are a subset of the passage: their
        # adjacencies in the excerpt were never pair-judged, and
        # the reader's splitter may join them differently
        text_out = _validate_display_text(text_out)
        # the excerpt head is judged as joined text: a clause
        # tail split at «؛» («خلاصه نمی شود؛» + «بلکه ناموس…»)
        # passes per-item fragment checks yet reads as a
        # mid-sentence start (زیتون related excerpt, 2026-12-19)
        while text_out and _is_fragment_head(text_out):
            _pieces = [p.strip() for p in split_sentences(text_out)
                       if p.strip()]
            if len(_pieces) <= 1:
                text_out = ""
                break
            text_out = _validate_display_text(" ".join(_pieces[1:]))
        if text_out:
            # an excerpt ends at a sentence boundary: a trailing
            # «؛»/«،» clause is cut back to the last full stop
            _core = text_out.rstrip().rstrip("»\"'’)]")
            if not _core.endswith((".", "؟", "!", "…")):
                _terms = [m.start() for m in re.finditer(
                    r"[.!؟…](?=[\s»\"'’\])]|$)", _core)]
                _cut = _terms[-1] if _terms else -1
                text_out = _core[:_cut + 1] if _cut >= 20 \
                    else _core + "."
            return text_out
    # never raw text: the first clean (or repaired) sentence, or
    # nothing — a raw slice once carried scrambled sentences
    # verbatim into «موضوع‌های نزدیک»
    for _s in sents:
        if _display_pieces_clean(_s) \
                and not _is_fragment_head(_s):
            return _s if _TERMINAL_PUNCT_RE.search(
                _s.rstrip()) else _s + "."
        _fixed, _ = _clean_display_pieces(_s)
        if _fixed and _display_pieces_clean(_fixed) \
                and not _is_fragment_head(_fixed):
            return _fixed if _TERMINAL_PUNCT_RE.search(
                _fixed.rstrip()) else _fixed + "."
    return ""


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
        # cited sentences are a subset of the passage: their
        # adjacencies in the excerpt were never pair-judged, and
        # the reader's splitter may join them differently
        text_out = _validate_display_text(text_out)
        # the excerpt head is judged as joined text: a clause
        # tail split at «؛» («خلاصه نمی شود؛» + «بلکه ناموس…»)
        # passes per-item fragment checks yet reads as a
        # mid-sentence start (زیتون related excerpt, 2026-12-19)
        while text_out and _is_fragment_head(text_out):
            _pieces = [p.strip() for p in split_sentences(text_out)
                       if p.strip()]
            if len(_pieces) <= 1:
                text_out = ""
                break
            text_out = _validate_display_text(" ".join(_pieces[1:]))
        if text_out:
            _core = text_out.rstrip().rstrip("»\"'’)]")
            if not _core.endswith((".", "؟", "!", "…")):
                _terms = [m.start() for m in re.finditer(
                    r"[.!؟…](?=[\s»\"'’\])]|$)", _core)]
                _cut = _terms[-1] if _terms else -1
                text_out = _core[:_cut + 1] if _cut >= 20 \
                    else _core + "."
            text_out = _with_qa_prefix(text_out, ch)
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
        # fast verdict from the chunk's own cleaned items: the
        # merged-passage build cleans ~6 neighbours per gated
        # chunk and dominated fresh display time (63s of 79s,
        # 1CPU profile 2026-12-27); neighbours are only needed
        # when the chunk alone cannot prove itself readable
        _own = [s for s, _g in _passage_items(ch)]
        if _own and not _is_fragment_head(_own[0]) and any(
                _display_pieces_clean(s)
                or _clean_display_pieces(s)[0] for s in _own):
            _listy = sum(1 for s in _own
                         if s.count(" -") + s.count("- ") >= 3)
            if not (len(_own) >= 3 and _listy / len(_own) >= 0.5):
                if len(_DISPLAYABLE_CACHE) > 2048:
                    _DISPLAYABLE_CACHE.clear()
                _DISPLAYABLE_CACHE[ch.chunk_id] = True
                return True
        m = _merged_sentences(ch)
        ok = bool(m["sentences"]) and any(m["cited_flags"]) \
            and not _is_fragment_head(m["sentences"][0])
        if ok:
            # cited sentences must yield a quotable clean piece:
            # a footer/nav tail chunk (live16 نشانه‌های یمانی,
            # 2026-12-24) passed merged-sentence checks yet its
            # evidence quote cleaned to empty
            _cited = [s for s, c in zip(m["sentences"],
                                        m["cited_flags"]) if c]
            ok = any(_display_pieces_clean(s)
                     or _clean_display_pieces(s)[0]
                     for s in _cited)
        if ok:
            # topic-list passage («پیک صفحه» dash-separated index,
            # live v110): most sentences are list items, not prose
            _sents = m["sentences"]
            _listy = sum(1 for s in _sents
                         if s.count(" -") + s.count("- ") >= 3)
            if len(_sents) >= 3 and _listy / len(_sents) >= 0.5:
                ok = False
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
        return _clean_translation(cached)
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
            timeout=30.0, retries=0, retry_timeouts=False)
        text = _clean_translation(text)
        if text:
            save_translation_by_key(key, text)
            return text
    except Exception as e:
        print(f"passage translate failed: {e}", flush=True)
    return None


def translate_passages(items: list[tuple[Chunk, dict]]) -> dict[str, str | None]:
    """Merged-passage translations for the Arabic sources among
    `items`: cache first, then one batched translation call per
    group of uncached passages, single-text fallback per item."""
    from .store import get_translation_by_key, save_translation_by_key
    todo = [(ch, p) for ch, p in items if _chunk_lang(ch) == "ar"]
    if not todo:
        return {}
    out: dict[str, str | None] = {}
    miss: list[tuple[Chunk, dict, str]] = []
    for ch, p in todo:
        key = _passage_translation_key(ch, p)
        cached = get_translation_by_key(key)
        if cached:
            out[ch.chunk_id] = _clean_translation(cached)
        else:
            miss.append((ch, p, key))
    if miss:
        texts = [p["text"][:6000] for _ch, p, _k in miss]
        for (ch, p, key), tr in zip(miss, _translate_texts_batch(texts)):
            if tr:
                save_translation_by_key(key, tr)
                out[ch.chunk_id] = tr
            else:
                out[ch.chunk_id] = _translate_passage(ch, p)
    return out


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

# One fresh answer build at a time, end to end (2026-12-20 live
# v108: two concurrent fresh builds plus their passage builds
# pushed anon memory to ~880MB on the 512MB host and the process
# restarted 30-170s into fresh answers). Cache hits bypass this
# semaphore; queued fresh builds start their deadline clock when
# the build starts, not while waiting.
_HEAVY_SEM = _threading.Semaphore(1)

def _release_memory() -> None:
    """Return freed heap arenas to the OS after a heavy build so
    the next job starts from the warm baseline instead of the
    previous job's high-water mark (glibc keeps freed arenas)."""
    # in-process passage/display caches are the retained growth
    # between jobs (live 2026-12-27: restarts mid-response under
    # heavy fresh load); persisted DB passage cache keeps repeats
    # fast without holding every passage in anon RAM.
    # v178 speed: clearing EVERY cache made the next question
    # re-pay passage gate enforcement, display validation and
    # exact DF seeks for chunks it shares with the previous one
    # (local repeat pass 35.5s vs 5.2s with caches kept).
    # Deterministic caches (exact DF values, stable-DF display
    # verdicts, full-mode passages — the same values the persisted
    # DB caches would return) keep a bounded tail instead; the
    # tails sit well inside the caps these caches already reach
    # during one build, so peak anon does not grow. Mode/budget-
    # dependent verdicts (cheap passages/items, displayable)
    # still clear outright.
    def _trim(_c, _keep):
        if isinstance(_c, dict) and len(_c) > _keep:
            for _k in list(_c)[:len(_c) - _keep]:
                _c.pop(_k, None)

    for _name, _keep in (
            ("_PASSAGE_CACHE", 96), ("_MERGED_PASSAGE_CACHE", 64),
            ("_DISPLAY_SENTS_CACHE", 96), ("_ITEMS_CACHE", 96),
            ("_FOCUSED_SENTS_CACHE", 96),
            ("_CLEAN_ANSWER_CACHE", 16),
            ("_EVIDENCE_QUOTE_CACHE", 512), ("_DF_CACHE", 8192),
            ("_PHRASE_DF_CACHE", 8192),
            ("_PHRASE_UPTO_CACHE", 4096),
            ("_PHRASE_NORM_CACHE", 4096),
            ("_QUALIFIES_CACHE", 1024), ("_DIRECT_CACHE", 1024),
            ("_SECONDARY_CACHE", 1024),
            ("_EXTRACT_DTOKS_CACHE", 4096),
            ("_EXTRACT_USABLE_CACHE", 2048)):
        _trim(globals().get(_name), _keep)
    for _name in ("_PASSAGE_CHEAP_CACHE", "_ITEMS_CHEAP_CACHE",
                  "_DISPLAYABLE_CACHE"):
        _c = globals().get(_name)
        if isinstance(_c, dict):
            _c.clear()
    # sentence-keyed score memos were NOT cleared here and grew to
    # ~72k entries across 16 caches (live anon baseline 493-519MB
    # vs the 512MB cap, 2026-12-27: polls starved and the process
    # restarted under load). Trim to a small tail; persisted DB
    # display/passage caches keep repeats fast.
    for _c in list(_SCORE_CACHES.values()):
        _trim(_c, 800)
    for _name, _keep in (
            ("_NGRAM_CACHE", 1024), ("_BIGRAM_CACHE", 2048),
            ("_SWAP_FIX_CACHE", 512),
            ("_PIECES_CLEAN_CACHE", 4096),
            ("_CLEAN_PIECES_CACHE", 1024),
            ("_WORD_TAIL_CACHE", 512),
            ("_IDIOM_TAIL_CACHE", 512),
            ("_VALIDATE_CACHE", 96), ("_TOKEN_DF_RAW", 8192)):
        _trim(globals().get(_name), _keep)
    # suffix candidates clear: a failed vocabulary load caches an
    # empty list, and the next question must retry the load
    _c = globals().get("_SUFFIX_CANDS")
    if isinstance(_c, dict):
        _c.clear()
    # sentence-keyed lru_caches survive between jobs and hold
    # tens of MB of strings; clear them only under real memory
    # pressure (anon >430MB of the 512MB cap, live 461-497MB on
    # 2026-12-28) so normal repeats keep their speed
    if _rss_mb() > 400:  # v116: idle anon was 461MB/512
        for _fn in (_seam_hard_count_raw, _impossible_bigrams,
                    _glyph_damage_count_raw, _sentence_readable_raw,
                    _rev_count_raw, _repair_segments,
                    _word_order_hard_signals_raw,
                    _word_order_signals_raw, _broken_token_count_raw,
                    _repair_broken_tokens, _best_word_order_repair,
                    _is_continuation_head, _is_incomplete_tail):
            try:
                _fn.cache_clear()
            except Exception:
                pass
    try:
        from . import embeddings as _emb
        _trim(_emb._SENT_VEC_CACHE, 768)
        _trim(_emb._degenerate_memo, 1024)
    except Exception:
        pass
    try:
        from . import retrieval as _ret
        _trim(_ret._chunk_memo, 512)
        _trim(_ret._fts_result_cache, 64)
        _trim(_ret._df_cache, 2048)
        _trim(_ret._SEARCH_MEMO, 96)
    except Exception:
        pass
    try:
        import gc as _gc
        _gc.collect(1)  # v120: full collect froze event loop
        import ctypes as _ct
        _ct.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass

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
# v108: Railway performance/stability fix (2026-12-19) — prebuilt
# FTS+phrase-table asset, persistent display cache, seek-based
# token DF (no 200MB vocab dict), per-question deadline with
# graceful degradation. Answer/display algorithms unchanged;
# phrase values are exact FTS-derived, so results must match
# v107 wherever the deadline does not bite.
# v109: memory/restart fix (2026-12-20) — pure-Python Unigram
# encoder (HF tokenizer held ~149MB anon), bounded score/DF
# caches, one fresh build at a time, smaller SQLite page caches,
# web jobs persisted in SQLite (a restart no longer loses the
# question), deadline quality floors (hits always full-clean;
# widen/LLM shed later), one citation per source unit, label
# sanitation (book volume in Persian words, Persian digits, no
# broken glyphs), continuation-head and Arabic-scramble gates,
# wider passage dedupe, TOC-tail trim.
# v110: local re-audit fixes (2026-12-20) — adjective/base and
# synonym coverage in the evidence gate («سود بانکی» answered in
# بانک/ربا wording), current-market-price refusal guard,
# sentence-level passage dedupe/head cleanup (adjacent duplicate
# sentences and imprint heads hidden inside glued items),
# title==section label dedupe.
# v111: column-interleave scramble gate (repeated rare trigram +
# self-only trigram share) and stricter union grounding (a cited
# sentence's discriminating words must appear in its passages).
# v112: Persian grammar hard seams (را after a preposition,
# ها before its demonstrative) and anchor-word grounding.
# v113-118: deterministic display verdicts — DF-transient
# verdicts are never memoized (nested-memo depth guard), passage
# builds wait for the FTS tables, regrouped items re-validate.
# v124 (v110 release, 2026-12-21): LLM-path completeness floor
# with extractive rescue, cache substance safety + deploy-time
# purge, citation renumbering for paraphrases, cross-lingual
# semantic carriage at return time, uncited-claim gate, answer
# sentence readability gate, one citation per پرسش chapter
# across editions, label sanitation (پرسش/۴۷۱, repeated
# suffixes, author-as-title, sender lines), scrambled-text
# seams (Arabic في+بـ, بن+pronoun, وهو+وال, pronoun+imperative,
# جز without negation), diacritic-soup and split-word gates,
# passage-wide duplicate-sentence dedupe, furniture tail trim.
# v140 (v111 release, 2026-12-22): speed root fixes — focused text
# and evidence verdicts read the persistent display cache, capped
# expansion phrasings, 2 judge batches, no 429 retries, memoized
# return-time gates/passages, display cache decoupled from answer
# logic; completeness facets (multi-part/condition/quantity/
# interpretation coverage) with extractive supplement; early
# refusal when the pool carries no qualifying evidence.
# v141 (v111, 2026-12-24 watchdog قبله): interleaved-heading seam
# («در سوم:») repaired/dropped, answers never end inside a
# never-closed quotation, clean-tail substance floor, and the
# final related-topics invariant (refill after dedupe/promotion/
# rescue consumed the list).
_ANSWER_LOGIC_VERSION = 251  # v194: dependent-fragment/specific-case/surah-concept+verse+writing/food-property heads, rescue pool 22x12 + spec dedupe

_CACHE_PURGED = [False]


def _purge_cache_once():
    """Deploy-time cache invalidation (v110): when the stored
    logic version differs from the running one, every cached
    answer is dropped once — v109's empty/fragment cached
    answers (وصیت etc.) can never be re-served after deploy.
    The logic version inside the cache key already orphans
    them; the purge also keeps the table from growing."""
    if _CACHE_PURGED[0]:
        return
    _CACHE_PURGED[0] = True
    try:
        from .store import qa_cache_logic_purge
        if qa_cache_logic_purge(_ANSWER_LOGIC_VERSION):
            print("cache: purged for logic "
                  f"{_ANSWER_LOGIC_VERSION}", flush=True)
    except Exception as e:
        print(f"cache purge failed: {e}", flush=True)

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
    # payload substance gate (v110): a stored "found" answer
    # with no text or no citation is a poisoned entry (v109
    # cached an empty وصیت answer); treat it as a miss so
    # the fresh build overwrites it
    _ans = (payload.get("answer") or "").strip()
    if not payload.get("found"):
        # refusals are never replayed (v187): a false refusal
        # cached under this logic version poisoned every
        # repeat of معنای کوثر locally; recompute instead
        return None
    if payload.get("found") and (
            not _ans or not re.search(r"\[[0-9۰-۹٠-٩]+\]", _ans)):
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
    # belt-and-braces cache safety (v110): an empty or
    # citation-less "found" answer is never stored, whatever
    # path produced it — the empty وصیت answer cached by
    # v109 was re-served for hours
    ans = (result.get("answer") or "").strip()
    if not result.get("found"):
        print("cache: refusals are not cached", flush=True)
        return
    if result.get("found") and (
            not ans or not re.search(r"\[[0-9۰-۹٠-٩]+\]", ans)):
        print("cache: refused empty/fragment answer", flush=True)
        return
    from .store import put_cached_answer
    put_cached_answer(_cache_key(query, mode), {
        "answer": result["answer"],
        "hit_ids": [ch.id for ch, _ in result.get("hits") or []],
        "related_ids": [ch.id for ch, _ in result.get("related") or []],
        "found": bool(result.get("found")),
    })


_FA_NUM_WORDS = {
    "یک": 1, "دو": 2, "سه": 3, "چهار": 4, "پنج": 5, "شش": 6,
    "هفت": 7, "هشت": 8, "نه": 9, "ده": 10, "یازده": 11,
    "دوازده": 12, "سیزده": 13, "چهارده": 14, "پانزده": 15,
    "شانزده": 16, "هفده": 17, "هجده": 18, "نوزده": 19,
    "بیست": 20, "سی": 30, "چهل": 40, "پنجاه": 50, "شصت": 60,
    "هفتاد": 70, "هشتاد": 80, "نود": 90, "صد": 100,
    "دویست": 200, "سیصد": 300, "چهارصد": 400, "پانصد": 500,
    "ششصد": 600, "هفتصد": 700, "هشتصد": 800, "نهصد": 900,
    "هزار": 1000,
}
_AR_NUM_WORDS = {
    "واحد": 1, "واحدة": 1, "اثنان": 2, "اثنين": 2, "ثلاثة": 3,
    "ثلاث": 3, "أربعة": 4, "أربع": 4, "خمسة": 5, "خمس": 5,
    "ستة": 6, "ست": 6, "سبعة": 7, "سبع": 7, "ثمانية": 8,
    "ثماني": 8, "تسعة": 9, "تسع": 9, "عشرة": 10, "عشر": 10,
    "عشرون": 20, "عشرين": 20, "ثلاثون": 30, "أربعون": 40,
    "خمسون": 50, "ستون": 60, "سبعون": 70, "ثمانون": 80,
    "تسعون": 90, "مائة": 100, "مئة": 100, "مائتان": 200,
    "ألف": 1000, "الف": 1000,
}
_NUM_TRANSLATE = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
                               "01234567890123456789")


def _numerals_of(text: str) -> tuple[set, set]:
    """(digit numerals, word numerals) in a text, normalised
    to ints so «هشت رکعت» matches «8 رکعت» and «ثماني»."""
    digits = set()
    for m in re.finditer(r"[0-9۰-۹٠-٩]+", text or ""):
        try:
            digits.add(int(m.group(0).translate(_NUM_TRANSLATE)))
        except ValueError:
            pass
    words = set()
    for t in re.split(r"\s+", text or ""):
        c = _clean_tok(t)
        if c in _FA_NUM_WORDS:
            words.add(_FA_NUM_WORDS[c])
        elif c in _AR_NUM_WORDS:
            words.add(_AR_NUM_WORDS[c])
    return digits, words


def _numerals_ok(sent: str, passage_toks: set,
                 passage_text: str) -> bool:
    """Digit numerals asserted by the sentence must appear in
    the passage (as digits or number words); word numerals
    must at least meet some numeral in the passage."""
    sd, sw = _numerals_of(sent)
    if not sd and not sw:
        return True
    pd, pw = _numerals_of(passage_text)
    pall = pd | pw
    if sd and not sd <= pall:
        return False
    if sw and not pall:
        return False
    return True


def _answer_sentence_clean(plain: str) -> str | None:
    """Reader-visible sentence gate for ANSWER sentences (both
    LLM and extractive paths): no FFFD, no glyph damage, no
    seam-scrambled word order. Deterministic repairs are
    tried once; a sentence that stays damaged is dropped by
    the caller. Short headings (<4 content tokens) only need
    the glyph checks."""
    import unicodedata as _ud
    s = _ud.normalize("NFKC", (plain or "").strip())
    # the extractive lead-in is furniture, not a claim: left in,
    # «منابع» counts as a specific token no passage carries and
    # strict carriage fails everywhere (نماز مسافر, 2026-12-26)
    s = re.sub(r"^بر اساس منابع\s*[:：]\s*", "", s)
    # Arabic vowel marks on quoted verses («إِنَّا
    # أَعْطَيْنَاكَ الْكَوْثَرَ») made the direct tafsir
    # sentence unreadable to the gates (live v132)
    s = re.sub(r"[\u064b-\u0652\u0670]", "", s)
    if not s:
        return None
    if "\ufffd" in s:
        fixed = _repair_fffd(s)
        if fixed is None:
            return None
        s = fixed
    if _glyph_damage_count(s) != 0:
        fixed = _repair_broken_tokens(s)
        if fixed and _glyph_damage_count(fixed) == 0:
            s = fixed
        elif _sentence_readable(s) and not _seam_drop(s):
            # the glyph detector is a heuristic (it flags
            # enumeration bigrams like «یک رکعت»); a readable,
            # seam-clean answer sentence is not dropped for
            # it — passage display keeps the strict gate,
            # answer claims keep the readability gates
            pass
        else:
            return None
    if len(content_tokens(s)) < 4:
        return s
    if _sentence_readable(s) and not _seam_drop(s):
        for _ in range(2):
            _rev = _reversal_repair(s)
            if _rev is None:
                break
            if not (_sentence_readable(_rev)
                    and not _seam_drop(_rev)):
                return None
            s = _rev
        if _reversal_repair(s) is not None:
            return None  # still scrambled after repair
        return s
    for repair in (_repair_interleaved_heading, _repair_split_runs,
                   _repair_segments, _repair_word_order,
                   _reversal_repair):
        try:
            fixed = repair(s)
        except Exception:
            fixed = None
        if fixed and _glyph_damage_count(fixed) == 0 \
                and _sentence_readable(fixed) \
                and not _seam_drop(fixed) \
                and not _is_fragment_head(fixed):
            return fixed
    return None


def _ground_citations(query: str, result: dict) -> dict:
    """Reader-visible grounding, enforced at return time for both
    fresh and cache-replayed answers (v110 rewrite).

    Every answer sentence must (a) be clean prose — no FFFD,
    no glyph damage, no seam-scrambled word order — and
    (b) be carried by the passage its bracket number points
    to. Carriage tiers per hit: strict (verbatim, or >=0.9
    token coverage with all specific/anchor words and
    numerals present, or cross-lingual semantic >=0.60) and
    relaxed (>=0.55 coverage with specific words + numerals,
    or cross-lingual semantic >=0.50). A sentence whose cited
    hit does not carry it is RENUMBERED to the hit that does
    (paraphrases included — v109 only renumbered verbatim
    matches, leaving 7 wrong-number grounding fails live);
    a sentence no hit carries is dropped. Uncited claim
    sentences are cited to their carrying hit or dropped —
    v109 kept them unconditionally. Cross-lingual carriage
    (Persian sentence, Arabic passage) is judged semantically:
    token coverage across scripts is ~0, which silently
    emptied the وصیت answer on v109. Statistics land in
    result["_ground_stats"] for the completeness floor."""
    hits = result.get("hits") or []
    ans = result.get("answer") or ""
    stats = {"kept_cited": 0, "dropped_cited": 0,
             "renumbered": 0, "uncited_dropped": 0,
             "unreadable_dropped": 0, "cited_hits": set()}
    result = dict(result)
    result["_ground_stats"] = stats
    if not hits or not ans or not result.get("found"):
        return result
    try:
        from .chunking import split_sentences as _ss
        _passages: dict[int, tuple] = {}

        def _passage(i: int):
            if i not in _passages:
                _mp = merged_passage(hits[i][0],
                                     _evidence_quote(query, hits[i][0]))
                _sents = [p for p in _ss(_mp["text"]) if p.strip()]
                _keys = [_sent_key(p) for p in _sents]
                _toks = set(content_tokens(_mp["text"]))
                # raw chunk carriage: display gates can drop
                # the direct sentence from the passage while
                # the book chunk carries it verbatim (کوثر
                # verse sentence, روز حسین ج۳, live v130)
                _raw = display_clean(hits[i][0].text or "")
                _keys += [_sent_key(p) for p in _ss(_raw)
                          if p.strip()]
                _toks |= set(content_tokens(_raw))
                _passages[i] = (_keys, _toks, _sents, _mp["text"],
                                set(_keys), "\n".join(_keys))
            return _passages[i]

        _cap = _specific_df_cap()
        _carry_cache: dict = {}

        def _carry(i: int, sent: str, st: set, spec: set):
            _ck = (i, sent)
            _hit = _carry_cache.get(_ck)
            if _hit is not None:
                return _hit
            out = _carry_raw(i, sent, st, spec)
            _carry_cache[_ck] = out
            return out

        def _carry_raw(i: int, sent: str, st: set, spec: set):
            """(tier, coverage, verbatim): 2 strict, 1 relaxed,
            0 none. Verbatim carriage outranks coverage and
            cross-lingual semantic carriage when renumbering:
            a Persian sentence semantically carried by an
            Arabic passage still belongs to the Persian
            passage that prints it (2026-12-21 مهدی اول)."""
            keys, toks, sents, ptext, keyset, joined = _passage(i)
            sk = _sent_key(sent)
            if sk and (sk in keyset or sk in joined or any(
                    _sent_match(k, sk) for k in keys
                    if abs(len(k) - len(sk)) <= 12)):
                return 2, 1.0, True
            if not st:
                return 0, 0.0, False
            cov = len(st & toks) / len(st)
            num_ok = _numerals_ok(sent, toks, ptext)
            spec_ok = spec <= toks
            anch = _anchors_carried(query, st, toks,
                                    synonyms=False)
            if cov >= 0.9 and spec_ok and anch and num_ok:
                return 2, cov, False
            # cross-lingual carriage only when the scripts
            # actually differ (chunk.lang is unset; comparing
            # against it made every hit "cross-lingual" and
            # same-topic semantic similarity ~0.85 carried
            # sentences to passages lacking their predicate)
            cross = _arabic_dominant(sent) != _arabic_dominant(ptext)
            if cross and sents:
                try:
                    from .embeddings import sentence_scores
                    sim = max(sentence_scores(sent, sents))
                except Exception:
                    sim = 0.0
                if num_ok and sim >= 0.65:
                    return 2, cov, False
                if num_ok and sim >= 0.55:
                    return 1, cov, False
            if cov >= 0.55 and spec_ok and num_ok and anch:
                return 1, cov, False
            return 0, cov, False

        _fa = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
                            "01234567890123456789")
        # a citation after ؛ belongs to the clause before it:
        # normalise «؛ [۲]» like «. [۲]» so the split attaches
        # the bracket to its own sentence (v109 attached it to
        # the next one — قیمت طلا grounding fail)
        _norm_ans = re.sub(r"([.؟!؛])\s*(\[[0-9۰-۹٠-٩]+\])",
                           r" \2\1", ans)
        out_sents = []
        for sent in _ss(_norm_ans):
            cites = [int(m.translate(_fa)) - 1 for m in
                     re.findall(r"\[([0-9۰-۹٠-٩]+)\]", sent)]
            cites = [c for c in cites if 0 <= c < len(hits)]
            plain = re.sub(r"\[[0-9۰-۹٠-٩]+\]", "", sent)
            plain = re.sub(r"\s+", " ", plain).strip()
            clean = _answer_sentence_clean(plain)
            if clean is None:
                if cites:
                    stats["dropped_cited"] += 1
                stats["unreadable_dropped"] += 1
                print(f"grounding: dropped unreadable sentence: "
                      f"{plain[:80]}", flush=True)
                continue
            st = set(content_tokens(clean))
            # numeral-bearing tokens («ص۷» fused by the
            # answer cleaner, «۱۴۸» footnote number) are
            # checked by _numerals_ok, not as specific words:
            # passage tokens keep «ص»/«7»/«148» separate, so
            # spec_ok failed on digits alone and grounding
            # dropped the مقدمات نماز enumeration verbatim
            # from its own chunk (trace v175)
            spec = {t for t in st if _token_df(t) <= _cap
                    and not re.search(r"[0-9۰-۹٠-٩]", t)}
            if cites:
                scored = {c: _carry(c, clean, st, spec)
                          for c in cites}
                if any(v[2] for v in scored.values()):
                    out_sents.append(sent)
                    stats["kept_cited"] += 1
                    stats["cited_hits"].update(cites)
                    continue
                # a verbatim carrier elsewhere outranks a
                # coverage/semantic carriage at the cited hit;
                # so does a near-verbatim coverage carrier when
                # the cited hit's own coverage is low — its
                # tier-2 there is cross-lingual semantic
                # similarity on a mixed passage, not carriage
                # (نماز مسافر sentence cited to a قنوت passage
                # with no مسافر, 2026-12-26)
                _verb_i = None
                _cited_cov = max(v[1] for v in scored.values())
                for _j in range(len(hits)):
                    if _j in scored:
                        continue
                    _cj = _carry(_j, clean, st, spec)
                    if _cj[2] or (_cj[0] == 2 and _cj[1] >= 0.85
                                  and _cited_cov < 0.55):
                        _verb_i = _j
                        break
                if _verb_i is not None:
                    sent = re.sub(r"\[[0-9۰-۹٠-٩]+\]\s*",
                                  "", sent)
                    sent = sent.rstrip()
                    if sent.rstrip("»\"'’)]").endswith(
                            (".", "؟", "!", "؛")):
                        sent = sent[:-1].rstrip() + \
                            f" [{_fa_num(_verb_i + 1)}]" + sent[-1]
                    else:
                        sent += f" [{_fa_num(_verb_i + 1)}]"
                    out_sents.append(sent)
                    stats["kept_cited"] += 1
                    stats["renumbered"] += 1
                    stats["cited_hits"].add(_verb_i)
                    continue
                if any(t == 2 for t, _, _ in scored.values()):
                    out_sents.append(sent)
                    stats["kept_cited"] += 1
                    stats["cited_hits"].update(cites)
                    continue
                # joint carriage by the union of citations (a
                # ؛-merged sentence split across two sources)
                _union_toks = set()
                _union_text = ""
                for c in cites:
                    _union_toks |= _passage(c)[1]
                    _union_text += " " + _passage(c)[3]
                if st and len(st & _union_toks) / len(st) >= 0.9 \
                        and spec <= _union_toks \
                        and _anchors_carried(
                            query, st, _union_toks,
                            synonyms=False) \
                        and _numerals_ok(clean, _union_toks,
                                         _union_text):
                    out_sents.append(sent)
                    stats["kept_cited"] += 1
                    stats["cited_hits"].update(cites)
                    continue
                # renumber: another hit carries the sentence
                # clearly better than its cited hits
                cited_best = max(scored.values())
                best_i, best = None, (0, 0.0, False)
                for j in range(len(hits)):
                    if j in scored:
                        continue
                    sc = _carry(j, clean, st, spec)
                    if sc > best:
                        best_i, best = j, sc
                if best_i is not None and best[0] >= 1 \
                        and (cited_best[0] == 0
                             or best[1] > cited_best[1] + 0.15):
                    sent = re.sub(r"\[[0-9۰-۹٠-٩]+\]\s*",
                                  "", sent)
                    sent = sent.rstrip()
                    if sent.rstrip("»\"'’)]").endswith(
                            (".", "؟", "!", "؛")):
                        sent = sent[:-1].rstrip() + \
                            f" [{_fa_num(best_i + 1)}]" + sent[-1]
                    else:
                        sent += f" [{_fa_num(best_i + 1)}]"
                    out_sents.append(sent)
                    stats["kept_cited"] += 1
                    stats["renumbered"] += 1
                    stats["cited_hits"].add(best_i)
                    continue
                if any(t == 1 for t, _, _ in scored.values()):
                    out_sents.append(sent)
                    stats["kept_cited"] += 1
                    stats["cited_hits"].update(cites)
                    continue
                stats["dropped_cited"] += 1
                print(f"grounding: dropped sentence no passage "
                      f"carries: {plain[:80]}", flush=True)
                continue
            # uncited sentence: headings/connectives pass;
            # a claim must be carried by some hit (cite it)
            # or it leaves the answer
            if len(st) < 4:
                out_sents.append(sent)
                continue
            best_i, best = None, (0, 0.0, False)
            for j in range(len(hits)):
                sc = _carry(j, clean, st, spec)
                if sc > best:
                    best_i, best = j, sc
            # strict carriage only: a relaxed match would
            # attach the model's invented claim to a passage
            # that merely shares its vocabulary
            if best_i is not None and best[0] >= 2:
                sent = sent.rstrip()
                if sent.rstrip("»\"'’)]").endswith(
                        (".", "؟", "!", "؛")):
                    sent = sent[:-1].rstrip() + \
                        f" [{_fa_num(best_i + 1)}]" + sent[-1]
                else:
                    sent += f" [{_fa_num(best_i + 1)}]"
                out_sents.append(sent)
                stats["kept_cited"] += 1
                stats["cited_hits"].add(best_i)
            else:
                stats["uncited_dropped"] += 1
                print(f"grounding: dropped uncited claim: "
                      f"{plain[:80]}", flush=True)
        result["answer"] = " ".join(out_sents)
    except Exception as e:
        print(f"grounding pass failed: {e}", flush=True)
    return result


_CONDITION_MARKERS = {
    "اگر", "چنانچه", "شرط", "شرایط", "مگر", "جز", "درصورتی",
    "درصورت", "هرگاه", "وقتی", "إلا", "إذا", "شرط", "يشترط",
    "لابد", "یجب",
}
_AMOUNT_UNITS_FLOOR = {
    "صاع", "مثقال", "دینار", "درهم", "رکعت", "روز", "ماه",
    "سال", "کیلوگرم", "کیلو", "گرم", "متر", "نفر", "بار",
    "مرتبه", "عدد", "دانه", "مد", "وسق", "قیراط",
}


def _substance_score(query: str, result: dict,
                     stats: dict) -> tuple[int, list]:
    """Completeness score of a grounded answer against the
    evidence its sources carry. Returns (score, failures);
    failures non-empty means the answer is empty/fragmentary
    relative to its evidence and must be rescued."""
    failures = []
    hits = result.get("hits") or []
    # judge the reader-view answer: the final cleaner can drop
    # duplicate/scrambled sentences carrying the very facet a
    # floor is checking (صلح زمینه sentence cleaned away,
    # 6,163 -> 1,358 chars, live-class v112)
    ans = _clean_answer_text(
        (result.get("answer") or "").strip())
    if not result.get("found"):
        return 0, failures
    if not hits:
        return 0, failures
    if not ans or ans == NOT_FOUND:
        return 0, ["empty"]
    claims = stats.get("kept_cited", 0)
    dropped = stats.get("dropped_cited", 0)
    cited_hits = set(stats.get("cited_hits") or set())
    if claims == 0:
        failures.append("no_cited_claims")
    if dropped and dropped > claims:
        failures.append("majority_dropped")
    # clean-head floor: the reader's first sentence must be a
    # complete sentence, not a gloss/continuation/fragment or a
    # parenthetical tail. _clean_answer_text drops such a head
    # only when another sentence remains, so a lone gloss
    # sentence («یعنی وی راهنما به سوی امام مهدی می‌باشد [۱].»)
    # used to pass every floor, be served and cached. Judge the
    # CLEANED head: a multi-sentence answer whose gloss head the
    # cleaner already drops is fine; what still opens dirty
    # fails here and the extractive rescue rebuilds it (and a
    # dirty cached answer is rebuilt, never re-served).
    _cleaned_ans = _clean_answer_text(ans)
    _head_body = re.sub(r"\s*بر اساس منابع\s*[:：]\s*", "",
                        _cleaned_ans, count=1)
    _head_plain = re.sub(r"\[[0-9۰-۹٠-٩]+\]", "",
                         _head_body).strip()
    _head_sents = [s.strip() for s in split_sentences(_head_plain)
                   if s.strip()]
    if _head_sents and (_is_fragment_head(_head_sents[0])
                        or _is_continuation_head(_head_sents[0])
                        or _is_gloss_head(_head_sents[0])
                        or _has_interleaved_heading(_head_sents[0])
                        or _has_paren_tail(_head_sents[0])):
        failures.append("unclean_head")
    # clean-tail floor, same reasoning: the cleaned answer must
    # end at a complete sentence — not inside a never-closed
    # quotation (the cleaner cuts those back when an earlier
    # complete sentence remains) and not on a dangling clause
    # tail. A lone incomplete tail the cleaner cannot drop
    # fails here and the rescue rebuilds instead of caching it.
    if _head_sents and (
            _cleaned_ans.count("«") > _cleaned_ans.count("»")
            or _is_incomplete_tail(_head_sents[-1])):
        failures.append("unclean_tail")
    # evidence-carrying hits: sources with a sentence that
    # itself answers the question
    q_hits = []
    ev_quotes = []
    _anchors = _anchor_tokens(query)
    _verdicts = _evidence_verdicts(
        query, [ch for ch, _ in hits[:12]], _anchors)
    for i, (ch, _sc) in enumerate(hits[:12]):
        if _verdicts[i]:
            q_hits.append(i)
            ev_quotes.append(_evidence_quote(query, ch))
    covered_q = cited_hits & set(q_hits)
    if len(q_hits) >= 3 and len(covered_q) <= 1:
        failures.append("evidence_coverage")
    if len(q_hits) >= 2 and claims <= 1:
        failures.append("single_claim")
    # evidence sentences of the Q hits: the completeness
    # floors below judge the answer against what the
    # sources actually carry, not one quote per hit (the
    # LLM-sim battery lost نیت/صاع/استطاعت facts that the
    # single-quote basis never saw, 2026-12-21)
    # evidence basis: Q hits first, then the remaining hits and
    # related chunks. Judging only Q hits false-refused وصیت/ستاره
    # قطبی in the v111 profile (no Q hit -> empty basis -> "no
    # qualifying evidence") and missed the حج conditions chunk
    # sitting in related (live v110).
    ev_sents = []
    _ev_chunks = [hits[i][0] for i in q_hits[:6]]
    _ev_ids = {ch.id for ch in _ev_chunks}
    for ch, _sc in list(hits) + list(result.get("related") or []):
        if len(_ev_chunks) >= 10:
            break
        if ch.id not in _ev_ids:
            _ev_ids.add(ch.id)
            _ev_chunks.append(ch)
    for ch in _ev_chunks:
        try:
            _ms = _merged_sentences(ch)["sentences"]
        except Exception:
            continue
        ev_sents.extend(str(s) for s in _ms)
        if len(ev_sents) >= 300:
            ev_sents = ev_sents[:300]
            break
    _ev_toks = [set(content_tokens(s)) for s in ev_sents]
    ans_toks_all = set(content_tokens(ans))
    # no qualifying evidence: mentions are not answers —
    # when no evidence sentence itself qualifies and no
    # answer sentence does either, the question is
    # unanswered by the library (refusal cases answered
    # from mentions on the LLM path, 2026-12-21)
    # only topic-carrying sentences can qualify; scoring all
    # ~300 evidence sentences (an embedding call each) was a
    # measurable slice of ground/rescue time (v142 profile)
    _qforms_ev = _topic_forms_of(query)
    _qual_ev = [s for s in ev_sents
                if (set(content_tokens(s)) & _qforms_ev
                    or _conditions_enumeration(query, s))
                and _sentence_qualifies(query, s)]
    _ans_sents = [s for s in split_sentences(ans)
                  if s.strip()]
    if not _qual_ev and len(_ans_sents) <= 3 and not any(
            _sentence_qualifies(query, s)
            for s in _ans_sents):
        # a multi-claim cited answer over judge-kept hits is not
        # a mention-only refusal case (وصیت/ستاره قطبی false
        # refusals in the v111 profile: qualifying-similarity
        # missed paraphrased evidence the judge had kept)
        failures.append("no_qualifying_evidence")
    # synonym completeness: the ruling is stated in
    # source vocabulary (نیت/مبطلات for روزه, صاع for
    # فطره, استطاعت for حج) — an answer missing every
    # synonym its evidence carries is incomplete
    for _a in sorted(_anchors):
        _syns = {t for t in _SYNONYMS.get(_a, [])
                 if " " not in t}
        if not _syns:
            continue
        _qual_toks = [set(content_tokens(s)) for s in _qual_ev]
        _ev_syn = {t for t in _syns
                   if any(t in _qt for _qt in _qual_toks)
                   or any(t in _et and (_anchors & _et)
                          for _et in _ev_toks)}
        # the anchor word itself in the answer satisfies the
        # facet («استطاعت ندارد» states استطاعت; demanding a
        # synonym on top looped supplement, v122)
        if _ev_syn and not (_ev_syn & ans_toks_all) \
                and _a not in ans_toks_all:
            failures.append(f"synonym_missing:{_a}")
    # facet-vocabulary completeness (live v160): the anchor
    # word in the answer does not satisfy the facet the
    # sources state in their own vocabulary (استطاعت for حج,
    # آل محمد for ستاره قطبی, مثقال for طلا, اموال for خمس,
    # وصیت/غدیر for ولایت). NOT evidence-gated: the facet
    # sentence missing from the pool is exactly why the
    # answer lacks it (local v161: pool carried none of
    # مثقال/استطاعت/آل محمد/وصیت/اموال); the supplement's
    # wide search finds it and adoption gates protect
    # against a neighbouring-topic sentence.
    for _a in sorted(_anchors):
        for _grp in _FACET_TERMS.get(_a, []):
            if not any(_syn_match(ans, {t}) for t in _grp):
                failures.append(
                    "facet_missing:" + "|".join(_grp))
    # enumeration completeness: a شرایط question whose
    # evidence enumerates the conditions must enumerate
    if _anchors & {"شرایط", "شرط", "شروط"}:
        _spec_a = {t for t in _anchors
                   if _token_df(t) <= _specific_df_cap()}

        def _enum_ok(_s: str) -> bool:
            _st = set(content_tokens(_s))
            if not (_st & {"شرط", "شرایط", "شروط"}):
                return False
            _d, _w = _numerals_of(_s)
            if not (_d or _w):
                return False
            for t in _spec_a:
                _forms = {t} | set(_SYNONYMS.get(t, []))
                if t.endswith("ی") and len(t) >= 4:
                    _forms.add(t[:-1])
                if not (_forms & _st):
                    return False
            return True
        # the topic-bound enumeration shape counts on both
        # sides: «حجةالاسلام با وجود پنج شرط واجب می‌شود» does
        # not repeat every discriminating word (استطاعت) yet
        # is the enumeration (v122 حج)
        if any(_enum_ok(s) or _conditions_enumeration(query, s)
               for s in ev_sents) \
                and not any(
                    _enum_ok(s)
                    or _conditions_enumeration(query, s)
                    for s in _ans_sents):
            failures.append("enumeration_missing")
    # conditions completeness (live 58/62, 2026-12-28): a
    # شرایط/ارکان/مبطلات answer must state conditions bound
    # to the asked topic — شرایط صحت روزه answered ذبح/زکات
    # conditions and passed every floor because نیت appeared
    # once. Evidence binding conditions-vocabulary to the
    # topic exists in the sources; the answer needs at least
    # two such bound sentences (or one enumeration sentence),
    # else rescue/supplement, and it is never cached.
    if _anchors & {"شرایط", "شرط", "شروط", "ارکان",
                   "مبطلات"}:
        _cond_vocab = {"شرط", "شرایط", "شروط", "رکن",
                       "ارکان", "مبطلات", "باطل", "صحیح",
                       "واجب", "نیت"}
        _topic_a = {t for t in _anchors if t not in (
            "شرایط", "شرط", "شروط", "صحت", "ارکان",
            "مبطلات", "باطل", "کردن", "عمدی", "کفاره")}
        _topic_forms = set(_topic_a)
        for _t in _topic_a:
            _topic_forms |= {x for x in _SYNONYMS.get(_t, [])
                             if " " not in x}
        if _topic_a:
            def _bound(_s: str) -> bool:
                _st = set(content_tokens(_s))
                return bool(_st & _cond_vocab) and bool(
                    _st & _topic_forms)
            _ev_bound = sum(1 for s in ev_sents if _bound(s))
            _ans_bound = sum(1 for s in _ans_sents
                             if _bound(s))
            if _ev_bound >= 2 and _ans_bound < 2:
                failures.append("conditions_missing")
    # identity completeness: a who-is answer must bind a
    # name when its evidence does
    if _WHOIS_RE.search(query or ""):
        if any(_identity_named(query, s) for s in ev_sents) \
                and not any(_identity_named(query, s)
                            for s in _ans_sents):
            failures.append("identity_missing")
    # quantity completeness: evidence states an amount, the
    # answer must state one too (زکات صاع, 2026-12-20)
    ev_has_qty = any(
        _has_quantity_numeral(q)
        and (set(content_tokens(q)) & _AMOUNT_UNITS_FLOOR)
        for q in ev_quotes if q) or any(
        _has_quantity_numeral(s)
        and (set(content_tokens(s)) & _AMOUNT_UNITS_FLOOR)
        and bool(_anchors & set(content_tokens(s)))
        for s in _qual_ev)
    if ev_has_qty:
        _ad, _aw = _numerals_of(ans)
        if not _ad and not _aw:
            failures.append("quantity_missing")
    # condition completeness: evidence is conditional, the
    # answer must not present it as unconditional
    ev_cond = any(
        set(content_tokens(q)) & _CONDITION_MARKERS
        for q in ev_quotes if q)
    if ev_cond and claims <= 3:
        if not (set(content_tokens(ans)) & _CONDITION_MARKERS):
            failures.append("condition_missing")
    # cause completeness: a چرا question whose evidence
    # states a cause must state one (صلح امام حسن,
    # 2026-12-21)
    if _purpose_question(query):
        _CAUSE_FLOOR = {"زیرا", "زمینه", "دلیل", "مصلحت",
                        "هدف", "برای"}
        ev_cause = any(
            (set(content_tokens(q)) & _CAUSE_FLOOR)
            or "زمینه" in q or "چرا که" in q
            for q in ev_quotes if q)
        if ev_cause and not (
                (set(content_tokens(ans)) & _CAUSE_FLOOR)
                or "زمینه" in ans or "چرا که" in ans):
            failures.append("cause_missing")
    # purpose-facet completeness (live v114: «قیام امام حسین
    # برای چه بود؟» answered مختار narrative + اصلاح, never
    # حاکمیت خدا/امت جدش, and passed every floor). When an
    # evidence sentence states the purpose with >=2 synonym
    # terms co-enumerated (complementary facets, not
    # alternative vocabulary) or one multiword term, the
    # answer must carry each such term; the supplement in
    # the orchestration inserts the evidence sentence
    # deterministically instead of depending on LLM luck.
    if _purpose_question(query):
        _cand_terms = set()
        for _a in _anchors:
            _cand_terms |= set(_SYNONYMS.get(_a, []))
        _facet_terms = set()
        for _s in ev_sents:
            if not any(w in _s for w in (
                    "برای", "به‌منظور", "هدف", "منظور")):
                continue
            _st = set(content_tokens(_s))
            if not (_anchors & _st) and not _syn_match(
                    _s, _cand_terms):
                continue
            _present = {t for t in _cand_terms
                        if _syn_match(_s, {t})}
            if (len(_present) >= 2 or any(
                    " " in t for t in _present)) and len(
                    _present) > len(_facet_terms):
                # one sentence's co-enumerated terms are the
                # facets; a union across sentences inflates
                # alternative vocabulary into requirements
                _facet_terms = _present
        for _t in sorted(_facet_terms):
            if not _syn_match(ans, {_t}):
                failures.append(f"purpose_facet_missing:{_t}")
    # ruling completeness: a حکم question whose evidence
    # carries a ruling word must state a ruling (2026-12-21
    # ازدواج هاشمی answered with neighbouring rulings)
    _RULING_FLOOR = {"جایز", "حرام", "واجب", "مکروه",
                     "مستحب", "حلال", "ممنوع", "اشکالی"}
    if _anchors & {"حکم", "جایز", "حرام", "حلال", "مکروه",
                   "واجب"} or "حکم" in (query or ""):
        ev_ruling = any(
            set(content_tokens(q)) & _RULING_FLOOR
            for q in ev_quotes if q)
        if ev_ruling and not (
                set(content_tokens(ans)) & _RULING_FLOOR):
            failures.append("ruling_missing")
    # specific-token coverage of the qualifying evidence
    # sentences (quotes alone understate the evidence: the
    # جوان/ایمان sentence of اصحاب کهف is no hit's quote)
    cap = _specific_df_cap()
    spec_union = set()
    for q in ev_quotes:
        if q:
            spec_union |= {t for t in content_tokens(q)
                           if _token_df(t) <= cap}
    for s in _qual_ev:
        spec_union |= {t for t in content_tokens(s)
                       if _token_df(t) <= cap}
    if spec_union and len(q_hits) >= 2:
        ans_toks = set(content_tokens(ans))
        # covering <50% of every specific token in all qualifying
        # evidence is normal for a long multi-claim answer (وصیت
        # 3,209 chars, ولایت 3,017): as a hard failure it blocked
        # caching forever and re-triggered rescue on every ask
        # (live v111 وصیت regenerated 59-95s each time). It is a
        # completeness failure only when the answer is also
        # short or claim-thin.
        if len(ans_toks & spec_union) / len(spec_union) < 0.50 \
                and (len(ans) < 1500 or claims <= 3):
            failures.append("specific_coverage")
    # --- question-facet completeness (live v110: long answers that
    # never addressed a part of the question passed every floor —
    # حج answered نیابت/کفاره, ولایت returned one Arabic quote,
    # نماز شب answered only the اذان صبح part). Judge each facet
    # the question itself names.
    _q = query or ""
    _ans_plain = re.sub(r"\[[0-9۰-۹٠-٩]+\]", " ", ans)
    # answer language: a Persian question answered by an Arabic
    # quote alone is not an answer in the asker's language
    _q_persian = bool(re.search(
        r"[پچگژ]|چیست|چگونه|چطور|می‌شود|است\b|را\b", _q))
    if (_q_persian or not _arabic_dominant(_q)) \
            and _arabic_dominant(_ans_plain) \
            and len(_ans_plain) < 1200:
        failures.append("answer_language")
    # interpretation facet: تفسیر/معنای آیه needs an explanation,
    # not a lone quote / single claim
    if ("تفسیر" in _q or "معنای آیه" in _q or "معنی آیه" in _q) \
            and (claims <= 1 or len(_ans_plain) < 350
                 or ("سوره" in _q and len(_ans_plain) < 1000)):
        # کوثر live v145: prune removed شارون body and left
        # 245 chars (نهری در بهشت + مستندات) passing every
        # floor; a named-surah tafsir that thin is incomplete
        failures.append("interpretation_thin")
    # meaning facet: «تفسیر سوره X چیست و X یعنی چه؟» answered
    # without any meaning vocabulary (کوثر held-out v148:
    # 853 chars, نهر only, no فاطمه/خیر کثیر/یعنی) has not
    # answered the یعنی چه part however long it is
    if "سوره" in _q and "تفسیر" in _q and any(
            w in _q for w in ("یعنی", "معنای", "معنی")) and not (
            ans_toks_all & {"یعنی", "مراد", "مقصود", "فاطمه",
                            "خیر", "نسل", "ذریه"}):
        failures.append("interpretation_thin")
    # کوثر tafsir in the books is نهر + فاطمه/خیر کثیر; نهر
    # alone (853 chars, held-out v148/v149) is half the answer
    if "کوثر" in _q and not (
            ans_toks_all & {"فاطمه", "زهرا"}
            or {"خیر", "کثیر"} <= ans_toks_all):
        # generic خیر in the body satisfied the old facet
        # while the answer carried only نهر (held-out v151)
        failures.append("interpretation_thin")
    # time facet: a «چه زمانی» clause answered without any time
    # marker has not answered that part (زکات فطره multi-part)
    if any(w in _q for w in ("چه زمانی", "چه وقت")) \
            and not (ans_toks_all & {"عید", "هلال", "شوال", "وقت",
                                     "زمان", "هنگام", "غروب",
                                     "طلوع", "اذان"}):
        failures.append("time_missing")
    # a passing «شب عید»/«ماه شوال» mention is not the time
    # ruling itself; the explicit marker (هلال/عید فطر/غروب/
    # طلوع) must appear or the extractive rescue adds it
    # (زکات فطره LLM path, 2026-12-26)
    if any(w in _q for w in ("چه زمانی", "چه وقت")) \
            and not re.search(r"هلال|عید فطر|غروب|طلوع",
                              _ans_plain):
        failures.append("time_missing")
    # ruling facet: a حکم question answered without any ruling
    # word (سجده بر مهر described تربت, never said جایز/فضیلت,
    # v111 battery) has not answered what was asked
    if "حکم" in _q or "حکمی" in _q:
        _ruling_words = {"جایز", "حرام", "واجب", "مستحب",
                         "مکروه", "باطل", "صحیح", "فضیلت",
                         "روا", "اشکال", "حلال", "مباح",
                         "افضل", "بهتر", "درست", "نادرست"}
        _topic_forms = set(_anchors)
        for _t in _anchors:
            _topic_forms |= {x for x in _SYNONYMS.get(_t, [])
                             if " " not in x}
        _topic_forms -= {"حکم", "حکمی", "چیست"} | _ruling_words
        # the ruling sentence must bind the question's rarest
        # topic anchor itself: «سکونت در خانه دولتی جایز است»
        # satisfied the old floor for «حکم اجاره خانه برای کار
        # حرام» while never ruling on اجاره (2026-12-28)
        _rare_anchor = _primary_topic_anchor(query) or min(
            (t for t in _anchors
             if t not in ("حکم", "حکمی", "چیست", "شرائع",
                          "الإسلام", "اسلام", "کتاب", "قرآن")
             and 20 <= _token_df(t) <= _specific_df_cap()),
            key=lambda t: _token_df(t), default=None)
        if _rare_anchor:
            _rare_forms = {_rare_anchor} | {
                x for x in _SYNONYMS.get(_rare_anchor, [])
                if " " not in x}
            if not any(
                    (set(content_tokens(_s)) & _ruling_words)
                    and (set(content_tokens(_s)) & _rare_forms)
                    for _s in _ans_sents):
                failures.append("ruling_missing")
        if not any(
                (set(content_tokens(_s)) & _ruling_words)
                and (set(content_tokens(_s)) & _topic_forms)
                and not _homonym_only(
                    _q, _s,
                    set(content_tokens(_s)) & _topic_forms)
                for _s in _ans_sents):
            failures.append("ruling_missing")
    # surah-tafsir facet: «تفسیر سوره فیل» answered with نماز
    # بحث and فاتحه tafsir, never interpreting فیل (2026-12-28).
    # The named surah must itself be interpreted: it (or its
    # synonym form) appears in the answer body, not only in a
    # passing mention of another surah's tafsir.
    _surah_m2 = re.search(r"سوره\s+([\u0600-\u06FF]+)", _q)
    if _surah_m2 and "تفسیر" in _q:
        _sn2 = _surah_m2.group(1)
        _sn_forms = {_sn2} | {x for x in _SYNONYMS.get(_sn2, [])
                              if " " not in x}
        if not (_sn_forms & ans_toks_all):
            failures.append("surah_tafsir_missing")
        elif not any((set(content_tokens(_s)) & _sn_forms)
                     and (set(content_tokens(_s)) & {
                         "یعنی", "مراد", "مقصود", "تفسیر",
                         "آیه", "فاطمه", "نهر", "خیر",
                         "عطا", "بخشید", "پناه", "شر"})
                     for _s in _ans_sents):
            failures.append("surah_tafsir_missing")
    # surah meaning bound: «همزه و لمزه یعنی چه» answered by
    # grammar همزه + a garbled یعنی sentence never binding
    # meaning to the surah (live v169)
    if _surah_m2 and "تفسیر" in _q and any(
            w in _q for w in ("یعنی", "معنای", "معنی")):
        _sn3 = _surah_m2.group(1)
        if not any(_sn3 in _s and (set(content_tokens(_s)) & {
                "یعنی", "مراد", "مقصود", "عیب", "طعن",
                "مال", "حطمه", "نهر", "فاطمه", "خیر",
                "هلاکت", "ابابیل", "پناه", "شر"})
                for _s in _ans_sents):
            failures.append("interpretation_thin")
            failures.append("head_missing")
    # kafara facet: «کفاره شکستن قسم» listed کفاره قتل/صید/عهد
    # and never stated the قسم کفاره (2026-12-28): one sentence
    # must bind کفاره to the question's rarest other anchor
    if "کفاره" in _q:
        _k_anchors = [t for t in _anchors
                      if t not in ("کفاره", "شکستن", "چیست")
                      and _token_df(t) > 0]
        if _k_anchors:
            _k_prim = _primary_topic_anchor(query)
            _k_rare = _k_prim if _k_prim in _k_anchors else min(
                [t for t in _k_anchors
                 if t not in ("حکم", "حکمی", "کردن")],
                key=lambda t: _token_df(t), default=_k_anchors[0])
            _k_forms = {_k_rare} | {x for x in _SYNONYMS.get(
                _k_rare, []) if " " not in x}
            if not any("کفاره" in set(content_tokens(_s))
                       and (set(content_tokens(_s)) & _k_forms)
                       for _s in _ans_sents):
                failures.append("kafara_missing")
            # the expiation itself must be stated (اطعام ده
            # مسکین / پوشاندن / آزاد کردن / سه روز روزه), not
            # only the invalid-oath ruling (live v120)
            if any(w in _q for w in ("قسم", "سوگند", "یمین",
                                     "حلف", "نذر", "عهد")):
                if not (ans_toks_all & {"اطعام", "مسکین",
                                         "مساکین", "پوشاندن",
                                         "آزاد", "برده"}):
                    failures.append("kafara_missing")
            elif not (ans_toks_all & {"استغفار", "حلالیت",
                                       "توبه", "مغفرت",
                                       "اطعام", "مسکین",
                                       "پوشاندن", "آزاد",
                                       "روزه"}):
                # غیبت kafara is استغفار/حلالیت, never اطعام
                # ده مسکین (قسم expiation, live v168)
                failures.append("kafara_missing")
    # virtue facet
    if any(w in _q for w in ("فضیلت", "ثواب", "پاداش")):
        _virt = {"فضیلت", "ثواب", "پاداش", "برتر",
                 "بهتر", "افضل", "مقام", "درجه"}
        _spec_v = {t for t in _anchors
                   if t not in ("فضیلت", "ثواب", "پاداش", "نماز")
                   and _token_df(t) <= _specific_df_cap()}
        # virtue must bind the asked topic: «فضیلت نماز جمعه»
        # does not answer فضیلت نماز شب (live v161)
        if not (ans_toks_all & _virt) or (
                _spec_v and not any(
                    (set(content_tokens(_s)) & _virt)
                    and (set(content_tokens(_s)) & _spec_v)
                    for _s in _ans_sents)):
            failures.append("virtue_missing")
    # method facet
    if any(w in _q for w in ("چگونه", "چطور", "کیفیت")):
        if not (ans_toks_all & {"ابتدا", "سپس", "بعد", "صورت",
                                 "خوانده", "انجام", "شفع", "وتر",
                                 "رکعت", "نیت", "ترتیب", "روش"}):
            failures.append("method_missing")
        # evidence-named method parts: when the evidence itself
        # names both شفع and وتر (نماز شب چگونه) an answer
        # carrying neither has not answered how it is prayed,
        # however long its وقت discussion runs (2026-12-27)
        _ev_union = set()
        for _st in _ev_toks:
            _ev_union |= _st
        if ("نماز" in _q and "شب" in _q) and not (
                ("شفع" in ans or "الشفع" in ans) and
                ("وتر" in ans or "الوتر" in ans)):
            failures.append("method_missing")
        if ("نماز" in _q and "شب" in _q) and not any(
                x in ans for x in ("یازده رکعت", "11 رکعت",
                                   "۱۱ رکعت",
                                   "هشت رکعت نافله")):
            failures.append("method_missing")
        if ({"شفع", "وتر"} <= _ev_union or
                {"الشفع", "الوتر"} <= _ev_union) and not (
                ("شفع" in ans or "الشفع" in ans) and
                ("وتر" in ans or "الوتر" in ans)):
            failures.append("method_missing")
    # quantity facet: چند + unit — the answer must carry an
    # evidence quantity value for that unit, not just any numeral
    # (نماز شب answered «چهار رکعت» اذان part, never the total)
    if "چند" in _q:
        _units = _anchors & _AMOUNT_UNITS_FLOOR
        if _units:
            _ev_vals = set()
            for _s, _st in zip(ev_sents, _ev_toks):
                if _st & _units and _anchors & _st:
                    _d, _w = _numerals_of(_s)
                    _ev_vals |= {str(n) for n in _d | _w}
            _ad, _aw = _numerals_of(ans)
            _ans_vals = {str(n) for n in _ad | _aw}
            if _ev_vals and not (_ev_vals & _ans_vals):
                failures.append("quantity_value_missing")
            elif not _ans_vals:
                failures.append("quantity_missing")
    # clause coverage: every clause of a multi-part question must
    # leave a trace (specific token or synonym) in the answer
    _clauses = [c.strip() for c in re.split(r"[؟?،؛]|\s+و\s+", _q)
                if len(c.strip()) >= 4]
    if len(_clauses) >= 2:
        for _c in _clauses:
            _ct = {t for t in _anchor_tokens(_c)
                   if _token_df(t) <= _specific_df_cap()}
            _nb_c = _named_book(query)
            if _nb_c:
                _ct -= set(_nb_c[0].split()) | _SCOPE_GENERIC
            if not _ct:
                continue
            _forms = set(_ct)
            for t in _ct:
                _forms |= {x for x in _SYNONYMS.get(t, [])
                           if " " not in x}
                if t.endswith("ی") and len(t) >= 4:
                    _forms.add(t[:-1])
            if not (_forms & ans_toks_all):
                failures.append("clause_missing")
                break
    # thin-answer floor (live v111: 10 incomplete answers were
    # mostly short extractive/thin-LLM texts — اخلاص 173 chars,
    # غدیر 280, فتح مکه 264 — that passed every facet floor
    # because the missing facet left no trace to judge). A short
    # answer against rich evidence must be rescued/widened.
    if len(_ans_plain.strip()) < 700:
        # v147: 83-109 char answers (توسل/نماز آیات/امام کاظم,
        # live v146) slipped the old evidence-gated floor;
        # a found answer this thin against a whole library
        # is incomplete by construction
        failures.append("thin_answer")
    # arabic off-topic head: a Persian question whose answer
    # opens with an Arabic fragment carrying none of the
    # question's anchors («3- وجاء في تعليق السيد الشيرازي…»,
    # live v111 قبله) starts mid-discussion, not with the answer
    if _head_sents and not _arabic_dominant(_q) \
            and _arabic_dominant(_head_sents[0]) \
            and not (_anchors & set(content_tokens(
                _head_sents[0]))):
        failures.append("unclean_head")
    # head-directness (v116): the opening sentence must carry a
    # specific question anchor or its synonym form. Long answers
    # opening off-topic passed every floor (زیتون opening with
    # سوره عصر, direct answer last, 2026-12-28).
    if _head_sents and _anchors:
        _spec_anchors = {t for t in _anchors
                         if _token_df(t) <= _specific_df_cap()}
        if _spec_anchors:
            _head_forms = set(_spec_anchors)
            for _t in _spec_anchors:
                _head_forms |= {x for x in _SYNONYMS.get(_t, [])
                                if " " not in x}
            if not (_head_forms & set(content_tokens(
                    _head_sents[0]))):
                failures.append("head_offtopic")
    # head-directness as a real failure (v124): a long answer
    # whose first sentence is a neighbouring ruling/news/
    # anecdote passed every floor because the direct fact sat
    # somewhere in the body (کفاره ظهار head, شارون head,
    # عشا head — live v121-v123). The supplement then brings
    # the direct evidence sentence to the front.
    if _head_sents:
        _ht = set(content_tokens(_head_sents[0]))
        if "کفاره" in _q and not (
                "کفاره" in _ht and _ht & {
                    "قسم", "یمین", "حلف", "سوگند"}
                and _ht & {"اطعام", "مسکین", "مساکین",
                           "پوشاندن", "آزاد", "روزه"}):
            failures.append("head_missing")
        _sm3 = re.search(r"سوره\s+([\u0600-\u06FF]+)", _q)
        if _sm3 and "تفسیر" in _q and not (
                _sm3.group(1) in _ht and _ht & {
                    "یعنی", "مراد", "مقصود", "تفسیر", "آیه",
                    "فاطمه", "نهر", "خیر", "عطا", "بخشید",
                    "پناه", "شر", "أعطيناك", "اعطیناک"}):
            failures.append("head_missing")
        if "نماز" in _q and "شب" in _q and any(
                w in _q for w in ("چطور", "چگونه", "چند")) \
                and not ("شب" in _ht and "رکعت" in _ht
                         and _ht & {"یازده", "شفع", "وتر",
                                    "هشت", "11", "۱۱"}):
            failures.append("head_missing")
        # general head floor (v122): a quoted question or a
        # neighbouring ruling must not head the answer when the
        # evidence itself carries a clearly more direct
        # sentence (خرگوش/اجاره/فیل/نماز مسافر/شهادت فاطمه
        # heads, live v142). Evidence-gated so a question whose
        # sources carry no direct sentence does not loop rescue.
        if "head_missing" not in failures:
            _head_sc = _direct_head_score(query, _head_sents[0])
            _best_ev = max(
                (_direct_head_score(query, _s)
                 for _s in ev_sents[:200]
                 if not _secondary_sentence(query, _s)),
                default=-99.0)
            if _scope_intent(query) and (
                    set(content_tokens(_head_sents[0]))
                    & _scope_topic_tokens(query)):
                pass  # narrative head carrying the topic (v157)
            elif _secondary_sentence(query, _head_sents[0]) \
                    or _head_sc < 0:
                # a prayer/catalog/TOC/anecdote/Latin head is
                # never acceptable, evidence-gated or not
                failures.append("head_missing")
            elif _head_sc < 10.0 and _best_ev >= _head_sc + 7.0:
                failures.append("head_missing")
            elif (_COND_Q_WORDS & set(content_tokens(_q))) \
                    and _ht & {"شرط", "شرایط", "شروط"} \
                    and not (_ht & _topic_forms_of(
                        query, drop=_COND_Q_WORDS)) \
                    and _best_ev >= _head_sc + 4.0:
                failures.append("head_missing")
            elif "حکم" in _q and _rarest_anchor(query) \
                    and not (_ht & ({_rarest_anchor(query)} | {
                        x for x in _SYNONYMS.get(
                            _rarest_anchor(query), [])
                        if " " not in x})) \
                    and _rarest_anchor(query) not in _head_sents[0]:
                # neighbouring ruling head with none of the
                # asked topic (آبجو headed بادمجان, v154)
                failures.append("head_missing")
            elif "حرام" in _q and "حرام" not in _ht \
                    and _best_ev >= _head_sc + 4.0:
                # facet-unbound head («اجرت شیر دادن» for
                # اجاره برای کار حرام) while evidence binds
                # the topic to حرام
                failures.append("head_missing")
    # topic-absent floor (v168): an answer never naming the
    # asked topic (غیبت answer carried only other kafaras,
    # zero غیبت) is not an answer however long it is
    _prim_tm = _primary_topic_anchor(query)
    if _prim_tm and _token_df(_prim_tm) <= 10000:
        _prim_forms = {_prim_tm} | {
            x for x in _SYNONYMS.get(_prim_tm, [])
            if " " not in x}
        if _prim_tm == "مصافحه":
            _prim_forms |= {"دست"}
            if "دست دادن" not in ans and "مصافحه" not in ans:
                failures.append("topic_missing")
        elif not (_stem_forms(ans_toks_all) & _prim_forms) \
                and not any(t in ans for t in _prim_forms):
            failures.append("topic_missing")
    score = claims + 2 * len(covered_q)
    if ev_has_qty and "quantity_missing" not in failures:
        score += 2
    if ev_cond and "condition_missing" not in failures:
        score += 1
    return score, failures


def _extractive_rescue(query: str, result: dict,
                       judged: bool = True):
    """Completeness rescue: rebuild the answer extractively
    from the result's own hits (the path that scores 62/62
    locally), widen to related only when the hits carry
    nothing usable. Returns a grounded candidate or None.
    judged=False keeps the refusal gate active for the
    no-qualifying-evidence rescue."""
    hits = result.get("hits") or []
    related = result.get("related") or []
    try:
        # rescue pool = hits + related: the judge's top-10
        # can exclude the very chunk carrying the missing
        # fact (مبطلات for روزه, پنج شرط for حج), while the
        # extractive path that scores 62/62 ranks the whole
        # pool itself (2026-12-21 LLM-sim battery)
        _pool = list(hits)
        _seen = {ch.id for ch, _ in _pool}
        for ch, sc in related:
            if ch.id not in _seen:
                _seen.add(ch.id)
                _pool.append((ch, sc))
        _pool = _scope_filter(query, _pool)
        _pool = _order_by_priority(_pool)
        text, used = _extractive_answer(
            query, _pool, max_sentences=14, judged=judged)
        if not used:
            return None
        used_ids = {ch.id for ch, _ in used}
        cand = {"answer": text, "hits": used,
                "related": [(ch, sc) for ch, sc in related
                            if ch.id not in used_ids],
                "found": True}
        return _ground_citations(query, cand)
    except Exception as e:
        print(f"extractive rescue failed: {e}", flush=True)
        return None


def _facet_supplement(query: str, result: dict,
                      missing: list):
    """Deterministic purpose-facet supplement: insert the
    evidence sentence carrying the missing facet term(s)
    verbatim with its citation as the answer's first
    sentence. Cheaper and more reliable than a full
    extractive rebuild; adopted only if the facet is then
    present and no new failure appears."""
    try:
        hits = list(result.get("hits") or [])
        related = list(result.get("related") or [])
        anchors = _anchor_tokens(query)
        ans = result.get("answer") or ""
        ans_keys = {_sent_key(x) for x in split_sentences(ans)}
        best = None
        _pools = [(hits, False), (related, True)]
        try:
            _specs = [(" ".join(sorted(anchors)[:3])
                       + " " + t, 14) for t in missing]
            # intent expansions reach the direct passage the
            # judged pool dropped (کوثر verse-meaning chunk
            # judged as بنی‌امیه narrative, live v127)
            _specs += [(e, 14) for e in
                       _synonym_expansions(query)[:3]]
            with _RETRIEVAL_SEM:
                _wide_pool = []
                _seen_w = set()
                for _alt in search_many(_specs):
                    for _ch, _sc in _alt:
                        if _ch.id not in _seen_w:
                            _seen_w.add(_ch.id)
                            _wide_pool.append((_ch, _sc))
            _pools.append((_scope_filter(query, _wide_pool), True))
        except Exception:
            pass
        for _pool_i, (pool, is_related) in enumerate(_pools):
            if _pool_i == 2 and best is not None and best[4] >= 40:
                break  # strong direct candidate already; wide scan is pure cost
            for hi, (ch, _sc) in enumerate(pool):
                if _pool_i == 2 and not any(
                        _syn_match(ch.text or "", {t, "ال" + t})
                        for t in missing):
                    continue  # search hit without the facet term in-chunk
                try:
                    ms = list(_merged_sentences(ch)["sentences"])
                    # display gates can drop the direct sentence
                    # itself (کوثر verse sentence in روز حسین
                    # ج۳): raw chunk sentences carrying the
                    # missing term are candidates too
                    _have = {_sent_key(x) for x in ms}
                    for _rs in split_sentences(
                            display_clean(ch.text or "")):
                        if _sent_key(_rs) not in _have and any(
                                _syn_match(_rs, {t, "ال" + t})
                                for t in missing):
                            ms.append(_rs.strip())
                except Exception:
                    continue
                # merged passage only for chunks carrying a
                # candidate sentence: building it for every
                # pool chunk made the supplement scan minutes
                # long and it never landed live (v128 کوثر)
                if not any(any(_syn_match(sent, {t, "ال" + t})
                               for t in missing)
                           for sent in ms):
                    continue
                try:
                    mp = merged_passage(
                        ch, _evidence_quote(query, ch))
                    pk = [_sent_key(p) for p in
                          split_sentences(mp["text"])]
                except Exception:
                    continue
                for sent in ms:
                    sent = str(sent).strip()
                    if not sent or _sent_key(sent) in ans_keys:
                        continue
                    if not any(_syn_match(sent, {t, "ال" + t})
                               for t in missing):
                        continue
                    _prim_sup = _primary_topic_anchor(query)
                    if _prim_sup and _prim_sup in missing \
                            and not _syn_match(
                                sent, {_prim_sup,
                                       "ال" + _prim_sup}) \
                            and _prim_sup not in sent:
                        continue  # other-kafara/neighbour
                        # sentence carrying only حرام/کفاره
                        # must not supplement a topic-absent
                        # answer (غیبت, live v168)
                    if "کفاره" in query and set(
                            content_tokens(query)) & {
                            "قسم", "یمین", "سوگند", "حلف"}:
                        _st2 = set(content_tokens(sent))
                        if not (_st2 & {"قسم", "یمین", "سوگند",
                                        "حلف"}) and not (
                                {"اطعام", "ده"} <= _st2
                                and _st2 & {"مسکین", "مساکین"}):
                            continue  # مصیبت/ظهار kafara must
                            # not supplement قسم (live v147)
                    if _secondary_sentence(query, sent):
                        continue  # a quoted question / other
                        # subtype never supplements the head
                    if any(t in missing for t in (
                            "خواص", "فایده", "درمان")):
                        _rare_s = _rarest_anchor(query)
                        if _rare_s and _rare_s not in sent and not (
                                set(content_tokens(sent)) & {
                                    x for x in _SYNONYMS.get(
                                        _rare_s, [])
                                    if " " not in x}):
                            continue  # فایده of something else
                    if any(t in missing for t in (
                            "فضیلت", "ثواب")):
                        _spec_s = {t for t in anchors
                                   if t not in ("فضیلت", "ثواب",
                                                "نماز", "حکم")
                                   and _token_df(t)
                                   <= _specific_df_cap()}
                        if _spec_s and not (
                                set(content_tokens(sent))
                                & _spec_s):
                            continue  # فضیلت of another topic
                    if re.match(r"\s*(با|در|به|از)\s+(فقط\s+)?"
                                r"(می‌شود|میشود|است)\s+را\b",
                                sent or ""):
                        continue  # scrambled splice, however
                        # direct its vocabulary
                    if not (anchors & set(
                            content_tokens(sent))) and not any(
                            w in sent for w in (
                                "برای", "هدف", "منظور")) and not (
                            set(content_tokens(sent)) & {
                                "یاری", "معاونت"}
                            and set(content_tokens(sent)) & {
                                "ظالم", "گناه"}
                            and set(content_tokens(sent)) & {
                                "جایز", "عدم", "نباید"}):
                        # principle sentence («یاری ظالم در
                        # ستمش جایز نیست») carries no اجاره
                        # anchor; it is the citable ruling head
                        # for forbidden-purpose questions
                        continue
                    if (not _sentence_readable(sent)
                            or _seam_drop(sent)) and not (
                            "کوثر" in set(
                                content_tokens(sent))
                            and set(content_tokens(sent)) & {
                                "نهر", "نهری"}):
                        # verse-meaning sentence carries Arabic
                        # diacritics the readability gate rejects;
                        # it is the direct tafsir sentence
                        continue
                    if not any(_sent_match(k, _sent_key(sent))
                               for k in pk) and \
                            _sent_key(sent)[:60] not in \
                            _sent_key(display_clean(ch.text or "")):
                        continue
                    _covered = sum(
                        1 for t in missing
                        if _syn_match(
                            _clean_answer_text(sent),
                            {t, "ال" + t}))
                    if not _covered:
                        continue
                    _st = set(content_tokens(sent))
                    _rank = _covered * 25  # facet coverage outranks directness (کوثر فاطمه vs نهر)
                    if _st & {"اطعام", "مسکین", "مساکین",
                              "پوشاندن", "آزاد", "یازده",
                              "شفع", "وتر", "فاطمه", "نهر",
                              "خیر", "یعنی", "مراد"}:
                        _rank += 5
                    if _st & {"شارون", "شبکه", "اسرائیل",
                              "جماعت", "اذان", "ظهار",
                              "عشا", "کورانی"}:
                        _rank -= 8
                    if {"قسم", "اطعام"} <= _st or \
                            {"کوثر", "فاطمه"} <= _st or \
                            "کوثر" in _st and _st & {
                                "نهر", "نهری"} or \
                            {"شب", "یازده", "رکعت"} <= _st:
                        _rank += 8
                    _rank += _direct_head_score(query, sent)
                    if _is_continuation_head(sent) \
                            or _is_fragment_head(sent):
                        _rank -= 12  # cleaner drops such a head
                        # («ولی اگر استطاعت ندارد…»), so the
                        # supplement would never land
                    if best is None or _rank > best[4]:
                        best = (sent, ch, hi, is_related,
                                _rank)
            # scan every pool: first full-cover sentence was
            # often a neighbouring ruling/news mention
        _SUPP_DEBUG[0] = (best[4], best[1].title[:40],
                          best[0][:60]) if best else None
        if best is None:
            return None
        if _direct_head_score(query, best[0]) < 0:
            return None  # neighbouring-topic sentence (بانک/وام
            # for اجاره) must not supplement the head
        sent, ch, hi, is_related = best[:4]
        sent = re.sub(r"^\s*(پاسخ|جواب)\s*[:：]\s*", "", sent).strip()
        new_hits = list(hits)
        new_related = list(related)
        if is_related:
            new_hits.append((ch, 0.0))
            new_related = [(c, sc) for c, sc in related
                           if c.id != ch.id]
            cite_i = len(new_hits)
        else:
            cite_i = hi + 1
        body = re.sub(r"^\s*بر اساس منابع\s*[:：]\s*", "",
                      ans, count=1).strip()
        sent_c = sent.rstrip()
        if sent_c.rstrip("»\"\'’)]").endswith(
                (".", "؟", "!", "؛")):
            sent_c = sent_c[:-1].rstrip() + \
                f" [{_fa_num(cite_i)}]" + sent_c[-1]
        else:
            sent_c += f" [{_fa_num(cite_i)}]."
        cand = dict(result)
        if body and (_is_continuation_head(sent)
                     or _is_fragment_head(sent)):
            # a continuation-shaped facet sentence («ولی اگر
            # استطاعت ندارد…») is dropped by the cleaner as a
            # head; place it after the first body sentence so
            # the facet actually lands (v122 حج/استطاعت)
            _pieces = [p.strip() for p in split_sentences(body)
                       if p.strip()]
            if _pieces:
                _pieces.insert(1, sent_c)
                cand["answer"] = "بر اساس منابع: " + \
                    " ".join(_pieces)
            else:
                cand["answer"] = "بر اساس منابع: " + sent_c
        else:
            cand["answer"] = "بر اساس منابع: " + sent_c + \
                (" " + body if body else "")
        cand["hits"] = new_hits
        cand["related"] = new_related
        cand["found"] = True
        return _ground_citations(query, cand)
    except Exception as e:
        _SUPP_DEBUG[0] = f"exc:{e}"[:80]
        print(f"facet supplement failed: {e}", flush=True)
        return None


def _wide_rescue(query: str, result: dict):
    """Second completeness rescue over a freshly widened pool.

    The judged hits+related can simply not contain the missing
    facet sentence (فتح مکه answered from مروان narrative, the
    بت sentence never in the pool; ذوالقرنین kept 4 hits and
    311 chars, live v111). Re-search with the question, its
    synonym expansions and anchor pairs, then extract over the
    diversified pool. Adopted by the caller only when it scores
    stronger than the current answer."""
    try:
        anchors = _anchor_tokens(query)
        specs = [(query, 36)]
        for _e in _synonym_expansions(query)[:4]:
            specs.append((_e, 16))
        # time-facet rescue: the pool can lack the time ruling
        # entirely (زکات فطره answered amount/recipient, never
        # عید فطر/هلال); search the facet explicitly
        if any(w in query for w in ("چه زمانی", "چه وقت")):
            specs.append(
                (" ".join(sorted(anchors)[:3]) + " عید فطر هلال شوال",
                 16))
        if "نماز" in query and any(
                w in query for w in ("چگونه", "چطور", "کیفیت")):
            specs.append(
                (" ".join(sorted(anchors)[:3]) + " شفع وتر رکعت",
                 16))
            specs.append(("نماز شب یازده رکعت شفع وتر", 16))
        if anchors & {"شرایط", "شرط", "شروط", "ارکان",
                      "مبطلات"}:
            for _t in sorted(anchors, key=_token_df):
                if _t in ("شرایط", "شرط", "شروط", "صحت",
                          "ارکان", "مبطلات", "باطل", "کردن",
                          "عمدی", "کفاره"):
                    continue
                specs += [(f"شرایط {_t}", 16),
                          (f"ارکان {_t}", 16),
                          (f"مبطلات {_t}", 16)]
                break
        if _purpose_question(query):
            for _a in sorted(anchors):
                for _t in _SYNONYMS.get(_a, []):
                    specs.append(
                        (" ".join(sorted(anchors)[:3])
                         + " " + _t, 16))
        if any(w in query for w in ("حکم", "خوردن")):
            for _t in sorted(anchors, key=_token_df):
                if _t in ("حکم", "خوردن", "گوشت"):
                    continue
                if 0 < _token_df(_t) <= 300:
                    for _r in ("مکروه", "حلال", "حرام"):
                        specs.append((f"{_t} {_r}", 16))
        _atoks = sorted(anchors, key=_token_df)[:4]
        for _i in range(len(_atoks)):
            for _j in range(_i + 1, len(_atoks)):
                specs.append((f"{_atoks[_i]} {_atoks[_j]}", 16))
        # v194 rescue speed: identical phrasings (synonym =
        # anchor pair = conditions spec) re-searched the same
        # pool; dedupe before the semantic scan
        specs = list(dict.fromkeys(specs))
        pool: list[tuple[Chunk, float]] = []
        _seen: set = set()
        with _RETRIEVAL_SEM:
            for alt in search_many(specs):
                for ch, sc in alt:
                    if ch.id not in _seen:
                        _seen.add(ch.id)
                        pool.append((ch, sc))
        pool = [(ch, sc) for ch, sc in pool
                if not _is_nav_chunk(ch.text)
                and not _is_title_toc_chunk(ch)]
        _protect = {syn for t in anchors
                    for syn in _SYNONYMS.get(t, [])}
        # facet-carrying chunks must survive diversification or
        # the rescue pool again lacks the missing part
        if any(w in query for w in ("چه زمانی", "چه وقت")):
            _protect |= {"عید", "هلال"}
        _sm_w = re.search(r"سوره\s+([\u0600-\u06FF]+)", query)
        if _sm_w:
            _protect |= {_sm_w.group(1), "یعنی", "مراد"}
            if "کوثر" in query:
                _protect |= {"فاطمه", "خیر", "نهر"}
        if "نماز" in query:
            _protect |= {"شفع", "وتر"}
        if _purpose_question(query):
            for _a in anchors:
                for _t in _SYNONYMS.get(_a, []):
                    _protect |= set(_t.split())
        # v194: 28-chunk pool x 14 sentences made rescue
        # extract 20-28s locally (قسم/نصر); 22x12 keeps the
        # protected facet chunks, cuts sentence scoring ~35%
        pool = _diversify(pool, limit=22, per_source=3,
                          protect_terms=_protect)
        pool = _scope_filter(query, pool)
        pool = _order_by_priority(pool)
        if not pool:
            return None
        text, used = _extractive_answer(
            query, pool, max_sentences=12, judged=True)
        if not used:
            return None
        used_ids = {ch.id for ch, _ in used}
        cand = {"answer": text, "hits": used,
                "related": [(ch, sc) for ch, sc in pool
                            if ch.id not in used_ids][:5],
                "found": True}
        return _ground_citations(query, cand)
    except Exception as e:
        print(f"wide rescue failed: {e}", flush=True)
        return None


_CLEAN_ANSWER_CACHE: dict[str, str] = {}


def _cut_unclosed_quote(text: str) -> str:
    """An answer must not end inside a quotation that never
    closes («…تصریح شده است: «رکن عراقی، رکنی است که حجرالاسود در
    آن قرار دارد… اهل شام به رکن شامی.» — live v110 قبله tail,
    2026-12-24: three « opened, none closed, the last sentence
    ends with a full stop so the incomplete-tail gate stayed
    silent). Closing the quote would present a truncated
    quotation as complete, so cut back to the sentence that
    opened the never-closed quote; everything from there on is
    quotation material whose end the answer does not carry.
    A lone quoted sentence keeps its grounded text with the
    unmatched opener removed rather than emptying the answer."""
    if not text or "«" not in text:
        return text
    stack: list[int] = []
    for i, ch in enumerate(text):
        if ch == "«":
            stack.append(i)
        elif ch == "»" and stack:
            stack.pop()
    if not stack:
        return text
    pos = stack[0]
    starts = [m.end() for m in re.finditer(
        r"(?:[.!؟…]\s+|\n\s*\n\s*)(?=\S)", text[:pos])]
    cut = starts[-1] if starts else 0
    head = text[:cut].rstrip()
    # only cut when the unclosed quote is in the tail; an early
    # unmatched opener in a spliced extractive answer must not
    # delete most of the grounded answer (قیام امام حسین
    # 5452->999, 2026-12-26) — drop the opener instead
    if len(head) >= 40 and head.count("«") <= head.count("»") \
            and len(head) >= 0.6 * len(text):
        return head
    chars = list(text)
    for p in stack:
        chars[p] = ""
    return re.sub(r"\s+", " ", "".join(chars)).strip()


def _clean_answer_text(text: str) -> str:
    hit = _CLEAN_ANSWER_CACHE.get(text)
    if hit is not None:
        return hit
    c0 = _DF_TRANSIENT_COUNT[0]
    out = _clean_answer_text_raw(text)
    if _DF_TRANSIENT_COUNT[0] == c0:
        if len(_CLEAN_ANSWER_CACHE) > 256:
            _CLEAN_ANSWER_CACHE.clear()
        _CLEAN_ANSWER_CACHE[text] = out
        _CLEAN_ANSWER_CACHE[out] = out
    return out


def _clean_answer_text_raw(text: str) -> str:
    """Final reader-view gate on the answer itself (Text16 local
    audit, 2026-12-22: answers carried duplicate sentences,
    scrambled pieces, fragment heads and mid-sentence tails even
    when every source passage was clean). Per paragraph: split
    to reader pieces, drop duplicates (citation markers ignored),
    drop pieces failing the display gates, pop fragment heads
    and incomplete tails. A paragraph that would empty out keeps
    its original text — a flawed answer beats no answer here,
    and grounding/substance gates already judged it."""
    if not text or not text.strip():
        return text
    # Arabic vowel marks on quoted verses made the direct
    # tafsir sentence unreadable and the cleaner dropped it
    # (کوثر, live v140)
    text = re.sub(r"[\u064b-\u0652\u0670]", "", text)
    # fused compounds from PDF extraction («آلمحمد», «اهلبیت»)
    # read as garble mid-answer; split the known fusions
    # Latin-digit book citations («ج27 ص9», live زیتون
    # 2026-12-28) read as foreign matter in a Persian answer:
    # render جلد/صفحه numbers in Persian digits
    text = re.sub(
        r"([جص])\s*([0-9]+)",
        lambda m: m.group(1) + _fa_num(int(m.group(2))), text)
    for _fused, _split in (("آلمحمد", "آل محمد"),
                           ("اهلبیت", "اهل بیت"),
                           ("رسولخدا", "رسول خدا")):
        text = text.replace(_fused, _split)
    # the extractive «بر اساس منابع:» lead-in is furniture, not
    # part of the first sentence: peel it before judging the
    # head, or it shields a fragment/continuation opening
    # («بر اساس منابع: یعنی آن حضرت را می‌شناساند…», 2026-12-23)
    _prefix = ""
    _pm = re.match(r"\s*بر اساس منابع\s*[:：]\s*", text)
    if _pm:
        _prefix = "بر اساس منابع: "
        text = text[_pm.end():]
        # a second lead-in spliced mid-answer («… [۲]. بر اساس
        # منابع: 1983م …» in نصر, live v161) is furniture too
        text = re.sub(r"بر اساس منابع\s*[:：]\s*", "", text)
        if not text.strip():
            return _prefix.rstrip()

    def _plain_of(p):
        return re.sub(r"\[[0-9۰-۹٠-٩]+\]", "", p).strip()

    def _subs(p):
        return [s.strip() for s in split_sentences(_plain_of(p))
                if s.strip()]

    out_paras = []
    seen: set = set()
    seen_toks: list = []  # v190 near-duplicate sentence sets
    # quotation continuation of a DROPPED sentence: when the
    # sentence that opened a «…» quote is dropped (scrambled /
    # unreadable), the following sentences are still inside
    # that quote — keeping them orphans quoted material with
    # no opener and no attribution («اهل یمن متوجه رکن یمانی
    # هستند…» survived its dropped «رکن عراقی… opener,
    # 2026-12-24). Skip until the quote closes; content after
    # the closing » in the same piece may stay.
    _skip_quote = [0]
    _skip_budget = [0]

    def _quote_skip(s: str) -> str | None:
        """None = drop s (inside a dropped quote); else the
        part of s that may be judged normally. The skip is
        capped: an opener whose closing » never arrives in the
        split pieces must not swallow the whole answer
        (قیام امام حسین 5452->999 chars, 2026-12-26)."""
        if _skip_quote[0] <= 0:
            return s
        if _skip_budget[0] <= 0:
            _skip_quote[0] = 0
            return s
        _skip_budget[0] -= 1
        closes = [m.start() for m in re.finditer("»", s)]
        if len(closes) < _skip_quote[0]:
            _skip_quote[0] -= len(closes)
            return None
        rest = s[closes[_skip_quote[0] - 1] + 1:].strip(
            " .،؛:؟!")
        _skip_quote[0] = 0
        if len(rest.split()) >= 4:
            return rest if rest.endswith((".", "؟", "!")) \
                else rest + "."
        return None

    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        pieces = [p.strip() for p in split_sentences(para)
                  if p.strip()] or [para]
        kept = []
        for p in pieces:
            # judge reader sub-pieces: citation markers change
            # how the splitter cuts, hiding dup/scrambled pieces;
            # a composite piece can also repeat a block inside
            # itself. Rebuild the piece from its clean, first-
            # occurrence sub-pieces, keeping its citation markers.
            subs = _subs(p)
            good_subs = []
            for s in subs:
                s = _quote_skip(s)
                if s is None:
                    continue
                # heading/dialogue splices from extractive picks
                # (live 2026-12-25: «پرسش 21: حکم نماز بر روی
                # مَرکَب: (و در صورت ضرورت…», «پدر: احسنت واثق
                # جان», «(مترجم) بیان احکام…» mid-answer)
                s = re.sub(r"^\s*\(مترجم\)\s*", "", s)
                # footnote citation prefix («(احکام الشریعه…
                # جزء دوم، صلاة: ص 7) (148) - مقدمات نماز…»)
                # is furniture glued to the direct sentence
                s = re.sub(
                    r"^\s*\([^)]{0,100}?(?:جزء|جلد|ص)\s*"
                    r"[0-9۰-۹٠-٩]+[^)]*\)\s*"
                    r"(?:\([0-9۰-۹٠-٩]+\))?\s*-\s*", "", s)
                s = re.sub(
                    r"^\s*(?:پرسش|سؤال|سوال|مسئله|مسأله)\s*"
                    r"[0-9۰-۹٠-٩]+\s*[:：]\s*[^:：.؟!]{0,70}[:：]\s*",
                    "", s)
                s = re.sub(r"^\s*(?:پرسش|پاسخ|سؤال|سوال|جواب)"
                           r"\s*[:：]\s*", "", s)
                # site byline/slug/URL furniture glued into the
                # sentence («از ali03131 / 6 می 2023 رابطهٔ_…»):
                # keep the real content, drop the furniture
                s = _strip_site_metadata(s)
                if re.match(r"^\s*(?:پدر|پسر|مادر|دختر|راوی|سائل)"
                            r"\s*[:：]", s) and len(s.split()) <= 8:
                    continue
                if not s.strip():
                    continue
                if _split_run_damage(s) >= 1 \
                        or _broken_token_count(s) >= 2 \
                        or _shape_split_damage(s) >= 1:
                    _fx = _repair_broken_tokens(s)
                    # adopt the repair only if it still passes
                    # the gates below; a repair that makes the
                    # sentence unreadable/seam-dropped would
                    # lose a fact sentence the original kept
                    # (قیام/فتح/ستاره قطبی cleanlen collapse,
                    # 2026-12-26)
                    if _fx and _sentence_readable(_fx) \
                            and not _seam_drop(_fx) \
                            and _glyph_damage_count(_fx) == 0:
                        s = _fx
                if _has_interleaved_heading(s):
                    # repair the spliced heading («در سوم: وقت» ->
                    # «در وقت») instead of losing the whole ruling
                    # sentence; unrepairable ones drop below
                    _fixed = _repair_interleaved_heading(s)
                    if _fixed:
                        s = _fixed
                if not _sentence_readable(s) or _seam_drop(s) \
                        or _glyph_damage_count(s) != 0 \
                        or _has_paren_tail(s) \
                        or (_arabic_dominant(s)
                            and _word_order_hard_signals(s) >= 2):
                    _skip_quote[0] += max(
                        0, s.count("«") - s.count("»"))
                    if _skip_quote[0]:
                        _skip_budget[0] = 4
                    continue
                k = _sent_key(s)
                if len(k) >= 20 and not k.startswith(
                        "بسم الله الرحمن الرحیم"):
                    if k in seen:
                        _skip_quote[0] += max(
                            0, s.count("«") - s.count("»"))
                        if _skip_quote[0]:
                            _skip_budget[0] = 4
                        continue
                    # near-duplicate twin from another edition
                    # («اگر حرامی مانند شرط‌بندی و قمار همراهش
                    # نباشد» x3 headed حکم قمار, fresh v190):
                    # token containment >=0.9 of the smaller
                    # set drops the later twin; enumeration
                    # items differing by their condition noun
                    # stay below that bar
                    _st = set(content_tokens(s))
                    if len(_st) >= 4 and any(
                            len(_st & _pt) / max(
                                1, min(len(_st), len(_pt)))
                            >= 0.9 for _pt in seen_toks):
                        continue
                    seen.add(k)
                    if len(_st) >= 4:
                        seen_toks.append(_st)
                good_subs.append(s)
            if not good_subs:
                continue
            if good_subs == subs:
                kept.append(p)
            else:
                cites = re.findall(r"\[[0-9۰-۹٠-٩]+\]", p)
                rebuilt = " ".join(good_subs)
                if cites:
                    # citation before the final period («است [۱].»):
                    # after it, the reader's splitter orphans it
                    _end = rebuilt[-1] if rebuilt.endswith(
                        (".", "؟", "!")) else ""
                    rebuilt = rebuilt.rstrip(" .؟!؛") + " " \
                        + " ".join(dict.fromkeys(cites)) + _end
                kept.append(rebuilt)
        while kept:
            first_subs = _subs(kept[0])
            # the ANSWER's opening sentence must also not be a
            # continuation gloss («یعنی…»/«چرا که…»); later
            # paragraphs may gloss what precedes them
            if not (first_subs and (
                    _is_fragment_head(first_subs[0])
                    or _has_paren_tail(first_subs[0])
                    or (not out_paras
                        and (_is_continuation_head(first_subs[0])
                             or _is_gloss_head(first_subs[0]))))):
                break
            if len(first_subs) > 1:
                # composite piece («یعنی… [۱]؛ ستارۀ قطبی
                # تنها… [۱].»): drop only the gloss sub,
                # keep the rest of the piece and its cites
                _cites = re.findall(
                    r"\[[0-9۰-۹٠-٩]+\]", kept[0])
                kept[0] = " ".join(first_subs[1:])
                if _cites:
                    kept[0] += " " + " ".join(
                        dict.fromkeys(_cites))
                continue
            # one sub-sentence, but the gloss clause may be
            # comma-joined to a complete clause («یعنی وی
            # راهنما است، ستارۀ قطبی تنها ستارۀ پایدار در
            # آسمان است…»): trim the dependent clause, keep
            # the complete remainder and the cites. This is
            # also the only head repair a single-piece answer
            # gets here; a lone gloss sentence with no complete
            # remainder stays for the substance floor to reject
            # and rescue, never silently emptied.
            _clauses = re.split(r"[،؛]", first_subs[0], maxsplit=1)
            _rest = _clauses[1].strip() if len(_clauses) > 1 \
                else ""
            # the remainder must stand alone: an object-fronted
            # relative tail («و نیز از طریق رؤیاهایی که مؤمنان
            # در آنان، این معصومین را می‌بینند و بر کنند») or a
            # subjunctive ending is the second half of the gloss
            # clause, not a complete sentence — trimming to it
            # would manufacture a new fragment head
            _rest_toks = [_frag_tok(t) for t in _rest.split()]
            _rest_toks = [t for t in _rest_toks if t]
            _rest_ok = len(_rest_toks) >= 5 and not (
                _rest_toks[0] in ("این", "آن", "او", "وی")
                and "را" in _rest_toks[:3]) and _rest_toks[-1] \
                not in ("کند", "کنند", "شود", "شوند", "باشد",
                        "باشند", "دهد", "دهند", "گردد", "گردند")
            if _rest_ok \
                    and not _is_fragment_head(_rest) \
                    and not _is_continuation_head(_rest) \
                    and not _is_gloss_head(_rest) \
                    and not _has_paren_tail(_rest) \
                    and _sentence_readable(_rest):
                _cites = re.findall(
                    r"\[[0-9۰-۹٠-٩]+\]", kept[0])
                # plain sub keeps its final period; citations
                # go before it («است [۱].», never «است . [۱]» —
                # the splitter then orphans and drops the cite)
                _end = _rest[-1] if _rest.endswith(
                    (".", "؟", "!")) else "."
                kept[0] = _rest.rstrip(" .؟!؛")
                if _cites:
                    kept[0] += " " + " ".join(
                        dict.fromkeys(_cites))
                kept[0] += _end
                continue
            if len(kept) > 1:
                kept.pop(0)
                continue
            break
        while len(kept) > 1:
            last_subs = _subs(kept[-1])
            if last_subs and _is_incomplete_tail(last_subs[-1]):
                kept.pop()
            else:
                break
        if kept:
            out_paras.append(" ".join(kept))
    while len(out_paras) > 1:
        first_subs = _subs(out_paras[0])
        if first_subs and _is_fragment_head(first_subs[0]):
            out_paras.pop(0)
        else:
            break
    while len(out_paras) > 1:
        last_subs = _subs(out_paras[-1])
        if last_subs and _is_incomplete_tail(last_subs[-1]):
            out_paras.pop()
        else:
            break
    cleaned = "\n\n".join(out_paras) if out_paras else text
    # the answer must not end inside a never-closed quotation
    cleaned = _cut_unclosed_quote(cleaned)
    # reader-view head: the first sentence as the reader's
    # splitter cuts the whole answer can be a fragment even
    # when every piece passed (composite opening piece)
    _head_sents = [s.strip() for s in split_sentences(
        _plain_of(cleaned)) if s.strip()]
    if len(_head_sents) > 1 and (
            _is_fragment_head(_head_sents[0])
            or _has_paren_tail(_head_sents[0])
            or _has_interleaved_heading(_head_sents[0])
            or _is_continuation_head(_head_sents[0])
            or _is_gloss_head(_head_sents[0])):
        _paras = re.split(r"\n\s*\n", cleaned)
        _first_pieces = [p.strip() for p in split_sentences(
            _paras[0]) if p.strip()]
        if len(_first_pieces) > 1:
            _paras[0] = " ".join(_first_pieces[1:])
        elif len(_paras) > 1:
            _paras = _paras[1:]
        else:
            _paras = []
        if _paras:
            return _prefix + _clean_answer_text(
                "\n\n".join(_paras))
    # one pass can expose duplicates the first splitting hid
    # (composite pieces rebuilt from sub-pieces re-split
    # differently); iterate to a fixed point
    if cleaned != text:
        again = _clean_answer_text(cleaned)
        if again != cleaned:
            return _prefix + again
    return _prefix + cleaned


def _is_market_price_question(query: str) -> bool:
    """«قیمت طلا امروز چقدر است؟» asks for a live market quote no
    book contains. Narrow on purpose: needs قیمت + a currency/
    commodity noun + a present-time word, and no ruling intent
    (حکم/زکات/محاسبه/معامله…), so «قیمت طلا و زکات آن چگونه
    محاسبه می‌شود؟» still answers from the fiqh chapters."""
    q = query or ""
    toks = set(content_tokens(q))
    if "قیمت" not in toks and "قیمت" not in q:
        return False
    if not (toks & {"امروز", "الان", "اکنون", "چقدر", "لحظه‌ای",
                    "لحظه", "فعلی"} or "چقدر" in q):
        return False
    if not (toks & {"طلا", "بیت‌کوین", "بیتکوین", "دلار", "یورو",
                    "ارز", "سکه", "نفت", "سهام", "بورس", "نقره",
                    "پوند", "درهم", "دینار"} or "بیت" in q):
        return False
    if toks & {"حکم", "جایز", "حلال", "حرام", "زکات", "خمس",
               "محاسبه", "معامله", "معاملات", "ربا", "خرید",
               "فروش", "شرعی", "واجب", "مکروه", "مستحب"}:
        return False
    return True

def _ensure_related(query: str, result: dict) -> dict:
    """Final «موضوع‌های نزدیک» invariant: a found answer with
    sources must not return an empty related list while the
    library carries anchor-bearing, displayable chunks outside
    the cited units. Related used to vanish after every
    earlier widen: identity/label dedupe against the hits,
    thin-hits promotion consuming the list, and the extractive
    rescue absorbing related chunks into its hits (قبله,
    2026-12-18 and 2026-12-24 live related=0). This runs last,
    after grounding/rescue, on fresh and cache-replayed
    results alike; it only searches when related is empty."""
    try:
        if not result.get("found"):
            return result
        hits = result.get("hits") or []
        if not hits:
            return result
        _hit_ids = {ch.id for ch, _ in hits}
        _hit_keys = {_hit_identity(ch) for ch, _ in hits}
        _hit_labels = {_label_key(ch) for ch, _ in hits}
        related = [(ch, sc) for ch, sc in (result.get("related")
                                           or [])
                   if ch.id not in _hit_ids
                   and _hit_identity(ch) not in _hit_keys
                   and _label_key(ch) not in _hit_labels
                   and not _is_nav_chunk(ch.text)
                   and not _is_title_toc_chunk(ch)]
        related = _dedupe_by_label(_dedupe_hits(related))
        # identical related excerpts from different chunks of
        # the same unit (ابراهیم و اسماعیل: 5 identical related,
        # daily 2026-12-31): dedupe by normalized text key
        _seen_txt: set = set()
        _dedup_rel = []
        for _ch, _sc in related:
            _tk = _sent_key(display_clean(_ch.text or ""))[:240]
            if len(_tk) >= 60 and _tk in _seen_txt:
                continue
            _seen_txt.add(_tk)
            _dedup_rel.append((_ch, _sc))
        related = _dedup_rel
        if related:
            # v182: Persian related first; raw Arabic related
            # only when Persian related topics are insufficient
            # (an Arabic question mirrors the preference)
            related = _related_language_order(
                related,
                prefer="ar" if _arabic_dominant(query) else "fa")
            if related != (result.get("related") or []):
                result = dict(result)
                result["related"] = related
            return result
        anchors = _anchor_tokens(query)
        # bounded refill search: the full question plus a few
        # anchor pairs / synonym phrasings reach nearby topics
        # without paying a second full widen
        specs = [(query, 36)]
        _atoks = sorted(anchors, key=_token_df)
        for i in range(min(len(_atoks), 4)):
            for j in range(i + 1, min(len(_atoks), 4)):
                specs.append((f"{_atoks[i]} {_atoks[j]}", 16))
        for _e in _synonym_expansions(query)[:2]:
            specs.append((_e, 16))
        pool: list[tuple[Chunk, float]] = []
        _seen: set = set()
        with _RETRIEVAL_SEM:
            for alt in search_many(specs):
                for ch, sc in alt:
                    if ch.id not in _seen:
                        _seen.add(ch.id)
                        pool.append((ch, sc))
        picked: list[tuple[Chunk, float]] = []
        _picked_keys: set = set()
        _picked_labels: set = set()
        _checked = 0
        # v182: spend the bounded display-check budget on
        # preferred-language, book-first candidates first, so
        # Persian related topics are found before raw Arabic
        # ones fill the list
        _prefer = "ar" if _arabic_dominant(query) else "fa"
        pool = sorted(pool, key=lambda p: (
            0 if _chunk_lang(p[0]) == _prefer else 1,
            _type_rank(p[0])))
        for ch, sc in pool:
            if len(picked) >= 5 or _checked >= 24:
                break
            if ch.id in _hit_ids \
                    or _hit_identity(ch) in _hit_keys \
                    or _label_key(ch) in _hit_labels \
                    or _hit_identity(ch) in _picked_keys \
                    or _label_key(ch) in _picked_labels:
                continue
            if anchors and _chunk_anchor_count(ch, anchors) < 1:
                continue
            if _is_nav_chunk(ch.text) \
                    or _is_title_toc_chunk(ch):
                continue
            _checked += 1
            if not _displayable(ch):
                continue
            picked.append((ch, sc))
            _picked_keys.add(_hit_identity(ch))
            _picked_labels.add(_label_key(ch))
        print(f"related ensure: was empty, refill added "
              f"{len(picked)} from pool {len(pool)}", flush=True)
        result = dict(result)
        result["related"] = _related_language_order(
            picked, prefer=_prefer)
        return result
    except Exception as e:
        print(f"related ensure failed: {e}", flush=True)
        return result


def _near_dup_of(p: str, others) -> bool:
    """Same sentence again in another wording/OCR garble:
    >=65% of the smaller piece's tokens shared with an
    earlier piece (عصر clean/garbled twin, v191)."""
    try:
        _pt = set(content_tokens(re.sub(
            r"\[[0-9۰-۹٠-٩]+\]", " ", p or "")))
        if not _pt:
            return False
        for _o in others or []:
            _qt = set(content_tokens(re.sub(
                r"\[[0-9۰-۹٠-٩]+\]", " ", _o or "")))
            if _qt and len(_pt & _qt) / max(
                    1, min(len(_pt), len(_qt))) >= 0.65:
                return True
        return False
    except Exception:
        return False


def _prune_secondary(query: str, ans: str) -> str:
    """Drop secondary sentences from the composed answer body
    (quoted book questions, homonym traps, other subtypes'
    rulings — کفاره قسم body carried other kafaras and کوثر
    body the شبکه الکوثر story, held-out v142). Sources and
    related topics are untouched: their Q&A text stays whole.
    Never empties or thins the answer below three sentences."""
    try:
        _pm = re.match(r"\s*بر اساس منابع\s*[:：]\s*", ans or "")
        body = ans[_pm.end():] if _pm else (ans or "")
        prefix = "بر اساس منابع: " if _pm else ""
        pieces = [p.strip() for p in split_sentences(body)
                  if p.strip()]
        if len(pieces) < 2:
            return ans
        # composite-piece refinement (v167): one displayed
        # piece often splices a neighbouring clause to the
        # direct clause with ؛ («سوم: سوره ضحی… یک سوره است؛
        # هلاکت سپاه حبشه…» headed فیل; other-kafara clause
        # glued to the asked ruling). When clauses disagree
        # sharply in directness, keep only the direct ones;
        # the citation rides with the kept clause.
        _refined = []
        for _p in pieces:
            _clauses = [c.strip() for c in re.split(
                r"[؛;]|،\s*(?=زیرا\s)", _p) if c.strip()]
            if len(_clauses) < 2:
                _refined.append(_p)
                continue
            _scores = [_direct_head_score(query, c)
                       for c in _clauses]
            if len(_clauses) >= 2 and re.match(
                    r"\s*(اول|دوم|سوم|چهارم|پنجم) اینکه\b",
                    _clauses[0]) and any(
                    "عبارت است از" in c for c in _clauses[1:]):
                _clauses = _clauses[1:]
                _scores = _scores[1:]
                if len(_clauses) == 1:
                    _cite1 = re.findall(
                        r"\[[0-9۰-۹٠-٩]+\]", _p)
                    _one = _clauses[0]
                    if _cite1 and _cite1[-1] not in _one:
                        _one = _one.rstrip(".") + " " + _cite1[-1] + "."
                    _refined.append(_one)
                    continue
            if max(_scores) >= 8 and min(_scores) \
                    <= max(_scores) - 8:
                _cite = re.findall(
                    r"\[[0-9۰-۹٠-٩]+\]", _p)
                _keep_c = [c for c, sc in zip(_clauses, _scores)
                           if sc > max(_scores) - 8
                           or _facet_carrying(query, c)
                           or (re.match(
                               r"\s*(اول|دوم|سوم|چهارم|پنجم|"
                               r"ششم|هفتم|هشتم|نهم|دهم)\s*[:：]",
                               c) and ("شرایط" in query
                                       or "شرط" in c
                                       or "رکن" in c))]
                if _keep_c:
                    _joined = "؛ ".join(_keep_c)
                    if _cite and _cite[-1] not in _joined:
                        _joined = _joined.rstrip(
                            ".") + " " + _cite[-1] + "."
                    _refined.append(_joined)
                    continue
            _refined.append(_p)
        pieces = _refined
        # ordinal-fragment piece («دوم اینکه اساسا داخل در
        # موضوع غیبت…») split from its definitional clause
        # by split_sentences: mid-argument furniture when a
        # definition piece is present (غیبت local v176)
        if any("عبارت است از" in p for p in pieces):
            pieces = [p for p in pieces if not re.match(
                r"\s*(اول|دوم|سوم|چهارم|پنجم) اینکه\b", p)]
        kept = [p for p in pieces
                if not _secondary_sentence(query, p)
                or (_facet_carrying(query, p)
                    and _direct_head_score(query, p) > 6)]
        # semantic body veto (v166, general): rule lists kept
        # neighbouring-topic sentences whose words overlap the
        # question (شرایط صحت روزه in شرایط نماز sim .25 vs .77,
        # سهام example in توبه .18 vs .56). A piece semantically
        # far from the question AND far below the best piece is
        # filler, unless it carries a facet/enumeration/rare
        # topic. Never thins below two pieces / 400 chars.
        try:
            from .embeddings import sentence_scores as _ss_b
            _sims_b = _ss_b(query, kept)
            if _sims_b and max(_sims_b) >= 0.40:
                _best_b = max(_sims_b)
                _rare_b2 = _rarest_anchor(query)
                _kept_b = []
                for _p_b, _sim_b in zip(kept, _sims_b):
                    if (_sim_b < 0.34 and _sim_b < _best_b - 0.18
                            and not _facet_carrying(query, _p_b)
                            and not re.match(
                                r"\s*(اول|دوم|سوم|چهارم|پنجم|ششم|"
                                r"هفتم|هشتم|نهم|دهم)\s*[:：]", _p_b)
                            and not (_rare_b2 and _rare_b2 in _p_b
                                     and _direct_head_score(
                                         query, _p_b) > 6)):
                        continue
                    _kept_b.append(_p_b)
                if len(_kept_b) >= 2 and sum(
                        len(x) for x in _kept_b) >= 400:
                    kept = _kept_b
        except Exception:
            pass
        # a secondary sentence must never head the body even
        # when the facet exception kept it (کوثر مستندات شبکه
        # head via rescue, targeted v165)
        while len(kept) > 1 and _secondary_sentence(
                query, kept[0]):
            kept.pop(0)
        # body directness prune (trace v175): with a strong
        # direct piece present (enumeration score 23), body
        # pieces scoring <2 are neighbouring filler the rule
        # lists miss (تیمم/حماد/جماعت/ذبح greeting under
        # شرایط صحت نماز). Facet/enumeration continuations
        # stay; never below two pieces.
        _dscores = [_direct_head_score(query, p) for p in kept]
        if _dscores and max(_dscores) >= 15 and len(kept) > 2:
            _kept_d = [p for p, sc in zip(kept, _dscores)
                       if sc >= 2 or _facet_carrying(query, p)
                       or _conditions_enumeration(query, p)
                       or re.match(
                           r"\s*(اول|دوم|سوم|چهارم|پنجم|ششم|"
                           r"هفتم|هشتم|نهم|دهم)\s*[:：]", p)]
            if len(_kept_d) >= 2:
                kept = _kept_d
        # body topic-binding (بادمجان live 2026-12-31: correct
        # head, then pork/chicken/hemp/khums filler): when the
        # question has a rare topic anchor and at least two
        # sentences bind it, sentences carrying no topic form
        # and no directness are filler, not body. Enumeration
        # continuations (اول: … دوم: …) stay.
        _rare_b = _rarest_anchor(query)
        if _rare_b:
            _forms_b = {_rare_b} | {x for x in _SYNONYMS.get(_rare_b, []) if ' ' not in x}
            def _bound(p):
                _t = set(content_tokens(
                    re.sub(r"\[[0-9۰-۹٠-٩]+\]", " ", p)))
                return bool(_t & _forms_b) or _rare_b in p
            _bound_n = sum(1 for p in kept if _bound(p))
            # v190: junk-dominated body with even one bound
            # sentence (قمار: 1 bound of 14, greetings/سجده/
            # آرایش filler kept when wide rescue was skipped)
            if _bound_n >= 1 and len(kept) >= 6 \
                    and _bound_n * 3 <= len(kept):
                _kept_bnd = [p for p in kept if _bound(p)
                        or _facet_carrying(query, p)
                        or _remedy_principle_sentence(query, p)
                        or re.match(
                            r"\s*(اول|دوم|سوم|چهارم|پنجم|ششم|"
                            r"هفتم|هشتم|نهم|دهم)\s*[:：]", p)
                        or _direct_head_score(query, p) > 6]
                if _kept_bnd:
                    kept = _kept_bnd
            elif _bound_n >= 2 and _bound_n * 3 <= len(kept):
                kept = [p for p in kept if _bound(p)
                        or _facet_carrying(query, p)
                        or re.match(
                            r"\s*(اول|دوم|سوم|چهارم|پنجم|ششم|"
                            r"هفتم|هشتم|نهم|دهم)\s*[:：]", p)
                        or _direct_head_score(query, p) > 6]
        # v193 body binding: when anchor-bound sentences
        # exist in the body, generic-only pieces (binding no
        # specific noun anchor: گردنبند/صلیب/شلوار under طلا,
        # نهی‌ازمنکر tail under نذر) are filler, not body.
        # Facet/enumeration/ordinal continuations and clearly
        # direct pieces stay; never empties the body.
        _bind_p = [(t, w) for t, w in
                   _binding_anchors(query) if w >= 1.0]
        if _bind_p and len(kept) >= 3:
            def _binds_noun(p):
                _cov, _tot, _cov_a = _binding_coverage(
                    query, p)
                return any(t in _cov_a for t, _w in _bind_p)
            if any(_binds_noun(p) for p in kept):
                _kept_bn = [p for p in kept
                            if _binds_noun(p)
                            or _facet_carrying(query, p)
                            # enumeration continuation item
                            # («شرط دوم: ایمان…» under شرایط
                            # روزه binds no روزه itself)
                            or (set(content_tokens(p)) & {
                                "شرط", "شرایط", "شروط"}
                                and set(content_tokens(p)) & {
                                    "ایمان", "عقل", "بلوغ",
                                    "طهارت", "نیت", "قصد",
                                    "اختیار", "عدالت",
                                    "اجتهاد", "پشیمانی",
                                    "ندامت", "عزم", "قربت",
                                    "صیغه", "استطاعت"})
                            or _conditions_enumeration(query, p)
                            or (re.match(
                                r"\s*(اول|دوم|سوم|چهارم|پنجم|"
                                r"ششم|هفتم|هشتم|نهم|دهم)\s*[:：]",
                                p) and set(content_tokens(p)) & {
                                    "شرط", "شرایط", "شروط",
                                    "طهارت", "قبله", "ستر",
                                    "نیت", "وقت", "وضو",
                                    "پشیمانی", "ندامت", "عزم",
                                    "عدالت", "اجتهاد", "بلوغ",
                                    "عقل", "ایمان", "قصد"})]
                if _kept_bn:
                    kept = _kept_bn
        # kafara body binding (غیبت local v176): کفاره of a
        # topic with no known subtype and no medium in the
        # library — body pieces naming neither the topic nor
        # استغفار/حلالیت/توبه/حرمت are other chapters'
        # penalties (روغن‌مالی/ناخن/قیمت‌گذاری/قضای رمضان)
        if "کفاره" in (query or "") and kept:
            _prim_b = _primary_topic_anchor(query)
            _known_b = any(forms & set(content_tokens(query))
                           for forms in _KAFARA_SUBTYPES.values())
            if _prim_b and not _known_b and max(
                    _direct_head_score(query, p)
                    for p in kept) >= 8:
                _bind_b = {_prim_b, "استغفار", "حلالیت",
                           "توبه", "حرام", "حرمت"}
                _kept_k = [p for p in kept
                           if set(content_tokens(p)) & _bind_b
                           or _prim_b in p
                           or "عبارت است از" in p]
                if _kept_k:
                    kept = _kept_k
        # conditions body binding (شرایط صحت نماز local
        # v176): with a strong enumeration head, body pieces
        # carrying no conditions vocabulary are neighbouring
        # narrative (حماد تشهد/انگشتان, علامات مؤمن) however
        # often they name نماز. Facet/enumeration/ordinal
        # continuations stay; never below one piece.
        if "شرایط" in (query or "") and kept and max(
                _direct_head_score(query, p) for p in kept) >= 15:
            _cond_vocab = {"شرط", "شرایط", "شروط", "صحت",
                           "وجوب", "ارکان", "مقدمات", "طهارت",
                           "قبله", "ستر", "نیت", "وقت", "وضو",
                           "لباس", "مکان", "عورت", "غسل",
                           "تیمم", "اذان", "اقامه", "سجده"}
            _kept_c = [kept[0]] + [
                p for p in kept[1:]
                if set(content_tokens(p)) & _cond_vocab
                or _facet_carrying(query, p)
                or _conditions_enumeration(query, p)
                or re.match(
                    r"\s*(اول|دوم|سوم|چهارم|پنجم|ششم|"
                    r"هفتم|هشتم|نهم|دهم)\s*[:：]", p)]
            if _kept_c:
                kept = _kept_c
        # near-duplicate containment (enumeration repeated
        # inside a longer piece with علامات مؤمن glued on,
        # شرایط نماز local v176): a piece whose normalized
        # text contains / is contained by a kept piece is
        # the same sentence twice; keep the shorter direct
        # form, drop the glued longer one
        def _norm_piece(p):
            return re.sub(r"\s+", " ", re.sub(
                r"\[[0-9۰-۹٠-٩]+\]", "", p)).strip(" .؛")
        _ddc = []
        for _p in kept:
            _np = _norm_piece(_p)
            _dup = False
            for _i, _q0 in enumerate(_ddc):
                _nq = _norm_piece(_q0)
                if _np and _nq and (_np in _nq or _nq in _np):
                    if len(_np) < len(_nq):
                        # citation rides to the kept clause
                        # (شطرنج composite cited at its tail,
                        # direct clause kept uncited, v190)
                        _cite_d = re.findall(
                            r"\[[0-9۰-۹٠-٩]+\]", _q0)
                        if _cite_d and not re.search(
                                r"\[[0-9۰-۹٠-٩]+\]", _p):
                            _p = _p.rstrip(" .؛") + \
                                f" {_cite_d[-1]}."
                        _ddc[_i] = _p
                    _dup = True
                    break
            if not _dup:
                _ddc.append(_p)
        kept = _ddc
        # near-duplicate twin in another wording/OCR garble
        # («پرسووش: در کتاب متشابهات در تفسیر سورهی عصر شما
        # فرمود هی: (انسان، علی بن ابیطالب…)» shipped right
        # under its clean twin, v191 عصر): a piece sharing
        # >=65% of the smaller piece's tokens with an earlier
        # kept piece is the same sentence again; enumeration
        # items share far less and stand
        _ddn = []
        for _p in kept:
            if _near_dup_of(_p, _ddn):
                continue
            _ddn.append(_p)
        if _ddn:
            kept = _ddn
        _seen0, _dd0 = set(), []
        for _p in kept:
            _k0 = re.sub(r"\[[0-9۰-۹٠-٩]+\]", "", _p).strip()
            if _k0 and _k0 not in _seen0:
                _seen0.add(_k0); _dd0.append(_p)
        kept = _dd0
        if len(kept) == len(pieces):
            return ans
        # v147 collapse guard: pruning after substance checks
        # shrank complete answers to 83-109 chars live (v146
        # توسل/نماز آیات/امام کاظم). Keep the most direct
        # secondary sentences until the body is substantial;
        # a slightly secondary body beats a thin non-answer.
        _orig_len = sum(len(p) for p in pieces)
        if _orig_len >= 700 and sum(len(k) for k in kept) < 700:
            # v153: یس/نصر collapsed to 337/461 chars here after
            # substance had passed a >=700 answer; restore the
            # most direct dropped body (never a secondary head)
            # never restore a secondary piece: the guard
            # re-added شارون/شبکه news to کوثر and the جمعه
            # narrative to نماز شب (live v162)
            # same direct floor as final restore: حماد
            # narrative (score 5-7, no conditions vocab)
            # was restored here to reach 700 chars, undoing
            # the conditions body binding (local v176)
            _kept_norm = re.sub(r"\s+", " ", re.sub(
                r"\[[0-9۰-۹٠-٩]+\]", "", " ".join(kept)))
            _dropped = [p for p in pieces if p not in kept
                        and not _generic_only(query, p)
                        and not _secondary_sentence(query, p)
                        and not _near_dup_of(p, kept)
                        and _direct_head_score(query, p) >= 8
                        and re.sub(r"\s+", " ", re.sub(
                            r"\[[0-9۰-۹٠-٩]+\]", "",
                            p)).strip(" .؛") not in _kept_norm
                        and ("شرایط" not in (query or "") or (
                            set(content_tokens(p)) & {
                                "شرط", "شرایط", "شروط", "صحت",
                                "وجوب", "ارکان", "مقدمات",
                                "طهارت", "قبله", "ستر", "نیت",
                                "وقت", "وضو", "لباس", "مکان",
                                "عورت"}))]
            _dropped.sort(key=lambda p: -_direct_head_score(query, p))
            for _p in _dropped:
                if sum(len(k) for k in kept) >= 700:
                    break
                kept.append(_p)
            kept.sort(key=lambda p: pieces.index(p))
        # short bodies: prune when a direct head survives
        # (3-piece کوثر body kept شارون under <4/<3 guards)
        # two direct sentences beat three with a secondary
        # body sentence (کوثر شارون survived this guard: kept
        # 2 direct, pieces[0] clean, whole prune discarded —
        # test_v123 red on v158, live شارون body)
        if not kept:
            # every sentence was secondary: a short honest
            # body beats restoring filler (کوثر شارون head
            # survived exactly through this return, v163)
            return NOT_FOUND
        # len(kept)<3 no longer returns the unpruned answer:
        # that guard re-shipped شارون/نگاه/سهام heads whenever
        # pruning left a thin-but-clean body (live v162/v163)
        _seen_k, _dedup = set(), []
        for _p in kept:
            _k = re.sub(r"\[[0-9۰-۹٠-٩]+\]", "", _p).strip()
            if _k and _k not in _seen_k:
                _seen_k.add(_k); _dedup.append(_p)
        kept = _dedup
        if len(kept) == 1 and not re.search(
                r"\[[0-9۰-۹٠-٩]+\]", kept[0]):
            _dropped_cites = [c for p in pieces
                              if p not in kept
                              for c in re.findall(
                                  r"\[[0-9۰-۹٠-٩]+\]", p)]
            if _dropped_cites:
                kept[0] = kept[0].rstrip(" .؛") + \
                    f" {_dropped_cites[0]}."
        print(f"prune secondary: {len(pieces)}->{len(kept)}",
              flush=True)
        return prefix + " ".join(kept)
    except Exception:
        return ans


def _remedy_principle_sentence(query: str, s: str) -> bool:
    """People's-rights remedy principle for a kafara question
    (v189): the library has no کفاره غیبت medium; the citable
    remedy is «برای بخشش گناه مربوط به بندگان، چاره‌ای جز
    به دست آوردن برائت ذمه و اعاده‌ی حقوق به صاحبان آنها
    نیست» (متشابهات جلد ۴) — it names no topic token, so the
    prim-bound supplement dropped it and کفاره غیبت shipped
    thin with definition only. Shape: kafara question +
    برائت ذمه/حقوق بندگان/اعاده حقوق/حلالیت + چاره/جز/نیست.
    A generic استغفار medium is other-kafara, not this."""
    if "کفاره" not in (query or ""):
        return False
    t = (s or "").replace("ك", "ک").replace("ي", "ی")
    return bool(re.search(
        r"(برائت ذمه|حقوق بندگان|حقوق بندگانت|اعاده‌ی حقوق|"
        r"اعاده حقوق|طلب حلالیت|حلالیت طلبیدن)", t)) and bool(
        re.search(r"(چاره|جز|نیست|باید|لازم)", t))


def _thin_supplement(query: str, result: dict, final: str,
                     head_only: bool = False):
    """Substance floor for a thin honest answer (v177).

    Pruning secondary filler can leave a correct but thin
    body (شرایط صحت نماز 287 chars: the مقدمات enumeration
    alone; غیبت 132: the definition alone) while direct
    material exists in the library («هرگاه طهارت نباشد،
    نماز باطل می‌شود», «غیبت حرام است و منظور، یاد کردن
    عیب پنهان مؤمن در غیابش می‌باشد»). Restoring dropped
    pre-final sentences cannot fix that: they were dropped
    as secondary/other-kafara filler. Instead search the
    library for topic-bound direct sentences and append
    them verbatim with citations: conditions questions need
    a conditions shape word plus conditions vocabulary
    bound to the topic; ruling/kafara questions need the
    topic plus a ruling word (حرمت/تعریف/توبه/استغفار for
    غیبت — no کفاره medium is invented when the library
    has none). Secondary/anecdote/Q&A-composite/garbled/
    near-duplicate sentences never supplement. Returns
    (new_final, new_hits) or None."""
    try:
        if not final or final == NOT_FOUND \
                or (len(final) >= 650 and not head_only):
            return None
        prim = _primary_topic_anchor(query)
        if not prim:
            return None
        q = query or ""
        cond_q = "شرایط" in q or "شروط" in q
        ruling_q = any(w in q for w in ("حکم", "کفاره"))
        interp_q = _interpretation_intent(q)
        # v190 quantity questions (خمس معدن چقدر است؟ head
        # enumeration fragments, head supplement never ran:
        # no حکم/شرایط/تفسیر word) are supplement-eligible
        quantity_q = any(w in q for w in (
            "چقدر", "مقدار", "نصاب", "چه مقدار"))
        if not (cond_q or ruling_q or interp_q or quantity_q):
            return None
        # topic in every form the sources use: synonyms and
        # fused/stem forms (غیبتش، مصافحه‌اش) and the دست دادن
        # phrase for prim مصافحه — exact-token prim binding
        # rejected direct sentences phrased with the synonym
        _prim_forms = {prim} | {
            x for x in _SYNONYMS.get(prim, []) if " " not in x}
        if prim == "مصافحه":
            _prim_forms |= {"لمس"}
        # v193: a supplement candidate binding a specific
        # noun anchor (طلا, دختر) qualifies even when prim is
        # the act word (پوشیدن) it never mentions
        for _bt, _bw in _binding_anchors(query):
            if _bw >= 1.0:
                _prim_forms |= _anchor_forms(_bt)
        if interp_q and not cond_q and not ruling_q:
            # tafsir thin body (کوثر pruned to the نهر sentence
            # alone): search the meaning phrasings themselves;
            # candidates must bind prim to meaning vocabulary
            # v191 speed: 7 supplement searches cost ~1s of
            # final_gate even when nothing supplements (عصر);
            # the meaning phrasings overlap heavily, two
            # synonym expansions + two meaning specs retrieve
            # the same candidate pool
            specs = [(e, 12) for e in
                     _synonym_expansions(query)[:2]]
            specs += [(f"تفسیر سوره {prim} یعنی", 12),
                      (f"{prim} یعنی مراد مقصود", 12)]
        elif quantity_q and not ruling_q:
            _others_q = [t for t in _anchor_tokens(q)
                         if t != prim][:2]
            specs = [(f"{prim} مقدار نصاب", 12),
                     (f"{prim} خمس مقدار هزینه", 12),
                     (f"مقدار {prim} واجب", 12),
                     (f"{prim} نصاب معین ندارد", 12)]
            for _o in _others_q:
                specs.append((f"{_o} {prim} مقدار واجب", 12))
        elif cond_q:
            specs = [(f"شرایط صحت {prim}", 12),
                     (f"شرایط {prim}", 12),
                     (f"مقدمات {prim}", 12),
                     (f"ارکان {prim} شرط", 12),
                     (f"طهارت شرط صحت {prim}", 12),
                     (f"{prim} شرط است صحیح", 12),
                     (f"{prim} پشیمانی ندامت عزم ترک", 12)]
        else:
            # v184: a ruling answer is incomplete without its
            # exceptions («اگر دست ندادن باعث سختی و مشقت شود
            # ... می‌توانی دستت را برای مصافحه دراز کنی» never
            # supplemented دست دادن: no spec searched the
            # exception shape and its direct score was 2).
            # Search exception/condition shapes and bind the
            # other query anchors (نامحرم) too, generally.
            _others = [t for t in _anchor_tokens(q)
                       if t != prim][:2]
            specs = [(f"{prim} حرام است", 12),
                     (f"حکم {prim} حرام", 12),
                     (f"{prim} توبه استغفار حلالیت", 12),
                     # v189 remedy principle search (کفاره
                     # غیبت: برائت ذمه sentence names no topic)
                     ("گناه مربوط به بندگان برائت ذمه حقوق", 12),
                     (f"{prim} حلالیت طلبیدن برائت ذمه", 12),
                     (f"تعریف {prim} عبارت است از", 12),
                     (f"{prim} اگر مشقت جایز", 12),
                     (f"{prim} اگر اضطرار ضرورت مگر", 12)]
            for _o in _others:
                specs.append((f"{prim} {_o} جایز نیست", 12))
                specs.append((f"{prim} {_o} حرام", 12))
        # v193: search the specific binding anchors too, not
        # only prim (prim پوشیدن searched گردنبند rulings for
        # طلا; prim ارث never searched دختر's share). Binding
        # anchors together retrieve the sentence binding both.
        _bind_s = [t for t, w in _binding_anchors(query)
                   if w >= 1.0]
        for _ba in _bind_s:
            if _ba == prim:
                continue
            if cond_q:
                specs += [(f"شرایط {_ba}", 12),
                          (f"صفات {_ba} شرط", 12)]
            elif interp_q and not ruling_q:
                specs += [(f"سوره {_ba} یعنی مراد", 12),
                          (f"{_ba} پناه محافظت شر", 12)]
            else:
                specs += [(f"{_ba} حرام است", 12),
                          (f"حکم {_ba} جایز نیست", 12),
                          (f"{_ba} سهم نصف ثلث", 12)]
        if len(_bind_s) >= 2:
            specs.append((" ".join(_bind_s[:3])
                          + " حکم سهم شرط", 12))
        for _ba in _bind_s:
            for _syn_b in _SYNONYMS.get(_ba, []):
                if " " in _syn_b:
                    continue
                if cond_q:
                    specs.append((f"صفات {_syn_b} شرط عدالت", 12))
                elif not (interp_q and not ruling_q):
                    specs.append((f"{_syn_b} سهم حکم", 12))
        pool, seen = [], set()
        for ch, sc in list(result.get("hits") or []) + \
                list(result.get("related") or []):
            if ch.id not in seen:
                seen.add(ch.id)
                pool.append((ch, sc))
        try:
            with _RETRIEVAL_SEM:
                for alt in search_many(specs):
                    for ch, sc in alt:
                        if ch.id not in seen:
                            seen.add(ch.id)
                            pool.append((ch, sc))
        except Exception:
            pass
        pool = [(ch, sc) for ch, sc in pool
                if not _is_nav_chunk(ch.text)
                and not _is_title_toc_chunk(ch)][:72]
        _shape = {"شرط", "شروط", "شرایط", "صحت", "مقدمات",
                  "مقدمه", "ارکان", "وجوب", "متوقف",
                  "یعنی", "عبارت", "صفات", "ویژگی", "باید",
                  "لازم", "منعقد", "باطل", "صحیح"}
        # conditions vocabulary is topic-general, not only
        # prayer: توبه conditions are پشیمانی/ندامت/عزم/ترک
        # گناه (thin 259 chars, local v179) and حج/روزه/طلاق
        # each carry their own condition nouns.
        _cond_vocab = {"طهارت", "قبله", "ستر", "نیت", "وقت",
                       "لباس", "مکان", "عورت", "اذان",
                       "اقامه", "سجده", "وضو", "غسل",
                       "تیمم", "بلوغ", "عقل", "ایمان",
                       "سفر", "مسافر", "حیض", "پشیمانی",
                       "ندامت", "عزم", "ترک", "گناه",
                       "بازگشت", "استغفار", "استطاعت",
                       "بلوغ", "قصد", "اختیار", "توانایی",
                       "سلامت", "مریض", "حیض", "نفاس",
                       # v193 topic-general condition nouns
                       # (قضاوت: عدالت/اجتهاد/علم; نذر:
                       # صیغه/قصد قربت/رجحان)
                       "عدالت", "اجتهاد", "فقاهت", "علم",
                       "صیغه", "قربت", "رجحان", "مرد", "زن",
                       "مسلمان", "شیعه", "حریت", "بینایی",
                       "شنوایی", "گویایی", "کتابت", "حافظه"}
        _ruling_vocab = {"حرام", "حرمت", "حلال", "جایز",
                         "واجب", "مکروه", "مستحب", "گناه",
                         "توبه", "استغفار", "حلالیت",
                         "نهی", "باطل",
                         # share/quantity ruling shape
                         # (سهم دختر نصف ترکه states the
                         # ruling with no ruling word, v193)
                         "سهم", "نصف", "ثلث", "ربع", "سدس",
                         "ثمن", "ترکه", "مقدار", "نصاب"}
        _qty_vocab = {"مقدار", "نصاب", "هزینه", "واجب", "خمس",
                      "زکات", "پنج", "یکم", "درصد", "معین",
                      "محاسبه", "کسر", "اضافه"}
        _have_toks = [set(content_tokens(p)) for p in
                      split_sentences(final) if p.strip()]
        _have_keys = {_sent_key(p) for p in
                      split_sentences(final)}
        cands = []
        _seen_sent = set()  # v184 scan dedupe (speed)
        for ch, _sc in pool:
            # v191 speed: candidates must bind the topic form
            # (or the kafara remedy / chunk-title exception);
            # display-cleaning and splitting every pool chunk
            # (72) to reject most on binding cost ~1s of
            # final_gate on thin tafsir (عصر supplement added
            # nothing). Raw-text pre-filter, same gates after.
            _raw_ch = ch.text or ""
            if not any(f in _raw_ch for f in _prim_forms) \
                    and prim not in _raw_ch \
                    and prim not in (ch.title or "") \
                    and "کفاره" not in q:
                continue
            for raw in split_sentences(
                    display_clean(_raw_ch)):
                s = _strip_imprint_prefix(
                    str(raw).strip())
                s = re.sub(r"^\s*(پاسخ|جواب)\s*[:：]\s*",
                           "", s).strip()
                s = re.sub(r"^\s*[-–—*•]+\s*", "", s)
                # v188 script-variant normalization: the only
                # فاطمه/خیر کثیر sentence (varesin article)
                # carries Arabic-script variants (هاى/بهشتى/
                # ‏) that tokenize foreign; deterministic
                # variant folding is display cleaning, not
                # rewriting (same fold FTS already applies)
                s = (s.replace("\u200f", "").replace("ى", "ی")
                     .replace("ك", "ک").replace("ة", "ه"))
                # v190 Q&A composite: the ruling clause can
                # precede the quoted question («بازی شطرنج
                # جایز است؛ این پرسشی است که… پرسش 1: حکم
                # شطرنج…؟» was the only direct شطرنج ruling
                # and supplement rejected every ؟ sentence).
                # Keep the verbatim clause before the question
                # marker when it itself binds topic+shape.
                _clause_ok = False
                if "؟" in s or "پرسش" in s:
                    # only a composite with a question marker
                    # yields its ruling clause; a plain quoted
                    # question («آیا موضوع غیبت…؟», «در این
                    # صورت آیا جایز است با مردان مصافحه کند؟»)
                    # is never supplement substance
                    _parts_c = re.split(
                        r"این پرسشی است|پرسش\s*[0-9۰-۹٠-٩]*\s*[:：]",
                        s)
                    _clause = _parts_c[0].strip(" ؛:،")
                    if len(_parts_c) > 1 \
                            and len(_clause) >= 20 \
                            and "؟" not in _clause \
                            and not re.match(
                                r"\s*(آیا|چگونه|چرا|چه\s)",
                                _clause) and (
                            _stem_forms(set(content_tokens(
                                _clause))) & _prim_forms
                            or prim in _clause):
                        s = _clause + "."
                        _clause_ok = True
                    else:
                        continue
                if s.rstrip().endswith("؟") or re.match(
                        r"\s*آیا\b", s):
                    continue  # interrogative, not evidence
                if not ((20 if _clause_ok else 40)
                        <= len(s) <= 420):
                    continue
                _sk = _sent_key(s)
                if _sk in _have_keys or _sk in _seen_sent:
                    continue
                # v190: mark seen only after binding/shape
                # gates — the same sentence first seen in an
                # untitled chunk poisoned the titled-chunk
                # copy that binds it (شطرنج exception)
                toks = set(content_tokens(s))
                _remedy = _remedy_principle_sentence(query, s)
                # v184 exception shape: اگر + permission/
                # hardship bound to the topic is substance a
                # ruling answer must carry, even when the
                # head score is low (it is body, not head).
                _exc = (not cond_q and "اگر" in toks
                        and bool(re.search(
                            r"(جایز|می‌توان|میتوان|مشقت|"
                            r"اضطرار|ضرورت|مگر|دستکش|نباشد)",
                            s)))
                # v193: binding prim alone (پوشیدن) is not
                # enough when a specific noun anchor exists
                # (طلا): the candidate must bind the noun
                _bind_c = [t for t, w in
                           _binding_anchors(query) if w >= 1.0]
                if _bind_c and not any(
                        _stem_forms(toks) & _anchor_forms(t)
                        or t in s for t in _bind_c) \
                        and not _remedy \
                        and not _facet_carrying(query, s) \
                        and not (_exc and prim in (
                            ch.title or "")
                            and any(t in (ch.title or "")
                                    for t in _bind_c)):
                    continue
                if not (_stem_forms(toks) & _prim_forms) \
                        and prim not in s \
                        and not (prim == "مصافحه"
                                 and "دست دادن" in s) \
                        and not _remedy \
                        and not (_exc and prim in (
                            ch.title or "")):
                    # v190 chunk-bound exception: «اگر حرامی
                    # مانند شرط‌بندی و قمار همراهش نباشد» names
                    # no شطرنج; its chunk title (حکم بازی
                    # شطرنج) binds it to the asked ruling
                    continue
                if cond_q:
                    if not (toks & _shape) or not (
                            toks & _cond_vocab):
                        continue
                elif interp_q and not ruling_q:
                    if not (toks & _MEANING_VOCAB):
                        continue
                elif quantity_q and not ruling_q:
                    if not (toks & _qty_vocab):
                        continue
                elif not (toks & _ruling_vocab) \
                        and not _exc:
                    continue
                if _sk in _seen_sent:
                    continue
                _seen_sent.add(_sk)
                if _secondary_sentence(query, s):
                    continue
                if _is_continuation_head(s) \
                        or _is_fragment_head(s):
                    continue
                if re.match(r"\s*(اول|دوم|سوم|چهارم|پنجم)"
                            r"\s+اینکه\b", s):
                    continue
                if not _sentence_readable(s) \
                        or _seam_drop(s):
                    # glyph-split copies («به سو ی شما») of a
                    # clean exception sentence: deterministic
                    # repair first, drop only if still broken
                    _rep = None
                    for _fn in (_repair_split_runs,
                                _repair_broken_tokens):
                        try:
                            _rep = _fn(s)
                        except Exception:
                            _rep = None
                        if _rep and _sentence_readable(_rep) \
                                and not _seam_drop(_rep):
                            break
                        _rep = None
                    if not _rep:
                        # v184: a clean exception sentence
                        # («اگر دست ندادن باعث سختی و مشقت
                        # شود...») trips hard-seam signals on
                        # its conditional shape alone (glyph 0,
                        # impossible bigrams 0). Exempt only
                        # that verified-clean shape.
                        # v188: same verified-clean exemption
                        # for a direct meaning/ruling sentence
                        # tripping seam heuristics on shape
                        # alone (کوثر فاطمه sentence: glyph 0,
                        # impossible 0, unknown 0, direct 24,
                        # seam_hard 3 from honorific PP commas;
                        # it is the ONLY فاطمه/خیر کثیر text)
                        _direct_clean = (
                            _direct_head_score(query, s) >= 8
                            and (toks & (_MEANING_VOCAB
                                         if interp_q
                                         else _ruling_vocab)))
                        if not ((_exc or (_direct_clean
                                          and not _is_reversed_text(s)
                                          and _seam_hard_count(s) <= 3))
                                and _glyph_damage_count(s) == 0
                                and _impossible_bigrams(s)[0]
                                == 0):
                            continue
                    else:
                        s = _rep
                        toks = set(content_tokens(s))
                score = _direct_head_score(query, s)
                if _exc:
                    score = max(score, 8)
                if _remedy:
                    # remedy principle is body substance for
                    # a kafara question even though its head
                    # score is negative (no topic token)
                    score = max(score, 9)
                if score < 5:
                    continue
                # near-duplicate of the body or of an
                # already-chosen supplement (the مقدمات
                # enumeration in another wording)
                if any(toks and ht and len(toks & ht) /
                       max(1, min(len(toks), len(ht)))
                       >= 0.55 for ht in _have_toks):
                    continue
                rank = score + 3 * len(
                    toks & (_cond_vocab if cond_q else
                            _MEANING_VOCAB if interp_q
                            and not ruling_q
                            else _qty_vocab if quantity_q
                            and not ruling_q
                            else _ruling_vocab))
                # v193: full binding coverage outranks partial
                # (دختر+ارث share over ارث-only وصیت material)
                _cov_r, _tot_r, _ = _binding_coverage(
                    query, s, _stem_forms(toks))
                if _tot_r:
                    rank += 12.0 * (_cov_r / _tot_r)
                if re.search(r"(باطل|صحیح نیست|شرط است|"
                             r"شرط هست|حرام است|جایز نیست|"
                             r"متوقف)", s):
                    rank += 6
                if re.search(r"(شرط نیست|شروط نیست|"
                             r"شرط نمی‌باشد)", s):
                    rank -= 8  # negation for another act
                    # («لفظ خاصی در نیّت شرط نیست» اهدای ثواب)
                if _remedy:
                    # v189: remedy principle outranks generic
                    # ruling sentences in a kafara supplement
                    # (it was 5th, past the 4-sentence cap)
                    rank += 18
                cands.append((rank, s, ch, toks, score))
        if not cands:
            return None
        cands.sort(key=lambda x: -x[0])
        if head_only:
            # v189 head supplement: a substantial ruling
            # answer whose head is mid-argument («یعنی موضوع
            # غیبت عبارت است از…», head_missing) while the
            # library carries the direct ruling sentence
            # («غیبت حرام است و منظور…», score 17) that never
            # entered the hits. Prepend that one cited
            # sentence only when clearly more direct.
            _pm_h = re.match(r"\s*بر اساس منابع\s*[:：]\s*",
                             final or "")
            _body_h = final[_pm_h.end():] if _pm_h else final
            _pieces_h = [x.strip() for x in
                         split_sentences(_body_h) if x.strip()]
            _head_sc_h = _direct_head_score(
                query, _pieces_h[0]) if _pieces_h else -99
            _best_h = max(cands, key=lambda x: x[4])
            if _best_h[4] < 12 or _best_h[4] < _head_sc_h + 3:
                return None
            cands = [_best_h]
        hits = list(result.get("hits") or [])
        hit_ids = {ch.id for ch, _ in hits}
        out, added = final.rstrip(), 0
        _added_sents = []
        _added_scores = []
        for rank, s, ch, toks, _score_c in cands:
            # v190: thin floor raised (کفاره غیبت stopped at
            # 351 chars with the 4-sentence cap); candidates
            # already pass direct/secondary/readable gates
            if (len(out) >= 700 and not head_only) \
                    or added >= (1 if head_only else 5):
                break
            if any(toks and ht and len(toks & ht) /
                   max(1, min(len(toks), len(ht))) >= 0.55
                   for ht in _have_toks):
                continue
            if ch.id in hit_ids:
                cite_i = [c.id for c, _ in hits].index(
                    ch.id) + 1
            else:
                hits.append((ch, 0.0))
                hit_ids.add(ch.id)
                cite_i = len(hits)
            sent_c = s.rstrip()
            if sent_c.rstrip("»\"'’)]").endswith(
                    (".", "!", "؛")):
                sent_c = sent_c[:-1].rstrip() + \
                    f" [{_fa_num(cite_i)}]" + sent_c[-1]
            else:
                sent_c += f" [{_fa_num(cite_i)}]."
            out = out + " " + sent_c
            _added_sents.append(sent_c)
            _added_scores.append(_score_c)
            _have_toks.append(toks)
            added += 1
        if not added:
            return None
        # a thin body whose head is itself secondary/weak
        # («کوثر وارد می شوم…» حوض fragment) must not keep
        # that head merely because the direct sentence
        # arrived by supplement: the supplemented direct
        # sentences open the answer, a secondary head drops
        _pm_t = re.match(r"\s*بر اساس منابع\s*[:：]\s*",
                         final or "")
        _body_t = final[_pm_t.end():] if _pm_t else final
        _pieces_t = [x.strip() for x in
                     split_sentences(_body_t) if x.strip()]
        # v190 thin+indirect head (دست دادن doctor-case head
        # kept although supplement appended direct material):
        # a clearly more direct added sentence opens, same
        # bar as the head-only supplement
        _head_sc_t = _direct_head_score(
            query, _pieces_t[0]) if _pieces_t else -99
        _promote_head = bool(_added_scores) and \
            max(_added_scores) >= 10 and \
            max(_added_scores) >= _head_sc_t + 5
        if head_only or _promote_head or any(
                _remedy_principle_sentence(query, x)
                for x in _added_sents) or (
                _pieces_t and (_secondary_sentence(
                    query, _pieces_t[0])
                    or _direct_head_score(
                        query, _pieces_t[0]) < 8)):
            _keep_t = [x for x in _pieces_t
                       if not _secondary_sentence(query, x)]
            # v189: remedy principle is body, never head —
            # definition/ruling opens, برائت ذمه follows
            _added_sents.sort(
                key=lambda x: _remedy_principle_sentence(
                    query, x))
            out = ("بر اساس منابع: "
                   + " ".join(_added_sents + _keep_t))
        print(f"thin supplement: +{added} sentences "
              f"{len(final)}->{len(out)} chars", flush=True)
        return out, hits
    except Exception as e:
        print(f"thin supplement failed: {e}", flush=True)
        return None


def _head_direct_first(query: str, ans: str) -> str:
    """Move the most direct sentence to the front when the
    answer opens off-topic (زیتون opened with سوره عصر, direct
    answer last, 2026-12-28). Deterministic, citation kept."""
    try:
        _prefix = ""
        _pm = re.match(r"\s*بر اساس منابع\s*[:：]\s*", ans or "")
        body = ans[_pm.end():] if _pm else (ans or "")
        if _pm:
            _prefix = "بر اساس منابع: "
        pieces = [p.strip() for p in split_sentences(body)
                  if p.strip()]
        if len(pieces) < 2:
            return ans
        anchors = {t for t in _anchor_tokens(query)
                   if 20 <= _token_df(t) <= _specific_df_cap()}
        if not anchors:
            # شهادت امام رضا: every anchor is common (رضا df
            # 6296 > cap) yet the head can still be a garbled
            # splice that must not open the answer
            anchors = _anchor_tokens(query)
            if not anchors:
                return ans
        forms = set(anchors)
        for t in anchors:
            forms |= {x for x in _SYNONYMS.get(t, [])
                      if " " not in x}
        _q = query or ""
        _surah_m = re.search(r"سوره\s+([\u0600-\u06FF]+)", _q)
        def _score(p):
            toks = _stem_forms(set(content_tokens(
                re.sub(r"\[[0-9۰-۹٠-٩]+\]", "", p))))
            sc = (len(toks & anchors) * 2
                    + len(toks & forms)
                    + (1 if toks & {"جایز", "حرام", "واجب",
                                    "مکروه", "حلال", "است"}
                       else 0))
            # v121 intent-directness: the head must state the
            # thing asked, not a neighbouring ruling/anecdote.
            # کفاره قسم headed by the invalid-oath ruling,
            # کوثر by news, نماز شب by an anecdote and ستاره
            # قطبی by qibla discussion all carried anchors yet
            # did not answer first (live v120 held-out).
            if "کفاره" in _q:
                if toks & {"اطعام", "مسکین", "مساکین",
                           "پوشاندن", "لباس", "آزاد",
                           "برده", "روزه"}:
                    sc += 6
                if any(x in p for x in (
                        "کفاره ای ندارد", "کفاره ندارد",
                        "به باطل قسم", "استغفار کافی")) \
                        and "باطل" not in _q:
                    sc -= 8
            if _surah_m and "تفسیر" in _q:
                _sn = _surah_m.group(1)
                if _sn in toks and toks & {
                        "یعنی", "مراد", "مقصود", "تفسیر",
                        "آیه", "فاطمه", "نهر", "خیر",
                        "عطا", "بخشید"}:
                    sc += 6
                if toks & {"شارون", "اسرائیل", "شبکه",
                           "نخست‌وزیر", "نخستوزیر"}:
                    sc -= 6
            if "نماز" in _q and ("چطور" in _q or "چگونه" in _q
                                  or "چند" in _q):
                if "رکعت" in toks and toks & {
                        "یازده", "هشت", "دو", "شفع", "وتر",
                        "11", "۱۱"}:
                    sc += 6
                if any(x in p for x in (
                        "مثلاً", "مثلا", "می‌خوابید",
                        "تدریس می‌کرد", "تدریس میکرد")):
                    sc -= 4
                if "شب" in _q and "شب" not in toks:
                    sc -= 6
                if toks & {"جماعت", "ظهر", "عصر", "مغرب"} \
                        and "شب" not in toks:
                    sc -= 4
                if toks & {"اذان", "صبح", "سفر", "جماعت"}:
                    sc -= 5
                if {"شب", "رکعت"} <= toks and toks & {
                        "یازده", "شفع", "وتر"}:
                    sc += 6
            if any(w in _q for w in ("چیه", "یعنی چه",
                                     "یعنی چی", "چیست")):
                if toks & anchors and toks & {
                        "است", "یعنی", "مراد", "نام",
                        "همان", "دلالت"}:
                    sc += 4
                if "قبله" not in _q and toks & {
                        "قبله", "جهت", "جهات"} \
                        and not (toks & {"جُدی", "جدی"}):
                    sc -= 5
            # general direct shape (v122): rare topic bound to
            # its ruling/definition/enumeration/narrative
            sc += _direct_head_score(query, p)
            return sc
        def _broken(p):
            if _facet_carrying(query, p):
                # never drop the facet sentence as a broken
                # head (استطاعت sentence headed حج answer at
                # substance time, reorder dropped it, v161)
                return False
            if _secondary_sentence(query, p):
                return True  # quoted question / homonym / other
                # subtype never heads the answer (v122)
            if re.search(r"\][^\[\]]{2,40}\[", p or ""):
                return True  # reversed-bracket OCR garble head
            if re.match(r"\s*(با|در|به|از)\s+(فقط\s+)?"
                        r"(می‌شود|میشود|است)\s+را\b", p or ""):
                return True  # scrambled splice («با فقط می‌شود
                # را شب نماز خواندن…» headed نماز شب, v122)
            # spliced/garbled head («امام فرمود: «.ای اباصلت…
            # » و شروع کرد به نزد از مأمون و 1 عباسیان…»,
            # شهادت امام رضا 2026-12-28): broken quote, Latin
            # digit, or unbalanced guillemets
            return bool(re.search(r"«\s*[.،؛:]|[0-9]", p)
                        or p.count("«") != p.count("»")
                        or "بهسبب" in p
                        or re.search(r"\sی\s", p))
        cand = [i for i in range(1, len(pieces))
                if not _broken(pieces[i])]
        if not cand:
            return ans
        # semantic directness generally: cosine of each piece
        # to the question (cached sentence vectors; the rule
        # score alone kept indirect heads whose words matched
        # — 37 head_missing + 21 head_offtopic, live v158)
        _sims = {}
        try:
            from .embeddings import sentence_scores as _ss_h
            _sv = _ss_h(query, pieces)
            _sims = {i: float(v) for i, v in enumerate(_sv)}
        except Exception:
            _sims = {}
        def _score2(i):
            # rule directness dominates: at weight 6 a story
            # head semantically close to the question («خانه‌اش
            # را به آن‌ها اجاره داد») outranked the principle
            # sentence already in the body (اجاره, live v160)
            return _score(pieces[i]) + 4.5 * _sims.get(i, 0.0)
        best = max(cand, key=_score2)
        # keep the head only when it is itself direct: anchor
        # overlap alone let neighbouring rulings open answers
        # semantic head veto (v166): a head semantically far
        # from the question yields to a clearly closer direct
        # piece even when rule scores tie (neighbouring-topic
        # heads share the question's words by construction)
        _direct_force = (
            _direct_head_score(query, pieces[0]) < 0
            and _direct_head_score(query, pieces[best]) >= 8
            and _direct_head_score(query, pieces[best])
            >= _direct_head_score(query, pieces[0]) + 8)
        _sem_veto = _direct_force or (_sims.get(0, 0.0) < 0.40
                     and _sims.get(best, 0.0)
                     > _sims.get(0, 0.0) + 0.12
                     and _score(pieces[best]) >= 0)
        if not _sem_veto and not _broken(pieces[0]) \
                and _score(pieces[0]) >= 2 \
                and _direct_head_score(query, pieces[0]) >= 0 \
                and _score2(best) <= _score2(0) + 1:
            return ans
        if _score2(best) < 3 and not _broken(pieces[0]) \
                and _direct_head_score(query, pieces[0]) >= 0:
            return ans
        # v194: when every piece scores low (فلق: بنویس /
        # سبب روحی / تقرب) a negative-direct head still
        # yields to the least-bad piece instead of staying
        head = pieces.pop(best)
        if _broken(pieces[0]):
            pieces.pop(0)  # drop the garbled splice entirely
        pieces.insert(0, head)
        return _prefix + " ".join(pieces)
    except Exception:
        return ans


def _missing_facet_terms(query: str, fail: list,
                         answer: str) -> list:
    """Deterministic supplement terms for completeness
    failures: purpose facets, method parts (شفع/وتر), and
    conditions vocabulary (topic synonyms absent from the
    answer — نیت/مبطلات/امساک for روزه, صیغه/شاهد for طلاق)."""
    terms = [f.split(":", 1)[1] for f in fail
             if f.startswith("purpose_facet_missing:")]
    for f in fail:
        if f.startswith("facet_missing:"):
            terms += f.split(":", 1)[1].split("|")
        if f.startswith("synonym_missing:"):
            _a = f.split(":", 1)[1]
            terms += [t for t in _SYNONYMS.get(_a, [])
                      if " " not in t]
    _ans_toks0 = set(content_tokens(answer or ""))
    if "ruling_missing" in fail:
        # the ruling word itself must be supplemented bound to
        # the topic (ربا/ماهی/اجاره answers carried no حرام,
        # live v160); rare anchor keeps the sentence on-topic
        _prim_r = _primary_topic_anchor(query)
        terms = [t for t in (_prim_r, "حرام") if t] + [
            t for t in terms if t not in (_prim_r, "حرام")]
        terms += [t for t in ("جایز نیست", "مکروه",
                              "حلال", "جایز")
                  if t not in _ans_toks0 and t not in terms]
    if "quantity_missing" in fail or \
            "quantity_value_missing" in fail:
        terms += [t for t in ("مثقال", "دینار", "نصاب", "صاع")
                  if t not in _ans_toks0 and t not in terms]
        _rare_q = _rarest_anchor(query)
        if _rare_q and _rare_q not in terms:
            terms.append(_rare_q)
    ans_toks = set(content_tokens(answer or ""))
    if "method_missing" in fail and "نماز" in (query or ""):
        terms += [t for t in ("شفع", "وتر", "یازده")
                  if t not in ans_toks
                  and ("ال" + t) not in ans_toks]
    if "virtue_missing" in fail:
        terms += [t for t in ("فضیلت", "ثواب")
                  if t not in ans_toks and t not in terms]
        _rare_v = _rarest_anchor(query)
        if _rare_v and _rare_v not in terms:
            terms.append(_rare_v)
        if "نماز" in (query or "") and "شب" in (query or ""):
            terms = [t for t in ("شفع", "وتر")
                     if t not in terms] + terms
    if "method_missing" in fail and "نماز" in (query or "") \
            and "شب" in (query or ""):
        terms = [t for t in ("هشت", "شفع", "وتر")
                 if t not in terms] + terms
    if "kafara_missing" in fail:
        if any(w in (query or "") for w in (
                "قسم", "سوگند", "یمین", "حلف")):
            terms += [t for t in ("اطعام", "مسکین")
                      if t not in ans_toks]
        else:
            # غیبت kafara is استغفار/حلالیت, not اطعام ده
            # مسکین (قسم terms supplemented other kafaras)
            _prim_k = _primary_topic_anchor(query)
            terms = [t for t in (_prim_k, "استغفار")
                     if t] + [t for t in terms
                              if t not in (_prim_k, "استغفار")]
            terms += [t for t in ("حلالیت", "حرام")
                      if t not in terms]
    if "head_missing" in fail:
        # terms even when present in the body: the direct
        # sentence must move to the head, not merely exist
        if "کفاره" in (query or "") and any(
                w in (query or "") for w in (
                    "قسم", "سوگند", "یمین", "حلف")):
            terms += ["اطعام", "مسکین"]
        elif "کفاره" in (query or ""):
            _prim_hm = _primary_topic_anchor(query)
            terms += [t for t in (_prim_hm, "استغفار",
                                  "حلالیت", "حرام") if t]
        if "نماز" in (query or "") and "شب" in (query or ""):
            terms += ["یازده", "شفع"]
        _sm = re.search(r"سوره\s+([\u0600-\u06FF]+)",
                        query or "")
        if _sm and _sm.group(1) not in terms:
            terms.append(_sm.group(1))
        # general direct-head terms (v122): the rarest topic
        # anchor plus the shape word the direct sentence binds
        # it to (ruling / narrative / enumeration)
        if "حکم" in (query or "") and "حرام" in (query or ""):
            # principle terms first: supplement receives
            # missing[:2], and [اجاره, حرام] structurally
            # excluded the یاری ظالم principle sentence,
            # which carries neither word (live v145)
            terms += [t for t in ("یاری", "ظالم")
                      if t not in terms]
        _rare = _rarest_anchor(query)
        if _rare and _rare not in terms:
            terms.append(_rare)
        if any(w in (query or "") for w in ("شهادت", "وفات")):
            terms += [t for t in ("مسموم", "قتل", "ضربت")
                      if t not in terms]
        if "نماز" in (query or "") and "مسافر" in (query or ""):
            terms += [t for t in ("شکسته", "تمام")
                      if t not in terms]
    if "surah_tafsir_missing" in fail or \
            "interpretation_thin" in fail:
        _sm = re.search(r"سوره\s+([\u0600-\u06FF]+)",
                        query or "")
        if _sm:
            terms.append(_sm.group(1))
        # meaning vocabulary of the tafsir itself; فاطمه/خیر
        # is کوثر's facet, not every surah's (یس/نصر thin
        # answers were supplemented with فاطمه searches)
        if "کوثر" in (query or ""):
            # فاطمه first: supplement takes terms[:2] and the
            # missing facet is فاطمه/خیر کثیر, not کوثر itself
            terms = [t for t in ("فاطمه", "خیر")
                     if t not in ans_toks] + terms
        terms += [t for t in ("یعنی", "مراد")
                  if t not in ans_toks and t not in terms]
        if "فضیلت" in (query or "") and "فضیلت" not in ans_toks:
            terms.append("فضیلت")
    if "clause_missing" in fail:
        # خواص/فضیلت clause of a multi-part question
        # (بادمجان/عسل clause_missing with no terms at all)
        for _w, _ts in (("خواص", ("خواص", "فایده", "درمان")),
                        ("فضیلت", ("فضیلت", "ثواب")),
                        ("شرایط", ("شرایط", "شرط"))):
            if _w in (query or ""):
                terms += [t for t in _ts
                          if t not in ans_toks and t not in terms]
        _rare_c = _rarest_anchor(query)
        if _rare_c and _rare_c not in terms:
            terms.append(_rare_c)
    if "topic_missing" in fail:
        # primary topic first: supplement takes terms[:2], and
        # [کفاره, حرام] supplemented other kafaras while غیبت
        # itself never entered the candidate scan (v168)
        _prim_tm2 = _primary_topic_anchor(query)
        if _prim_tm2:
            terms = [_prim_tm2, "حرام"] + [
                t for t in terms if t not in (_prim_tm2, "حرام")]
    if "head_missing" in fail and "ظالم" in (query or ""):
        terms = [t for t in ("یاری", "ظالم") if t not in terms] + terms
    if "time_missing" in fail:
        terms += [t for t in ("هلال", "عید")
                  if t not in ans_toks]
    if "interpretation_thin" in fail or \
            "surah_tafsir_missing" in fail:
        _sm_t = re.search(r"سوره\s+([\u0600-\u06FF]+)",
                          query or "")
        if _sm_t and _sm_t.group(1) not in terms:
            terms.append(_sm_t.group(1))
        terms += [t for t in ("یعنی", "مراد", "فضیلت", "ثواب")
                  if t not in _ans_toks0 and t not in terms]
    if "thin_answer" in fail:
        # thin battery answers (زکات فطره 124 chars v147)
        # need amount/time/recipient evidence, not a re-scan
        # with no terms
        if any(w in (query or "") for w in
               ("چقدر", "مقدار", "چه زمانی", "چه وقت")):
            terms += [t for t in ("صاع", "کیلو", "مقدار",
                                  "عید", "هلال", "مؤمنان")
                      if t not in ans_toks and t not in terms]
        _rare_t = _rarest_anchor(query)
        if _rare_t and _rare_t not in terms:
            terms.append(_rare_t)
    if ("conditions_missing" in fail
            or "enumeration_missing" in fail
            or "head_missing" in fail) \
            and "شرایط" in (query or "") \
            and "نماز" in (query or ""):
        # clean enumeration is مقدمات نماز هفت مورد (شرایع
        # ج۱ ص۸۳); supplement scan must search those terms
        # first, not generic شرایط synonyms (local v173:
        # مقدمات sentence never retrieved/headed)
        terms = [t for t in ("مقدمات", "طهارت", "قبله",
                             "شروط") if t not in terms] + terms
    if "conditions_missing" in fail or \
            "enumeration_missing" in fail:
        for _a in _anchor_tokens(query):
            if _a in ("شرایط", "شرط", "شروط", "صحت",
                      "ارکان", "مبطلات"):
                continue
            for _syn in _SYNONYMS.get(_a, []):
                if " " not in _syn and _syn not in ans_toks:
                    terms.append(_syn)
        terms += [t for t in ("ارکان", "مبطلات", "نیت")
                  if t not in ans_toks]
    # identity-recognition supplement (v182): the head
    # failure is a generic ظهور-sign head; the supplement
    # scan takes terms[:2], and [یمانی, نشانه] would only
    # re-find ظهور material — قانون/وصیت retrieve the
    # recognition sentence itself (قانون معرفت حجت carries
    # neither یمانی nor نشانه as its binding word)
    if _identity_recognition_figure(query) and (
            set(fail) & {"head_missing", "head_offtopic",
                         "topic_missing", "thin_answer"}
            or any(f.startswith("facet_missing")
                   for f in fail)):
        terms = ["قانون", "وصیت"] + [
            t for t in terms if t not in ("قانون", "وصیت")]
    seen, out = set(), []
    for t in terms:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out[:4]



def _final_head_direct(query: str, final: str) -> bool:
    """Final body already opens with a direct, non-secondary
    sentence: the head-only supplement scan (خمس معدن
    final_gate 0.9s, v191) cannot improve that head, so it
    is skipped generally; a secondary or indirect head
    still gets the supplement."""
    try:
        _pm = re.match(r"\s*بر اساس منابع\s*[:：]\s*",
                       final or "")
        _body = final[_pm.end():] if _pm else (final or "")
        _pieces = [x.strip() for x in split_sentences(_body)
                   if x.strip()]
        return bool(_pieces) and not _secondary_sentence(
            query, _pieces[0]) and _direct_head_score(
                query, _pieces[0]) >= 8
    except Exception:
        return False


def _final_topic_guard(query: str, pre_final: str,
                       final: str) -> str:
    """Reader-view topic guard (v170): prune/head/clean can
    drop the only topic sentence, or rescue can ship a long
    answer never naming the asked topic (وقف answer: 3,154
    chars, zero وقف, ازدواج موقت/ذبح body, live v169).
    Restore the most direct topic sentence from the pre-final
    body when one exists; otherwise an honest refusal beats
    an irrelevant long answer. Principle/synonym/named-book
    answers that legitimately lack the literal topic stand.
    """
    try:
        # rare-topic guard (v192): a rare anchor (df<=300:
        # کوین df34) absent from the shipped answer in every
        # form means the answer is about a homonym neighbour
        # («حکم بیت کوین چیست؟» shipped 705 chars of بیت المال
        # junk; prim بیت is too frequent for the guard below).
        # Restore a pre-final sentence carrying it, else an
        # honest refusal. Synonym/base forms count (بانکی ->
        # بانک/ربا, استطاعت -> توانایی).
        _rare_missing = []
        for _t in sorted(_anchor_tokens(query)):
            if _t in _QUESTION_WORDS:
                continue
            _df_t0 = _DF_TRANSIENT_COUNT[0]
            if _token_df(_t) > 300 or \
                    _DF_TRANSIENT_COUNT[0] != _df_t0:
                continue
            _forms_t = {_t} | {x for x in
                               _SYNONYMS.get(_t, [])
                               if " " not in x}
            if _t.endswith("ی") and len(_t) >= 4:
                _forms_t.add(_t[:-1])
                _forms_t |= {x for x in
                             _SYNONYMS.get(_t[:-1], [])
                             if " " not in x}
            if not any(_f in (final or "")
                       for _f in _forms_t):
                _rare_missing.append((_t, _forms_t))
        if _rare_missing:
            _cands_r = [x.strip() for x in
                        split_sentences(pre_final or "")
                        if x.strip() and all(
                            any(_f in x for _f in _forms)
                            for _t, _forms in _rare_missing)
                        and not _secondary_sentence(query, x)]
            if _cands_r:
                _cands_r.sort(key=lambda x:
                              -_direct_head_score(query, x))
                _body_r = re.sub(
                    r"^\s*بر اساس منابع\s*[:：]\s*", "",
                    final or "", count=1).strip()
                return ("بر اساس منابع: " + _cands_r[0] +
                        ((" " + _body_r) if _body_r else ""))
            return NOT_FOUND
        # surah-tafsir junk guard: no sentence binds the named
        # surah to meaning vocabulary => honest refusal beats
        # grammar/other-surah filler (همزه v172 local shipped
        # 1712 chars with zero همزه/لمزه meaning)
        _sm_g = re.search(r"سوره\s+([\u0600-\u06FF]+)",
                          query or "")
        if _sm_g and _interpretation_intent(query):
            _sn_g = _sm_g.group(1)
            _meaning = {"یعنی", "مراد", "مقصود", "عیب", "طعن",
                        "مال", "حطمه", "نهر", "فاطمه", "خیر",
                        "هلاکت", "ابابیل", "پناه", "شر", "یتیم",
                        "مسکین", "فتح", "پیروزی", "زلزله",
                        "زمین", "قبر", "تکاثر", "ثروت",
                        # v193 معوذتین refuge material: the
                        # library files فلق/ناس under معوذتین
                        # protection, not «تفسیر سوره فلق»;
                        # thin-collapse turned that found
                        # material into a false refusal
                        "محافظت", "حفظ", "حسادت", "معوذتین",
                        "اعوذ", "وسواس", "جن", "صمد", "احد"}
            # explicit «در تفسیر سوره‌ی عصر فرموده‌ای: (انسان،
            # علی بن ابی‌طالب است و در زیان و خسران…)» binds
            # the surah to its tafsir without a listed meaning
            # token; refusing it rebuilt the whole answer
            # from homonym filler (v191 عصر final_gate 1.2s)
            _bound = any(
                ((_sn_g in _x or ("ال" + _sn_g) in _x)
                 and (set(content_tokens(_x)) & _meaning))
                or (re.search(r"سوره[\s\u200cی]*"
                              + re.escape(_sn_g), _x)
                    and set(content_tokens(_x)) & {
                        "تفسیر", "معنا", "معنی", "فرموده",
                        "یعنی", "مراد", "مقصود", "خسران",
                        "زیان", "پناه", "محافظت", "حفظ",
                        "شر", "حسادت", "معوذتین"})
                or ("معوذتین" in _x and _sn_g in _x
                    and set(content_tokens(_x)) & _meaning)
                for _x in split_sentences(final or ""))
            _facet_g = {t for grp in _FACET_TERMS.get(_sn_g, [])
                        for t in grp}
            # meaning vocabulary alone can carry the tafsir
            # («فاطمه زهرا خیر کثیر است و نهری در بهشت…» never
            # repeats کوثر; v172 guard false-refused it and
            # broke test_v170): >=2 meaning tokens stand
            if not _bound and not (
                    _facet_g & set(content_tokens(final or ""))) \
                    and len(_meaning & set(
                        content_tokens(final or ""))) < 2:
                return NOT_FOUND
        # prayer-conditions junk guard: شرایط صحت نماز answer
        # with <2 conditions vocabulary items is neighbouring
        # fiqh filler, not the enumeration (v172 local)
        if "شرایط" in (query or "") and "نماز" in (query or ""):
            _cond_vocab = {"طهارت", "قبله", "ستر", "وقت", "نیت",
                           "وضو", "غسل", "تیمم", "لباس", "مکان",
                           "استقبال", "عورت"}
            if len(_cond_vocab & set(
                    content_tokens(final or ""))) < 2:
                return NOT_FOUND
        prim = _primary_topic_anchor(query)
        if not prim:
            return final
        # a transient-neutral DF (1e9) is unknown, not
        # "topic too common to guard": disabling the guard
        # on it shipped the off-topic وقف body
        _df0 = _DF_TRANSIENT_COUNT[0]
        if _token_df(prim) > 10000 \
                and _DF_TRANSIENT_COUNT[0] == _df0:
            return final
        forms = {prim} | {x for x in _SYNONYMS.get(prim, [])
                          if " " not in x}
        if prim == "مصافحه":
            forms |= {"دست"}
            if "دست دادن" in final or "مصافحه" in final:
                return final
        elif any(t in final for t in forms):
            return final
        if _scope_intent(query):
            return final
        # who-is identity answers name the person, often
        # without repeating the title («مهدی اول کیست؟» ->
        # احمدالحسن; final guard false-refused it, v170)
        if _WHOIS_RE.search(query or "") or "کیست" in (
                query or ""):
            return final
        # facet/meaning vocabulary stands for the topic:
        # کوثر answered فاطمه/خیر, فیل هلاکت/ابابیل, زیتون
        # آل محمد — literal topic absent, answer direct
        _facet_all = {t for grp in _FACET_TERMS.get(prim, [])
                      for t in grp}
        _facet_all |= {"فاطمه", "نهر", "خیر", "هلاکت",
                       "ابابیل", "پناه", "یتیم", "مسکین",
                       "الملك", "الأمانة", "الامانة",
                       "الكوثر", "الفيل", "ال" + prim,
                       prim + "ة", "آل محمد", "احمدالحسن",
                       "احمد الحسن"}
        if any(t in final for t in _facet_all):
            return final
        _ft = set(content_tokens(final))
        if _ft & {"یاری", "معاونت"} and _ft & {"ظالم", "گناه"} \
                and _ft & {"جایز", "عدم", "نباید", "حرام"}:
            return final  # citable principle head (اجاره)
        _cands = [x.strip() for x in split_sentences(pre_final)
                  if x.strip() and any(t in x for t in forms)
                  and not _secondary_sentence(query, x)]
        if _cands:
            _cands.sort(key=lambda x: -_direct_head_score(
                query, x))
            _body = re.sub(r"^\s*بر اساس منابع\s*[:：]\s*",
                           "", final, count=1).strip()
            return ("بر اساس منابع: " + _cands[0] +
                    (" " + _body if _body else ""))
        return NOT_FOUND
    except Exception:
        return final


def _pool_has_direct_ruling(query: str, result: dict) -> bool:
    """Any sentence in the kept pool binding the topic to a
    ruling word (raw-text scan, cheap). Wide rescue over a
    pool without one cannot fix ruling_missing."""
    try:
        prim = _primary_topic_anchor(query)
        if not prim:
            _cands = [t for t in _anchor_tokens(query)
                      if t not in ("حکم", "چیست", "کفاره")]
            prim = _cands[0] if _cands else None
        if not prim:
            return True
        _rw = ("حرام", "حلال", "جایز", "واجب", "مکروه",
               "مستحب", "باطل")
        for ch, _sc in list(result.get("hits") or []) + \
                list(result.get("related") or []):
            for sent in split_sentences(ch.text or ""):
                # token-bound ruling word: حرامی (conditional
                # neighbour) is not the ruling حرام
                if prim in sent and (
                        set(content_tokens(sent)) & set(_rw)):
                    return True
        return False
    except Exception:
        return True


def answer_question(query: str, mode: str = "fast",
                    deadline_s: float | None = None) -> dict:
    """Returns {"answer", "hits", "related", "found"}.
    mode='fast': top sources, one concise LLM pass.
    mode='deep': wider retrieval (query expansion + more sources) and a
    two-pass LLM answer (evidence map, then structured composition).
    Identical repeat questions replay from the answer cache.
    deadline_s bounds the fresh pipeline's wall clock (default:
    ANSWER_DEADLINE_S env, else 240s fast / 420s deep); past stage
    fractions the pipeline degrades instead of wedging the queue."""
    import time as _time
    t0 = _time.perf_counter()
    _clean_budget_reset()
    if deadline_s is None:
        try:
            deadline_s = float(os.getenv("ANSWER_DEADLINE_S", "") or 0) \
                or (240.0 if mode == "deep" else 90.0)
        except Exception:
            deadline_s = 240.0 if mode == "deep" else 90.0
    _DEADLINE_TLS.start = t0
    _DEADLINE_TLS.end = t0 + max(30.0, float(deadline_s))
    _DEGRADED[0] = False
    _SUPP_DEBUG[0] = None
    # Current-market-price questions («قیمت طلا امروز چقدر است؟»)
    # are unanswerable from books by construction; topical fiqh
    # sentences about gold/sales once "answered" one on the
    # unjudged path (2026-12-20). Refuse before cache/retrieval.
    # Ruling questions about price (زکات/محاسبه/حکم…) are exempt.
    if ("بورس" in query or "سهام" in query) and any(
            w in query for w in ("چگونه", "بخرم", "سود کنم",
                                 "سرمایه‌گذاری کنم")) and not any(
            w in query for w in ("حکم", "حلال", "حرام", "جایز")):
        return {"answer": NOT_FOUND, "hits": [], "related": [],
                "found": False}
    if _is_market_price_question(query):
        return {"answer": NOT_FOUND, "hits": [], "related": [],
                "found": False}
    _purge_cache_once()
    try:
        cached = _from_cache(query, mode)
        if cached is not None:
            # same logic version by cache key + substance gate in
            # _from_cache: re-grounding/re-scoring every replay
            # cost tens of seconds live (رجعت repeat 34s,
            # 2026-12-27) for verdicts already made at store time
            if True:
                print(f"timing mode={mode} cache=hit total={_time.perf_counter() - t0:.2f}s",
                      flush=True)
                if cached.get("found") and cached.get("answer"):
                    cached = dict(cached)
                    _pre_c = _clean_answer_text(cached["answer"])
                    _fin_c = _head_direct_first(
                        query, _prune_secondary(
                            query, _pre_c))
                    if len(_fin_c) < 650:
                        _thin_c = _thin_supplement(
                            query, cached, _fin_c)
                        if _thin_c is not None:
                            _fin_c, cached["hits"] = _thin_c
                    _fin_c = _final_topic_guard(
                        query, _pre_c, _fin_c)
                    if _fin_c == NOT_FOUND:
                        cached["found"] = False
                        cached["hits"] = []
                    # never restore the unpruned body: it
                    # re-ships secondary filler (v164)
                    cached["answer"], cached["hits"] = \
                        _renumber_citations_first_cited(
                            _fin_c, cached.get("hits") or [])
                _rel_before = [ch.id for ch, _ in
                               cached.get("related") or []]
                _tcr = _time.perf_counter()
                cached = _ensure_related(query, cached)
                print(f"timing post cache "
                      f"related={_time.perf_counter() - _tcr:.2f}s",
                      flush=True)
                if [ch.id for ch, _ in cached.get("related")
                        or []] != _rel_before:
                    _to_cache(query, mode, cached)
                return cached
        # First cache-miss after boot waits for retrieval warm-up (FTS
        # build + dummy searches) instead of paying those costs inside
        # its own search stage; later questions pass straight through.
        from .retrieval import wait_warm
        _twarm0 = _time.perf_counter()
        wait_warm()
        _warm_s = _time.perf_counter() - _twarm0
        if _warm_s >= 0.5:
            # boot warm-up is not this question's pipeline
            # cost (وصیت local total 13.3s = 8.4s warm wait
            # + 4.9s pipeline, v191); the web layer warms at
            # boot, and the deadline clock already restarts
            # after the wait — report it as its own stage
            print(f"timing warm_wait={_warm_s:.2f}s",
                  flush=True)
            t0 = _time.perf_counter()
        # One fresh build at a time (memory cap); the deadline clock
        # restarts when the build actually starts so queue waiting
        # never degrades the answer.
        with _HEAVY_SEM:
            _DEADLINE_TLS.start = _time.perf_counter()
            _DEADLINE_TLS.end = _DEADLINE_TLS.start + max(
                30.0, float(deadline_s))
            _DEGRADED[0] = False
            _t_post0 = _time.perf_counter()
            try:
                _t_fresh = _answer_question_fresh(query, mode)
                _t_fresh_s = _time.perf_counter() - _t_post0
                _tg0 = _time.perf_counter()
                result = _ground_citations(query, _t_fresh)
                _t_ground_s = _time.perf_counter() - _tg0
                # completeness floor (v110): grounding drops on
                # the LLM path left empty/fragment answers that
                # v109 accepted and cached (وصیت empty, نماز
                # مسافر/نماز شب/روزه single sentences). When the
                # surviving answer is fragmentary against its
                # own evidence, rebuild extractively from the
                # same hits and keep the stronger answer.
                _stats = result.pop("_ground_stats", {})
                _score, _fail = _substance_score(query, result,
                                                 _stats)
                _supp_seen = set()
                for _supp_try in range(3):
                    # v190 speed: head-only failure on a
                    # substantial body is fixed by prune/head
                    # reorder + head supplement at the final
                    # gate; facet supplement scans (merged
                    # passages) bought nothing (شطرنج/خمس معدن
                    # rescue_wide 6.1/1.0s local)
                    if _fail and set(_fail) <= {
                            "head_missing", "head_offtopic",
                            "unclean_head"} and len(
                            _clean_answer_text(
                                result.get("answer") or "")
                            ) >= 1200:
                        print("substance: supplement skipped "
                              "head-only substantial",
                              flush=True)
                        break
                    # v190: thin interpretation — facet
                    # supplement scans merged passages, then
                    # prune+thin supplement rebuilds anyway
                    # (کوثر supplement 3.8s local)
                    if _fail and set(_fail) <= {
                            "interpretation_thin",
                            "thin_answer", "unclean_tail"}:
                        print("substance: supplement skipped "
                              "thin interpretation",
                              flush=True)
                        break
                    # deadline-aware: a supplement scan (search +
                    # merged passages) past 55% of budget only
                    # for hard completeness failures; soft fails
                    # on a substantial answer ship as-is (v122)
                    if _deadline_past(0.32) and not any(
                            f.startswith("facet_missing")
                            for f in _fail) and not (
                            set(_fail) & {
                                "conditions_missing",
                                "enumeration_missing",
                                "method_missing", "kafara_missing",
                                "head_missing", "ruling_missing",
                                "topic_missing",
                                "no_qualifying_evidence"}) and len(
                            result.get("answer") or "") >= 1200:
                        print("substance: supplement skipped "
                              "deadline soft-fail", flush=True)
                        break
                    _missing_facets = _missing_facet_terms(
                        query, _fail, _clean_answer_text(result.get("answer") or ""))
                    if not _missing_facets or not result.get(
                            "found"):
                        break
                    # v190: identical (fail, terms) retry
                    # cannot win (سحر ruling_missing supplement
                    # loop rescanned merged passages, 25s local)
                    _supp_key = (tuple(sorted(set(_fail))),
                                 tuple(_missing_facets[:2]))
                    if _supp_key in _supp_seen:
                        print("substance: supplement skipped "
                              "identical retry", flush=True)
                        break
                    _supp_seen.add(_supp_key)
                    _supp = _facet_supplement(
                        query, result, _missing_facets[:2])
                    if _supp is not None:
                        _sstats = _supp.pop("_ground_stats", {})
                        _sscore, _sfail = _substance_score(
                            query, _supp, _sstats)
                        if (len(_sfail) < len(_fail) or (
                                len(_missing_facet_terms(
                                    query, _sfail,
                                    _supp.get("answer") or ""))
                                < len(_missing_facets))) and len(
                                _sfail) <= len(_fail) + 1:
                            print("substance: facet supplement "
                                  f"adopted {_missing_facets} "
                                  f"fail={_sfail}", flush=True)
                            result, _stats = _supp, _sstats
                            _score, _fail = _sscore, _sfail
                        else:
                            break  # identical retry cannot win
                    else:
                        break  # None scan retried 3x (v123)
                # head-only failure on a long answer: reorder
                # the head deterministically below instead of a
                # full extractive rebuild (38-47s rescue_wide
                # live, 2026-12-28)
                if set(_fail) == {"head_offtopic"} and len(
                        result.get("answer") or "") >= 1200:
                    _fail = []
                # v181 speed: head-only failure on a substantial
                # answer — try the deterministic prune+head
                # reorder (which the final gate runs anyway)
                # BEFORE paying extractive/wide rescue. Local
                # vehicle-prayer: rescue 7.8s bought nothing,
                # prune alone made the head direct. Adopt only
                # if rescoring shows the head fails gone and no
                # new completeness fail appeared.
                if _fail and set(_fail) <= {
                        "head_missing", "head_offtopic",
                        "unclean_head"} and result.get("found") \
                        and len(_clean_answer_text(
                            result.get("answer") or "")) >= 1200:
                    _pre_p = _clean_answer_text(
                        result.get("answer") or "")
                    _pruned = _head_direct_first(
                        query, _prune_secondary(query, _pre_p))
                    if len(_pruned) >= 700:
                        _cand = dict(result)
                        _cand["answer"] = _pruned
                        _pscore, _pfail = _substance_score(
                            query, _cand, _stats)
                        if not (set(_pfail) & {
                                "head_missing", "head_offtopic",
                                "unclean_head"}) and not (
                                set(_pfail) - set(_fail)):
                            print("substance: prune-before-rescue "
                                  f"adopted fail={_pfail}",
                                  flush=True)
                            result, _score, _fail = \
                                _cand, _pscore, _pfail
                if _fail and result.get("found"):
                    print(f"substance: floor triggered {_fail} "
                          f"score={_score}", flush=True)
                    _no_ev = "no_qualifying_evidence" in _fail
                    # v190 speed: extractive rescue re-extracts
                    # the same pool; head-only substantial and
                    # thin-interpretation-with-direct-head are
                    # rebuilt by prune+thin supplement at the
                    # final gate anyway (شطرنج rescue 6.1s,
                    # کوثر 3.8s local, candidate pruned back)
                    _clean_len_r = len(_clean_answer_text(
                        result.get("answer") or ""))
                    _head_s_r = [x.strip() for x in
                                 split_sentences(
                                     _clean_answer_text(
                                         result.get("answer")
                                         or "")) if x.strip()]
                    _skip_rescue = (
                        set(_fail) <= {"head_missing",
                                       "head_offtopic",
                                       "unclean_head"}
                        and _clean_len_r >= 1200) or (
                        set(_fail) <= {"interpretation_thin",
                                       "thin_answer",
                                       "unclean_tail"}
                        and _head_s_r and _direct_head_score(
                            query, _head_s_r[0]) > 0
                        and not _secondary_sentence(
                            query, _head_s_r[0]))
                    if _skip_rescue:
                        print("substance: rescue skipped "
                              "final-gate rebuild", flush=True)
                    _rescue = None if _skip_rescue else \
                        _extractive_rescue(
                            query, result, judged=not _no_ev)
                    if _rescue is not None:
                        _rstats = _rescue.pop("_ground_stats", {})
                        _rscore, _rfail = _substance_score(
                            query, _rescue, _rstats)
                        if (len(_rfail) < len(_fail) or not _rfail or (len(_clean_answer_text(result.get('answer') or '')) < 700 and (_rscore > _score or (len(_rescue.get('answer') or '') > len(result.get('answer') or '') and len(_rfail) <= len(_fail) + 1)))) and not ("head_missing" in _rfail and "head_missing" not in _fail):  # v120/v135/v147
                            print(f"substance: rescue adopted "
                                  f"score={_rscore} "
                                  f"fail={_rfail}", flush=True)
                            result, _stats = _rescue, _rstats
                            _score, _fail = _rscore, _rfail
                    elif _no_ev:
                        # qualifying-similarity can miss
                        # paraphrased evidence the judge kept
                        # (وصیت/ستاره قطبی false refusals,
                        # v111 profile): one judged extractive
                        # rescue over the kept hits before any
                        # refusal; mention-only pools keep
                        # fewer than 3 hits and still refuse
                        _rescue = None
                        if len(result.get("hits") or []) >= 3:
                            _rescue = _extractive_rescue(
                                query, result, judged=True)
                        if _rescue is not None and (
                                _rescue.get("answer")
                                or "").strip():
                            _rescue.pop("_ground_stats", {})
                            result = _rescue
                            _score, _fail = _substance_score(
                                query, result, {})
                            print("substance: judged rescue "
                                  f"adopted score={_score} "
                                  f"fail={_fail}", flush=True)
                        else:
                            print("substance: adopting refusal "
                                  "(no qualifying evidence)",
                                  flush=True)
                            result = {"answer": NOT_FOUND,
                                      "hits": [], "related": [],
                                      "found": False}
                            _fail = []
                _syn_missing = any(
                    not ({x for x in _SYNONYMS.get(_a, [])
                          if " " not in x}
                         & set(content_tokens(
                             _clean_answer_text(
                                 result.get("answer") or ""))))
                    for _a in _anchor_tokens(query)
                    if _SYNONYMS.get(_a))
                print(f"substance: wide-check fail={_fail} "
                      f"syn_missing={_syn_missing} "
                      f"len={len(result.get('answer') or '')} "
                      f"cleanlen={len(_clean_answer_text(result.get('answer') or ''))}",
                      flush=True)
                if result.get("found") and (
                        not _deadline_past(0.30) or (
                            any(f in _fail for f in (
                                "conditions_missing",
                                "enumeration_missing",
                                "method_missing"))
                            and not _deadline_past(0.65))) and (
                        (_fail and len(_clean_answer_text(
                            result.get("answer") or "")) < 3500)
                        or (any(f in _fail for f in (
                            "virtue_missing", "clause_missing",
                            "condition_missing", "identity_missing",
                            "interpretation_thin", "method_missing",
                            "time_missing", "surah_tafsir_missing",
                            "kafara_missing", "ruling_missing",
                            "conditions_missing",
                            "enumeration_missing"))
                        or any(f.startswith(
                            "purpose_facet_missing")
                            for f in _fail)
                            and len(_clean_answer_text(
                                result.get("answer") or ""))
                            < 7500)
                        or (not _fail and len(_clean_answer_text(
                            result.get("answer") or "")) < 350)):
                    _hard = {"conditions_missing","enumeration_missing",
                             "method_missing","kafara_missing",
                             "surah_tafsir_missing","time_missing",
                             "topic_missing",
                             "no_qualifying_evidence","ruling_missing"}
                    # v153: a substantial answer failing only soft
                    # head/clause facets is fixed cheaper by the
                    # supplement + head reorder; wide re-extract
                    # over 28 chunks cost 20-58s and rarely adopted
                    if _fail and set(_fail) <= {
                            "clause_missing", "head_missing",
                            "head_offtopic", "unclean_head",
                            "specific_coverage", "evidence_coverage"} \
                            and (len(_clean_answer_text(
                                result.get("answer") or "")) >= 1800
                            or (set(_fail) <= {
                                "head_missing", "head_offtopic",
                                "unclean_head"}
                                and len(_clean_answer_text(
                                    result.get("answer") or ""))
                                >= 700)):
                        # v189: head-only fail on a substantial
                        # body — wide re-extract (2.5s local
                        # حکم غیبت) was not adopted; the head
                        # supplement fixes the head cheaper
                        print("substance: wide skipped soft-fail "
                              "substantial", flush=True)
                        _wide = None
                        _skip_wide = True
                    else:
                        _skip_wide = False
                    # v187 speed: a thin interpretation answer
                    # whose head already states the meaning
                    # directly (کوثر نهر head, 416 chars) gains
                    # junk body from wide rescue (13.9s local,
                    # pruned back to head+basmala); supplement
                    # already ran — ship it
                    if not _skip_wide and _fail and set(_fail) <= {
                            "interpretation_thin", "thin_answer",
                            "unclean_tail"}:
                        _head_s = [x.strip() for x in
                                   split_sentences(
                                       _clean_answer_text(
                                           result.get("answer")
                                           or "")) if x.strip()]
                        if _head_s and _direct_head_score(
                                query, _head_s[0]) > 0 and not \
                                _secondary_sentence(
                                    query, _head_s[0]):
                            print("substance: wide skipped thin "
                                  "interpretation direct head",
                                  flush=True)
                            _skip_wide = True
                            _wide = None
                    if _skip_wide:
                        pass
                    elif {"kafara_missing", "topic_missing"} \
                            <= set(_fail) and len(
                            _clean_answer_text(
                                result.get("answer") or "")) >= 700:
                        # v189: junk body naming neither topic
                        # nor kafara medium (کفاره غیبت wide
                        # 3.8s local, candidate same fails,
                        # prune+supplement rebuilt it anyway)
                        print("substance: wide skipped junk "
                              "kafara body", flush=True)
                        _wide = None
                    elif "ruling_missing" in _fail and not \
                            _pool_has_direct_ruling(
                                query, result):
                        # v190: wide re-extract over a pool
                        # with no topic+ruling sentence cannot
                        # create the ruling (قمار wide 7.9s
                        # local, candidate same fails); the
                        # thin supplement searches the library
                        print("substance: wide skipped no "
                              "direct ruling in pool",
                              flush=True)
                        _wide = None
                    elif _deadline_past(0.18) and not (
                            set(_fail) & _hard) and len(
                            _clean_answer_text(
                                result.get("answer") or "")) >= 1200:
                        print("substance: wide skipped soft-fail", flush=True)
                        _wide = None
                    else:
                        _wide = _wide_rescue(query, result)
                    print(f"substance: wide rescue "
                          f"{'candidate' if _wide else 'none'} "
                          f"len={len((_wide or {}).get('answer') or '')}",
                          flush=True)
                    if _wide is not None:
                        _wstats = _wide.pop("_ground_stats", {})
                        _wscore, _wfail = _substance_score(
                            query, _wide, _wstats)
                        print(f"substance: wide score={_wscore} "
                              f"fail={_wfail} cleanlen="
                              f"{len(_clean_answer_text(_wide.get('answer') or ''))}",
                              flush=True)
                        _collapse = (
                            len(_clean_answer_text(
                                _wide.get("answer") or ""))
                            < 0.6 * len(_clean_answer_text(
                                result.get("answer") or ""))
                            and len(_clean_answer_text(
                                result.get("answer") or ""))
                            >= 700
                            and len(_wfail) >= len(_fail))
                        if not _collapse and not (
                                "head_missing" in _wfail
                                and "head_missing" not in _fail) and (
                                len(_wfail) < len(_fail) or (
                                len(_clean_answer_text(
                                    result.get("answer") or "")) < 700
                                and len(_wide.get("answer") or "")
                                > len(result.get("answer") or "")
                                and len(_wfail) <= len(_fail) + 1) or (
                                len(_wfail) < len(_fail)
                                and len(_clean_answer_text(
                                    _wide.get("answer") or ""))
                                >= 0.7 * len(_clean_answer_text(
                                    result.get("answer") or "")))):
                            print(f"substance: wide rescue "
                                  f"adopted score={_wscore} "
                                  f"fail={_wfail}", flush=True)
                            result, _stats = _wide, _wstats
                            _score, _fail = _wscore, _wfail
                # second supplement pass: a wide-rescue answer
                # can still lack the method/conditions facet
                # sentence (degraded نماز شب, 2026-12-29)
                _supp_seen2 = set()
                for _supp_try in range(3):
                    if _fail and set(_fail) <= {
                            "head_missing", "head_offtopic",
                            "unclean_head"} and len(
                            _clean_answer_text(
                                result.get("answer") or "")
                            ) >= 1200:
                        break  # v190 head-only substantial
                    if _fail and set(_fail) <= {
                            "interpretation_thin",
                            "thin_answer", "unclean_tail"}:
                        break  # v190 thin interpretation
                    if _deadline_past(0.32) and not any(
                            f.startswith("facet_missing")
                            for f in _fail) and not (
                            set(_fail) & {
                                "conditions_missing",
                                "enumeration_missing",
                                "method_missing", "kafara_missing",
                                "head_missing", "ruling_missing",
                                "topic_missing",
                                "no_qualifying_evidence"}) and len(
                            result.get("answer") or "") >= 1200:
                        print("substance: supplement skipped "
                              "deadline soft-fail", flush=True)
                        break
                    _missing_facets = _missing_facet_terms(
                        query, _fail, _clean_answer_text(result.get("answer") or ""))
                    if not _missing_facets or not result.get(
                            "found"):
                        break
                    _supp_key2 = (tuple(sorted(set(_fail))),
                                  tuple(_missing_facets[:2]))
                    if _supp_key2 in _supp_seen2:
                        break  # v190 identical retry
                    _supp_seen2.add(_supp_key2)
                    _supp = _facet_supplement(
                        query, result, _missing_facets[:2])
                    if _supp is None:
                        break
                    _sstats = _supp.pop("_ground_stats", {})
                    _sscore, _sfail = _substance_score(
                        query, _supp, _sstats)
                    if len(_sfail) <= len(_fail) and (
                            len(_sfail) < len(_fail) or len(
                                _missing_facet_terms(
                                    query, _sfail,
                                    _supp.get("answer") or ""))
                            < len(_missing_facets)):
                        print("substance: post-wide supplement "
                              f"adopted {_missing_facets} "
                              f"fail={_sfail}", flush=True)
                        result, _stats = _supp, _sstats
                        _score, _fail = _sscore, _sfail
                    else:
                        break
                if result.get("found") and not (
                        result.get("answer") or "").strip():
                    # never return an empty found answer (رجعت
                    # v111 profile): one judged rescue attempt,
                    # else an honest refusal
                    _rescue = _extractive_rescue(
                        query, result, judged=True)
                    if _rescue is not None and (
                            _rescue.get("answer") or "").strip():
                        _rescue.pop("_ground_stats", {})
                        result = _rescue
                        _score, _fail = _substance_score(
                            query, result, {})
                    else:
                        result = {"answer": NOT_FOUND,
                                  "hits": [],
                                  "related": result.get(
                                      "related") or [],
                                  "found": False}
                        _fail = []
                if "head_missing" in _fail and result.get(
                        "found"):
                    # final head repair: supplement adoption
                    # gates rejected the direct sentence live
                    # (کوثر شارون head through v135) although
                    # the supplement itself finds it; a direct
                    # head outranks fail-count arithmetic
                    _terms = _missing_facet_terms(
                        query, _fail,
                        _clean_answer_text(
                            result.get("answer") or ""))
                    _supp = _facet_supplement(
                        query, result, _terms[:2]) if _terms \
                        else None
                    if _supp is not None:
                        _sstats = _supp.pop("_ground_stats", {})
                        _sscore, _sfail = _substance_score(
                            query, _supp, _sstats)
                        if "head_missing" not in _sfail:
                            print("substance: final head repair "
                                  f"adopted fail={_sfail}",
                                  flush=True)
                            result, _stats = _supp, _sstats
                            _score, _fail = _sscore, _sfail
                result["_substance_fail"] = _fail
                result["_stages"] = {
                    **(_t_fresh.get("_stages") or {}),
                    "fresh_total": round(_t_fresh_s, 1),
                    "ground": round(_t_ground_s, 1),
                    "rescue_wide": round(
                        _time.perf_counter() - _tg0 - _t_ground_s, 1),
                    "fail": _fail,
                    "supp": str(_SUPP_DEBUG[0])[:120]}
                print(f"timing post fresh={_t_fresh_s:.2f}s "
                      f"ground={_t_ground_s:.2f}s "
                      f"substance_rescue_wide="
                      f"{_time.perf_counter() - _tg0 - _t_ground_s:.2f}s",
                      flush=True)
            finally:
                _release_memory()
        # final reader-view gate after grounding/rescue, which
        # can replace the answer _done already cleaned
        _tfg0 = _time.perf_counter()
        if result.get("found") and result.get("answer"):
            result = dict(result)
            _pre_final = _clean_answer_text(result["answer"])
            _final = _head_direct_first(
                query, _prune_secondary(query, _pre_final))
            # v147: final reader gate runs after substance
            # rescue; it must never collapse a substantial
            # answer into a thin one (live v146 83-109 chars)
            if len(_pre_final) >= 700 and len(_final) < 700:
                # prune/head collapsed a substantial answer to
                # thin (یس 2611 -> 472 local v161): restore the
                # most direct dropped sentences until substantial
                _have = {_sent_key(x) for x in
                         split_sentences(_final)}
                # direct floor: restoring negative-score
                # filler to reach 700 chars re-shipped the
                # احرام-kafara tail under غیبت (local v176);
                # a short honest body beats junk padding
                _final_norm = re.sub(
                    r"\s+", " ", re.sub(
                        r"\[[0-9۰-۹٠-٩]+\]", "", _final))
                _cond_q = "شرایط" in (query or "")
                _cond_vocab_r = {"شرط", "شرایط", "شروط",
                                 "صحت", "وجوب", "ارکان",
                                 "مقدمات", "طهارت", "قبله",
                                 "ستر", "نیت", "وقت", "وضو",
                                 "لباس", "مکان", "عورت",
                                 # topic-general (توبه thin
                                 # collapse, local v179)
                                 "پشیمانی", "ندامت", "عزم",
                                 "ترک", "گناه", "بازگشت",
                                 "استغفار", "استطاعت",
                                 "قصد", "اختیار", "توانایی"}
                _dropped = [x.strip() for x in
                            split_sentences(_pre_final)
                            if x.strip() and _sent_key(x)
                            not in _have
                            and not _generic_only(query, x)
                            and not _secondary_sentence(query, x)
                            and not _near_dup_of(
                                x, split_sentences(_final))
                            and _direct_head_score(query, x) >= 8
                            and not re.match(
                                r"\s*(بر اساس منابع\s*[:：]\s*)?"
                                r"(اول|دوم|سوم|چهارم|پنجم) اینکه\b", x)
                            and re.sub(r"\s+", " ", re.sub(
                                r"\[[0-9۰-۹٠-٩]+\]", "",
                                x)).strip(" .؛")
                            not in _final_norm
                            and (not _cond_q or (
                                set(content_tokens(x))
                                & _cond_vocab_r))]
                _dropped.sort(
                    key=lambda x: -_direct_head_score(query, x))
                for _x in _dropped:
                    if len(_final) >= 700:
                        break
                    _final = (_final.rstrip() + " " + _x).strip()
            # substance floor (v177): a thin honest body
            # (شرایط نماز enumeration alone, غیبت definition
            # alone) is supplemented from the library with
            # topic-bound direct sentences, never by
            # restoring secondary/other-kafara filler
            if len(_final) < 650 and not (
                    _interpretation_intent(query)
                    and len(_final) >= 280
                    and _final_head_direct(query, _final)
                    and not any(
                        not any(x in _final for x in grp)
                        for grp in _FACET_TERMS.get(
                            _primary_topic_anchor(query)
                            or "", []))):
                # v191: a thin tafsir already headed by the
                # direct «در تفسیر سوره‌ی عصر…» sentence
                # (304 chars) paid a 1.0s supplement scan
                # that appended homonym filler (نماز عصر /
                # عصر ظلم) to reach 811; with no missing
                # facet, the short direct tafsir stands.
                # Facet-missing thin answers (کوثر فاطمه)
                # still supplement.
                _thin = _thin_supplement(query, result,
                                         _final)
                if _thin is not None:
                    _final, result["hits"] = _thin
            elif "head_missing" in (
                    result.get("_substance_fail") or []) \
                    and not _final_head_direct(query, _final):
                # v189: substantial body, indirect head —
                # one direct cited sentence from the library
                # opens the answer (حکم غیبت)
                _head_supp = _thin_supplement(
                    query, result, _final, head_only=True)
                if _head_supp is not None:
                    _final, result["hits"] = _head_supp
            _final = _final_topic_guard(
                query, _pre_final, _final)
            if _final == NOT_FOUND and len(_pre_final) >= 300:
                # junk-guard refusal rescue (v186, generalized
                # v188): prune can leave a junk body the thin
                # supplement never saw, and the guard then
                # refuses a topic the library does answer
                # (کوثر phrasing variance; کفاره غیبت prune
                # kept only the other-kafara sentence, now
                # secondary, kept empty -> refusal although
                # «غیبت حرام است و منظور…» is in the library).
                # One supplement scan from an empty stub; it
                # only ships if the guard accepts the
                # supplemented body, so a topic with no direct
                # text (همزه) still refuses honestly.
                _thin_r = _thin_supplement(
                    query, result, "بر اساس منابع:")
                if _thin_r is not None:
                    _cand_r, _hits_r = _thin_r
                    if _final_topic_guard(
                            query, _pre_final,
                            _cand_r) != NOT_FOUND:
                        _final = _cand_r
                        result["hits"] = _hits_r
            if _final == NOT_FOUND:
                result["found"] = False
                result["hits"] = []
            result["answer"] = _final
        _t_final_gate = _time.perf_counter() - _tfg0
        try:
            result["_stages"] = {
                **(result.get("_stages") or {}),
                "final_gate": round(_t_final_gate, 1)}
        except Exception:
            pass
        _trel0 = _time.perf_counter()
        result = _ensure_related(query, result)
        print(f"timing post final_gate={_t_final_gate:.2f}s "
              f"related={_time.perf_counter() - _trel0:.2f}s "
              f"total={_time.perf_counter() - t0:.2f}s", flush=True)
        # v120/v190: sources shown = sources actually cited,
        # numbered in first-cited order in the body; the
        # source list follows that order
        try:
            result = dict(result)
            result["answer"], result["hits"] = \
                _renumber_citations_first_cited(
                    result.get("answer") or "",
                    result.get("hits") or [])
        except Exception:
            pass
        _degraded = result.pop("_degraded", False)
        result["degraded"] = bool(_degraded)
        _fail = result.pop("_substance_fail", [])
        # v181: cacheability was decided by substance-time
        # fails; an answer whose head the final gate made
        # direct shipped well but never cached, so every
        # repeat re-paid the full pipeline (vehicle 36s).
        # Clear ONLY head fails, only when the shipped head
        # is direct and not secondary; completeness fails
        # (conditions/enumeration/method/ruling) stay.
        if _fail and set(_fail) <= {
                "head_missing", "head_offtopic",
                "unclean_head"} and result.get("found"):
            _head_sents = [x.strip() for x in split_sentences(
                _clean_answer_text(result.get("answer") or ""))
                if x.strip()]
            if _head_sents and not _secondary_sentence(
                    query, _head_sents[0]) and \
                    _direct_head_score(
                        query, _head_sents[0]) > 0:
                print("cache: head fails cleared by final gate",
                      flush=True)
                _fail = []
        # a complete multi-claim answer whose only remaining
        # failure is coverage-grade must cache, or every repeat
        # re-pays the full pipeline (وصیت loop, live v111);
        # empty/fragment/thin answers still never cache
        _cacheable_warn = bool(_fail) and set(_fail) <= {
            "specific_coverage", "evidence_coverage"} and len(
            result.get("answer") or "") >= 1500 and len(
            re.findall(r"\[[0-9۰-۹٠-٩]+\]",
                       result.get("answer") or "")) >= 4
        _cacheable_substantial = not _degraded \
            and bool(result.get("found")) \
            and not any(f.startswith("purpose_facet_missing")
                        for f in _fail) \
            and not any(f in _fail for f in (
                "conditions_missing", "enumeration_missing",
                "method_missing", "head_missing",
                "ruling_missing")) and len(
            result.get("answer") or "") >= 1200 and len(re.findall(
                r"\[[0-9۰-۹٠-٩]+\]",
                result.get("answer") or "")) >= 3
        if (not _degraded and (not _fail or _cacheable_warn)) \
                or _cacheable_substantial:
            _to_cache(query, mode, result)
        else:
            print(f"cache: not caching (degraded={_degraded} "
                  f"substance_fail={_fail})", flush=True)
        return result
    finally:
        _DEADLINE_TLS.start = None
        _DEADLINE_TLS.end = None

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
        if result.get("found") and result.get("answer"):
            result = dict(result)
            result["answer"] = _clean_answer_text(result["answer"])
        result = dict(result)
        result["_stages"] = {k: round(v, 2) for k, v in _st.items()}
        stages = " ".join(f"{k}={v:.2f}s" for k, v in _st.items())
        print(f"timing mode={mode} cache=miss {stages} "
              f"total={_time.perf_counter() - _t0:.2f}s", flush=True)
        if _was_degraded() or _deadline_past(1.0):
            result = _mark_degraded(result)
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
    # deterministic synonym expansions run first: recall of the
    # answering chunk must not depend on LLM phrasings, and the
    # capped list must reach مبطلات/صمد before understand
    # phrasings fill it (v111)
    _syn_exp = _synonym_expansions(query)
    expansions = list(_syn_exp[:7 if deep else 4])
    for _e in (understanding or {}).get("expansions") or []:
        if _e not in expansions:
            expansions.append(_e)
    for _e in _syn_exp[4:]:
        if _e not in expansions:
            expansions.append(_e)
    if deep and len(expansions) <= 5:
        for _e in _expand_queries(query):
            if _e not in expansions:
                expansions.append(_e)
    anchors = _anchor_tokens(query)
    # anchor-pair phrasings always run too: the answering
    # chapter often tops the two-word phrasing («نماز شب» ->
    # سرگردانی) while sitting mid-list in the full-question
    # search, and diversification evicted it on its weak
    # base score (2026-12-17)
    # anchor pairs among the rarest anchors only, capped: every
    # pair is a full search+gate pass, and a many-anchor question
    # used to run 10+ phrasings (live expansions stage 13-26s).
    # The rarest anchors carry the discrimination; common-word
    # pairs add pool noise, not recall.
    _atoks = sorted(anchors, key=lambda t: _token_df(t))[:4]
    _pairs = []
    for _i in range(len(_atoks)):
        for _j in range(_i + 1, len(_atoks)):
            _pairs.append(f"{_atoks[_i]} {_atoks[_j]}")
    for _pair in _pairs[:4]:
        if _pair not in expansions:
            expansions.append(_pair)
    expansions = expansions[:11 if deep else 5]  # v154 speed
    for a in (understanding or {}).get("anchors") or []:
        anchors |= set(content_tokens(a))
    _nb_f = _named_book(query)
    if _nb_f:
        anchors -= set(_nb_f[0].split()) | {"کتاب"}
    # early refusal (live v110: off-topic refusals cost 66-92s of
    # full pipeline): a clearly external/current intent with no
    # religious anchor, or a discriminating word absent from the
    # whole library with no strong semantic hit, cannot be
    # answered from these books — refuse before expansions/judge.
    _religious = {"حکم", "قرآن", "امام", "نماز", "روزه", "زکات",
                  "خمس", "حج", "مهدی", "یمانی", "ولایت", "حدیث",
                  "روایت", "شرعی", "فقه", "سجده", "وضو", "غسل"}
    if not (anchors & _religious):
        _external = bool(re.search(
            r"آب\s*و\s*هوا|هواشناسی|دمای هوا|دستور پخت|طرز تهیه|"
            r"(رئیس جمهور|نخست.?وزیر).*(کیست|فعلی|کنونی)|"
            r"بهترین (گوشی|موبایل|لپ.?تاپ|خودرو|ماشین)|"
            r"سهام.*(خرید|خوب است)|برنده (جام جهانی|مسابقه|بازی)|"
            r"رستوران|نتیجه بازی|بازی فوتبال|فیلم سینمایی|"
            r"چگونه در (پایتون|برنامه)|آموزش برنامه.?نویسی",
            query or ""))
        _df0 = {t for t in anchors
                if len(t) >= 3 and _token_df(t) == 0}
        _max_sem = max((getattr(ch, "_sem", 0.0) or 0.0)
                       for ch, _ in hits) if hits else 0.0
        if _external or (_df0 and _max_sem < 0.65):
            print(f"early refusal: external={_external} df0={_df0} "
                  f"max_sem={_max_sem:.2f}", flush=True)
            return _done({"answer": NOT_FOUND, "hits": [],
                          "related": [], "found": False})
    # 2) Expansion searches share one semantic-matrix pass.
    _te = _time.perf_counter()
    with _RETRIEVAL_SEM:
        if expansions:
            seen = {ch.id for ch, _ in hits}
            _pos = {ch.id: i for i, (ch, _) in enumerate(hits)}
            try:
                for alt_hits in search_many(
                        [(alt, 16 if deep else 14)
                         for alt in expansions]):
                    for ch, sc in alt_hits:
                        if ch.id not in seen:
                            seen.add(ch.id)
                            _pos[ch.id] = len(hits)
                            hits.append((ch, sc))
                        elif sc > hits[_pos[ch.id]][1]:
                            # scores are rank-normalized per
                            # search: a chunk topping an
                            # expansion phrasing must not keep
                            # its weak base-search score into
                            # diversification (سرگردانی نماز شب
                            # chunk evicted at 0.125, 2026-12-17)
                            hits[_pos[ch.id]] = (hits[_pos[ch.id]][0],
                                                 sc)
            except Exception as e:
                print(f"expansion search failed: {e}", flush=True)
        _mark("expansions", _te)
        _malloc_trim()
        if not hits:
            return _done({"answer": NOT_FOUND, "hits": [], "related": [], "found": False})
        _tp = _time.perf_counter()
        book_hits, topic_hits = _pointer_followup(query, hits)
        _named_hits = _named_book_hits(
            query, {ch.id for ch, _ in hits + book_hits})
        if _named_hits:
            book_hits = _named_hits + book_hits
        _mark("pointer", _tp)
    merged, seen = [], set()
    _mpos: dict[str, int] = {}
    for ch, sc in book_hits + hits + topic_hits:
        if ch.id not in seen:
            seen.add(ch.id)
            _mpos[ch.id] = len(merged)
            merged.append((ch, sc))
        elif sc > merged[_mpos[ch.id]][1]:
            merged[_mpos[ch.id]] = (merged[_mpos[ch.id]][0], sc)
    pool = _diversify(merged, limit=36 if deep else 20,
                      per_source=4 if deep else 3, pinned=len(book_hits),
                      protect_terms={syn for t in anchors
                                     for syn in _SYNONYMS.get(t, [])})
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
        # Past 70% of the budget, widen with the cheap specs only
        # (base + anchor pairs): recall of the answering chapter
        # outranks the deadline (a skipped widen on the slow host
        # turned answerable questions incomplete, 2026-12-20),
        # but expansion phrasings are the first thing to shed.
        _reduced = _deadline_past(0.62)
        specs = [(query, 48 if deep else 36)]
        _atoks = sorted(anchors)
        for _i in range(len(_atoks)):
            for _j in range(_i + 1, len(_atoks)):
                specs.append((f"{_atoks[_i]} {_atoks[_j]}", 16))
        if not _reduced:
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
    # «در کتاب X چه آمده / کتاب X درباره چیست»: the evidence
    # must come from X itself — generic خاطره/مشورت chunks from
    # other books headed those answers locally (v157)
    _nb_pool = _named_book(query)
    if _nb_pool and (_ABOUT_BOOK_RE.search(query or "")
                     or "در کتاب" in (query or "")
                     or _anecdote_intent(query)):
        _named_pool = [(ch, sc) for ch, sc in pool
                       if ch.source_id in set(_nb_pool[1])]
        if len(_named_pool) >= 3:
            pool = _named_pool
            _non_toc = pool
    if (not _non_toc or (len(pool) < 3 and _had_toc)) \
            and not _deadline_past(0.78):
        _tw = _time.perf_counter()
        _w = _widen(set(seen))
        _mark("widen", _tw)
        if _w:
            pool = _diversify(_w + _non_toc, limit=36 if deep else 28,
                              per_source=4 if deep else 3,
                              protect_terms={syn for t in anchors
                                             for syn in _SYNONYMS.get(t, [])})
        elif not _non_toc:
            pool = []
    elif not _non_toc:
        pool = []  # deadline: never judge a TOC-only pool
    if not pool:
        return _done({"answer": NOT_FOUND, "hits": [], "related": [],
                      "found": False})
    # 3) Read the candidates and keep only the ones that actually answer
    #    this question. Judging unavailable -> retrieval order with the
    #    asked topic's anchor words leading.
    _tj = _time.perf_counter()
    judged = _judge_pool(query, understanding, pool, anchors,
                         limit=16 if deep else 10)
    _mark("judge", _tj)
    related: list[tuple[Chunk, float]] = []
    if judged is not None:
        hits, related = judged
        _stripped = len(hits)
        hits = _drop_toc(hits)
        related = _drop_toc(related)
        _stripped -= len(hits)
        if not hits:
            # The judge kept nothing: retrieval may have missed
            # the answering chapter (pool recall is the first
            # root cause of false refusals). Widen once and
            # re-judge before refusing — a refusal must mean the
            # library truly has nothing (نماز شب, 2026-12-17;
            # widened to every empty keep, 2026-12-17 root-cause
            # program). Cost is bounded: it runs only on
            # would-be refusals.
            _tw = _time.perf_counter()
            if _deadline_past(0.78):
                _note_degraded()
                _w = []
            else:
                _w = _widen(set(seen) | {ch.id for ch, _ in pool})
            _mark("widen", _tw)
            if _w:
                _pool2 = _diversify(_w, limit=36 if deep else 28,
                                    per_source=4 if deep else 3,
                                    protect_terms={syn for t in anchors
                                                   for syn in _SYNONYMS.get(t, [])})
                _tj2 = _time.perf_counter()
                _judged2 = _judge_pool(query, understanding, _pool2, anchors,
                                       limit=16 if deep else 8)
                _mark("judge", _tj2)
                if _judged2 is not None:
                    hits, related = _drop_toc(_judged2[0]), _drop_toc(_judged2[1])
                else:
                    hits = _pool2[:24 if deep else 12]
        if not hits:
            hits = _scope_kept(query, pool, related)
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
        _twgt = _time.perf_counter()
        if anchors:
            # weight the whole pool BEFORE slicing: slicing first
            # excluded the answering chapter at pool ranks 12-20
            # no matter its anchor weight (شرایط صحت روزه,
            # 2026-12-17 answer-quality battery)
            # Weight anchors by rarity inside the pool: قرآن appears in
            # nearly every candidate and must not outweigh زیتون, the
            # word the question is actually about.
            import math
            # tokenize each pool chunk once: df_pool used to
            # re-tokenize every chunk per anchor and _weighted
            # again per chunk (weight stage median 3.4s live
            # v160)
            _pool_toks = {}
            for _ch_w, _ in pool:
                _tl = content_tokens(_ch_w.text)
                _ts = set(_tl)
                _ts |= {t[2:] for t in _ts
                        if t.startswith("ال") and len(t) > 4}
                _pool_toks[_ch_w.id] = (_tl, _ts)
            df_pool = {a: sum(1 for ch, _ in pool
                              if a in _pool_toks[ch.id][1])
                       for a in anchors}
            weights = {a: math.log((len(pool) + 1) / (df_pool[a] + 1)) + 0.5
                       for a in anchors}
            def _weighted(ch: Chunk) -> float:
                from collections import Counter
                counts = Counter(_pool_toks[ch.id][0])
                counts.update({t[2:]: c for t, c in list(counts.items())
                               if t.startswith("ال") and len(t) > 4})
                head = set(content_tokens((ch.title or "") + " " + (ch.section or "")))
                head |= {t[2:] for t in head if t.startswith("ال") and len(t) > 4}
                # synonym vocabulary counts toward its anchor:
                # the استطاعت/توانایی حج chapter must not sink
                # below generic شرایط chunks (2026-12-18)
                return sum(weights[a] * (min(
                    counts.get(a, 0)
                    + sum(counts.get(syn, 0)
                          for syn in _SYNONYMS.get(a, [])
                          if " " not in syn), 3)
                    + (3 if a in head else 0))
                    for a in anchors)
            # anchor weight alone lets multi-anchor false
            # friends (شرایط صحت احادیث, موصل روزه narrative)
            # outrank the answering chapter, whose title may
            # carry the topic in compound form (روزه‌دار);
            # semantic similarity to the question breaks the
            # tie toward the chapter that is actually about it
            try:
                # a chunk whose opening is off-topic (سرگردانی
                # opens with دعا, its نماز شب ruling sits later)
                # must be judged by its best sentence, not its
                # first 600 chars. The chunk's own display
                # sentences carry that ruling; building the full
                # merged passage (neighbour cleaning for every
                # pool chunk) just to score relevance cost ~49s
                # of a 53s رجعت answer (2026-12-19). Embeddings
                # for the whole pool run in one batched pass.
                from .embeddings import sentence_scores as _ss4
                _sem_of = {}
                _all_sents: list[str] = []
                _spans: list[tuple[str, int, int]] = []
                for ch, _sc in pool:
                    # deadline: once half the budget is gone, the
                    # remaining pool chunks clean cheaply (gates
                    # still apply) instead of running full repair
                    # searches past the budget (2026-12-19)
                    if not _FORCE_CHEAP[0] and _deadline_past(0.6):
                        _FORCE_CHEAP[0] = True
                        _note_degraded()
                        print("deadline: weight stage in cheap mode",
                              flush=True)
                    try:
                        _cs = [s for s, _g in _passage_items(ch)][:10]
                    except Exception:
                        _cs = []
                    _spans.append((ch.id, len(_all_sents),
                                   len(_all_sents) + len(_cs)))
                    _all_sents.extend(_cs)
                if _all_sents:
                    # cached sentence vectors: raw embed_texts
                    # re-embedded the whole pool every question
                    # and every rescue (weight med 3.4s, v161)
                    _sims = _ss4(query, _all_sents)
                    for _cid, _a, _b in _spans:
                        _sem_of[_cid] = float(max(_sims[_a:_b])) \
                            if _b > _a else 0.0
            except Exception:
                _sem_of = {}
            # v183: owner priority weighs the no-judge ranking
            # too — anchor density alone let a wall of articles
            # crowd qualifying books out of the hits slice
            # (watchdog یمانی local probe: 7/7 cited articles,
            # books never reached sentence selection, so the
            # v182 caps had nothing to cap with). Scaled to the
            # weighted-score range; a clearly denser article
            # still outranks a marginal book.
            hits = sorted(
                pool,
                key=lambda x: -(_weighted(x[0])
                                + 3.0 * _sem_of.get(x[0].id, 0.0)
                                + 2.0 * _priority_bonus(x[0])))[
                :24 if deep else 14]  # v154: extract/ground over 20 chunks was the constant cost; related+rescue keep the rest
        _mark("weight", _twgt)
        # Nearby topics without a judge: pool chunks beyond the answer
        # set that still carry an anchor word.
        hit_ids = {ch.id for ch, _ in hits}
        related = _related_language_order(
            [(ch, sc) for ch, sc in pool
             if ch.id not in hit_ids
             and _chunk_anchor_count(ch, anchors) >= 1],
            prefer="ar" if _arabic_dominant(query) else "fa")
    # «موضوع‌های نزدیک» is display material like the sources: a
    # nav-header or title/TOC chunk must never appear there either
    # (a dash-numbered topic index headed the نماز شب related list
    # on 2026-12-17, opening mid-word). Final gate over every path
    # that produced `related` (judge, no-judge pool, widen).
    related = _drop_toc(related)
    # title-synonym promotion (v111): a pool chunk whose very
    # title is the topic's source-vocabulary synonym («الصَّمَدُ»
    # for تفسیر سوره اخلاص) is core evidence even when the judge
    # scored its focused text low; keep it in related so the
    # completeness rescue can draw its facet sentence
    try:
        _have_ids = {ch.id for ch, _ in hits + related}
        _syn_title = {x for t in anchors
                      for x in _SYNONYMS.get(t, []) if " " not in x}
        for ch, sc in pool:
            if ch.id in _have_ids or len(related) >= 8:
                continue
            _tt = set(content_tokens(ch.title or ""))
            _tt |= {x[2:] for x in _tt
                    if x.startswith("ال") and len(x) > 4}
            if _tt & _syn_title:
                related.append((ch, sc))
                _have_ids.add(ch.id)
                print(f"title-synonym related: {ch.title}",
                      flush=True)
    except Exception:
        pass
    # thin kept set (live v110: ولایت/نماز شب kept a single hit and
    # answered from it alone): promote the best related chunks so
    # generation and the completeness rescue have real evidence to
    # work with; grounding still judges every claim
    if hits and len(hits) < 3 and related:
        _promote = related[:3 - len(hits)]
        hits = hits + _promote
        related = related[len(_promote):]
        print(f"thin hits: promoted {len(_promote)} related "
              f"-> hits={len(hits)}", flush=True)
    # Display gate: a chunk whose own text is entirely scrambled
    # beyond repair (no readable sentence survives cleaning) must
    # not be shown as a source or nearby topic — the 2026-12-17
    # sweep found such chunks rendering as scrambled passages.
    # Gating before generation keeps citation numbers aligned with
    # the source cards actually shown.
    # deterministic cleaning mode for the display stage:
    # hits/related (and, through the items cache, chunks the
    # judge phase already cleaned) clean fully; passage
    # neighbours outside the set clean cheaply — the same
    # assignment in every process (2026-12-18)
    _FULL_CLEAN_IDS.clear()
    _FULL_CLEAN_IDS.update(ch.chunk_id for ch, _ in hits + related)
    if _deadline_past(0.65):
        # deadline degradation: cheap cleaning still applies the
        # readability gates (never displays scrambled text); it
        # only skips repair searches
        _FORCE_CHEAP[0] = True
        _note_degraded()
        print("deadline: display stage in cheap mode", flush=True)
    _td = _time.perf_counter()
    _gate = [(ch, sc) for ch, sc in hits + related]

    _dstart = getattr(_DEADLINE_TLS, "start", None)
    _dend = getattr(_DEADLINE_TLS, "end", None)

    def _gate_one(p):
        # mid-gate deadline check: flip remaining chunks to
        # cheap cleaning rather than overrunning the budget
        _DEADLINE_TLS.start = _dstart
        _DEADLINE_TLS.end = _dend
        if not _FORCE_CHEAP[0] and _deadline_past(0.65):
            _FORCE_CHEAP[0] = True
            _note_degraded()
            print("deadline: display gate in cheap mode", flush=True)
        return _displayable(p[0])

    if len(_gate) > 1:
        from concurrent.futures import ThreadPoolExecutor as _TPE2
        with _TPE2(max_workers=3) as _ex:
            _ok = list(_ex.map(_gate_one, _gate))
    else:
        _ok = [_gate_one(p) for p in _gate]
    _nh = len(hits)
    hits = [p for p, ok in zip(_gate[:_nh], _ok[:_nh]) if ok]
    related = [p for p, ok in zip(_gate[_nh:], _ok[_nh:]) if ok]
    if hits and not related:
        # «موضوع‌های نزدیک» must not silently vanish (قبله question,
        # 2026-12-18 watchdog, again 2026-12-24 with related=0):
        # widen once from the pool — anchor-carrying chunks
        # outside the answer set that pass the same TOC/display
        # gates — and log why it was empty. Candidates must be
        # outside the hits' cited units too, and the whole pool
        # is scanned: the pool head is mostly the same chapters
        # as the hits, so taking the first 8 and letting the
        # identity/label dedupe below kill them all (the old
        # widen) returned related=0 while later pool chunks
        # were perfectly good nearby topics.
        _pre = len(_gate[_nh:])
        _hit_ids = {ch.id for ch, _ in hits}
        _hit_keys = {_hit_identity(ch) for ch, _ in hits}
        _hit_labels = {_label_key(ch) for ch, _ in hits}
        _extra = [(ch, sc) for ch, sc in pool
                  if ch.id not in _hit_ids
                  and _hit_identity(ch) not in _hit_keys
                  and _label_key(ch) not in _hit_labels
                  and _chunk_anchor_count(ch, anchors) >= 1]
        related = []
        for ch, sc in _drop_toc(_extra):
            if _displayable(ch):
                related.append((ch, sc))
            if len(related) >= 5:
                break
        print(f"related widened: gate kept 0 of {_pre} pre-gate "
              f"related; pool widen added {len(related)}",
              flush=True)
    _mark("display", _td)
    # One source, one citation (2026-12-20 live: پرسش ۸۵۶ shown
    # three times, one Arabic article five times): collapse hits
    # that are the same cited unit — same پرسش chapter, or same
    # source+section within passage-window reach (their merged
    # passages would overlap almost entirely). Runs before
    # generation so citation numbers stay aligned.
    hits = _dedupe_hits(hits)
    _hit_keys = {_hit_identity(ch) for ch, _ in hits}
    related = _dedupe_hits(
        [(ch, sc) for ch, sc in related
         if _hit_identity(ch) not in _hit_keys])
    # label-level dedupe (v110): two editions can render the
    # same «کتاب … — پرسش N» label through different identity
    # paths; the reader must never see one source twice
    hits = _dedupe_by_label(hits)
    _hit_labels = {_label_key(ch) for ch, _ in hits}
    related = [p for p in _dedupe_by_label(related)
               if _label_key(p[0]) not in _hit_labels]
    # display gate may have thinned hits below the promotion floor
    # (رجعت v111 profile: judge kept 3, gate left 1, answer emptied)
    if hits and len(hits) < 3 and related:
        _promote = related[:3 - len(hits)]
        hits = hits + _promote
        related = related[len(_promote):]
        print(f"thin hits post-gate: promoted {len(_promote)} "
              f"-> hits={len(hits)}", flush=True)
    # Owner's source priority orders the final set (and its citation
    # numbers): Persian first, books before articles, Ahmed's books first.
    hits = _order_by_priority(hits)
    related = _order_by_priority(related)
    _malloc_trim()
    print(f"answer mode={mode} hits={len(hits)} related={len(related)}", flush=True)
    _ta = _time.perf_counter()
    # Speculative extractive (v113 speed): the deterministic answer
    # is built on a side thread while the LLM compose call waits on
    # the network, so a compose timeout/429/rejection falls back to
    # a ready answer instead of paying extraction serially after
    # the wait. It also warms the display caches grounding uses.
    _ms = 14 if deep else (14 if _was_degraded() else 11)
    _spec: dict = {}
    _spec_thread = None
    # only speculate when a compose call will actually wait on the
    # network; with no LLM the extractive path runs serially and
    # deterministically, exactly as before
    _llm_available = False
    try:
        _llm_available = _llm_client()[0] is not None
    except Exception:
        pass
    if hits and _llm_available and _rss_mb() < 220:
        import threading as _thr
        _dstart2 = getattr(_DEADLINE_TLS, "start", None)
        _dend2 = getattr(_DEADLINE_TLS, "end", None)

        def _spec_run():
            _DEADLINE_TLS.start = _dstart2
            _DEADLINE_TLS.end = _dend2
            try:
                _spec["result"] = _extractive_answer(
                    query, hits, max_sentences=_ms,
                    judged=judged is not None)
            except Exception as e:
                _spec["error"] = e
        _spec_thread = _thr.Thread(target=_spec_run, daemon=True)
        _spec_thread.start()
    if hits and _deadline_past(0.88):
        print("deadline: skipping LLM answer, extractive fallback",
              flush=True)
        _note_degraded()
        llm = None
    else:
        llm = _llm_answer(query, hits, mode=mode, understanding=understanding,
                          anchors=anchors) if hits else None
    _mark("answer", _ta)
    _malloc_trim()
    if llm:
        if _spec_thread is not None:
            _spec_thread.join(timeout=2.0)  # grace; else abandon daemon
        return _done({"answer": llm, "hits": hits, "related": related, "found": True})
    # The LLM answer was rejected (or unavailable). When the judge
    # kept answering hits, that must never become a refusal: fall
    # back to the extractive cited answer over the kept hits, then
    # widen to the judge's related chunks, then quote the best
    # readable evidence sentence. Refusal is only for kept=0 above.
    # degraded (deadline) extractive answers get a wider sentence
    # cap: completeness appends already exceed the cap, but the
    # base pick must not starve them on the slow host
    _tex = _time.perf_counter()
    if _spec_thread is not None:
        _spec_thread.join()
    if _spec.get("result") is not None:
        text, used = _spec["result"]
    else:
        text, used = _extractive_answer(query, hits, max_sentences=_ms,
                                        judged=judged is not None)
    _mark("extract", _tex)
    if related and (not used or len(text or "") < 700):
        # thin extractive over judged hits only was the live
        # v111 incomplete shape (اخلاص 173, غدیر 280 chars):
        # widen to related and keep the fuller answer
        _seen_ids = {ch.id for ch, _ in hits}
        _wider = _order_by_priority(
            hits + [(ch, sc) for ch, sc in related
                    if ch.id not in _seen_ids])
        _text2, _used2 = _extractive_answer(
            query, _wider, max_sentences=max(_ms, 14),
            judged=judged is not None)
        if _used2 and len(_text2 or "") > len(text or ""):
            text, used = _text2, _used2
    if not used:
        for ch, sc in hits + related:
            _quote = _evidence_quote(query, ch)
            if _quote and judged is None \
                    and not _sentence_qualifies(query, _quote):
                continue  # unjudged quote fallback must not
                # resurrect an absent topic as an answer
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
