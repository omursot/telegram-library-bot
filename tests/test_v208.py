"""v208: qibla identity over symbolic direction, marriage
subtype condition not general head, causal openers."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_qibla_identity_over_symbolic():
    q = "قبله مسلمانان کجاست؟"
    symbolic = ("به همین دلیل خداوند در خانه‌ی حرام خود دستور داده است "
                "که مسلمانان در پنج نماز روزانه به سوی آن (قبله) رو کنیم "
                "و این قبله به علامتی اشاره دارد که اشاره به مشرق می‌کند")
    identity = "مراد از قبله، جهت کعبه است"
    kaaba = "قبله‌ی اسلام تغییر کرد و کعبه قبله‌ی مسلمانان شد"
    assert A._direct_head_score(q, identity) > A._direct_head_score(q, symbolic)
    assert A._direct_head_score(q, kaaba) > A._direct_head_score(q, symbolic)

def test_marriage_subtype_not_general_head():
    q = "شرایط صحت عقد ازدواج چیست؟"
    temp = "مشخص بودن مدت در عقد ازدواج موقت شرط است و اگر مدت را ذکر نکنند عقد صحیح نیست"
    general = "در عقد ازدواج ایجاب و قبول و قصد انشا شرط است"
    assert A._direct_head_score(q, general) > A._direct_head_score(q, temp)
    q2 = "شرایط صحت عقد ازدواج موقت چیست؟"
    assert A._direct_head_score(q2, temp) > A._direct_head_score(q, temp)

def test_method_parts_bound_to_night_prayer():
    # شفع/وتر expansions/facets only for نماز شب (آیات rescue)
    import inspect
    src = inspect.getsource(A)
    assert 'if "چگونه" in query and "شب" in query' in src

def test_eating_head_not_work_ruling():
    q = "حکم خوردن گوشت خوک چیست؟"
    work = "کار کردن در محل خرید و فروش گوشت خوک جایز است"
    direct = "خوردن گوشت خوک حرام است و جایز نیست"
    assert A._direct_head_score(q, direct) > A._direct_head_score(q, work)
