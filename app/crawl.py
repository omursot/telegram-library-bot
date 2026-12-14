"""Respectful site crawler that builds the library from the user's source sites.

Usage:
  python -m app.crawl --sitemap https://almahdyoon.co/sitemap.xml --dry-run
  python -m app.crawl --seed https://almahdyoon.co/category/mahdavi-library/ --max-depth 3
  python -m app.crawl --sitemap https://ahmedalhasan.com/sitemap.xml --include "/d/(book|post|question)/"

Rules built in:
  - allowlist = the user's five domains; robots.txt respected; 1 request/second
  - PDFs discovered on book pages are fetched next (priority), with the book
    page's title/author/code carried over; the summary page itself is not
    ingested when a PDF exists (the PDF is the full text, with exact pages)
  - HTML books (e.g. ahmedalhasan.org BookContent) are split by chapter
    headings; printed chapter-start pages come from the book's own TOC
  - the same book (normalized title + language) is ingested once across all
    five sites; Persian translations and Arabic originals are separate
  - resume state in data/crawl_state.json; original URLs kept for citations
"""
import argparse
import hashlib
import json
import os
import re
import time
from collections import deque
from urllib.parse import urljoin, urlparse, unquote
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser

UA = "RezaLibraryBot/1.0 (personal Q&A library crawler)"
ALLOW_DOMAINS = {"almahdyoon.co", "almahdyoon.com", "varesin.org",
                 "ahmedalhasan.org", "ahmedalhasan.com"}
STATE_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "crawl_state.json")
INCOMING = os.path.join(os.path.dirname(__file__), "..", "data", "sources", "incoming")
SKIP_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".css", ".js",
            ".zip", ".rar", ".mp3", ".mp4", ".woff", ".woff2", ".ico")
SKIP_PATH = ("/login", "/register", "/cart", "/checkout", "/wp-admin", "/feed",
             "?replytocom", "/amp/", "/ir/", "vb.almahdyoon", "/tag/", "/author/")
MAX_PDF_BYTES = 150 * 1024 * 1024

def _fetch(url: str, timeout: int = 60) -> tuple[bytes, str]:
    from urllib.parse import quote
    import subprocess
    safe_url = quote(url, safe=":/?&=#%+@")  # encode raw Persian/Arabic in paths, keep existing %XX
    last = None
    for attempt in range(4):
        try:
            # curl copes with the chunked responses these sites cut short for urllib
            p = subprocess.run(
                ["curl", "-sL", "--compressed", "--max-time", str(timeout),
                 "-A", UA, "-w", "\n%{content_type}", safe_url],
                capture_output=True, timeout=timeout + 30)
            if p.returncode != 0:
                raise RuntimeError(f"curl exit {p.returncode}: {p.stderr.decode(errors='ignore')[:200]}")
            body, _, ctype = p.stdout.rpartition(b"\n")
            return body, ctype.decode(errors="ignore").split(";")[0].strip() or "text/html"
        except Exception as e:
            last = e
            if attempt < 3:
                time.sleep(3 * (attempt + 1))
    raise last

def _robots_ok(url: str, cache: dict) -> bool:
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in cache:
        rp = RobotFileParser()
        try:
            # fetch with our own UA: rp.read() uses Python-urllib, which some
            # WAFs block with 403 (and a 403 makes the parser assume disallow-all)
            data, _ = _fetch(base + "/robots.txt", timeout=15)
            rp.parse(data.decode("utf-8", errors="ignore").splitlines())
        except Exception as e:
            # robots.txt unreachable (incl. WAF 403 on that path): no rules were
            # published to us; the sites' sitemaps invite indexing, so proceed
            # at the same polite rate and log it.
            print(f"WARN robots.txt for {base} not retrieved ({e}); proceeding without rules", flush=True)
            rp = None
        cache[base] = rp
    rp = cache[base]
    return True if rp is None else rp.can_fetch(UA, url)

def norm_url(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}{p.path}".rstrip("/") or url

def wanted(url: str) -> bool:
    p = urlparse(url)
    host = p.netloc.lower().removeprefix("www.")
    if host not in ALLOW_DOMAINS:
        return False
    low = url.lower()
    if low.endswith(SKIP_EXT) or any(s in low for s in SKIP_PATH):
        return False
    if re.search(r"/(about|privacy|search|contact|terms|gallery)(/|$|\?)", low):
        return False  # site chrome pages, not library content
    return True

def sitemap_urls(sitemap_url: str) -> list[str]:
    try:
        data, _ = _fetch(sitemap_url)
    except Exception as e:
        print(f"WARN sitemap {sitemap_url} not retrieved ({e})", flush=True)
        return []
    text = data.decode("utf-8", errors="ignore")
    out = []
    for u in re.findall(r"<loc>(.*?)</loc>", text):
        u = u.strip()
        if u.endswith(".xml"):
            try:
                out.extend(sitemap_urls(u))
            except Exception:
                pass
        else:
            out.append(u)
    return out

def detect_lang(text: str, url: str = "", title: str = "") -> str:
    blob = f"{title} {url}".lower()
    if "دوزبانه" in title or "arabic-farsi" in blob or "ar_fr" in blob or "ثنائي" in title:
        return "ar-fa"
    # content first: some sites serve Persian text under /ar/ paths and vice versa
    fa_chars = len(re.findall(r"[پچگژ]", text))
    ar_script = len(re.findall(r"[\u0600-\u06FF]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if ar_script > latin and ar_script > 50:
        return "fa" if fa_chars >= 5 else "ar"
    low = url.lower()
    if "/fa/" in low or "almahdyoon.co" in low or "varesin.org" in low:
        return "fa"
    if "/ar/" in low or "almahdyoon.com" in low:
        return "ar"
    if "/en/" in low:
        return "en"
    if ar_script > latin:
        return "fa" if fa_chars >= 3 else "ar"
    return "en" if latin else "unknown"

def title_key(title: str, lang: str) -> str:
    from .normalize import normalize
    t = normalize(title)
    t = re.sub(r"^(کتاب|معرفی کتاب|معرفی|دانلود کتاب|دانلود فایل pdf|pdf)\s+", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return f"{t}|{lang}"

def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        s = json.load(open(STATE_PATH, encoding="utf-8"))
        s.setdefault("titles", {})
        return s
    return {"done": {}, "failed": {}, "titles": {}}

def save_state(state: dict):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    json.dump(state, open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

LISTING_PATTERNS = ("/category/", "/Category/", "/Library/Index", "/Library/Author/",
                    "/Library/Category", "/page/", "/d/book", "/d/post", "/d/question",
                    "/d/sermon", "/d/statement", "/d/ledger", "/d/reason", "/d/doubt",
                    "/d/meeting", "/d/class", "/d/ansar", "supporters-mahdi-books",
                    "mahdavi-library", "mahdi-library")

def _is_listing_page(url: str) -> bool:
    low = url.lower()
    path = urlparse(url).path.strip("/")
    if path in ("", "fa", "ar", "en") or path.lower() in ("fa/home", "ar/home", "en/home", "home"):
        return True  # homepages: follow links only
    if "/bookcontent/" in low:
        return False  # individual book full-text pages are content
    if re.search(r"/d/(book|post|question|sermon|statement|ledger|reason|doubt|meeting|class)/[^/]+", low):
        return False  # individual item pages are content, their roots are listings
    return any(p.lower() in low for p in LISTING_PATTERNS)

_TITLE_SKIP = ("انتشارات", "هیئت", "ناشر", "چاپ", "ویرایش", "تاریخ", "کد کتاب", "تلفن",
               "نشانی", "www", "http", "احمدالحسن", "احمد الحسن", "مترجم", "گردآورنده",
               "نوبت", "مشخصات", "فهرست", "بسم الله", "بسم‌الله")

def _pdf_title(pages: list, filename: str) -> str:
    if pages:
        # book titles repeat as running headers; author/publisher lines do not
        from collections import Counter
        cand = Counter()
        first_seen = {}
        for _, _, text in pages[:6]:
            for line in text.splitlines():
                line = line.strip(" :：")
                if 4 <= len(line) <= 90 and 1 <= len(line.split()) <= 10 \
                        and not any(s in line for s in _TITLE_SKIP):
                    cand[line] += 1
                    first_seen.setdefault(line, len(first_seen))
        if cand:
            return max(cand, key=lambda l: (cand[l], -first_seen[l]))
    return os.path.splitext(filename)[0].replace("_", " ").replace("-", " ")

_TITLE_SUFFIXES = (
    " - المهدیون | وب سایت رسمی فارسی انصار امام مهدی (ع) و یمانی موعود امام احمد الحسن (ع)",
    " - المهدیون", " | وب سایت رسمی فارسی انصار امام مهدی (ع) و یمانی موعود امام احمد الحسن (ع)",
    " | جوانان احمد الحسن", " - احمد الحسن (ع)", " | احمد الحسن (ع)",
    " - الموقع الرسمي للدعوة المهدوية المباركة", " | مؤسسه رسانه‌ای وارثین ملکوت",
)

def clean_display_title(title: str) -> str:
    """Book-page <title>s carry wrappers («معرفی کتاب «X» + دانلود... - سایت»).
    The library should cite the book's own title."""
    t = (title or "").strip()
    for suf in _TITLE_SUFFIXES:
        if t.endswith(suf):
            t = t[: -len(suf)].strip()
    m = re.search(r"«([^»]{3,120})»", t)
    if m and ("معرفی" in t or "دانلود" in t or t.startswith("کتاب")):
        inner = m.group(1).strip()
        rest = t[m.end():].strip(" -–+")
        # keep a volume/part qualifier that follows the quoted title
        vol = re.match(r"(\(?(جلد|جزء|الجزء)\s*[^) ]+\)?|\([^)]{1,30}\))", rest)
        return inner + (f" {vol.group(1)}" if vol else "")
    t = re.sub(r"^(معرفی کتاب|معرفی|دانلود کتاب)\s+", "", t)
    t = re.sub(r"\s*\+\s*دانلود.*$", "", t)
    return t.strip(" -–") or title

def _lang_sample(pages: list) -> str:
    return " ".join(t for _, _, t in pages[:5])[:4000]

def _is_book_listing(url: str, pdf_links: list[str]) -> bool:
    if not pdf_links:
        return False
    low = url.lower()
    return any(k in low for k in ("mahdavi-library", "mahdi-library", "/d/book/", "books=",
                                  "%da%a9%d8%aa%d8%a7%d8%a8", "کتاب", "supporters-mahdi-books"))

def ingest_one(url: str, meta_hint: dict | None = None) -> dict:
    from .ingest import extract_html_sections, extract_pdf
    from .store import add_source
    meta_hint = meta_hint or {}
    data, ctype = _fetch(url)
    digest = hashlib.sha256(data).hexdigest()[:16]
    low = url.lower()
    if low.endswith(".pdf") or ctype == "application/pdf":
        if len(data) > MAX_PDF_BYTES:
            return {"ok": False, "error": f"PDF بزرگ‌تر از حد مجاز ({len(data)//1048576}MB)", "hash": digest}
        domain = urlparse(url).netloc.removeprefix("www.")
        folder = os.path.join(INCOMING, domain); os.makedirs(folder, exist_ok=True)
        name = unquote(os.path.basename(urlparse(url).path)) or f"{digest}.pdf"
        if not name.lower().endswith(".pdf"):
            name += ".pdf"
        path = os.path.join(folder, name)
        open(path, "wb").write(data)
        from .ingest import extract_pdf_scored
        pages, garble = extract_pdf_scored(path)
        title = clean_display_title(meta_hint.get("title") or "") or _pdf_title(pages, name)
        author = meta_hint.get("author", "")
        lang = meta_hint.get("lang") or detect_lang(_lang_sample(pages), url, title)
        sid, n = add_source(title, author, "pdf", url, pages)
        return {"ok": True, "kind": "pdf", "chunks": n, "source_id": sid, "hash": digest,
                "lang": lang, "title": title, "code": meta_hint.get("code", ""),
                "garble": round(garble, 4)}
    html = data.decode("utf-8", errors="ignore")
    title, sections, raw_links, meta = extract_html_sections(html)
    links = [norm_url(urljoin(url, unquote(h))) for h in raw_links]
    pdf_links = [l for l in links if wanted(l) and l.lower().endswith(".pdf")]
    lang = detect_lang(" ".join(t for _, _, t in sections[:4])[:4000], url,
                       f"{title} {meta.get('page_title', '')}")
    if _is_listing_page(url):
        # generic listings (categories, tables): do not carry the page title to
        # PDFs; each PDF gets its own title from its first page / filename
        return {"ok": False, "listing": True, "error": "صفحه فهرست؛ فقط لینک‌هایش دنبال می‌شود",
                "hash": digest, "links": links, "pdf_links": pdf_links,
                "meta": {"title": "", "author": "", "code": "", "lang": lang},
                "lang": lang, "title": title}
    if _is_book_listing(url, pdf_links):
        return {"ok": False, "listing": True, "error": "صفحه معرفی کتاب؛ PDF آن وارد می‌شود",
                "hash": digest, "links": links, "pdf_links": pdf_links,
                "meta": {"title": meta.get("title") or title, "author": meta.get("author", ""),
                         "code": meta.get("code", ""), "lang": lang},
                "lang": lang, "title": title}
    text_len = sum(len(t) for _, _, t in sections)
    if text_len < 2500 and len(links) > 30:
        return {"ok": False, "listing": True, "error": "صفحه پیوندمحور (فهرست)؛ فقط لینک‌هایش دنبال می‌شود",
                "hash": digest, "links": links, "pdf_links": pdf_links,
                "meta": {"title": "", "author": "", "code": "", "lang": lang},
                "lang": lang, "title": title}
    if text_len < 300:
        return {"ok": False, "error": "متن کافی ندارد (احتمالاً صفحه فهرست است)", "hash": digest,
                "links": links, "pdf_links": pdf_links, "lang": lang, "title": title}
    title = clean_display_title(title)
    sid, n = add_source(title or url, meta.get("author", ""), "url", url, sections)
    return {"ok": True, "kind": "html", "chunks": n, "source_id": sid, "hash": digest,
            "lang": lang, "title": title, "code": meta.get("code", ""), "links": links, "pdf_links": pdf_links}

def crawl(urls: list[str], limit: int = 0, delay: float = 1.0, langs: set[str] | None = None,
          max_depth: int = 4, include: str = "", dry_run: bool = False) -> dict:
    state = load_state()
    robots_cache: dict = {}
    inc = re.compile(include) if include else None
    queue: deque[tuple[str, int]] = deque()
    queued: set[str] = set()
    def push(u: str, depth: int, front: bool = False, allow_done: bool = False):
        if u in queued or (u in state["done"] and not allow_done):
            return
        if inc and not inc.search(u) and not u.lower().endswith(".pdf"):
            return
        queued.add(u)
        (queue.appendleft if front else queue.append)((u, depth))
    # restore the frontier saved by a previous run so a restart does not
    # orphan branches that were discovered but not yet visited
    for u, d in state.get("queue", []):
        push(u, d, allow_done=True)
    for u in urls:
        if wanted(u):
            push(norm_url(u), 0, allow_done=True)
    pending_meta: dict[str, dict] = {}
    seen_hashes = {v.get("hash") for v in state["done"].values()}
    stats = {"ok": 0, "listing": 0, "skip_done": 0, "skip_dup_title": 0,
             "skip_robots": 0, "failed": 0, "by_lang": {}, "by_kind": {}}
    while queue:
        if limit and stats["ok"] >= limit:
            break
        url, depth = queue.popleft()
        if url in state["done"]:
            stats["skip_done"] += 1
            # harvest links from already-visited pages once, so restarts can
            # rebuild the frontier; PDFs and robots-skips have nothing to give
            harvested = state.setdefault("harvested", {})
            if url not in harvested and not url.lower().endswith(".pdf") \
                    and not state["done"][url].get("skipped") and depth < max_depth:
                harvested[url] = True
                try:
                    if _robots_ok(url, robots_cache):
                        data, ctype = _fetch(url)
                        if ctype != "application/pdf":
                            from .ingest import extract_html_sections
                            _t, _s, raw_links, _m = extract_html_sections(data.decode("utf-8", errors="ignore"))
                            for link in [norm_url(urljoin(url, unquote(h))) for h in raw_links]:
                                if wanted(link):
                                    push(link, depth + 1, front=link.lower().endswith(".pdf"))
                except Exception:
                    pass
                state["queue"] = list(queue)
                save_state(state)
            continue
        if dry_run:
            print(f"DRY d{depth} {url}"); continue
        if not _robots_ok(url, robots_cache):
            stats["skip_robots"] += 1
            state["done"][url] = {"skipped": "robots"}; save_state(state); continue
        try:
            res = ingest_one(url, pending_meta.get(url))
        except Exception as e:
            state["failed"][url] = str(e)[:200]; stats["failed"] += 1
            print(f"FAIL {url}: {e}", flush=True); save_state(state); time.sleep(delay); continue
        if res.get("hash") in seen_hashes and res.get("ok"):
            state["done"][url] = {"hash": res["hash"], "dup": True}; stats["skip_done"] += 1
            save_state(state); time.sleep(delay); continue
        seen_hashes.add(res.get("hash"))
        # title+language dedupe across the five sites. A clean PDF (exact pages)
        # beats HTML; a garbled PDF loses to clean HTML full text.
        if res.get("ok") and res.get("title"):
            from .store import delete_source
            tk = title_key(res["title"], res.get("lang", ""))
            prev = state["titles"].get(tk)
            if prev and prev.get("source_id") != res.get("source_id"):
                new_wins = (
                    (res.get("kind") == "pdf" and prev.get("kind") == "html" and res.get("garble", 0) <= 0.03)
                    or (res.get("kind") == "html" and prev.get("kind") == "pdf" and prev.get("garble", 0) > 0.03)
                )
                if new_wins:
                    delete_source(prev["source_id"])
                    state["titles"][tk] = {"source_id": res.get("source_id"), "kind": res.get("kind"),
                                           "garble": res.get("garble", 0)}
                    print(f"UPGRADE {res['title']} [{res.get('lang')}] {prev.get('kind')}->{res.get('kind')}", flush=True)
                else:
                    delete_source(res.get("source_id"))
                    state["done"][url] = {"hash": res.get("hash"), "dup_title": tk}
                    stats["skip_dup_title"] += 1
                    print(f"DUP  {res['title']} [{res.get('lang')}]", flush=True)
                    save_state(state); time.sleep(delay); continue
            else:
                state["titles"][tk] = {"source_id": res.get("source_id"), "kind": res.get("kind"),
                                       "garble": res.get("garble", 0)}
        if langs and res.get("ok") and res.get("lang") not in langs:
            state["done"][url] = {"hash": res.get("hash"), "skipped_lang": res.get("lang")}
            save_state(state); time.sleep(delay); continue
        if res.get("ok"):
            state["done"][url] = {k: v for k, v in res.items() if k not in ("links", "pdf_links")}
            stats["ok"] += 1
            stats["by_lang"][res.get("lang", "?")] = stats["by_lang"].get(res.get("lang", "?"), 0) + 1
            stats["by_kind"][res.get("kind", "?")] = stats["by_kind"].get(res.get("kind", "?"), 0) + 1
            print(f"OK   [{res.get('lang')}/{res.get('kind')}] {res.get('title') or url} chunks={res.get('chunks')}", flush=True)
        elif res.get("listing"):
            state["done"][url] = {"listing": True, "hash": res.get("hash")}
            stats["listing"] += 1
            for pl in res.get("pdf_links", []):
                pending_meta[pl] = res.get("meta", {})
                push(pl, depth + 1, front=True)
            print(f"LIST {res.get('title') or url} -> {len(res.get('pdf_links', []))} PDF", flush=True)
        else:
            state["failed"][url] = res.get("error", "unknown"); stats["failed"] += 1
            print(f"SKIP {url}: {res.get('error')}", flush=True)
        # PDFs linked from any page go next, carrying the page's title as metadata
        for pl in res.get("pdf_links", []):
            pending_meta.setdefault(pl, {"title": res.get("title", ""), "author": "", "code": res.get("code", "")})
            push(pl, depth + 1, front=True)
        if depth < max_depth:
            for link in res.get("links", []):
                if wanted(link):
                    push(link, depth + 1)
        state["queue"] = list(queue)
        save_state(state); time.sleep(delay)
    return stats

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--sitemap", action="append", default=[])
    p.add_argument("--seed", action="append", default=[])
    p.add_argument("--urls", default="", help="text file with one URL per line")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    p.add_argument("--max-depth", type=int, default=4)
    p.add_argument("--include", default="", help="regex; only matching URLs are queued (PDFs always pass)")
    p.add_argument("--langs", default="", help="comma list like fa,ar (empty = all)")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    urls: list[str] = list(args.seed)
    for sm in args.sitemap:
        urls.extend(sitemap_urls(sm))
    if args.urls:
        urls.extend(l.strip() for l in open(args.urls, encoding="utf-8") if l.strip())
    urls = [norm_url(u) for u in urls if wanted(u)]
    print(f"{len(urls)} نشانی واجد شرایط پیدا شد.", flush=True)
    langs = {x.strip() for x in args.langs.split(",") if x.strip()} or None
    stats = crawl(urls, limit=args.limit, delay=args.delay, langs=langs, max_depth=args.max_depth,
                  include=args.include, dry_run=args.dry_run)
    print(json.dumps(stats, ensure_ascii=False))

if __name__ == "__main__":
    main()
