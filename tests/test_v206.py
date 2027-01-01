"""v206: cache-replay None guard, head supplement after thin,
method questions supplement-eligible."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_method_intent():
    assert A._method_intent("نماز شب چگونه خوانده می‌شود؟")
    assert not A._method_intent("شرایط صحت نماز چیست؟")
    assert not A._method_intent("حکم خوردن گوشت خرگوش چیست؟")

def test_strong_head_direct():
    q = "نماز شب چگونه خوانده می‌شود؟"
    edge = ("بر اساس منابع: اگر اذان صبح شود و چهار رکعت از "
            "نماز شب را خوانده باشد، نماز‌های نافله بیش را "
            "به طور مختصر به پایان می‌رساند [۱].")
    comp = ("بر اساس منابع: نماز شب هشت رکعت است، به اضافۀ "
            "دو رکعت شفع و یک رکعت وتر [۱].")
    assert not A._final_head_direct(q, edge, strong=True)
    assert A._final_head_direct(q, comp, strong=True)

def test_conditions_enumeration_strong():
    q = "شرایط صحت نماز چیست؟"
    arkan = ("بر اساس منابع: و ارکان نماز پنج‌تا هستند: نیت، "
             "تکبیره‌الاحرام، قیام، رکوع و دو سجده [۱].")
    moq = ("بر اساس منابع: مقدمات نماز هفت مورد است: طهارت، "
           "وقت، قبله، لباس، مکان، ستر عورت و اذان و اقامه [۱].")
    assert not A._final_head_direct(q, arkan, strong=True)
    assert A._final_head_direct(q, moq, strong=True)

def test_narration_not_method_head():
    q = "نماز شب چگونه خوانده می‌شود؟"
    comp = ("نماز شب، هشت رکعت است، به اضافۀ دو رکعت شفع و "
            "یک رکعت وتر")
    narr = ("روایت شده است که هر‌کس قبل از نماز صبح بیدار "
            "شود و نماز وتر و نافلۀ نماز صبح که دو رکعت قبل "
            "از نماز صبح است را ادا کند، برایش نماز شب "
            "نوشته می‌شود")
    assert A._direct_head_score(q, comp) > \
        A._direct_head_score(q, narr) + 3
