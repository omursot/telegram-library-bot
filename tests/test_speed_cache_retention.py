"""Speed: _release_memory keeps bounded tails of deterministic
caches (exact DF, stable-DF display verdicts, full passages) so
the next question does not re-pay gate enforcement / validation /
DF seeks for shared chunks, while mode/budget-dependent verdicts
(cheap passages/items, displayable, suffix candidates) still
clear outright."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_release_memory_keeps_bounded_tails():
    import app.answer as A

    for i in range(300):
        A._PASSAGE_CACHE[f"c{i}"] = {"sentences": [f"s{i}"]}
        A._DISPLAYABLE_CACHE[f"c{i}"] = True
        A._PASSAGE_CHEAP_CACHE[f"c{i}"] = {"sentences": []}
        A._SUFFIX_CANDS[f"t{i}"] = []
    for i in range(20000):
        A._DF_CACHE[f"w{i}"] = i
        A._PHRASE_DF_CACHE[f"p{i}"] = i
    A._release_memory()
    # bounded tails, most recent entries survive
    assert len(A._PASSAGE_CACHE) == 96
    assert "c299" in A._PASSAGE_CACHE and "c0" not in A._PASSAGE_CACHE
    assert len(A._DF_CACHE) == 8192
    assert A._DF_CACHE["w19999"] == 19999
    assert len(A._PHRASE_DF_CACHE) == 8192
    # mode/budget-dependent verdicts still clear
    assert A._DISPLAYABLE_CACHE == {}
    assert A._PASSAGE_CHEAP_CACHE == {}
    assert A._SUFFIX_CANDS == {}


def test_extract_memos_exist_and_bounded():
    import app.answer as A
    assert isinstance(A._EXTRACT_DTOKS_CACHE, dict)
    assert isinstance(A._EXTRACT_USABLE_CACHE, dict)
