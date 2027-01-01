"""v200: quantity supplement amount-shape gate (exception
boost never fills it), nisab-tax head, conditional
purification case never heads, علت نزول surah expansion."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_nisab_sentence_outscores_recipient():
    q = "زکات گندم چقدر است؟"
    good = "شرایط وجوب زکات: رسیدن به حدنصاب (850 کیلوگرم) [۱]."
    bad = ("با وجود مستحق، جایز نیست زکات را به غیر مستحق "
           "بپردازد و اگر یکی از این موارد را مرتکب شود "
           "گناه کرده و ضامن است [۱].")
    assert A._direct_head_score(q, good) > \
        A._direct_head_score(q, bad)


def test_conditional_purification_not_head():
    q = "آب کر چقدر است؟"
    good = ("آب کر: معادل 457 لیتر است یا آبی که طول و عرض "
            "و عمق آن هرکدام سه وجب باشد [۱].")
    bad = ("و اگر تغییر به‌وجود‌آمده در آن از بین نرفت، "
           "باید یک حجم آب کر دیگر بر آن افزود [۱].")
    assert A._direct_head_score(q, good) > \
        A._direct_head_score(q, bad)


def test_equivalence_numeral_heads():
    q = "آب کر چقدر است؟"
    ans = ("بر اساس منابع: در غیر این صورت یک بار دیگر آب "
           "کر به آن می‌افزاییم تا تغییر از بین برود [۱]. "
           "آب کر: معادل 457 لیتر است یا آبی که طول و عرض "
           "و عمق آن هرکدام سه وجب باشد [۲].")
    out = A._head_direct_first(q, ans)
    assert "معادل 457" in out.split(".")[0], out
