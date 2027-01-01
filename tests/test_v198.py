"""v198 heads: quantity nisab/equivalence vs recipient/density/
impurity, definition must define asked topic, comparison head,
bare ordinal item in conditions."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def _better(q, good, bad):
    assert A._direct_head_score(q, good) > \
        A._direct_head_score(q, bad), (
            A._direct_head_score(q, good),
            A._direct_head_score(q, bad))


def test_kr_equivalence_head():
    _better("آب کر چقدر است؟",
            "آب کر: معادل 457 لیتر است یا آبی که طول و عرض و "
            "عمق آن هرکدام سه وجب باشد [۱].",
            "اگر چگالی آب مشخص نباشد معادل یک کیلوگرم یک لیتر "
            "محاسبه می‌شود [۱].")


def test_zakat_nisab_head():
    _better("زکات گندم چقدر است؟",
            "شرایط وجوب زکات: رسیدن به حدنصاب (850 کیلوگرم) و "
            "بر مقدار کمتر از آن زکات واجب نمی‌شود [۱].",
            "اگر امام زکات را درخواست کند واجب است آن را به "
            "امام بپردازند [۱].")


def test_khums_ordinal_not_head():
    _better("شرایط وجوب خمس چیست؟",
            "گذشتن یک سال برای خارج کردن خمس غنیمت در نظر "
            "گرفته نمی‌شود و خمس غنیمت به محض به دست آوردن آن "
            "واجب می‌گردد [۱].",
            "دوم : در هیچ یک از مواردی که خمس در آنها واجب "
            "است گذشتن یک سال بر آن مال شرط نیست [۱].")


def test_khol_definition_anchor():
    _better("طلاق خلع چیست؟",
            "اگر زن در برابر پرداخت چیزی به مرد درخواست خلع "
            "کند و مرد او را طلاق دهد، طلاق بائن صورت میگیرد "
            "[۱].",
            "در مبارات جدایی با صیغۀ طلاق جاری می‌شود، ولی در "
            "خلع اینگونه نیست [۱].")
    _better("طلاق خلع چیست؟",
            "خلع عبارت است از طلاق دادن در برابر دریافت عوض "
            "همراه با تنفر زن [۱].",
            "رات عبارت است از طلاق دادن در برابر دریافت عوض "
            "همراه با تنفر دو طرف [۱].")
