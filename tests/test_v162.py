"""v162: promo/bibliography/salutation secondary, virtue bound
to topic, Arabic/rare-absent/non-ruling heads, قضا/نصر facets."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.answer import (_secondary_sentence, _direct_head_score,
                        _missing_facet_terms, _clean_answer_text)


def test_promo_secondary():
    q = "تفسیر سوره نصر چیست و نصر یعنی چه؟"
    assert _secondary_sentence(
        q, "برای معرفت نسبت به حقایق قرآن حتما کتاب گزیده‌ای "
           "از تفسیر سوره فاتحه را مطالعه کنید.")
    assert not _secondary_sentence(
        q, "نصر یعنی یاری و فتح خدا که با آن دین کامل شد.")


def test_arabic_bibliography_secondary():
    q = "تفسیر سوره نصر چیست و نصر یعنی چه؟"
    assert _secondary_sentence(
        q, "بحر العلوم تفسير السمرقندي الناشر: دار الكتب "
           "العلمية سنة النشر 1413 هـ.")
    assert _secondary_sentence(
        q, "أبو النصر الجوهري صاحب كتاب صحاح اللغة.")


def test_virtue_other_prayer_secondary():
    q = "نماز شب چند رکعت است و چگونه خوانده می‌شود و فضیلت آن چیست؟"
    assert _secondary_sentence(
        q, "پس مرا بر عملی راهنمایی بفرما که فضیلت نماز جمعه "
           "در آن باشد تا به اهلم خبر دهم.")
    assert not _secondary_sentence(
        q, "فضیلت نماز شب بسیار است و ثواب آن بزرگ است.")


def test_salutation_preamble_secondary_and_head():
    q = "خوردن میگو چه حکمی دارد؟"
    s = ("آقا و مولای من، شنیده‌ام که شما جواز خوردن گوشت از "
         "بازارهای اسلامی را صادر کرده اید.")
    assert _secondary_sentence(q, s)
    assert _direct_head_score(q, "خوردن میگو جایز می‌باشد.") > \
        _direct_head_score(q, s)


def test_definition_fragment_secondary():
    q = "حکم خوردن ماهی بدون فلس چیست؟"
    assert _secondary_sentence(
        q, "تکه های سفت ایست که روی پوست ماهی را : فلس یا "
           "پولک می پوشاند.")
    assert not _secondary_sentence(
        q, "ماهی بدون فلس خوردنش حرام است.")


def test_arabic_head_below_persian():
    q = "تفسیر سوره نصر چیست و نصر یعنی چه؟"
    a = _direct_head_score(
        q, 'إذ نزلت عليه سورة النصر: "فسبح بحمد ربك" واستعد '
           'للقاء الله.')
    b = _direct_head_score(
        q, "نصر یعنی فتح و پیروزی و یاری خدا به پیامبرش.")
    assert b > a


def test_rare_absent_head_below_topic_head():
    q = "نماز قضا چگونه خوانده می‌شود و چه زمانی واجب است؟"
    a = _direct_head_score(
        q, "نماز شب، هشت رکعت است به اضافۀ دو رکعت شفع و یک "
           "رکعت وتر.")
    b = _direct_head_score(
        q, "هر نمازی که از انسان فوت شود قضای آن واجب است.")
    assert b > a


def test_virtue_missing_terms():
    q = "نماز شب چند رکعت است و چگونه خوانده می‌شود و فضیلت آن چیست؟"
    terms = _missing_facet_terms(q, ["virtue_missing"], "متن")
    assert "شفع" in terms and "وتر" in terms


def test_repeated_prefix_cleaned():
    out = _clean_answer_text(
        "بر اساس منابع: نصر یعنی فتح خدا است و یاری اوست. "
        "بر اساس منابع: این سوره در مدینه نازل شد و فتح مکه "
        "را خبر داد.")
    assert out.count("بر اساس منابع") <= 1
