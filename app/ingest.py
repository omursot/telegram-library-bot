import os
import re
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.request import Request, urlopen

def _title_from(path: str, fallback: str = "") -> str:
    return fallback or os.path.splitext(os.path.basename(path))[0].replace("_", " ").replace("-", " ").strip() or "بدون عنوان"

def garble_score(text: str) -> float:
    """Share of garbled content: private-use glyphs, stretched letter runs
    (لـللل), standalone diacritic tokens and single-letter token soup.
    TOC dot leaders (....) are not garble and are ignored."""
    if not text:
        return 1.0
    # Presentation-form Arabic (ﷲ-style glyphs from some PDF fonts) is
    # readable text once NFKC-folded — judge garble on the folded text,
    # not on the raw glyphs (شبهات وردود scored 0.7-1.2 raw, 0.04 folded).
    import unicodedata as _ud
    text = _ud.normalize("NFKC", text)
    bad = len(re.findall(r"[\ue000-\uf8ff\ufffd]", text))
    # mojibake: rare Arabic-block codepoints used as letters by broken font encodings
    # U+06CC (Persian ی) sits inside the last range but is an
    # ordinary letter: counting it as mojibake pushed short
    # clean sentences («بنابراین هر صاع، سه کیلوگرم می‌باشد»,
    # garble 0.133) over the usability gate (2026-12-18)
    # ordinary Arabic punctuation (، U+060C, ؛ U+061B, ؟
    # U+061F) is not mojibake either: «بنابراین هر صاع، سه
    # کیلوگرم می‌باشد» scored 0.133 on its comma alone
    bad += 3 * len(re.findall(r"[\u0600-\u060B\u060D-\u060F\u0610-\u061A\u061C-\u061E\u06D6-\u06DC\u06DF-\u06E8\u06EA-\u06EB\u06ED-\u06FC]", text))
    bad += sum(len(m.group(0)) for m in re.finditer(r"([^\W\d_])\1{3,}", text, flags=re.UNICODE))
    toks = text.split()
    if toks:
        bad += 3 * sum(1 for t in toks if re.fullmatch(r"[\u064B-\u0652\u0670]+", t))
        bad += sum(1 for t in toks if len(t) == 1 and t.isalpha())
    # visual-order extraction leaves common words char-reversed (تسا، هک، یاریبس)
    _REV = {"تسا", "هک", "یم", "هدش", "دنک", "دوب", "تسین", "یارب", "نآ", "نیا", "دش", "درک", "دنتسه",
            "يف", "نم", "ىلع", "ىلإ", "نأ", "وه", "يه", "نع", "دق", "يف"}
    _COMMON = {"است", "و", "که", "در", "به", "از", "را", "با", "این", "آن", "می", "شود",
               "الله", "فی", "من", "الی", "علی", "ما", "لا", "هو", "هي", "كان", "قال",
               "بود", "شد", "برای", "بر", "تا", "نیز", "هم", "اگر", "اما", "خواهد", "باشد",
               "دارد", "کنند", "گفت", "نیست", "هر", "خود", "پس", "پیش", "بین", "روی"}
    _REV |= {w[::-1] for w in _COMMON if len(w) >= 3}
    if toks:
        clean = [t.strip("،.:؛؟()«»") for t in toks]
        score_rev = 2 * sum(1 for t in clean if t in _REV) / max(len(text), 1)
        alpha_toks = [t.replace("\u0640", "") for t in clean if t.isalpha()]
        if alpha_toks:
            rev_ratio = sum(1 for t in alpha_toks if t in _REV) / len(alpha_toks)
            if rev_ratio > 0.05:
                score_rev += (rev_ratio - 0.05) * 1.2
            # Char-reversed extraction: reversed forms of common words
            # outnumber the common words themselves (clean prose is
            # the opposite by a wide margin).
            rev_set = {w[::-1] for w in _COMMON if w[::-1] not in _COMMON}
            rev_n = sum(1 for t in alpha_toks if t in rev_set)
            com_n = sum(1 for t in alpha_toks if t in _COMMON)
            if rev_n >= 3 and rev_n > com_n:
                score_rev += 0.15
        # Word-order reversal (visual-order extraction): sentences end
        # with prepositions/conjunctions or start with finite verbs —
        # unnatural in both Persian and Arabic prose.
        _PREP_END_G = {"و", "که", "در", "به", "از", "با", "را", "برای", "تا", "یا", "هم", "نیز", "بر",
                       "بلکه", "چون", "زیرا", "لذا", "اما", "اگر", "ولی", "پس",
                       "في", "من", "إلى", "على", "ما", "لا", "لم", "لن", "أن", "إن", "إلي", "علي",
                       "لأن", "لكن", "بل", "ثم", "فقد", "إذن", "حتى", "عند"}
        _VERB_START = {"است", "بود", "شد", "می‌شود", "شود", "کند", "دارد", "باشد", "نیست", "خواهد"}
        def _ct(t: str) -> str:
            return t.strip("،.:؛؟()«»").replace("\u0640", "")
        sents = [s.split() for s in re.split(r"[.!؟?؛\n]+", text) if len(s.split()) >= 6]
        if len(sents) >= 3:
            bad_sents = sum(
                1 for st in sents
                if _ct(st[-1]) in _PREP_END_G
                or _ct(st[0]) in _VERB_START
                or _ct(st[0]).startswith(("می‌", "نمی‌")))
            frac = bad_sents / len(sents)
            if frac > 0.2:
                score_rev += (frac - 0.2) * 0.8
    else:
        score_rev = 0.0
    score = bad / max(len(text), 1) + score_rev
    # mojibake (broken font encoding): Arabic-script text with almost no
    # recognizable common words is not readable text, whatever its chars are
    ar = len(re.findall(r"[\u0600-\u06FF]", text))
    if toks and ar / max(len(text), 1) > 0.4:
        common = {"است", "و", "که", "در", "به", "از", "را", "با", "این", "آن", "می", "شود",
                  "الله", "فی", "من", "الی", "علی", "ما", "لا", "هو", "هي", "كان", "قال",
                  "بود", "شد", "برای", "بر", "تا", "نیز", "هم", "اگر", "اما", "خواهد"}
        hits = sum(1 for t in toks if t.strip("،.:؛()«»") in common)
        if hits / len(toks) < 0.01:
            score += 0.05
    return score

def _visual_ratio(text: str) -> float:
    """Share of sentences that look visual-order reversed (preposition-
    final or verb-initial) — garble_score alone misses word-order
    damage (تفسیر scored 0.036 while its lines were reversed)."""
    sents = [s.strip() for s in re.split(r"[.؟!؛\n]", text) if len(s.split()) >= 6]
    if not sents:
        return 0.0
    verb_start = {"است", "بود", "شد", "می‌شود", "شود", "کند", "دارد", "باشد", "نیست", "خواهد"}
    bad = 0
    for s in sents:
        toks = [t.strip("،.:؛؟()«»") for t in s.split()]
        if toks and (toks[-1] in _PREP_END or toks[0] in verb_start):
            bad += 1
    return bad / len(sents)

def _pages_garble(pages: list) -> float:
    sample = " ".join(t for _, _, t in pages[:8])[:20000]
    return garble_score(sample) + 0.5 * _visual_ratio(sample)

_PREP_END = {"و", "که", "در", "به", "از", "با", "را", "برای", "تا", "یا", "هم", "نیز", "بر",
             "فی", "من", "الی", "علی", "ما", "لا", "لم", "لن", "ان", "أن", "إن", "به‌سوی"}

def _line_score(line: str) -> float:
    toks = line.split()
    score = garble_score(line)
    if toks and toks[-1].strip("،.:؛") in _PREP_END:
        score += 0.05  # a line ending in a preposition/conjunction is likely reversed
    if toks and toks[0].strip("،.:؛") in {"است", "بود", "شد", "می‌شود"}:
        score += 0.03  # verb-first is unnatural for Persian prose lines
    return score

def _fix_visual_rtl(text: str) -> str:
    """Some RTL PDFs extract in visual order. Only touch lines with a strong
    reversal signal (preposition-final, punctuation-initial, verb-initial)
    and only when a reversed candidate is clearly cleaner."""
    out = []
    for line in text.splitlines():
        ar = len(re.findall(r"[\u0600-\u06FF]", line))
        toks = line.split()
        if ar > 10 and ar / max(len(line), 1) > 0.5 and len(toks) >= 4:
            trigger = (
                toks[-1].strip("،.:؛") in _PREP_END
                or line.lstrip()[:1] in ")]}\u060c،:؛"
                or toks[0].strip("،.:؛") in {"است", "بود", "شد", "می‌شود", "فرمود", "گفت"}
            )
            if trigger:
                cands = [" ".join(reversed(toks)), line[::-1]]
                best = min(cands, key=_line_score)
                if _line_score(best) < _line_score(line) - 0.015:
                    out.append(best)
                    continue
        out.append(line)
    return "\n".join(out)

def extract_pdf_scored(path: str) -> tuple[list[tuple[int | None, str, str]], float]:
    """Extract with several engines/modes and keep the cleanest text.
    RTL PDFs vary wildly: visual-order reversal is repaired per line."""
    candidates: list[list] = []
    try:
        import pymupdf
        doc = pymupdf.open(path)
        for kwargs in ({}, {"sort": True}):
            pages = [(i, "", _fix_visual_rtl(page.get_text(**kwargs) or "")) for i, page in enumerate(doc, start=1)]
            candidates.append([p for p in pages if p[2].strip()])
    except Exception:
        pass
    try:
        from pypdf import PdfReader
        reader = PdfReader(path)
        pages = [(i, "", _fix_visual_rtl(page.extract_text() or "")) for i, page in enumerate(reader.pages, start=1)]
        candidates.append([p for p in pages if p[2].strip()])
    except Exception:
        pass
    candidates = [c for c in candidates if c]
    if not candidates:
        raise ValueError("از این PDF متنی استخراج نشد؛ احتمالاً اسکن تصویری است و به OCR نیاز دارد.")
    best = min(candidates, key=_pages_garble)
    return best, _pages_garble(best)

def extract_pdf(path: str) -> list[tuple[int | None, str, str]]:
    return extract_pdf_scored(path)[0]

def extract_docx(path: str) -> list[tuple[int | None, str, str]]:
    try:
        import docx  # python-docx
        d = docx.Document(path)
        section, blocks = "", []
        for p in d.paragraphs:
            t = p.text.strip()
            if not t:
                continue
            if p.style and p.style.name.lower().startswith("heading"):
                section = t
            blocks.append((None, section, t))
        # merge consecutive blocks of same section
        merged: list[tuple[int | None, str, str]] = []
        for _, sec, t in blocks:
            if merged and merged[-1][1] == sec:
                merged[-1] = (None, sec, merged[-1][2] + "\n" + t)
            else:
                merged.append((None, sec, t))
        return merged
    except ImportError:
        # stdlib fallback: read document.xml from the zip
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml")
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        root = ET.fromstring(xml)
        texts = ["".join(n.text or "" for n in p.findall(".//w:t", ns)) for p in root.findall(".//w:p", ns)]
        return [(None, "", "\n".join(t for t in texts if t.strip()))]

def extract_text_file(path: str) -> list[tuple[int | None, str, str]]:
    raw = open(path, encoding="utf-8", errors="ignore").read()
    # Markdown headings / فصل / بخش become section labels
    pages, section, buf = [], "", []
    def flush():
        if buf:
            pages.append((None, section, "\n".join(buf))); buf.clear()
    for line in raw.splitlines():
        m = re.match(r"^\s{0,3}#{1,6}\s+(.+)", line) or re.match(r"^\s*((فصل|بخش|باب)\s+.+)", line)
        if m:
            flush(); section = m.group(1).strip()
        else:
            buf.append(line)
    flush()
    return pages or [(None, "", raw)]

class _TextHTML(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts = []; self.skip = False; self.title = ""
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip = True
    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.skip = False
    def handle_data(self, data):
        if not self.skip and data.strip():
            self.parts.append(data.strip())

_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

def _to_int(s: str) -> int | None:
    s = s.translate(_FA_DIGITS)
    return int(s) if s.isdigit() else None

def _norm_heading(s: str) -> str:
    from .normalize import normalize
    s = re.sub(r"^[-–—\s\d۰-۹٠-٩\.\)\(]+", "", s.strip())
    return normalize(s)

class _SectionHTML(HTMLParser):
    """Split a page into (heading, text) sections using h1-h4 boundaries."""
    def __init__(self):
        super().__init__()
        self.sections: list[tuple[str, list[str]]] = [("", [])]
        self.links: list[str] = []
        self.skip = False
        self._heading: list[str] | None = None
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip = True
        if tag in ("h1", "h2", "h3", "h4"):
            self._heading = []
        if tag == "a":
            for k, v in attrs:
                if k == "href" and v:
                    self.links.append(v)
    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.skip = False
        if tag in ("h1", "h2", "h3", "h4") and self._heading is not None:
            head = " ".join(self._heading).strip()
            self._heading = None
            if head:
                self.sections.append((head, []))
    def handle_data(self, data):
        if self.skip:
            return
        t = data.strip()
        if not t:
            return
        if self._heading is not None:
            self._heading.append(t)
        else:
            self.sections[-1][1].append(t)

def extract_html_sections(html: str) -> tuple[str, list[tuple[int | None, str, str]], list[str], dict]:
    """Returns (title, [(printed_page|None, section, text)], links, meta).

    Printed page numbers come from the book's own table of contents when the
    page lists chapter titles with page numbers (ahmedalhasan.org BookContent
    style). The page stored for a section is the printed page where that
    chapter starts, exactly as the TOC states it.
    """
    import html as _html
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    title = _html.unescape(re.sub(r"\s+", " ", m.group(1)).strip()) if m else ""
    page_title = title
    p = _SectionHTML(); p.feed(html)
    raw_sections = [(h, "\n".join(parts)) for h, parts in p.sections if "\n".join(parts).strip() or h]
    full_text = "\n".join(t for _, t in raw_sections)
    # metadata table (almahdyoon book posts / BookContent front matter)
    meta: dict = {}
    for key, pats in {
        "title": [r"نام کتاب\s*[:：]\s*([^\n|]+)", r"اسم الكتاب\s*[:：]\s*([^\n|]+)"],
        "author": [r"نویسنده\s*[:：]\s*([^\n|]+)", r"المؤلف\s*[:：]\s*([^\n|]+)"],
        "code": [r"کد کتاب\s*[:：]?\s*([\d۰-۹٠-٩/\-]+)", r"رمز الكتاب\s*[:：]?\s*([\d/\-]+)"],
    }.items():
        for pat in pats:
            mm = re.search(pat, full_text)
            if mm:
                meta[key] = mm.group(1).strip(" ."); break
    meta["page_title"] = page_title
    if meta.get("title"):
        title = meta["title"]
    if title.strip() in ("متن کتاب", "نص الكتاب", "متن کتاب - احمد الحسن (ع)", "نص الكتاب - احمد الحسن (ع)", ""):
        # BookContent pages without a نام کتاب label: the title is the short
        # lines before the author line in the front matter
        skip = ("انتشارات", "عدد", "چاپ", "هـ", "وبسايت", "وب سایت", "http", "بسم", "جهت اطلاعات", "لطفاً", "لطفا", "متن کتاب", "نص الكتاب")
        cand = []
        for line in full_text.splitlines()[:25]:
            line = line.strip()
            if not line:
                continue
            if re.match(r"(نویسنده|المؤلف|تأليف|تالیف)\s*[:：]", line):
                break
            if any(s in line for s in skip) or len(line.split()) > 7 or len(line) > 80:
                continue
            cand.append(line.strip("()"))
            if len(cand) >= 4:
                break
        if cand:
            title = re.sub(r"\s+", " ", " ".join(cand)).strip()
            meta["title"] = title
    # TOC: lines like "پیشگفتار 13" / "سرگردانی بنی‌اسرائیل 17" in the front matter
    toc: dict[str, int] = {}
    for line in re.split(r"[\n,،]", full_text[:6000]):
        mm = re.match(r"\s*(.+?)\s+([\d۰-۹٠-٩]{1,4})\s*$", line.strip())
        if mm:
            page = _to_int(mm.group(2))
            key = _norm_heading(mm.group(1))
            if page and key and len(key) > 2:
                toc.setdefault(key, page)
    sections: list[tuple[int | None, str, str]] = []
    for head, text in raw_sections:
        if len(text.strip()) < 40 and head:
            continue
        page = toc.get(_norm_heading(head)) if head else None
        sections.append((page, head.strip(" -–—"), text.strip()))
    if not sections:
        sections = [(None, "", full_text)]
    return title, sections, p.links, meta

def extract_url(url: str) -> tuple[str, list[tuple[int | None, str, str]]]:
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (TelegramRAGBot)"})
    html = urlopen(req, timeout=30).read().decode("utf-8", errors="ignore")
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    title = re.sub(r"\s+", " ", m.group(1)).strip() if m else url
    p = _TextHTML(); p.feed(html)
    text = "\n".join(p.parts)
    if len(text) < 200:
        raise ValueError("متن کافی از این لینک استخراج نشد.")
    return title, [(None, "", text)]

def ingest_file(path: str, title: str = "", author: str = ""):
    from .store import add_source
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        pages, st = extract_pdf(path), "pdf"
    elif ext == ".docx":
        pages, st = extract_docx(path), "docx"
    elif ext in (".txt", ".md", ".markdown"):
        pages, st = extract_text_file(path), ext[1:]
    else:
        raise ValueError(f"فرمت پشتیبانی نمی‌شود: {ext} (pdf, docx, txt, md)")
    return add_source(_title_from(path, title), author, st, os.path.abspath(path), pages)

def ingest_url(url: str, author: str = ""):
    from .store import add_source
    title, pages = extract_url(url)
    return add_source(title, author, "url", url, pages)
