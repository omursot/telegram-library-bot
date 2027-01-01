"""v201: همزه synonyms, food-ruling riding/narrative
secondary, conditions narrative secondary."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_hamza_synonyms():
    assert "حطمه" in A._SYNONYMS.get("همزه", []) or \
        any("حطم" in v for v in A._SYNONYMS.get("همزه", []))


def test_riding_not_food_body():
    q = "حکم خوردن گوشت اسب چیست؟"
    s = ("حکم سوار شدن بر دوچرخه، موتورسیکلت، اسب یا هر "
         "وسیلۀ دارای زین برای زن مکروه است [۱].")
    assert A._secondary_sentence(q, s)


def test_rhetorical_not_food_body():
    q = "حکم خوردن گوشت اسب چیست؟"
    s = ("فرق شما با آن جماعت رذل که خواستند بگویند اسب "
         "هم بر سینه‌اش تازاندیم، پس خدای حسین کجاست که "
         "نجاتش دهد از این مصیبت [۲]؟")
    assert A._secondary_sentence(q, s)


def test_eating_ruling_stays():
    q = "حکم خوردن گوشت اسب چیست؟"
    s = "خوردن گوشت اسب مکروه است [۱]."
    assert not A._secondary_sentence(q, s)


def test_conditions_narrative_secondary():
    q = "شرایط صحت نماز چیست؟"
    s = ("دو رکعت را به همین منوال خواند و در تشهد در "
         "حالت نشسته بود، وقتی از تشهد فارغ گردید سلام "
         "گفت و فرمود: «ای حماد این‌گونه نماز بگزار» [۵].")
    assert A._secondary_sentence(q, s)


def test_conditions_enumeration_stays():
    q = "شرایط صحت نماز چیست؟"
    s = ("مقدمات نماز هفت مورد است: وقت نمازها، قبله، "
         "لباس نمازگزار، مکان نماز، اذان و اقامه [۱].")
    assert not A._secondary_sentence(q, s)
