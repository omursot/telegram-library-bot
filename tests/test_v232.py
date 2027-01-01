"""v232 neighbour-enum subject, promotion replaces twin,
final near-dup dedupe, ordinal sequence symmetry (logic 300)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

NAZR = ("دو شرط دارد: شرط اول: کامل بودن عقل؛ پس نذر کودک "
        "یا دیوانه صحیح نیست. شرط دوم: آزاد بودن؛ پس نذر "
        "برده فقط با اجازۀ مولایش صحیح است و حج بر او واجب "
        "است اگر نذر کند که به حج برود [۱].")
HAJJ = ("حجة الاسلام با وجود پنج شرط واجب می‌شود: اول: "
        "بلوغ، دوم: عقل، سوم: آزادی، چهارم: استطاعت، "
        "پنجم: اسلام [۱].")


def test_neighbour_enum_subject():
    # elided-subject نذر list is not حج conditions
    assert not A._conditions_enumeration(
        "شرایط وجوب حج چیست؟", NAZR)
    # same block IS the نذر answer
    assert A._conditions_enumeration("شرایط نذر چیست؟", NAZR)
    # qualified opener keeps its topic
    assert A._conditions_enumeration(
        "شرایط وجوب حج چیست؟", HAJJ)


def test_final_near_dup_dedupe():
    full = ("شرط دوم: ایمان به خداوند متعال و فرستاده اش و "
            "امامان و مهدیون روزۀ کافر به خدا، پیامبر یا "
            "امامان یا مهدیون صحیح نیست [۱].")
    trunc = ("شرط دوم: ایمان به خداوند متعال و فرستاده اش و "
             "امامان و مهدیون روزۀ کافر به خدا پیامبر [۲].")
    out = A._dedupe_final_sentences(
        "بر اساس منابع: " + full + " " + trunc)
    assert out.count("شرط دوم") == 1
    assert "صحیح نیست" in out
    # distinct ordinal items survive
    first = "شرط اول: عاقل بودن روزه از طرف دیوانه صحیح نیست [۱]."
    out2 = A._dedupe_final_sentences(
        "بر اساس منابع: " + first + " " + full)
    assert "شرط اول" in out2 and "شرط دوم" in out2


def test_logic_version():
    assert A._ANSWER_LOGIC_VERSION == 300
