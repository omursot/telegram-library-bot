"""v175: مقدمات نماز trace — grounding numeral spec, named-prayer
secondary for generic شرایط نماز, footnote prefix strip."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

Q = "شرایط صحت نماز چیست؟"

def test_named_prayer_secondary_despite_conditions_vocab():
    from app.answer import _secondary_sentence
    assert _secondary_sentence(Q, "طهارت در نماز میت شرط نیست.")
    assert _secondary_sentence(
        Q, "واجب: نیت، روبه قبله بودن و قرار دادن سر میت در سمت راست نمازگزار.")
    assert _secondary_sentence(
        Q, "نماز فاطمه دو رکعت است که در رکعت اول یک مرتبه حمد خوانده میشود.")
    # generic enumeration is NOT secondary
    assert not _secondary_sentence(
        Q, "مقدمات نماز هفت مورد است: تعداد نمازها، وقت نمازها، قبله، لباس نمازگزار، مکان نماز، آنچه سجده بر آن صحیح است، اذان و اقامه.")
    # asked named prayer stays
    assert not _secondary_sentence(
        "شرایط نماز جمعه چیست؟",
        "نماز جمعه با حضور امام و شرایط آن واجب می‌شود و طهارت شرط است.")

def test_footnote_prefix_stripped():
    from app.answer import _clean_answer_text
    out = _clean_answer_text(
        "بر اساس منابع: (احکام الشریعه بین السائل و المجیب جزء دوم، صلاة: ص 7) (148) - "
        "مقدمات نماز هفت مورد است: تعداد نمازها، وقت نمازها، قبله، لباس نمازگزار، "
        "مکان نماز، آنچه سجده بر آن صحیح است، اذان و اقامه. [۱]")
    assert "مقدمات نماز هفت مورد" in out, out
    assert "الشریعه" not in out, out

def test_body_directness_prune():
    from app.answer import _prune_secondary
    ans = ("بر اساس منابع: مقدمات نماز هفت مورد است: تعداد نمازها، وقت نمازها، "
           "قبله، لباس نمازگزار، مکان نماز، آنچه سجده بر آن صحیح است، اذان و اقامه [۱]. "
           "خداوند به شما بهترین پاداش را بدهد [۲]. "
           "در تیمم، طهارت اعضای تیمم شرط است [۳]. "
           "چون صحت نماز متوقف بر امور دیگری است [۴].")
    out = _prune_secondary(Q, ans)
    assert "مقدمات نماز هفت مورد" in out, out
    assert "بهترین پاداش" not in out, out
    assert "تیمم" not in out, out
