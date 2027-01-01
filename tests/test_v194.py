"""v194: dependent-fragment / specific-case / surah-concept /
writing-instruction / food-anecdote heads (نذر/اخلاص/تقیه/
بادمجان/فلق local v154)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_dependent_fragment_not_head():
    q = "معنای تقیه چیست؟"
    frag = ("همان‌طور که عمل به تقیه در سایر مواردی که مجاز نیست، "
            "باعث هلاکت مؤمن می‌شود [۱].")
    direct = ("بنابراین، تقیه به معنی ترک جهاد و عمل در راه خدا نیست، "
              "بلکه به معنی انجام کار با احتیاط می‌باشد [۱].")
    assert A._direct_head_score(q, direct) > \
        A._direct_head_score(q, frag) + 5


def test_conditions_specific_case_not_head():
    q = "شرایط نذر چیست؟"
    case = ("دوم: وقتی نذر کند به حج برود، اگر نیتش حجة الاسلام باشد، "
            "این دو با هم ادغام می‌شوند [۲].")
    case2 = ("چهارم: اگر فردی نذر کند تنها یک روز معتکف شود، "
             "نذر او منعقد نمی‌شود [۴].")
    general = ("اگر در هنگام نذر شرط کند که هر وقت خواست نذر را بر هم "
               "بزند، می‌تواند چنین کند و قضا ندارد [۱].")
    assert A._direct_head_score(q, general) > \
        A._direct_head_score(q, case) + 3
    assert A._direct_head_score(q, general) > \
        A._direct_head_score(q, case2) + 3


def test_surah_concept_definition_not_head():
    q = "تفسیر سوره اخلاص چیست؟"
    concept = ("اخلاص حقیقی یعنی چشم‌پوشیدن از هر چه ماسوی خداوند "
               "سبحان است، حتی از انانیت و هویت [۱].")
    verse = ("«الله الصمد»: صمد کاملی است که برای برآوردن نیازها و "
             "رفع نقص به او رجوع می‌کنند [۲].")
    assert A._direct_head_score(q, verse) > \
        A._direct_head_score(q, concept) + 5


def test_surah_writing_instruction_not_head():
    q = "تفسیر سوره فلق چیست؟"
    writing = ("در کاغذی سفید با گلاب و زعفران، فاتحه، معوذتین "
               "(سوره‌های فلق و ناس) و آیة الکرسی را بنویس [۱].")
    purpose = ("هر شب با معوذتین (سوره ناس و فلق) و آیة الکرسی او را "
               "محافظت کن [۲].")
    assert A._direct_head_score(q, purpose) > \
        A._direct_head_score(q, writing) + 5


def test_food_anecdote_not_head():
    q = "حکم خوردن بادمجان چیست؟"
    anecdote = "به یاد دارم یک بار برای ما بادمجان آوردند [۱]."
    prop = ("پس آن (بادمجان) برای کسی که گمان کند بیماری‌زاست، بیماری "
            "است، و برای کسی که گمان کند داروست، داروست [۱].")
    assert A._direct_head_score(q, prop) > \
        A._direct_head_score(q, anecdote) + 5


def test_balke_yaani_opening_not_head():
    q = "معنای تقیه چیست؟"
    dep = "یعنی اگر بخواهد، می‌تواند تقیه کند و اگر نخواهد، می‌تواند عمل به آن را ترک کند [۱]."
    direct = "تقیه به معنی انجام کار با احتیاط می‌باشد [۲]."
    assert A._direct_head_score(q, direct) > A._direct_head_score(q, dep) + 5
    q2 = "تفسیر سوره اخلاص چیست؟"
    dep2 = "بلکه وی باید با اخلاص، بر عمل و بندگی مداومت نماید [۱]."
    verse = "«الله الصمد»: صمد کاملی است که برای برآوردن نیازها به او رجوع می‌کنند [۲]."
    assert A._direct_head_score(q2, verse) > A._direct_head_score(q2, dep2) + 5
