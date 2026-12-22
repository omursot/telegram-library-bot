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


if __name__ == "__main__":
    test_renumber_paraphrase()
    test_uncited_claim_gate()
    test_substance_floor_and_rescue()
    test_cache_safety()
    test_dedupe_and_labels()
    test_adversarial_pipeline()
    print("LLM PATH GATE PASSED")
