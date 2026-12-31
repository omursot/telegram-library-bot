"""v164: prune never restores secondary; garbled Arabic and
duplicate body sentences dropped; contents entries secondary."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.answer import _secondary_sentence, _prune_secondary


def test_thin_clean_body_not_unpruned():
    q = "تفسیر سوره کوثر چیست و کوثر یعنی چه؟"
    ans = ("بر اساس منابع: هر دو حادثه اتفاق افتاد و مدارک نیز "
           "موجود است [۲]. وی همچنین گفت: شارون که در آن زمان "
           "نخست‌وزیر اسرائیل بود باید هلاک شود [۱]. بعد از این "
           "قسمت، کورانی دیگر در شبکۀ الکوثر حضور نیافت و شارون "
           "به کما رفت و هلاک شد [۱].")
    out = _prune_secondary(q, ans)
    assert "شارون" not in out and "کورانی" not in out


def test_garbled_arabic_secondary():
    assert _secondary_sentence(
        "تفسیر سوره نصر چیست و نصر یعنی چه؟",
        "«للنيب ا٤بوعود النصر من السورة عليو تشتمل ما إذل إشارة» [۴].")


def test_contents_entry_secondary():
    assert _secondary_sentence(
        "در کتاب از تبار مهر درباره تواضع چه خاطره‌ای آمده است؟",
        "سید طالب صافی، ۱ خاطره [۳]؛")


def test_duplicate_sentence_dropped():
    q = "تفسیر سوره نصر چیست و نصر یعنی چه؟"
    sent = "نصر یعنی یاری و پیروزی خدا و فتح نزدیک است [۱]."
    out = _prune_secondary(q, "بر اساس منابع: " + sent + " " + sent +
                           " شارون نخست‌وزیر اسرائیل بود [۲].")
    assert out.count("نصر یعنی") == 1 and "شارون" not in out
