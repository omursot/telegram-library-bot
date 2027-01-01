"""v190: first-cited citation order, thin supplement forms/
quantity/QA-clause, near-duplicate dedupe, TOC/neighbour
secondary, rescue waste cuts."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A
from app.store import Chunk

def _ch(i):
    return Chunk(chunk_id=f"c{i}", source_id=f"s{i}", title=f"t{i}",
                 author="", source_type="pdf", uri="", page=i,
                 section="", chunk_index=0, text="")

def test_citation_first_cited_order():
    hits = [(_ch(i), 0.0) for i in (1, 2, 3, 4)]
    ans, out = A._renumber_citations_first_cited(
        "الف [۲]. ب [۳]. ج [۴]؛ د [۱]. ه [۲].", hits)
    assert ans == "الف [۱]. ب [۲]. ج [۳]؛ د [۴]. ه [۱].", ans
    assert [c.chunk_id for c, _ in out] == ["c2", "c3", "c4", "c1"]

def test_citation_uncited_and_invalid_drop():
    hits = [(_ch(i), 0.0) for i in (1, 2, 3)]
    ans, out = A._renumber_citations_first_cited(
        "الف [3]. ب [99].", hits)
    assert ans == "الف [۱]. ب .", ans
    assert [c.chunk_id for c, _ in out] == ["c3"]

def test_citation_no_cites_unchanged():
    hits = [(_ch(1), 0.0)]
    ans, out = A._renumber_citations_first_cited("متن", hits)
    assert ans == "متن" and len(out) == 1

def test_near_duplicate_twin_dropped():
    ans = ("بر اساس منابع: اگر حرامی مانند شرط‌بندی و قمار، "
           "همراهش نباشد [۱]. اگر حرامی مانند شرط‌بندی و قمار "
           "همراهش نباشد [۲]. بازی شطرنج اگر حرامی مانند شرط "
           "بندی و قمار همراهش نباشد [۳].")
    out = A._clean_answer_text(ans)
    assert out.count("همراهش نباشد") == 1, out

def test_enumeration_items_kept():
    ans = ("بر اساس منابع: شرط اول نماز طهارت و وضو گرفتن "
           "برای نمازگزار است [۱]. شرط دوم نماز قبله و جهت "
           "خواندن برای نمازگزار است [۱].")
    out = A._clean_answer_text(ans)
    assert "طهارت" in out and "قبله" in out, out

def test_toc_and_neighbour_secondary():
    assert A._secondary_sentence(
        "تفسیر سوره عصر چیست؟",
        "سر فصل ها فهرست موضوعات کتاب پرسش ۱۵۹: تفسیر سوره‌ی عصر از نگاهی دیگر")
    assert A._secondary_sentence(
        "حکم دست دادن با نامحرم چیست؟",
        "مصافحه و دست دادن نماز‌گذاران مؤمن از راست و چپ پس از تمام شدن نمازشان، مستحب می‌باشد.")
    assert not A._secondary_sentence(
        "حکم دست دادن با نامحرم چیست؟",
        "اما در مورد دکتر زن مسلمان، جایز نیست با مرد مسلمان یا غیرمسلمان مصافحه کند.")

def test_pool_has_direct_ruling():
    ch = _ch(1); ch.text = "اگر حرامی مانند قمار همراهش نباشد."
    assert not A._pool_has_direct_ruling(
        "حکم قمار چیست؟", {"hits": [(ch, 0.0)], "related": []})
    ch.text = "قمار حرام است و نباید انجام شود."
    assert A._pool_has_direct_ruling(
        "حکم قمار چیست؟", {"hits": [(ch, 0.0)], "related": []})

def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 247
