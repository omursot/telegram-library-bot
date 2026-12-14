"""Unit tests for the understand/judge helpers (no LLM needed)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.answer import _parse_json, _select_judged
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
