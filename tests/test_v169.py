"""v169: primary-topic anchor + topic-first supplement + homonym/garble."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_primary_topic_anchor():
    from app.answer import _primary_topic_anchor
    assert _primary_topic_anchor("حکم غیبت کردن چیست و کفاره آن چیست؟") == "غیبت"
    assert _primary_topic_anchor("حکم ربا و سود بانکی چیست؟") == "ربا"
    assert _primary_topic_anchor("تفسیر سوره قدر چیست و شب قدر چه فضیلتی دارد؟") == "قدر"
    assert _primary_topic_anchor("حکم دست دادن مرد با زن نامحرم چیست؟") == "مصافحه"
    assert _primary_topic_anchor("شرایط صحت نماز چیست؟") == "نماز"
    assert _primary_topic_anchor("شرایط توبه واقعی چیست و چگونه باید توبه کرد؟") == "توبه"
    assert _primary_topic_anchor("حکم وقف چیست و شرایط صحت وقف چه چیزهایی است؟") == "وقف"
    assert _primary_topic_anchor("حکم خوردن گوشت خرگوش چیست؟") == "خرگوش"
    assert _primary_topic_anchor("نماز غفیله چند رکعت است؟") == "غفیله"


def test_riba_direct_outscores_bank_account():
    from app.answer import _direct_head_score
    q = "حکم ربا و سود بانکی چیست؟"
    bank = "شما می‌توانی آن را از طریق حساب‌های بانکی که برای این موضوع در نظر گرفته شده است به برخی از مؤمنانی که در این حوزه مسئول هستند برسانی."
    direct = "اگر پولی را قرض دهد و بر قرض‌گیرنده واجب کند که پول را به همراه زیادی [آن] برگرداند، این زیادی رباست."
    assert _direct_head_score(q, direct) > _direct_head_score(q, bank)


def test_qadr_direct_outscores_imamat():
    from app.answer import _direct_head_score
    q = "تفسیر سوره قدر چیست و شب قدر چه فضیلتی دارد؟"
    imamat = "امامت مقامی است که خداوند پس از نبوت و خلت، به عنوان مرتبه‌ای سوم و فضیلتی عظیم به ابراهیم خلیل علیه السلام عطا کرد."
    direct = "ایشان فرمود: در تفسیر سورۀ قدر ذکر شده است که فاطمه همان قدر است."
    assert _direct_head_score(q, direct) > _direct_head_score(q, imamat)


def test_garble_and_homonym_secondary():
    from app.answer import _secondary_sentence
    assert _secondary_sentence(
        "شرایط صحت نماز چیست؟",
        "اگر تعداد نفرات و سایر شرایط کامل ]نیمروز[ هنگام زوالشود، اقامۀ نماز بر این امام واجب خواهد بود.")
    assert _secondary_sentence(
        "تفسیر سوره همزه چیست و همزه و لمزه یعنی چه؟",
        "مثل : « جبریل » با کسرۀ جیم و بدون همزه ، و نیز با فتحهدار کردن آن.")
    assert _secondary_sentence(
        "شرایط توبه واقعی چیست؟",
        "احتمال یک رخداد به وسیلهی مربع عددی که تابع موج شرودینگر نامیده میشود، بیان میشود.")
    assert _secondary_sentence(
        "تفسیر سوره فیل چیست و اصحاب فیل چه کسانی بودند؟",
        "مگر در دو سوره‌ی الضحی و الم نشرح، و سوره‌ی فیل و لایلاف.")


def test_topic_missing_terms_primary_first():
    from app.answer import _missing_facet_terms
    terms = _missing_facet_terms(
        "حکم غیبت کردن چیست و کفاره آن چیست؟",
        ["topic_missing", "kafara_missing", "head_missing"], "")
    assert terms[:2] == ["غیبت", "استغفار"] or terms[0] == "غیبت", terms


def test_expansions_primary_first():
    from app.answer import _synonym_expansions
    ex = _synonym_expansions("حکم ربا و سود بانکی چیست؟")
    assert ex and "ربا" in ex[0], ex
    ex2 = _synonym_expansions("شرایط توبه واقعی چیست و چگونه باید توبه کرد؟")
    assert not any("واقعی" in e for e in ex2[:4]), ex2
    ex3 = _synonym_expansions("حکم وقف چیست و شرایط صحت وقف چه چیزهایی است؟")
    assert not any("چیزهایی" in e for e in ex3[:4]), ex3
