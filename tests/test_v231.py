"""v231 complete-inline-enum no-pad, prefixed ordinal penalty,
list-marker head, furniture secondary (logic 299)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

NAMAZ = ("مقدمات نماز هفت مورد است: تعداد نمازها، وقت نمازها، "
         "قبله، لباس نمازگزار، مکان نماز، آنچه سجده بر آن "
         "صحیح است، اذان و اقامه [۱].")
SAFAR = ("شرایط سفر سفری که در آن نماز شکسته میشود، شش شرط "
         "دارد که عبارت اند از: اعتبار مسافت، قصد طی کردن "
         "مسافت، سفرش را با اقامت در میان سفر قطع کنند، سفر "
         "مجاز باشد (حرام نباشد)، سفرش بیش از حضورش نباشد، "
         "شکستن پس از مخفی شدن اذان باشد [۱].")


def test_complete_inline_enumeration():
    assert A._complete_inline_enumeration(
        "شرایط صحت نماز چیست؟", NAMAZ) == 7
    assert A._complete_inline_enumeration(
        "شرایط روزه در سفر چیست؟", SAFAR) == 6
    # truncated list / opener alone / unqualified section list
    assert A._complete_inline_enumeration(
        "شرایط صحت نماز چیست؟",
        "مقدمات نماز هفت مورد است: تعداد نمازها، وقت نمازها، "
        "قبله [۱].") == 0
    assert A._complete_inline_enumeration(
        "شرایط وجوب خمس چیست؟",
        "آنچه به آن خمس تعلق می‌گیرد، که شامل هفت مورد است "
        "[۱]:") == 0
    assert A._complete_inline_enumeration(
        "شرایط نذر چیست؟",
        "دو شرط دارد: شرط اول: کامل بودن عقل؛ شرط دوم: "
        "آزاد بودن [۱].") == 0


def test_prefixed_ordinal_item_penalty():
    q = "حکم روزه در سفر چیست؟"
    item = ("شرط ششم: مسافر تا زمانی که صدای اذان شهر را "
            "می شوند جایز نیست نمازش را بشکند، یا روزه اش "
            "را افطار کند")
    ruling = ("روزۀ مسافری که باید نماز را شکسته بخواند با "
              "علم به حکم در ماه رمضان صحیح نیست و باید آن "
              "را قضا کند")
    assert A._direct_head_score(q, item) < 0
    assert A._direct_head_score(q, ruling) > \
        A._direct_head_score(q, item) + 10


def test_furniture_secondary():
    q = "شرایط روزه در سفر چیست؟"
    assert A._secondary_sentence(
        q, "کتاب نماز دارای چند فصل اصلی است: مقدمات نماز، "
           "افعال نماز، مبطلات نماز، نماز مسافر")
    assert A._secondary_sentence(
        q, "ر.ک: نماز مسافر (مترجم) (۳۶۸) - یعنی خوابیده و "
           "تا بعد از اذان ظهر روز بعد بیدار نشده باشد")
    assert A._secondary_sentence(
        "حکم روزه در سفر چیست؟",
        "باید در سفر نمازشان را کامل بخوانند باید روزه هم "
        "بگیرند، و که آنان چهببارم: اینها افراد کثیر السفر "
        "هستند")
    # controls
    assert not A._secondary_sentence(
        q, "در فصل نماز مسافر آمده است که مسافر باید نماز "
           "را شکسته بخواند و روزه را افطار کند")
    assert not A._secondary_sentence(
        q, "مسافر باید روزه را افطار کند (ر.ک: نماز مسافر) "
           "و نماز را شکسته بخواند")
    assert not A._secondary_sentence(q, SAFAR)


def test_logic_version():
    assert A._ANSWER_LOGIC_VERSION == 299
