"""v159: QA prefix fallback, other-chapter secondary, TOC list,
negation/martyrdom/wasiyat heads, principle expansion trigger."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.answer import (_secondary_sentence, _direct_head_score,
                        _synonym_expansions, qa_prefix, _QA_SECTION_RE)
from app.store import Chunk

def test_other_chapter_ruling_secondary():
    q = "اگر کسی خانه‌اش را برای انجام کار حرام اجاره بدهد، خود اجاره و پول آن چه حکمی دارد؟"
    assert _secondary_sentence(q, "در صورتی که سال مالی خمس تمام شود و با پول خود مسکن نخریده باشد، باید خمسش را بدهد.")
    assert not _secondary_sentence(q, "یاری ظالم در گناه جایز نیست و اجاره دادن برای کار حرام جایز نیست.")

def test_toc_dash_list_secondary():
    q = "حکم خوردن بادمجان چیست و چه خواصی دارد؟"
    assert _secondary_sentence(q, "گریبان خود پر دارد -حکم گذاشتن حلقه در بینی -حکم خوردن خرچنگ -شرکت در تظاهرات")

def test_news_secondary_in_tafsir():
    q = "تفسیر سوره کوثر چیست و کوثر یعنی چه؟"
    assert _secondary_sentence(q, "شارون نخست‌وزیر اسرائیل درباره کوثر سخن گفت و شبکه آن را پخش کرد.")

def test_negation_facet_head():
    q = "حکم خوردن ماهی بدون فلس چیست؟"
    inv = _direct_head_score(q, "اگر بدانید فلس یا پولک دارد خوردنش جایز است.")
    direct = _direct_head_score(q, "ماهی بدون فلس خوردنش حرام است و نباید خورد.")
    assert direct > inv

def test_martyrdom_marker_head():
    q = "نحوه شهادت امام رضا چگونه بود؟"
    a = _direct_head_score(q, "امام رضا با انگور مسموم به شهادت رسید.")
    b = _direct_head_score(q, "باقی افراد پس از سال ۱۸۳ هجری در قید حیات بودند.")
    assert a > b

def test_principle_expansion_for_zalem():
    ex = _synonym_expansions("حکم کمک کردن به ظالم و یاری او چیست؟")
    assert any("یاری ظالم" in e for e in ex), ex

def test_qa_section_no_colon():
    assert _QA_SECTION_RE.search("پرسش ۶۹۲ حکم ازدواج موقت")
    assert _QA_SECTION_RE.search("پرسش ۶۹۲: حکم ازدواج")

def test_qa_prefix_fallback_section():
    ch = Chunk(chunk_id="x1", source_id="s1", title="کتاب نمونه",
               author="", source_type="pdf", uri="", page=1,
               section="پرسش ۱۲: حکم خوردن میگو چیست؟",
               text="خوردن میگو جایز است.", chunk_index=5)
    assert "میگو" in qa_prefix(ch)

if __name__ == "__main__":
    for _n, _f in sorted(list(globals().items())):
        if _n.startswith("test_"):
            _f(); print(_n, "ok")
    print("test_v159 ok")
