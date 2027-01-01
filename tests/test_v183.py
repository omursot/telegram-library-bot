"""v183: shortcode strip, one-book sentence cap, related fa>=2.

v182 local probe (watchdog یمانی): related still carried a raw
Arabic item and a site shortcode («[divider …]»); cited sources
7/7 articles because the no-judge weight ranking had no owner
priority and books never reached sentence selection.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A
from app.store import Chunk

_FA = ("یمانی موعود نشانه‌هایی دارد که در کتاب‌ها آمده است و "
       "پژوهشگران چگونگی شناخت او را گام‌به‌گام بررسی کرده‌اند.")
_AR = ("إنّ اليمانيّ الموعود له علامات كثيرة مذكورة في الكتب "
       "ويعرف بها المؤمنون الذين ينتظرون ظهوره في آخر الزمان.")


def _ch(cid, book=False, author="", text=_FA, title=None):
    return Chunk(chunk_id=cid, source_id="src-" + cid,
                 title=title or ("کتاب " + cid), author=author,
                 source_type="pdf" if book else "url",
                 uri="" if book else "https://example.org/" + cid,
                 page=3 if book else None, section="",
                 chunk_index=0, text=text)


def test_shortcode_is_site_metadata_and_stripped():
    s = '[divider style="thin" title=""] یمانی موعود پرچمی دارد و نشانه‌های او در روایت‌ها آمده است.'
    assert A._has_site_metadata(s)
    out = A._strip_site_metadata(s)
    assert "divider" not in out and "[" not in out, out
    assert "یمانی موعود پرچمی دارد" in out, out
    s2 = "[vc_row][vc_column]شناخت یمانی از راه وصیت پیامبر ممکن است و کتاب‌ها آن را شرح داده‌اند.[/vc_column][/vc_row]"
    out2 = A._strip_site_metadata(s2)
    assert "vc_" not in out2 and "شناخت یمانی" in out2, out2


def test_citation_markers_never_shortcode():
    s = "یمانی موعود پرچم هدایت دارد [۱] و وصیت پیامبر نشانه اوست [2]."
    assert not A._has_site_metadata(s)
    assert A._strip_site_metadata(s) == s
    assert "[۱]" in A.display_clean(s)


def test_display_clean_strips_shortcode():
    out = A.display_clean('[divider style="thin"] ' + _FA)
    assert "divider" not in out and "یمانی موعود" in out, out


def test_one_book_sentence_caps_articles_lightly():
    hits = [(_ch("a1"), 0.9), (_ch("b1", book=True), 0.5)]
    one_book = [("جمله مقاله", 0, 3.0, 3, 0.8),
                ("جمله کتاب", 1, 2.0, 2, 0.5)]
    assert A._article_sentence_cap(one_book, hits, 11) == 5
    assert A._article_sentence_cap(one_book, hits, 5) == 3
    weak = [("جمله مقاله", 0, 3.0, 3, 0.8),
            ("اشاره کتاب", 1, 0.5, 1, 0.2)]
    assert A._article_sentence_cap(weak, hits, 11) is None


def test_related_two_persian_drop_raw_arabic():
    fa = [(_ch(f"f{i}"), 0.9) for i in range(2)]
    ar = [(_ch("r0", text=_AR), 0.95)]
    out = A._related_language_order(ar + fa)
    assert [c.id for c, _ in out] == ["f0", "f1"], out
    # one Persian only: Arabic still fills after it
    out = A._related_language_order(ar + fa[:1])
    assert [c.id for c, _ in out] == ["f0", "r0"], out


def test_extraction_seams_unreadable():
    assert not A._sentence_readable(
        "-09 و این نیز نشانه ای آسمانی دیگری است که به علامت های گذشته اضافه می شود.")
    assert not A._sentence_readable(
        "یمانی و سفیانی را از علائم ظهور امام زمان ذکر و و سفیانی که این بیان در روایات آمده است.")
    assert not A._sentence_readable(
        "البته جهاد در زیر پرچم هدایت یمانی.")
    # clean short sentences with a verb stay readable
    assert A._sentence_readable("نماز شب یازده رکعت است.")
    assert A._sentence_readable(
        "یمانی موعود پرچم هدایت دارد و مردم را به حق دعوت می‌کند.")


if __name__ == "__main__":
    for _n, _f in sorted(list(globals().items())):
        if _n.startswith("test_"):
            _f(); print(_n, "ok")
    print("test_v183 ok")
