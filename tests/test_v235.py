"""v235 fresh: زلزله homonym, غسل method head, author meta (logic 303)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_author_meta_singular_future():
    assert A._AUTHOR_META_RE.search("جزئیات مفصلی دارند که اکنون وقتش نرسیده و بیان خواهم کرد.")
    assert A._drop_author_meta_sentences(
        "موسیقی حرام است [۱]. اکنون وقتش نرسیده و بیان خواهم کرد [۲]. گوش دادن جایز نیست [۳].") \
        == "موسیقی حرام است [۱]. گوش دادن جایز نیست [۳]."

def test_method_intent_general():
    assert A._method_intent("غسل جنابت چگونه است؟")
    assert A._method_intent("وضو چگونه است؟")
    assert not A._method_intent("چگونه یمانی را بشناسیم؟")
    assert not A._method_intent("حکم غسل جنابت چیست؟")

def test_method_shape_heads():
    q = "غسل جنابت چگونه است؟"
    method = "چگونگی غسل کردن: پنج چیز در غسل واجب است: نیت و شستن پوست بدن."
    cond = "اگر نیت کرده باشد که این غسل فقط به‌سبب جنابت باشد، طهارت باطل است."
    assert A._direct_head_score(q, method) > A._direct_head_score(q, cond)

def test_zalzale_event_secondary():
    q = "تفسیر سوره زلزله چیست؟"
    assert A._secondary_sentence(q, "زلزله و عذاب الهی در تهران این روزها شاهد زلزله‌های زیادی هستیم.")
    assert A._secondary_sentence(q, "هارون از حضرت فاطمه نقل می‌کند: در زمان ابوبکر زلزله‌ای آمد.")
    assert "زلزله" not in A._MEANING_VOCAB
