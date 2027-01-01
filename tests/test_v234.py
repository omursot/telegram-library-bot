"""v234 وجوب روزه/نیابت/عقد heads (logic 302)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_neighbour_guard_asked_act_glued():
    s = ("نیابت سه شرط دارد: مسلمان‌بودن، کامل‌بودن عقل، "
         "حج واجب بر ذمه نداشتن و در احرام نیز چنین است.")
    assert A._conditions_enumeration("شرایط نیابت حج چیست؟", s)
    # unasked neighbour still rejected under حج question
    assert not A._conditions_enumeration(
        "شرایط وجوب حج چیست؟", s)


def test_homonym_niyabat_ame_secondary():
    s = ("روی سخن ما در اینجا دربارۀ نیابت عامه ای است که "
         "فقها برای فقیه جامع الشرایط اثبات میکنند.")
    assert A._secondary_sentence("شرایط نیابت حج چیست؟", s)
    assert not A._secondary_sentence("نیابت عامه فقها چیست؟", s)


def test_modifier_facet_not_carrying():
    s = "اگر هر وقت مستطیع شد حج بر او واجب می‌شود."
    assert not A._facet_carrying("شرایط نیابت حج چیست؟", s)
    assert A._facet_carrying("شرایط وجوب حج چیست؟", s)


def test_conditions_expansions_source_phrasings_front():
    ex = A._synonym_expansions("شرایط نیابت حج چیست؟")
    assert "نیابت صحیح است" in ex[:5], ex[:6]
    assert "نیابت شرط دارد" in ex[:5], ex[:6]


def test_nested_facet_head_demoted():
    q = "شرایط صحت عقد ازدواج چیست؟"
    velayat = ("در عقد ازدواج هیچ کس بر دیگری ولایت ندارد "
               "و برای ولایت داشتن ایمان و عدالت شرط است.")
    shahed = ("در عقد ازدواج، حضور دو شاهد شرط است و یا "
              "آنکه ازدواج مشهور گردد.")
    assert A._direct_head_score(q, shahed) > \
        A._direct_head_score(q, velayat)


def test_scattered_ordinal_never_heads():
    q = "شرایط صحت عقد ازدواج چیست؟"
    item = "چهارم: شرط کردن حق فسخ در عقد تنها در مهریه صحیح است."
    shahed = "در عقد ازدواج، حضور دو شاهد شرط است."
    assert A._direct_head_score(q, shahed) > \
        A._direct_head_score(q, item)


def test_separated_opener_count():
    p = ("برای این که روزه واجب شود باید هفت شرط در او "
         "محقق شود و این شرایط عبارت اند از:")
    assert A._enum_opener_count(p) == 7


def test_incomplete_stated_run():
    final = ("بر اساس منابع: شرایط لازم برای وجوب روزه باید "
             "هفت شرط در او محقق شود [۱]. اول: عاقل بودن "
             "[۱]. شرط دوم: ایمان [۲]. سوم: سفر [۳]. "
             "چهارم: منطقه [۴]. پنجم: منطقه [۴]. ششم: "
             "مشروعیت [۴].")
    assert A._enum_incomplete_stated(
        "شرایط وجوب روزه چیست؟", final)
    complete = ("بر اساس منابع: شرایط لازم برای وجوب روزه "
                "[۱]: شرط اول: بلوغ [۱]. شرط دوم: عقل [۱]. "
                "شرط سوم: سلامت [۲]. شرط چهارم: اقامت [۳]. "
                "شرط پنجم: حکم مقیم [۳]. شرط ششم: پاک بودن "
                "از حیض [۴]. شرط هفتم: پاک بودن از نفاس [۴].")
    assert not A._enum_incomplete_stated(
        "شرایط وجوب روزه چیست؟", complete)


def test_logic_version():
    assert A._ANSWER_LOGIC_VERSION == 302
