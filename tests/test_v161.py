"""v161: facet vocabulary, ruling/quantity supplement terms,
narrative/anecdote/list-example heads, QA heading-first prefix."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.answer import (_secondary_sentence, _direct_head_score,
                        _missing_facet_terms, qa_prefix,
                        _with_qa_prefix)
from app.store import Chunk


def test_quoted_question_preamble_secondary():
    q = "حکم خوردن ماهی بدون فلس چیست؟"
    assert _secondary_sentence(
        q, "در پاسخ پیشینتان در کتاب پاسخ‌های فقهی در مورد ماهی "
           "فرموده بودید: اگر بدانید فلس دارد خوردنش جایز است.")
    assert not _secondary_sentence(
        q, "ماهی بدون فلس خوردنش حرام است.")


def test_list_example_mention_secondary():
    q = "حکم خوردن بادمجان چیست و چه خواصی دارد؟"
    assert _secondary_sentence(
        q, "کارکنان غذاخوری مرغ تذکیه نشده را در کنار دیگر مواد "
           "غذایی مثل فلافل، بادمجان و سیب‌زمینی قرار می‌دهند.")
    assert not _secondary_sentence(
        q, "خوردن بادمجان جایز است و خواص آن چنین است.")


def test_other_chapter_subject_secondary():
    q = "نماز قضای پدر بر پسر بزرگتر واجب است؟"
    assert _secondary_sentence(
        q, "اگر کسی اعتکاف واجب را آغاز کند و قبل از کامل "
           "کردنش فوت کند، قضای آن بر عهده ولی او واجب است.")


def test_anecdote_head_below_ruling():
    q = "قیمت طلا و زکات آن چگونه محاسبه می‌شود؟"
    a = _direct_head_score(
        q, "من در هر ماه رمضان اموال و جواهراتم را محاسبه "
           "می‌کنم و زکات آن را می‌پردازم.")
    b = _direct_head_score(
        q, "نصاب طلا بیست مثقال است و زکات آن واجب می‌شود.")
    assert b > a


def test_narrative_head_below_principle():
    q = ("اگر کسی خانه‌اش را برای انجام کار حرام اجاره بدهد، "
         "خود اجاره و پول آن چه حکمی دارد؟")
    a = _direct_head_score(
        q, "پس آن‌ها را به خانۀ خود برد و خانه‌اش را به آن‌ها "
           "اجاره داد.")
    b = _direct_head_score(
        q, "عدم یاری ظالم به هر شکلی، حتی در حد اجاره دادن "
           "وسیلۀ نقلیه و مانند آن.")
    assert b > a, (a, b)


def test_subtype_conditions_head_below_enumeration():
    q = "شرایط وجوب حج چیست؟"
    a = _direct_head_score(
        q, "کسی که شرایط وجوب حج برایش مهیا نشده باشد می‌تواند "
           "نایب شود حتی اگر به حج نرفته باشد.")
    b = _direct_head_score(
        q, "حجة الاسلام با وجود پنج شرط واجب می‌شود: اول بلوغ "
           "و کامل شدن عقل.")
    assert b > a, (a, b)


def test_facet_terms_from_failures():
    assert "استطاعت" in _missing_facet_terms(
        "شرایط وجوب حج چیست؟", ["facet_missing:استطاعت|مستطیع"],
        "حج واجب است")
    assert "حرام" in _missing_facet_terms(
        "حکم ربا و سود بانکی چیست؟", ["ruling_missing"],
        "ربا در گندم نیست")
    assert "مثقال" in _missing_facet_terms(
        "قیمت طلا و زکات آن چگونه محاسبه می‌شود؟",
        ["quantity_missing"], "زکات طلا واجب است")


def test_qa_prefix_cross_reference_not_question():
    ch = Chunk(chunk_id="x2", source_id="s2",
               title="پیوست سوم: در پاسخ پرسش ۱۵۰",
               author="", source_type="pdf", uri="", page=1,
               section="", text="الفهرس", chunk_index=3)
    assert qa_prefix(ch) == ""


def test_qa_prefix_heading_first():
    ch = Chunk(chunk_id="x3", source_id="s3", title="کتاب نمونه",
               author="", source_type="pdf", uri="", page=1,
               section="پرسش ۱۲: حکم خوردن میگو چیست؟",
               text="خوردن میگو جایز است.", chunk_index=5)
    assert qa_prefix(ch).startswith("پرسش ۱۲")


if __name__ == "__main__":
    for _n, _f in sorted(list(globals().items())):
        if _n.startswith("test_"):
            _f(); print(_n, "ok")
    print("test_v161 ok")
