"""v204: dream/vision narrative secondary for ruling/tafsir
questions, named-prayer-subtype conditions expansions,
catalog-list prefix strip. General shapes."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_dream_symbol_secondary_for_ruling():
    assert A._secondary_sentence(
        "حکم خوردن خرچنگ چیست؟",
        "خرچنگ: نمایان‌گر انسان منحرف از دین خداست که صفت "
        "حسادت را در خود دارد [۳].")
    assert A._secondary_sentence(
        "حکم خوردن خرچنگ چیست؟",
        "در یکی از سجده هایم موی سرم در حفرۀ آب فرو رفت و "
        "دیدم یک خرچنگ دریایی به موهای پیشانی‌ام چنگ "
        "انداخته است [۳].")

def test_vision_narrative_secondary_for_tafsir():
    assert A._secondary_sentence(
        "تفسیر سوره تکاثر چیست؟",
        "تمام آیات سورۀ تکاثر در پهنۀ آسمان نورانی نوشته "
        "شده بود و تلألؤ نورش چشمانم را نوازش می‌کرد [۱].")

def test_dream_kept_when_asked():
    assert not A._secondary_sentence(
        "تعبیر خواب خرچنگ چیست؟",
        "خرچنگ: نمایان‌گر انسان منحرف از دین خداست [۳].")
    assert not A._secondary_sentence(
        "خاطره‌ای از از تبار مهر بگو",
        "در خواب دیدم که نور چشمانم را نوازش می‌کرد [۱].")

def test_ruling_sentence_not_secondary():
    assert not A._secondary_sentence(
        "حکم خوردن خرچنگ چیست؟",
        "خوردن خرچنگ حرام است، أما خوردن روبیان جایز "
        "است [۲].")

def test_catalog_prefix_stripped():
    ans = ("بر اساس منابع: دوم: فهرست حیوانات خشکی که "
           "خوردنشان مکروه است حکم گورخر مکروه است [۱].")
    out = A._prune_secondary("حکم خوردن گوشت گورخر چیست؟", ans)
    assert out.startswith("بر اساس منابع: حکم گورخر مکروه")
    assert "فهرست" not in out

def test_conditions_facet_not_anchor():
    assert "جوب" not in A._anchor_tokens(
        "شرایط وجوب نماز جمعه چیست؟")
    assert "شرایط" not in A._anchor_tokens(
        "شرایط وجوب نماز جمعه چیست؟")

def test_garble_shattered_words():
    assert A._garble_fragment_sentence(
        "خوردن خرچنگ یا همان ی وان یح که ابو الجن بی ده ی "
        "نام یم شود حرام است [۵].")
    assert not A._garble_fragment_sentence(
        "خوردن خرچنگ حرام است [۱].")

def test_logic_version():
    assert A._garble_fragment_sentence(
        "خوردن خرچنگ یاهمان یونا یح کهابو الجنبی هدی نام "
        "یم شود حراماست [۱].")
    assert A._ANSWER_LOGIC_VERSION == 265
