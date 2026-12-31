"""v163: collapse guard never restores secondary; other-surah/
other-prayer/example/opinion/contents secondary."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.answer import _secondary_sentence, _prune_secondary


def test_other_surah_secondary():
    q = "تفسیر سوره ماعون چیست و ماعون یعنی چه؟"
    assert _secondary_sentence(
        q, "در کتاب متشابهات در تفسیر سوره‌ی عصر شما فرموده‌ای "
           "انسان علی بن ابی‌طالب است.")
    assert not _secondary_sentence(
        q, "ماعون یعنی یاری رساندن و سوره ماعون از یتیم و "
           "مسکین سخن می‌گوید.")


def test_other_prayer_secondary():
    q = "نماز جعفر طیار چند رکعت است و فضیلت آن چیست؟"
    assert _secondary_sentence(
        q, "نماز شب، هشت رکعت است به اضافۀ دو رکعت شفع و یک "
           "رکعت وتر.")
    assert not _secondary_sentence(
        q, "نماز جعفر طیار چهار رکعت است و تسبیحات دارد.")


def test_example_and_opinion_secondary():
    assert _secondary_sentence(
        "شرایط توبه واقعی چیست؟",
        "بهعنوان مثال اگر سرمایه گذاری تصور کند سهام شرکت س "
        "بالاتر از قیمت واقعی‌اش است.")
    assert _secondary_sentence(
        "داستان حضرت یونس و ماهی در قرآن چیست؟",
        "نظر دوم: تعدادی از مفسرین مانند فخر رازی صحرا را به "
        "قیامت معنا کرده‌اند.")


def test_contents_list_secondary():
    q = "در کتاب از تبار مهر درباره تواضع چه خاطره‌ای آمده است؟"
    assert _secondary_sentence(
        q, "سید طالب صافی، ۱ خاطره؛ شیخ جهاد اسدی، ۱ خاطره؛ "
           "شیخ احمد خالدی، ۱ خاطره.")


def test_collapse_guard_no_secondary_restore():
    q = "تفسیر سوره کوثر چیست و کوثر یعنی چه؟"
    ans = ("بر اساس منابع: کوثر یعنی خیر کثیر و نهر بهشتی است "
           "و مراد از آن فاطمه است [۱]. بعد از این قسمت، "
           "کورانی دیگر در شبکۀ الکوثر حضور نیافت و شارون به "
           "کما رفت و هلاک شد [۲]. مستندات ضبط‌شده در سایت ما "
           "قرار دارد و این از یک جهت نشانه است [۲]. آنچه "
           "اتفاق افتاد این بود که او در شبکۀ ایرانی الکوثر "
           "برنامه داشت [۱].")
    out = _prune_secondary(q, ans)
    assert "شارون" not in out and "کورانی" not in out
