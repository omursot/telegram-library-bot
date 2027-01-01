"""v233 scattered enum gather, heading-anchored block (logic 301)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

Q = "شرایط وجوب حج چیست؟"
PIECES = [
    "حجة الاسلام با وجود پنج شرط واجب می‌شود: اول: بلوغ و کامل شدن عقل بر کودک و دیوانه واجب نیست [۱].",
    "اگر کودک ممیز یا دیوانه به نیت مستحبی به حج برود حجةالاسلامش صحیح است [۱].",
    "اگر کودک احرام ببندد حکم او چنین است [۱].",
    "مسئلۀ دیگری درباره کودک و حج بیان شده است [۱].",
    "سوم: زاد و راحله این دو برای کسی شرط است که برای انجام حج باید طی طریق کند [۱].",
    "پنجم: پیمودن راه امکان‌پذیر باشد [۱].",
    "چهارم: باید مخارج خانواده‌اش را تا زمان بازگشتنش از حج داشته باشد [۱].",
    "و مادر بر او ولایت ندارد. دوم: آزاد بودن بر برده واجب نیست حتی اگر مولایش اجازه داده باشد [۱].",
    "دوم: نهی از منکر واجب است [۲].",
]


def test_scattered_gather():
    out = A._atomic_enum_pieces(list(PIECES), Q)
    unit = out[0]
    for marker in ("اول:", "دوم: آزاد", "سوم:", "چهارم:", "پنجم:"):
        assert marker in unit, marker
    assert unit.index("دوم:") < unit.index("سوم:")
    assert "نهی از منکر" not in unit
    # query-blind callers never gather
    out2 = A._atomic_enum_pieces(list(PIECES))
    assert not any("پنجم:" in x and "دوم:" in x for x in out2)


def test_neighbour_opener_never_gathers():
    pieces = [
        "شرایط نیابت حج سه شرط دارد: اول: بلوغ [۱].",
        "اگر نایب کودک باشد حکم او چنین است [۱].",
        "مسئلۀ دیگری درباره نیابت بیان شده است [۱].",
        "سوم: عدالت [۱].",
        "دوم: عقل [۱].",
    ]
    out = A._atomic_enum_pieces(list(pieces), Q)
    assert not any("سوم:" in x and "دوم:" in x for x in out)


def test_complete_run_head_guard():
    ans = ("بر اساس منابع: شرایط لازم برای کسی که روزه توسط او "
           "صحیح است [۱]: شرط اول: عاقل بودن [۲]. شرط دوم: "
           "ایمان [۲]. شرط سوم: طهارت [۳]. شرط ششم: نبود "
           "مرضی که روزه با آن صحیح نباشد [۴].")
    out = A._head_direct_first("شرایط صحت روزه چیست؟", ans)
    assert out.startswith("بر اساس منابع: شرایط لازم")


def test_logic_version():
    assert A._ANSWER_LOGIC_VERSION == 301
