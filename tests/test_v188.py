"""v188: prim-bound ruling qualifies despite homonym df,
generic استغفار medium is other-kafara, supplement seam
exemption for verified-clean direct meaning sentence."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_hokm_ghibat_qualifies():
    q = "حکم غیبت چیست؟"
    s = "پاسخ: غیبت حرام است و منظور، یاد کردن عیب پنهان مؤمن در غیابش می‌باشد."
    assert A._sentence_qualifies(q, s)

def test_generic_istighfar_other_kafara():
    q = "کفاره غیبت چیست؟"
    s = "اگر کفاره‌اش را بدهد پس از ادا کردن دیگر چیزی بر عهده‌اش نیست، حتی اگر کفارۀ او استغفار بوده باشد."
    assert A._secondary_sentence(q, s)
    # topic-bound remedy stands
    assert not A._secondary_sentence(
        q, "مسئلة دوم: کفاره غیبت استغفار برای غیبت‌شونده است.")

def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 249
