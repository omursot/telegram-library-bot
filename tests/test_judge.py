"""Unit tests for the understand/judge helpers (no LLM needed)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import answer as _ans
from app.answer import (_check_citations, _extractive_answer, _parse_json,
                        _select_judged, _strip_toc_tail)
from app.store import Chunk


def _ch(cid, text):
    return Chunk(chunk_id=cid, source_id="s" + cid, title="t", author="",
                 source_type="pdf", uri="", page=1, section="",
                 chunk_index=0, text=text)


def test_parse_json_object_and_array():
    assert _parse_json('{"a": 1}') == {"a": 1}
    assert _parse_json('پاسخ: [{"i":1,"s":3}] تمام') == [{"i": 1, "s": 3}]
    assert _parse_json("no json here") is None
    assert _parse_json("") is None


def test_select_judged_keeps_answer_chunks_only():
    pool = [(_ch("1", "متن درباره ولایت و حکومت"), 0.9),
            (_ch("2", "زیتون در قرآن یعنی نور و هدایت"), 0.5),
            (_ch("3", "بحثی نزدیک ولی بدون جواب زیتون"), 0.4)]
    scores = {0: 0, 1: 3, 2: 1}
    kept = _select_judged(pool, scores, {"زیتون"}, limit=8)
    assert [c.id for c, _ in kept] == ["2"]


def test_select_judged_fallback_to_anchored_mention():
    pool = [(_ch("1", "متن نامرتبط"), 0.9),
            (_ch("2", "اشاره‌ای به زیتون در بحث دیگری"), 0.5),
            (_ch("3", "اشاره گذرا بدون کلمه موضوع"), 0.4)]
    scores = {0: 0, 1: 1, 2: 1}
    kept = _select_judged(pool, scores, {"زیتون"}, limit=8)
    assert [c.id for c, _ in kept] == ["2"]


def test_select_judged_refuses_when_nothing_answers():
    pool = [(_ch("1", "متن نامرتبط"), 0.9), (_ch("2", "متن دیگر"), 0.5)]
    assert _select_judged(pool, {0: 0, 1: 0}, {"زیتون"}, limit=8) == []


def test_select_judged_orders_by_score_then_pool_order():
    pool = [(_ch("1", "زیتون الف"), 0.9), (_ch("2", "زیتون ب"), 0.8),
            (_ch("3", "زیتون ج"), 0.7)]
    kept = _select_judged(pool, {0: 2, 1: 3, 2: 3}, {"زیتون"}, limit=8)
    assert [c.id for c, _ in kept] == ["2", "3", "1"]


# --- 2026-12-16 نماز مسافر refusal regression -----------------------

_RULING = ("در کتاب شرایع بیان داشتم که هر کس که مدت سفرش بیش از حضور "
           "در وطنش باشد، باید در سفر، نماز را تمام بخواند و روزه بگیرد، "
           "چه سفر او برای کار باشد و یا برای غیر آن.")


def test_extractive_judged_hit_answers_instead_of_refusing():
    # The ruling sentence carries only نماز of the query words; the
    # strict two-word gate silenced it, so a judge-kept hit became a
    # refusal. Judged mode must surface it.
    q = "حکم نماز مسافر در شرائع الإسلام چیست؟"
    hit = (_ch("r1", _RULING), 0.5)
    text, used = _extractive_answer(q, [hit], judged=True)
    assert used and "تمام بخواند" in text


def test_extractive_judged_still_refuses_unrelated():
    q = "بیت‌کوین چیست؟"
    hit = (_ch("r2", "متن درباره باغ و درخت و میوه و آب و خاک و باد است."), 0.5)
    _, used = _extractive_answer(q, [hit], judged=True)
    assert used == []


def test_llm_answer_retries_once_for_citations(monkeypatch=None):
    # First LLM reply has no citation -> rejected; the retry cites.
    replies = iter(["پاسخ بدون ارجاع درباره نماز مسافر.",
                    "شکستن نماز در سفر واجب است [1]."])
    orig_client, orig_chat = _ans._llm_client, _ans._llm_chat
    _ans._llm_client = lambda: (object(), "mock")
    _ans._llm_chat = lambda *a, **k: next(replies)
    try:
        out = _ans._llm_answer("حکم نماز مسافر چیست؟",
                               [(_ch("r3", _RULING), 0.5)], mode="fast",
                               anchors={"نماز", "مسافر"})
    finally:
        _ans._llm_client, _ans._llm_chat = orig_client, orig_chat
    assert out is not None and "[۱]" in out


def test_llm_answer_double_rejection_returns_none():
    orig_client, orig_chat = _ans._llm_client, _ans._llm_chat
    _ans._llm_client = lambda: (object(), "mock")
    _ans._llm_chat = lambda *a, **k: "پاسخ بدون ارجاع."
    try:
        out = _ans._llm_answer("حکم نماز مسافر چیست؟",
                               [(_ch("r4", _RULING), 0.5)], mode="fast",
                               anchors={"نماز", "مسافر"})
    finally:
        _ans._llm_client, _ans._llm_chat = orig_client, orig_chat
    assert out is None  # caller falls back to extractive, not refusal


def test_strip_toc_tail_keeps_ruling_text():
    t = ("اگر کسی قصد اقامت ده روز کند نمازش را تمام می‌خواند. "
         "سر فصل ها فهرست موضوعات کتاب فصل پنجم: نماز مسافر 29 01 فهرست کتاب نماز")
    out = _strip_toc_tail(t)
    assert "تمام می‌خواند" in out and "فهرست موضوعات" not in out
    assert _strip_toc_tail("متن کوتاه بدون فهرست") == "متن کوتاه بدون فهرست"
