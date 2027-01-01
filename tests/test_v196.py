"""v196: surah synonym expansions front (فلق pool), surah-
narrative secondary (نصر head), مسئلۀ-split prune (نذر body),
extractive Arabic translated in place."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_falaq_synonym_expansions_front():
    ex = A._synonym_expansions("تفسیر سوره فلق چیست؟")
    assert "سوره فلق دفع حسد" in ex[:5]
    assert "سوره فلق معوذتین" in ex[:5]


def test_nasr_narrative_secondary():
    q = "تفسیر سوره نصر چیست؟"
    assert A._secondary_sentence(
        q, "خداوند بنده ستبری را بر آن برمی گزیند که اصل و "
           "نسبش مجهول است و نصر و پیروزی با اوست [۱].")
    # direct Arabic surah sentence stays (translated in place)
    assert not A._secondary_sentence(
        q, "إذ نزلت عليه سورة النصر: فسبح بحمد ربك "
           "واستعد للقاء الله [۲].")
    # surah name as subject is tafsir
    assert not A._secondary_sentence(
        "تفسیر سوره کوثر چیست؟",
        "کوثر نهری در بهشت است که خداوند به پیامبر عطا "
        "کرده است [۱].")


def test_masala_split_prune():
    q = "شرایط صحت نذر چیست؟"
    body = ("بر اساس منابع: اگر در هنگام نذر شرط کند که هر "
            "وقت خواست نذر را بر هم بزند می‌تواند چنین کند "
            "و قضا ندارد [۱]. اگر دینی به گردن او باشد بین "
            "دین و اجرت‌المثل حج تقسیم می‌شود [۲]. مسئلۀ "
            "دوم: حج از نزدیک‌ترین مکان قضا می‌شود [۲]. "
            "مسئلۀ چهارم: بودن محرم همراه زن برای حج الزامی "
            "نیست [۳].")
    out = A._prune_secondary(q, body)
    assert "نزدیک‌ترین مکان" not in out
    assert "محرم همراه زن" not in out
    assert "نذر را بر هم بزند" in out
