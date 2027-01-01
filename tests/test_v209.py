"""v209: asker-voice quote not body/head, verse-content
tafsir stays, conditions requirement head + specific-case."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_asker_quote_secondary():
    q = "تفسیر سوره عصر چیست؟"
    quote = ("در کتاب متشابهات در تفسیر سوره‌ی عصر شما "
             "فرموده‌ای: انسان علی بن ابی‌طالب است و در خسران است")
    answer = "انسان علی بن ابی طالب است و او در خسران است نسبت به رسول الله"
    assert A._secondary_sentence(q, quote)
    assert not A._secondary_sentence(q, answer)
    assert A._direct_head_score(q, answer) > A._direct_head_score(q, quote)

def test_conditions_requirement_head():
    q = "شرایط صحت عقد ازدواج چیست؟"
    req = "در عقد ازدواج حضور دو شاهد شرط است و یا آنکه ازدواج مشهور گردد"
    detail = "لازم نیست حتما لفظ ایجاب پیش از پذیرفتن گفته شود بلکه صحیح است"
    case = "اگر یکی از زوجین قبل از نزدیکی مرتد شود عقد ازدواج فسخ می‌شود"
    assert A._direct_head_score(q, req) > A._direct_head_score(q, detail)
    assert A._secondary_sentence(q, case)
    assert not A._secondary_sentence(
        "اگر یکی از زوجین مرتد شود عقد چه می‌شود؟", case)
