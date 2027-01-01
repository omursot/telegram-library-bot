"""v185: suffix-candidate speed (profile 2027-01-01).

_suffix_candidates sorted every bucket match per fragment and
published a half-built index to parallel cleaning threads, so
threads re-sorted the whole vocabulary. Buckets are presorted
by df once and the index is published atomically; collecting
the first 12 matches in bucket order must equal the old
sort-all result.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_suffix_candidates_same_top12():
    vocab = {"کسانی": 900, "یمانی": 800, "زمانی": 700,
             "انسانی": 600, "طولانی": 500, "جسمانی": 400,
             "سفیانی": 300, "نعمانی": 200, "آسمانی": 100,
             "نماز": 5000, "آغاز": 4000}
    old_vocab, old_idx = A._VOCAB200, A._SUFFIX_INDEX
    A._VOCAB200, A._SUFFIX_INDEX = vocab, None
    A._SUFFIX_CANDS.pop("انی", None)
    try:
        out = A._suffix_candidates("انی")
    finally:
        A._VOCAB200, A._SUFFIX_INDEX = old_vocab, old_idx
        A._SUFFIX_CANDS.pop("انی", None)
    assert out == ["کسانی", "یمانی", "زمانی", "انسانی",
                   "طولانی", "جسمانی", "سفیانی", "نعمانی",
                   "آسمانی"], out


def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 250
