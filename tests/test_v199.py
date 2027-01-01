"""v199: nisab-tax + surah sabab-nuzul expansions front,
density footnote never heads a quantity question."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_nisab_expansions_front():
    ex = A._synonym_expansions("زکات گندم چقدر است؟")
    assert ex and "نصاب" in ex[0] and "گندم" in ex[0], ex[:3]


def test_surah_sabab_expansion():
    ex = A._synonym_expansions("تفسیر سوره مسد چیست؟")
    assert any("سبب نزول" in e and "مسد" in e for e in ex[:3]), ex[:3]


def test_density_footnote_not_head():
    q = "آب کر چقدر است؟"
    good = "آب کر: معادل 457 لیتر است یا آبی که طول و عرض و عمق آن هرکدام سه وجب باشد [۱]."
    bad = "اگر چگالی آب مشخص نباشد معادل یکای آن یعنی یک کیلوگرم معادل یک لیتر محاسبه می‌شود [۱]."
    assert A._direct_head_score(q, good) > A._direct_head_score(q, bad)
