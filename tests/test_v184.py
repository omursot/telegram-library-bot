"""v184: thin-supplement exception shape (دست دادن 313 chars).

The exception sentence («اگر دست ندادن باعث سختی و مشقت شود
... می‌توانی دستت را برای مصافحه دراز کنی») never supplemented:
no spec searched اگر/مشقت/جایز, its direct score was 2, and
glyph-split copies failed readable/seam without repair.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A
from app.store import Chunk


def _ch(cid, text):
    return Chunk(chunk_id=cid, source_id="src-" + cid,
                 title="کتاب " + cid, author="",
                 source_type="pdf", uri="", page=3,
                 section="", chunk_index=0, text=text)


def test_exception_sentence_supplements_thin_ruling(monkeypatch=None):
    exc = ("اگر دست ندادن باعث سختی و مشقت شود، اگر زن "
           "غیرمسلمان اول دستش را به‌سوی شما دراز کرد "
           "می‌توانی دستت را برای مصافحه به‌سوی او دراز کنی.")
    ch = _ch("x1", exc)
    orig = A.search_many
    A.search_many = lambda specs: [[(ch, 1.0)]] * len(specs)
    try:
        final = ("بر اساس منابع: جایز نیست با نامحرم مصافحه "
                 "کند [۱].")
        out = A._thin_supplement(
            "حکم دست دادن با نامحرم چیست؟",
            {"hits": [], "related": []}, final)
    finally:
        A.search_many = orig
    assert out, "exception sentence must supplement"
    assert "مشقت" in out[0] and "مصافحه" in out[0], out[0]
    assert len(out[0]) > len(final)


def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 244
