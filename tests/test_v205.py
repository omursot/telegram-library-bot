"""v205: conditions enumeration gate (شرایط facet-dropped from
anchors made the bonus dead), conditions/method heads."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_hajj_enumeration_heads_over_gloss():
    q = "شرایط وجوب حج چیست؟"
    enum = ("حجة الاسلام با وجود پنج شرط واجب می‌شود: اول: "
            "بلوغ و کامل شدن عقل بر کودک و دیوانه واجب نیست")
    gloss = ("(۷۲)- استقرار حج بر ذمه یعنی فرد دارای تمام "
             "شرایط وجوب حج شده و حج بر او واجب گشته است")
    assert A._conditions_enumeration(q, enum)
    assert A._direct_head_score(q, enum) > \
        A._direct_head_score(q, gloss)

def test_jumuah_condition_heads_over_method():
    q = "شرایط وجوب نماز جمعه چیست؟"
    cond = ("در صورتی که امامی معین وجود نداشته باشد اقامۀ "
            "نماز جمعه مستحب است، و با وجود امامی که امام "
            "معصوم او را منصوب نموده باشد اقامۀ نماز جمعه "
            "واجب است")
    method = ("واجب است که ابتدا دو خطبه خوانده و بعد دو "
              "رکعت نماز جمعه اقامه شود")
    assert A._direct_head_score(q, cond) > \
        A._direct_head_score(q, method)

def test_sahw_not_head_of_conditions():
    q = "شرایط صحت نماز چیست؟"
    moq = ("مقدمات نماز هفت مورد است: طهارت، وقت، قبله، "
           "لباس، مکان، ستر عورت و اذان و اقامه")
    sahw = ("سَهو: اگر در یکی از ارکان نماز اخلال ایجاد "
            "شود باید نماز تکرار شود")
    assert A._conditions_enumeration(q, moq)
    assert A._direct_head_score(q, moq) > \
        A._direct_head_score(q, sahw)

def test_night_prayer_composition_heads_over_edge_case():
    q = "نماز شب چگونه خوانده می‌شود؟"
    comp = ("نماز شب هشت رکعت است، به اضافۀ دو رکعت شفع و "
            "یک رکعت وتر")
    edge = ("اگر اذان صبح شود و چهار رکعت از نماز شب را "
            "خوانده باشد، نماز‌های نافله بیش را به طور "
            "مختصر به پایان می‌رساند")
    assert A._direct_head_score(q, comp) > \
        A._direct_head_score(q, edge)
