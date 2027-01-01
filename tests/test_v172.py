import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_quoted_verse_rare_exclusion():
    from app.answer import _sentence_qualifies_raw
    q = "معنای امانت در آیه «إنا عرضنا الأمانة» چیست؟"
    assert _sentence_qualifies_raw(
        q, "امانت، امامت و ولایت ولیّ خدا است.")


def test_syn_match_arabic_script():
    from app.answer import _syn_match
    assert _syn_match("سوره الفیل درباره سپاه حبشه است.", ["الفيل"])


def test_other_kafara_amount_shape_glyph_split():
    from app.answer import _secondary_sentence
    assert _secondary_sentence(
        "حکم غیبت کردن چیست و کفاره آن چیست؟",
        "و کفارۀ آن نیز به صورت اختیاری از میان سه ویژگی کفاره است (آزاد کردن بنده، دو ماه روز ۀ پیاپی، یا اطعام شصت مسکین).")


def test_generic_prayer_conditions_named_prayer_secondary():
    from app.answer import _secondary_sentence
    assert _secondary_sentence(
        "شرایط صحت نماز چیست؟",
        "قضای نماز: قضای نماز واجبی که زمان آن گذشته است، واجب است.")
    assert not _secondary_sentence(
        "شرایط صحت نماز چیست؟",
        "شرایط صحت نماز طهارت و استقبال قبله و ستر عورت و وقت است.")


def test_surah_meaning_expansions_front():
    from app.answer import _synonym_expansions
    out = _synonym_expansions(
        "سوره فیل درباره چه حادثه‌ای است و معنای آیات آن چیست؟")
    assert out and "تفسیر سوره فیل" in out[:3]


def test_moqaddamat_enumeration():
    from app.answer import _conditions_enumeration, _secondary_sentence
    assert _conditions_enumeration(
        "شرایط صحت نماز چیست؟",
        "مقدمات نماز هفت مورد است: تعداد نمازها، وقت نمازها، قبله، لباس نمازگزار، مکان نماز، آنچه سجده بر آن صحیح است، اذان و اقامه.")
    assert not _secondary_sentence(
        "شرایط صحت نماز چیست؟",
        "مقدمات نماز هفت مورد است: تعداد نمازها، وقت نمازها، قبله، لباس نمازگزار، مکان نماز، اذان و اقامه.")
