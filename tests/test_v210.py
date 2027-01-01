"""v210: narrator-questioner, polemic opponent, امام جمعه
neighbour, surname ruling guard, definition anecdote head."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_narrator_questioner_secondary():
    q = "حکم وصیت برای وارث چیست؟"
    ask = "محمد بن مسلم گوید: از امام باقر در مورد وصیت برای وارث پرسیدم."
    ruling = "ایشان فرمود: وصیت برای وارث جایز است."
    assert A._secondary_sentence(q, ask)
    assert not A._secondary_sentence(q, ruling)

def test_polemic_opponent_secondary():
    q = "تفسیر سوره قریش"
    polemic = ("این گفته طبق آنچه علی مدن می‌گوید از دو نظر "
               "مخالف ظاهر آیه است")
    assert A._secondary_sentence(q, polemic)
    assert not A._secondary_sentence(
        "پاسخ شبهه علی مدن چیست؟", polemic)

def test_imam_jome_neighbour():
    q = "شرایط امام جمعه چیست؟"
    prayer = "نماز جمعه جز با شرایط زیر واجب نمی‌شود: اول وجود حاکم عادل"
    assert A._secondary_sentence(q, prayer)
    assert not A._secondary_sentence(
        "شرایط وجوب نماز جمعه چیست؟", prayer)

def test_definition_anecdote_head():
    q = "معنای تواضع چیست؟"
    anecdote = "سپس عیسی فرمود: نهال حکمت تنها با فروتنی و تواضع رشد می‌کند"
    definition = "تواضع به معنی فروتنی و خضوع در برابر حق است"
    assert A._direct_head_score(q, definition) > \
        A._direct_head_score(q, anecdote)

def test_conditions_subcase():
    q = "شرایط صحت عقد ازدواج چیست؟"
    case = "اول: کسی که از روی آگاهی با زنی که در عده است ازدواج کند عقدش باطل است"
    assert A._secondary_sentence(q, case)
