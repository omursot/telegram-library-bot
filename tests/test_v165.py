import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.answer import _secondary_sentence

def test_stock_example_secondary():
    assert _secondary_sentence("شرایط توبه واقعی چیست؟",
        "بالاتر از قیمت واقعی‌اش مثلا حدود ۱۵ دلار برآورد شده و قرارداد فروش سهام آغاز می‌شود.")

def test_opinion_survey_secondary():
    assert _secondary_sentence("داستان حضرت یونس چیست؟",
        "با ملاحظه کلام مفسرین درمی‌یابیم زنده بودن یونس قطعی نشده است.")

def test_other_conditions_secondary():
    assert _secondary_sentence("شرایط صحت نماز چیست؟",
        "هنگام نیت باید تمام شرایط صحت روزه برقرار باشد.")
