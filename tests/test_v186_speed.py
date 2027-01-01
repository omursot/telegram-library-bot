"""v186 speed: bisect DF asset, trigram-zero phrase shortcut,
normalize/clean_tok single-pass (profile 2027-01-01).

Heavy fresh questions (رجعت/وصیت/نشانه‌های ظهور) spent their
time in _phrase_df FTS fallback scans, numpy searchsorted
overhead per DF lookup, and repeated replace/regex passes in
normalize/_clean_tok. All changes are value-identical: same
asset bytes read through array+bisect, a >3-token phrase with
a definitive-0 constituent trigram is exactly 0, and the
translate tables equal the sequential replaces.
"""
import os, sys
from array import array
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A
import app.retrieval as R
from app.normalize import normalize


def _asset():
    # tokens a=0 b=1 c=2 d=3; bigrams: a b=7, b c=9; trigrams: a b c=5
    bi = array("I", [(1 << 16) | 7, (2 << 16) | 9])
    tri = array("Q", [(((1 << 16) | 2) << 16) | 5])
    return {"tokens": {"a": 0, "b": 1, "c": 2, "d": 3},
            "bi_off": array("I", [0, 1, 2, 2, 2]),
            "tri_off": array("I", [0, 1, 1, 1, 1]),
            "bi": bi, "tri": tri,
            "tokdf_off": array("I", [0] * 65537),
            "tokdf": array("Q")}


def test_bisect_asset_values():
    asset = _asset()
    assert R._asset_phrase_df(asset, "a b") == 7
    assert R._asset_phrase_df(asset, "b c") == 9
    assert R._asset_phrase_df(asset, "a c") == 0
    assert R._asset_phrase_df(asset, "a b c") == 5
    assert R._asset_phrase_df(asset, "b c d") == 0
    assert R._asset_phrase_df(asset, "a zz") is None


def test_long_phrase_trigram_zero_shortcut(monkeypatch=None):
    asset = _asset()
    old = R._phrase_asset
    R._phrase_asset = asset
    try:
        # b c d is a definitive-0 trigram, so a b c d == 0
        # without any FTS scan
        assert R.phrase_df_lookup("a b c d") == 0
    finally:
        R._phrase_asset = old


def test_normalize_and_clean_tok_unchanged():
    assert normalize("وصیتِ پیامبر (ص) در شبِ وفات؟") == \
        "وصیت پیامبر ص در شب وفات؟"
    assert normalize("ي ك ة ؤ إ أ ٱ ۀ ﷲ") == "ی ک ه و ا ا ا ه الله"
    assert A._clean_tok("«مهدی(عج)»") == "مهدی"
    assert A._clean_tok("اِفراد،") == "افراد"


def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 244
