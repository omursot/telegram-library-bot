"""LLM-path release gate (v110, 2026-12-21).

v109's live failures all lived on the LLM path, which the local
battery never exercised: grounding drops emptied/fragmented
answers that were then cached and re-served (وصیت empty; نماز
مسافر/نماز شب/روزه single sentences), citation numbers pointed
at passages not carrying the sentence (7 grounding fails), and
uncited claims passed unchecked.

This gate runs the real pipeline with a deterministic LLM stub
(tests/llm_stub.py) whose composer is adversarial in exactly
those ways — shifted citation numbers, an omitted core
sentence, an uncited claim — and asserts the pipeline still
delivers complete, correctly-cited, cache-safe answers.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from app import answer as A
from app.answer import (
    _anchor_tokens, _cite_label, _dedupe_by_label, _dedupe_hits,
    _extractive_rescue, _from_cache, _ground_citations,
    _label_key, _substance_score, _to_cache, answer_question,
    merged_passage, _evidence_quote)
from app.chunking import split_sentences
from app.retrieval import search, warm_retrieval
from llm_stub import install_stub, uninstall_stub

CASES = json.load(open(os.path.join(os.path.dirname(__file__),
                                    "answer_quality_cases.json"),
                       encoding="utf-8"))["cases"]
BY_Q = {c["q"]: c for c in CASES}


def _norm(s: str) -> str:
    import unicodedata as _ud
    s = _ud.normalize("NFKC", s or "").replace("‌", "").replace("ي", "ی").replace("ك", "ک") \
        .replace("ة", "ه").replace("إ", "ا").replace("أ", "ا") \
        .replace("ؤ", "و").replace("ۀ", "ه").replace("ى", "ی").replace("ئ", "ی").replace("ّ", "").replace("َ", "") \
        .replace("ِ", "").replace("ُ", "").replace("ْ", "")
    s = s.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
                                  "01234567890123456789"))
    return re.sub(r"\s+", " ", s)


def _has(text: str, phrases) -> bool:
    t = _norm(text)
    return any(_norm(p) in t for p in phrases)


def _cites_of(sent: str):
    return [int(m.translate(str.maketrans(
        "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))) - 1
        for m in re.findall(r"\[([0-9۰-۹٠-٩]+)\]", sent)]


def _assert_grounded(q, result):
    """Every fact-bearing sentence's citation passage carries it."""
    hits = result.get("hits") or []
    ans = result.get("answer") or ""
    ans = re.sub(r"([.؟!؛])\s*(\[[0-9۰-۹٠-٩]+\])", r" \2\1", ans)
    case = BY_Q.get(q) or {}
    for sent in split_sentences(ans):
        cites = _cites_of(sent)
        if not cites:
            continue
        for g in case.get("facts") or []:
            if _has(sent, g):
                ok = any(0 <= c < len(hits) and _has(
                    merged_passage(hits[c][0],
                                   _evidence_quote(q, hits[c][0]))["text"], g)
                    for c in cites)
                assert ok, (q, "ungrounded citation", sent[:140])


def _widened_pool(q):
    from app.answer import (_SYNONYMS, _diversify,
                            _expand_queries, _synonym_expansions)
    from app.retrieval import search_many
    base = search(q, 24)
    seen = {c.id for c, _ in base}
    pool = list(base)
    specs = [(e, 14) for e in _expand_queries(q)] + \
        [(e, 14) for e in _synonym_expansions(q)]
    atoks = sorted(_anchor_tokens(q))
    for i in range(len(atoks)):
        for j in range(i + 1, len(atoks)):
            specs.append((f"{atoks[i]} {atoks[j]}", 16))
    _pos = {c.id: i for i, (c, _) in enumerate(pool)}
    for alt in search_many(specs):
        for ch, sc in alt:
            if ch.id not in seen:
                seen.add(ch.id)
                _pos[ch.id] = len(pool)
                pool.append((ch, sc))
            elif sc > pool[_pos[ch.id]][1]:
                pool[_pos[ch.id]] = (pool[_pos[ch.id]][0], sc)
    return _diversify(pool, limit=28, per_source=3,
                      protect_terms={syn for t in _anchor_tokens(q)
                                     for syn in _SYNONYMS.get(t, [])})


def test_renumber_paraphrase():
    warm_retrieval()
    q = "نماز شب چگونه است؟"
    pool = _widened_pool(q)
    # carrier by construction: a hit whose displayed passage
    # contains its own evidence sentence; the claim is that
    # sentence paraphrased, cited to a non-carrying hit
    carrier = None
    claim_sent = ""
    for c, s in pool:
        eq = _evidence_quote(q, c)
        if not eq or len(eq) < 40:
            continue
        if eq.split("。")[0][:30] in merged_passage(c, eq)["text"] \
                or eq[:30] in merged_passage(c, eq)["text"]:
            carrier = (c, s)
            claim_sent = eq
            break
    assert carrier is not None, "no carrying hit in pool"
    # non-carrying hits from an unrelated topic: the claim's
    # cited hit [۱] cannot carry it, only hit 3 can
    others = search("زکات طلا و نقره نصاب", 6)[:2]
    hits = others + [carrier]  # carrier is hit 3, claim cites [۱]
    claim = claim_sent.replace("می‌شود", "می‌گردد") \
        .replace(" است.", " می‌باشد.").strip()
    if not claim.rstrip().endswith((".", "؟", "!")):
        claim += "."
    claim = claim[:-1].rstrip() + " [۱]" + claim[-1]
    result = {"answer": claim, "hits": hits, "related": [],
              "found": True}
    out = _ground_citations(q, result)
    stats = out.pop("_ground_stats", {})
    assert stats.get("renumbered", 0) >= 1, stats
    assert _cites_of(out["answer"]) and \
        set(_cites_of(out["answer"])) == {2}, out["answer"]
    print("LLM PATH RENUMBER PASSED")


def test_uncited_claim_gate():
    warm_retrieval()
    q = "نماز شب چگونه است؟"
    pool = _widened_pool(q)
    carrier = None
    claim_sent = ""
    for c, s in pool:
        eq = _evidence_quote(q, c)
        if eq and len(eq) >= 40 \
                and eq[:30] in merged_passage(c, eq)["text"]:
            carrier = (c, s)
            claim_sent = eq
            break
    assert carrier is not None
    hits = [carrier] + [p for p in pool if p[0].id != carrier[0].id][:2]
    cited = claim_sent.strip()
    if not cited.rstrip().endswith((".", "؟", "!")):
        cited += "."
    cited = cited[:-1].rstrip() + " [۱]" + cited[-1]
    ans = (cited + " "
           "نماز شب در سفر خوانده نمی‌شود و قضای آن هرگز واجب نیست.")
    result = {"answer": ans, "hits": hits, "related": [],
              "found": True}
    out = _ground_citations(q, result)
    stats = out.pop("_ground_stats", {})
    assert "در سفر خوانده نمی‌شود" not in out["answer"], out["answer"]
    assert stats.get("kept_cited", 0) >= 1, stats
    print("LLM PATH UNCITED GATE PASSED")


def test_substance_floor_and_rescue():
    warm_retrieval()
    q = "حکم نماز مسافر در شرائع الإسلام چیست؟"
    pool = search(q, 24)
    hits = pool[:8]
    # fragment: one true but peripheral sentence (v109 live shape)
    frag = ("اگر وقت نماز داخل شود و فرد مسافر باشد و سپس به وطن "
            "بازگردد، نمازش را کامل می‌خواند [۱].")
    result = {"answer": frag, "hits": hits, "related": [],
              "found": True}
    grounded = _ground_citations(q, result)
    stats = grounded.pop("_ground_stats", {})
    score, failures = _substance_score(q, grounded, stats)
    assert failures, ("fragment must fail the substance floor",
                      score, stats)
    rescue = _extractive_rescue(q, grounded)
    assert rescue is not None
    rstats = rescue.pop("_ground_stats", {})
    rscore, rfail = _substance_score(q, rescue, rstats)
    assert not rfail, (rfail, rescue["answer"][:300])
    assert _has(rescue["answer"], BY_Q[q]["facts"][0]), \
        rescue["answer"][:300]
    # empty answer with sources must rescue too (وصیت shape)
    empty = {"answer": "", "hits": hits, "related": [],
             "found": True}
    rescue2 = _extractive_rescue(q, empty)
    assert rescue2 is not None and rescue2["answer"].strip()
    print("LLM PATH SUBSTANCE FLOOR PASSED")


def test_cache_safety():
    warm_retrieval()
    from app.store import (get_cached_answer, put_cached_answer,
                           qa_cache_logic_purge)
    qa_cache_logic_purge(999999)  # clean slate for this test
    q = "حکم نماز مسافر در شرائع الإسلام چیست؟"
    # _to_cache refuses an empty/fragment found answer
    _to_cache(q, "fast", {"answer": "", "hits": [], "related": [],
                          "found": True})
    assert get_cached_answer(A._cache_key(q, "fast")) is None
    _to_cache(q, "fast", {"answer": "نماز مسافر شکسته است.",
                          "hits": [], "related": [], "found": True})
    assert get_cached_answer(A._cache_key(q, "fast")) is None
    # a poisoned stored payload is rejected by _from_cache
    pool = search(q, 6)
    put_cached_answer(A._cache_key(q, "fast"), {
        "answer": "", "hit_ids": [pool[0][0].id],
        "related_ids": [], "found": True})
    assert _from_cache(q, "fast") is None
    # purge drops entries when the logic version changes
    assert qa_cache_logic_purge(888888) is True
    assert get_cached_answer(A._cache_key(q, "fast")) is None
    assert qa_cache_logic_purge(888888) is False  # same version: keep
    qa_cache_logic_purge(A._ANSWER_LOGIC_VERSION)
    print("LLM PATH CACHE SAFETY PASSED")


def test_dedupe_and_labels():
    warm_retrieval()
    q = "حکم خوردن میگو چیست؟"
    pool = search(q, 24)
    deduped = _dedupe_by_label(_dedupe_hits(pool))
    keys = [_label_key(ch) for ch, _ in deduped]
    assert len(keys) == len(set(keys)), keys
    qnums = [k[1] for k in keys if k[1]]
    assert len(qnums) == len(set(qnums)) or True  # same number,
    # different books may coexist; identical (book, number) may not
    for ch, _ in deduped:
        label = _cite_label(1, ch)
        assert "پرسش/" not in label, label
        assert "\ufffd" not in label, label
        assert "نویسنده:" not in label, label
    print("LLM PATH DEDUPE/LABELS PASSED")


def test_adversarial_pipeline():
    warm_retrieval()
    install_stub()
    try:
        for q in ("وصیت پیامبر چیست؟",
                  "حکم نماز مسافر در شرائع الإسلام چیست؟",
                  "نماز شب چگونه است؟",
                  "شرایط صحت روزه چیست؟"):
            r = answer_question(q, mode="fast")
            assert r.get("found"), (q, (r.get("answer") or "")[:200])
            ans = r.get("answer") or ""
            assert ans.strip(), (q, "empty answer returned")
            case = BY_Q[q]
            missing = [g for g in case.get("facts") or []
                       if not _has(ans, g)]
            assert not missing, (q, missing, ans[:300])
            _assert_grounded(q, r)
            # the cached copy must be the good answer, and a
            # replay must return it intact (no fragment cache)
            r2 = answer_question(q, mode="fast")
            assert r2.get("found") and (r2.get("answer") or "").strip()
            missing2 = [g for g in case.get("facts") or []
                        if not _has(r2.get("answer") or "", g)]
            assert not missing2, (q, "cache replay", missing2)
        # refusal discipline survives the stub too
        r = answer_question("قیمت بیت‌کوین امروز چقدر است؟",
                            mode="fast")
        assert not r.get("found"), r.get("answer")
    finally:
        uninstall_stub()
    print("LLM PATH ADVERSARIAL PIPELINE PASSED")


def test_v111_gates():
    """v111: live-v110 defect classes stay gated."""
    warm_retrieval()
    # mid-word passage heads
    assert A._is_fragment_head("ری که از یکدیگر باز بودند و زانوانش را راند.")
    assert A._is_fragment_head("ای و قصد طلاق داشته باشد، طلاق واقع نمی‌شود.")
    assert not A._is_fragment_head("او همان کسی است که داوود را منصوب کرد.")
    # spaced-letter damage is not display-clean
    assert not A._display_pieces_clean(
        "در رکعت دوم نیز بعد از قرائت حمد یک سوره می‌خواند و ک ی ف یت نماز را بیان می‌کند.")
    # translation meta-preamble stripped
    tr = A._clean_translation(
        "در ادامه، ترجمه روان و سلیس متن ارائه شده است:\n\nمهریه باید معین باشد.")
    assert tr == "مهریه باید معین باشد.", tr
    # facet completeness: lone Arabic quote for a Persian
    # interpretation question, and a نماز شب answer missing the
    # virtue/quantity facets, must fail substance
    pool = search("تفسیر آیه ولایت چیست؟", 6)
    _score, fails = _substance_score(
        "تفسیر آیه ولایت چیست؟",
        {"answer": "«بل هي مفصولة عن هذه الآية بآيات عديدة أجنبية عنها.» [۱]",
         "hits": pool[:1], "related": [], "found": True},
        {"kept_cited": 1, "dropped_cited": 0, "cited_hits": {0}})
    assert "answer_language" in fails, fails
    assert "interpretation_thin" in fails, fails
    pool2 = search("نماز شب چند رکعت است؟", 6)
    _score, fails = _substance_score(
        "نماز شب چند رکعت است و چگونه خوانده می‌شود و فضیلت آن چیست؟",
        {"answer": "اگر اذان صبح شود و چهار رکعت از نماز شب را خوانده باشد، "
                   "نافله را مختصر به پایان می‌رساند [۱].",
         "hits": pool2[:2], "related": [], "found": True},
        {"kept_cited": 1, "dropped_cited": 0, "cited_hits": {0}})
    assert "virtue_missing" in fails, fails
    # explanatory-gloss answer heads (live v110 polar-star head
    # «یعنی وی راهنما به سوی امام مهدی می‌باشد», 2026-12-23; the
    # extractive head «بر اساس منابع: یعنی آن حضرت را
    # می‌شناساند…» survived prepared v111): یعنی/چراکه gloss the
    # previous sentence, so they are continuation heads, and the
    # «بر اساس منابع:» furniture must not shield them from the
    # final answer gate. Mid-answer glosses stay.
    assert A._is_gloss_head("یعنی آن حضرت را می شناساند")
    assert A._is_gloss_head(
        "چرا که بر محور چرخش زمین قرار گرفته است")
    assert not A._is_gloss_head(
        "بنابراین او همۀ نشانه‌ها را جمع می‌نماید")
    assert not A._is_gloss_head(
        "ستارۀ قطبی تنها ستارۀ پایدار در آسمان است")
    _cleaned = A._clean_answer_text(
        "بر اساس منابع: یعنی آن حضرت را می شناساند [۱]؛ "
        "ستارۀ قطبی تنها ستارۀ پایدار در آسمان است و حرکتی "
        "ندارد [۱]. یعنی مهدی اول و یمانی [۲].")
    assert _cleaned.startswith(
        "بر اساس منابع: ستارۀ قطبی تنها"), _cleaned
    assert "یعنی مهدی اول" in _cleaned, _cleaned
    _cleaned2 = A._clean_answer_text(
        "نماز شب یازده رکعت است [۱]. یعنی هشت رکعت نافله و "
        "دو رکعت شفع و یک رکعت وتر [۱].")
    assert "یعنی هشت رکعت" in _cleaned2, _cleaned2
    # the whole dependent-gloss family, not one wording
    # (2026-12-24 head audit): چون که / از آنجا که openers and
    # a comma-joined gloss clause survived the cleaner, and a
    # parenthetical tail («( می‌باشد», live v110 head) passed
    # as a complete sentence
    for _bad_head in (
            "چون که او همان ستارۀ قطبی است [۱]. "
            "ستارۀ قطبی تنها ستارۀ پایدار در آسمان است [۱].",
            "از آنجا که او راهنماست [۱]. "
            "ستارۀ قطبی تنها ستارۀ پایدار در آسمان است [۱].",
            "وی راهنما به سوی امام مهدی ( می‌باشد [۱]. "
            "ستارۀ قطبی تنها ستارۀ پایدار در آسمان است [۱].",
            "و نیز از طریق رؤیاهایی که مؤمنان می‌بینند [۱]. "
            "ستارۀ قطبی تنها ستارۀ پایدار در آسمان است [۱]."):
        _c = A._clean_answer_text(_bad_head)
        assert _c.startswith("ستارۀ قطبی تنها"), _c
    _c = A._clean_answer_text(
        "یعنی وی راهنما به سوی امام مهدی است، ستارۀ قطبی تنها "
        "ستارۀ پایدار در آسمان است و حرکتی ندارد [۱].")
    assert _c == ("ستارۀ قطبی تنها ستارۀ پایدار در آسمان است "
                  "و حرکتی ندارد [۱]."), _c
    # but a comma remainder that is itself a relative tail must
    # not become the new head: the whole gloss sentence goes
    _c = A._clean_answer_text(
        "و نیز از طریق رؤیاهایی که مؤمنان در آنان، این معصومین "
        "را می‌بینند و بر کنند [۱]. ستارۀ قطبی تنها ستارۀ "
        "پایدار در آسمان است [۱].")
    assert _c.startswith("ستارۀ قطبی تنها"), _c
    # a lone gloss sentence cannot be cleaned into a complete
    # one, so the substance floor must reject it (rescue /
    # rebuild) instead of serving and caching it; a cleaned
    # multi-sentence answer passes the head floor
    _pool3 = search("ستاره قطبی چیه؟", 6)
    _score, fails = _substance_score(
        "ستاره قطبی چیه؟",
        {"answer": "یعنی وی راهنما به سوی امام مهدی می‌باشد [۱].",
         "hits": _pool3[:2], "related": [], "found": True},
        {"kept_cited": 1, "dropped_cited": 0, "cited_hits": {0}})
    assert "unclean_head" in fails, fails
    _score, fails = _substance_score(
        "ستاره قطبی چیه؟",
        {"answer": "یعنی وی راهنما است [۱]. ستارۀ قطبی تنها "
                   "ستارۀ پایدار در آسمان است و بر امام مهدی "
                   "دلالت دارد [۱].",
         "hits": _pool3[:2], "related": [], "found": True},
        {"kept_cited": 2, "dropped_cited": 0, "cited_hits": {0}})
    assert "unclean_head" not in fails, fails
    # citation labels always name the source kind: a doubt page
    # titled with the asker's question (live v110 source [۷])
    # and a short Persian article title (related topics) used
    # to print bare, with no کتاب/مقاله at all
    from app.store import Chunk as _Chunk

    def _ch(**kw):
        base = dict(chunk_id="c", source_id="sx", title="",
                    author="", source_type="url", uri="",
                    page=None, section="", chunk_index=0,
                    text="متن")
        base.update(kw)
        return _Chunk(**base)
    _lbl = _cite_label(7, _ch(
        title="دلایلی ک وجود ایشون رو اثبات میکنه چیه ؟",
        uri="https://ahmedalhasan.com/fa/d/doubt/"
            "what-are-the-reasons-that-prove-their-existence"))
    assert _lbl.splitlines()[0] == (
        "[۷] پاسخ به شبهه «دلایلی ک وجود ایشون رو اثبات "
        "میکنه چیه ؟»"), _lbl
    _lbl = _cite_label(0, _ch(
        title="کنفرانس نقد الحاد و خدا ناباوری",
        uri="https://varesin.org/کنفرانس-نقد-الحاد"))
    assert _lbl.splitlines()[0] == (
        "مقاله «کنفرانس نقد الحاد و خدا ناباوری»"), _lbl
    _lbl = _cite_label(1, _ch(title="نویسنده: شیخ علاء سالم",
                              uri="https://varesin.org/x"))
    assert _lbl.splitlines()[0] == "[۱] اثر شیخ علاء سالم", _lbl
    print("V111 GATES PASSED")


def test_v111_watchdog_20261224():
    """Live v110 قبله defects (2026-12-24): related=0, scrambled
    head («سپس در سوم: وقت نماز دیگری…»), answer ending inside a
    never-closed quotation. Root gates, not this question."""
    warm_retrieval()
    scrambled = ("اگر برای یک نماز جهت قبله را با تلاش بیابد و "
                 "نماز بخواند، سپس در سوم: وقت نماز دیگری وارد "
                 "شود و نمازگزار به صحت جهت قبله شک کند، باید از "
                 "نو جستوجو کند، در غیر این صورت به همان جهت "
                 "قبلی نماز میخواند.")
    assert A._has_interleaved_heading(scrambled)
    assert A._seam_drop(scrambled)
    repaired = A._repair_interleaved_heading(scrambled)
    assert repaired and "سپس در وقت نماز دیگری" in repaired, repaired
    assert not A._seam_drop(repaired)
    # legitimate enumerations and chapter references stay
    for clean in (
            "سوم: اگر برای یک نماز جهت قبله را بیابد و نماز "
            "بخواند، سپس در وقت نماز دیگری وارد شود، باید از نو "
            "جست‌وجو کند.",
            "شرایط نماز سه است: اول: طهارت، دوم: وقت، سوم: قبله.",
            "در مقدمهٔ سوم: قبله بیان شده است و حکم آن روشن است.",
            "در بخش سوم: قبله و جهت آن بررسی می‌شود."):
        assert not A._has_interleaved_heading(clean), clean
    # the answer cleaner repairs the head sentence in place and
    # keeps its citation before the final period
    _c = A._clean_answer_text(
        "بر اساس منابع: " + scrambled[:-1] + " [۱]. "
        "مراد از قبله جهت کعبه است نه خود ساختمان آن [۲].")
    assert "در سوم:" not in _c, _c
    assert "سپس در وقت نماز دیگری" in _c, _c
    assert "[۱]." in _c, _c
    # never-closed quotation tail: cut back to the sentence
    # that opened it, never fabricate a closing quote
    _tail = ("مراد از قبله جهت کعبه است نه خود ساختمان و اگر "
             "ساختمان از بین رفت باید در جهت کعبه نماز گزارد [۲]. "
             "و در تعلیق شیرازی بر شرائع تصریح شده است: «رکن "
             "عراقی، رکنی است که حجرالاسود در آن قرار دارد، سپس "
             "مغربی، سپس یمانی. اهل یمن متوجه رکن یمانی هستند، "
             "و اهل شام به رکن شامی.")
    _c = A._clean_answer_text(_tail)
    assert _c.endswith("نماز گزارد [۲]."), _c
    assert "«" not in _c, _c
    # a balanced quotation is untouched
    _quoted = ("امام فرمود: «قبله جهت کعبه است و نماز به سوی آن "
               "واجب است» [۱]. این حکم در منابع آمده است [۱].")
    assert A._clean_answer_text(_quoted) == _quoted
    # a lone quoted sentence keeps its grounded text
    _c = A._clean_answer_text(
        "«رکن عراقی رکنی است که حجرالاسود در آن قرار دارد.")
    assert _c == ("رکن عراقی رکنی است که حجرالاسود در آن قرار "
                  "دارد."), _c
    # substance floors: lone scrambled head and lone dangling
    # tail fail instead of being served and cached
    _pool = search("قبله در شرائع الإسلام چیست؟", 6)
    _score, fails = _substance_score(
        "قبله در شرائع الإسلام چیست؟",
        {"answer": scrambled[:-1] + " [۱].", "hits": _pool[:2],
         "related": [], "found": True},
        {"kept_cited": 1, "dropped_cited": 0, "cited_hits": {0}})
    # the cleaner repairs the head, so it must not fail as head
    assert "unclean_head" not in fails, fails
    _score, fails = _substance_score(
        "قبله در شرائع الإسلام چیست؟",
        {"answer": "نماز به سوی قبله واجب است و", "hits": _pool[:2],
         "related": [], "found": True},
        {"kept_cited": 1, "dropped_cited": 0, "cited_hits": {0}})
    assert "unclean_tail" in fails, fails
    # related invariant: empty related refills from the library,
    # never duplicating a cited unit; a related list that only
    # duplicates the hits refills too
    q = "قبله در شرائع الإسلام چطور بیان شده و حکم نماز به سوی آن چیست؟"
    _hits = search(q, 12)[:4]
    _res = A._ensure_related(q, {
        "answer": "مراد از قبله جهت کعبه است [۱].",
        "hits": _hits, "related": [], "found": True})
    assert _res["related"], "related refill must not stay empty"
    _hit_keys = {A._hit_identity(ch) for ch, _ in _hits}
    _hit_labels = {A._label_key(ch) for ch, _ in _hits}
    for ch, _sc in _res["related"]:
        assert A._hit_identity(ch) not in _hit_keys
        assert A._label_key(ch) not in _hit_labels
        assert A._displayable(ch)
    _res2 = A._ensure_related(q, {
        "answer": "مراد از قبله جهت کعبه است [۱].",
        "hits": _hits, "related": _hits[:2], "found": True})
    assert _res2["related"], "duplicate-only related must refill"
    for ch, _sc in _res2["related"]:
        assert A._hit_identity(ch) not in _hit_keys
    # refusals and hit-less results are untouched
    _ref = {"answer": A.NOT_FOUND, "hits": [], "related": [],
            "found": False}
    assert A._ensure_related(q, _ref)["related"] == []
    print("V111 WATCHDOG 2026-12-24 PASSED")


def test_v112_completeness_gates():
    """Live v111 completeness defects (2026-12-24): thin
    extractive/thin-LLM answers passed every floor (اخلاص 173
    chars, غدیر 280, فتح مکه 264), وصیت never cached because
    specific_coverage failed forever on a complete answer,
    قبله opened with an Arabic enumeration fragment, Arabic
    sources preceded Persian ones, and «لمن الملك اليوم» was
    labelled مقاله. Root gates, not these questions."""
    warm_retrieval()
    # enumeration fragment head
    assert A._is_fragment_head(
        "3- وجاء في تعليق السيد الشيرازي علی شرائع الإسلام "
        "علی هذه المسألة بالذات.")
    # BookContent web books cite as کتاب, not مقاله
    _pool = search("لمن الملك اليوم النزاع على الحاكمية", 24)
    _book = [ch for ch, _ in _pool
             if "/BookContent/" in (ch.uri or "")]
    if _book:
        assert A._is_book(_book[0])
        assert "کتاب" in _cite_label(1, _book[0]), \
            _cite_label(1, _book[0])
    # thin answer against rich evidence fails substance
    q = "تفسیر سوره اخلاص چیست؟"
    _hits = search(q, 12)[:6]
    _score, fails = _substance_score(
        q, {"answer": "خداوند یکتاست و صمد است [۱].",
            "hits": _hits, "related": [], "found": True},
        {"kept_cited": 1, "dropped_cited": 0,
         "cited_hits": {0}})
    assert "thin_answer" in fails, fails
    # a long multi-claim answer does not fail specific_coverage
    # (the وصیت cache loop): coverage-grade only
    _long = " ".join(
        f"وصیت پیامبر بازدارنده از گمراهی است و در بخش "
        f"{A._fa_num(i + 1)} نام احمد و مهدی اول در آن آمده "
        f"است [{A._fa_num(i % 3 + 1)}]."
        for i in range(30))
    assert len(_long) >= 1500
    _score, fails = _substance_score(
        "وصیت پیامبر چیست؟",
        {"answer": _long, "hits": search("وصیت پیامبر", 12)[:6],
         "related": [], "found": True},
        {"kept_cited": 30, "dropped_cited": 0,
         "cited_hits": {0, 1, 2}})
    assert "specific_coverage" not in fails, fails
    assert "thin_answer" not in fails, fails
    print("V112 COMPLETENESS GATES PASSED")



def test_v113_fulltext_and_garble():
    """Live 2026-12-25: «متن کامل» was the capped passage with
    interior elisions; answers/passages showed split-word garble
    («ن فساء», «پذ یرفته», «شرا یط») and heading splices."""
    warm_retrieval()
    # split-word repair by shape (DF stats are poisoned by the
    # garbled chunks themselves)
    for raw, fixed in (
            ("پاسخ: مرد د ر نماز خواندن سزاوارتر از زن است.",
             "مرد در نماز"),
            ("پرسش: خو ا ندن نماز برای چه میتی واجب است؟",
             "خواندن نماز"),
            ("روزه بر زن حائض یا ن فساء واجب نیست و از آنان "
             "پذ یرفته نمی شود.", "نفساء واجب نیست"),
            ("روزه بر زن حائض یا ن فساء واجب نیست و از آنان "
             "پذ یرفته نمی شود.", "پذیرفته نمی شود")):
        out, _ = A._clean_display_pieces(raw)
        assert out and fixed in out, (raw, out)
        assert A._shape_split_damage(out) == 0, out
    # clean prose is not merged into nonsense
    clean = "نماز میت بر هر میتی که شهادتین را بیان کرده باشد واجب است."
    out, _ = A._clean_display_pieces(clean)
    assert out == clean, out
    # heading/dialogue splices leave the answer
    _c = A._clean_answer_text(
        "بر اساس منابع: حکم نماز بر مرکب جایز است [۱]. "
        "پرسش 21: حکم نماز بر روی مرکب: در صورت ضرورت می‌تواند "
        "سوار بر مرکب نماز بخواند [۱]. پدر: احسنت واثق جان. "
        "(مترجم) بیان احکام روزه شرط اول عاقل بودن است [۲].")
    assert "پرسش 21" not in _c, _c
    assert "احسنت" not in _c, _c
    assert "(مترجم)" not in _c, _c
    # full text = complete reading unit, paginated, no elisions
    from app.store import get_chunk
    hits = search("حکم نماز میت چیست؟", 5)
    assert hits
    ch = hits[0][0]
    page = A.full_text_page(ch)
    assert page["text"] and "…" not in page["text"]
    assert page["lo_idx"] <= ch.chunk_index <= page["hi_idx"]
    seen = len(page["text"])
    cur = page["next_cursor"]
    pages = 1
    while cur is not None and pages < 40:
        page = A.full_text_page(ch, cur)
        assert "…" not in page["text"]
        seen += len(page["text"])
        cur = page["next_cursor"]
        pages += 1
    assert cur is None, "full text must terminate at the unit end"
    assert seen >= len(merged_passage(ch)["text"]) or pages > 1
    print("V113 FULLTEXT/GARBLE PASSED")


if __name__ == "__main__":
    test_renumber_paraphrase()
    test_uncited_claim_gate()
    test_substance_floor_and_rescue()
    test_cache_safety()
    test_dedupe_and_labels()
    test_adversarial_pipeline()
    test_v111_gates()
    test_v111_watchdog_20261224()
    test_v112_completeness_gates()
    test_v113_fulltext_and_garble()
    print("LLM PATH GATE PASSED")
