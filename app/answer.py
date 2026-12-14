import os
import re

from .chunking import split_sentences
from .normalize import content_tokens
from .retrieval import search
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

def _cite_label(i: int, ch: Chunk) -> str:
    title = _clean_title(ch.title)
    bits = [f"کتاب «{title}»" if _is_book(ch) else title]
    if ch.author:
        bits.append(ch.author)
    loc = []
    if ch.page:
        loc.append(f"صفحه {ch.page}")
    if ch.section:
        loc.append(ch.section)
    label = " — ".join(bits)
    if loc:
        label += "، " + "، ".join(loc)
    if ch.source_type == "url":
        label += f"\n{ch.uri}"
    return f"[{i}] {label}"

def _evidence_quote(query: str, ch: Chunk, max_chars: int = 280) -> str:
    from .ingest import garble_score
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
        sc = len(q & set(content_tokens(s)))
        if sc > fallback_score:
            fallback, fallback_score = s, sc
        # the quoted evidence must be readable: skip extraction-damaged
        # sentences (visual-order fragments, heavy garble) when possible
        if _frag_ratio(s) > 0.10 or garble_score(s) > 0.08:
            continue
        if sc > best_score:
            best, best_score = s, sc
    q_text = best or fallback or ch.text[:max_chars]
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

def _extractive_answer(query: str, hits: list[tuple[Chunk, float]], max_sentences: int = 5) -> str:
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
        if getattr(ch, "_book", False):
            mode = "book"
        elif getattr(ch, "_sem", 0) >= 0.45:
            mode = "sem"
        else:
            mode = "strict"
        # never quote extraction-damaged sentences when cleaner ones exist
        sents = [s for s in split_sentences(ch.text) if _usable(s, mode)]
        if not sents:
            continue
        if mode in ("book", "sem"):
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
        return NOT_FOUND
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
            out.append(f"«{s}» (از منبع عربی) [{renum[i]}]")
            has_cross = True
        elif q_lang == "ar" and s_lang == "fa":
            out.append(f"«{s}» (من المصدر الفارسي) [{renum[i]}]")
            has_cross = True
        else:
            out.append(f"{s} [{renum[i]}]")
    used_hits = [hits[i] for i in used_order]
    note = ""
    if has_cross:
        note = "\n(بخشی از پاسخ از منبع عربی آمده است؛ با فعال شدن ترجمه هوشمند، همین بخش به فارسی برگردانده می‌شود.)" if q_lang == "fa" else ""
    return "بر اساس منابع:\n" + "\n".join(out) + note + "\n" + format_sources(query, used_hits)

def _llm_client():
    key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not key:
        return None, None
    from openai import OpenAI
    return OpenAI(api_key=key, base_url=os.getenv("LLM_BASE_URL") or None), os.getenv("LLM_MODEL", "gpt-4o-mini")

def _llm_chat(client, model, system, user, max_tokens):
    resp = client.chat.completions.create(
        model=model, temperature=0.1, max_tokens=max_tokens,
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": user}])
    return (resp.choices[0].message.content or "").strip()

def _check_citations(text: str, n_hits: int) -> str | None:
    """Drop citations that do not exist; require at least one valid citation."""
    valid = {str(i) for i in range(1, n_hits + 1)}
    used = set(re.findall(r"\[(\d+)\]", text))
    text = re.sub(r"\[(\d+)\]", lambda m: m.group(0) if m.group(1) in valid else "", text)
    return text if (used & valid) else None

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
            "هر عبارت در یک خط جدا، بدون شماره و توضیح اضافه.", 200)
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
               "اگر سؤال فارسی است و شاهد در منبع عربی است، معنای شاهد عربی را وفادارانه به فارسی ترجمه کن و در پاسخ بیاور؛ "
               "ترجمه باید دقیقاً همان معنای متن عربی باشد و چیزی به آن اضافه یا از آن کم نشود. "
               "اگر سؤال عربی است و شاهد فارسی است، همین کار را برعکس انجام بده.")

def _llm_answer(query: str, hits: list[tuple[Chunk, float]], mode: str = "fast") -> str | None:
    try:
        client, model = _llm_client()
        if client is None:
            return None
        per_chunk = 1500 if mode == "deep" else 4000
        context = "\n\n".join(
            f"[{i}] ({ch.title}{'، صفحه '+str(ch.page) if ch.page else ''}{'، '+ch.section if ch.section else ''})\n{ch.text[:per_chunk]}"
            for i, (ch, _) in enumerate(hits, start=1))
        if mode == "deep":
            # Pass 1: map the evidence in each source before composing.
            evidence = _llm_chat(
                client, model, _BASE_RULES,
                f"سؤال: {query}\n\nمتن منابع:\n{context}\n\n"
                "برای هر منبع شماره‌دار، نکته‌های مرتبط با سؤال را جداگانه و کوتاه فهرست کن و برای هر نکته ارجاع [شماره] بگذار. "
                "اگر منبعی به سؤال ربطی ندارد بنویس: نامرتبط. فقط همین فهرست را بنویس.", 1400)
            # Pass 2: compose a thorough, structured answer from the evidence map.
            text = _llm_chat(
                client, model, _BASE_RULES,
                f"سؤال: {query}\n\nنقشه شواهد منابع:\n{evidence}\n\nمتن منابع:\n{context}\n\n"
                "بر اساس نقشه شواهد و متن منابع، یک پاسخ عمیق و کامل بنویس با این ساختار:\n"
                "۱) «پاسخ کوتاه»: نتیجه اصلی در چند جمله.\n"
                "۲) «بررسی منابع»: هر منبع مرتبط چه می‌گوید؛ اگر منابع با هم اختلاف دارند، اختلاف را صریح بگو.\n"
                "۳) «جمع‌بندی»: نتیجه‌گیری از مجموع منابع.\n"
                "برای هر ادعا ارجاع [شماره] بگذار و هیچ مطلبی بیرون از منابع نیاور.", 2400)
        else:
            text = _llm_chat(
                client, model,
                _BASE_RULES + " کوتاه، روان و دقیق جواب بده؛ مثل یک دستیار هوش مصنوعی توضیح بده اما فقط از روی همین متن‌ها.",
                f"سؤال: {query}\n\nمتن منابع:\n{context}", 700)
        text = _check_citations(text, len(hits))
        if text is None:
            print("LLM answer rejected: no valid citation", flush=True)
            return None  # uncited answer -> fall back to extractive (safe)
        return text + "\n" + format_sources(query, hits)
    except Exception as e:
        print(f"LLM answer failed: {e}", flush=True)
        return None

_POINTER_RE = re.compile(r"(?:پرسش|سؤال|السؤال|سوال)\s*[:：]?\s*([0-9۰-۹٠-٩]+)")
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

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

    titles = {}
    for sid, title in source_titles():
        t = normalize(title)
        if len(t) >= 4:
            titles.setdefault(t, []).append(sid)
            if t.startswith("ال"):
                titles.setdefault(t[2:], []).append(sid)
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
        from .embeddings import embed_texts
        # every source whose title contains the book name (all volumes /
        # editions), not just an exact-title source
        book_sids = []
        for sid, title in source_titles():
            nt = normalize(title)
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
            fts_hits = _fts_search_ids(" ".join(sorted(topic_tokens)), top_k=600)
            if fts_hits:
                cand_ids = [cid for cid, _ in fts_hits if cid in book_id_set]
                if cand_ids:
                    scan_chunks = _gcbi(cand_ids[:400])
        except Exception:
            scan_chunks = None
        if scan_chunks is None:
            scan_chunks = (ch for sid in dict.fromkeys(book_sids)
                           for ch in iter_source_chunks(sid))
        for ch in scan_chunks:
                if ch.id in have:
                    continue
                scanned += 1
                if scanned % 1000 == 0:
                    _malloc_trim()  # keep scan transients from inflating arenas
                # one normalize per chunk (content_tokens would re-normalize
                # per sentence and blow the memory cap on a 5k-chunk book)
                norm = normalize(ch.text)
                toks = set(norm.split())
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
                if garble_score(ch.text) > 0.08:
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
            tv = embed_texts([topic])[0]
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

def answer_question(query: str, mode: str = "fast") -> tuple[str, list[tuple[Chunk, float]]]:
    """mode='fast': top sources, one concise LLM pass.
    mode='deep': wider retrieval (query expansion + more sources) and a
    two-pass LLM answer (evidence map, then structured composition)."""
    deep = mode == "deep"
    # Wider candidate pool than the final answer set: _diversify then
    # picks varied, book-first sources instead of one site's repeats.
    hits = search(query, top_k=30 if deep else 18)
    if deep:
        seen = {ch.id for ch, _ in hits}
        for alt in _expand_queries(query):
            try:
                for ch, sc in search(alt, top_k=12):
                    if ch.id not in seen:
                        seen.add(ch.id)
                        hits.append((ch, sc))
            except Exception as e:
                print(f"deep expansion search failed: {e}", flush=True)
        _malloc_trim()
    if not hits:
        return NOT_FOUND, []
    book_hits, topic_hits = _pointer_followup(query, hits)
    merged, seen = [], set()
    for ch, sc in book_hits + hits + topic_hits:
        if ch.id not in seen:
            seen.add(ch.id)
            merged.append((ch, sc))
    hits = _diversify(merged, limit=24 if deep else 8,
                      per_source=3 if deep else 2, pinned=len(book_hits))
    _malloc_trim()
    print(f"answer mode={mode} hits={len(hits)}", flush=True)
    llm = _llm_answer(query, hits, mode=mode)
    if llm:
        return llm, hits
    return _extractive_answer(query, hits, max_sentences=10 if deep else 5), hits
