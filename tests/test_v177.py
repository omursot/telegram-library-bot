"""v177: anecdote/memory narrative out of fiqh bodies
(شرایط روزه داعش episode), thin-answer substance supplement
(شرایط نماز enumeration alone, غیبت definition alone)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DAESH = ("آقای من، یکی از برادران انصار ما در حین درگیری‌های "
         "خشونت بار امروز با داعشی‌ها در موصل و در اثر گرمای "
         "شدید و شرایط میدان نبرد نتوانست روزه را کامل کند "
         "و افطار نمود.")

def test_anecdote_secondary_conditions():
    from app.answer import _secondary_sentence, _anecdote_sentence
    q = "شرایط روزه چیست؟"
    assert _anecdote_sentence(q, DAESH)
    assert _secondary_sentence(q, DAESH)
    # memory frame in a ruling answer is the same shape
    assert _secondary_sentence(
        "حکم روزه در سفر چیست؟",
        "به یاد دارم روزی که با یکی از برادران انصار ما در حین "
        "سفر بودیم، او روزه‌اش را افطار نمود و رفت.")
    # generic rule shapes stand, however narrative the framing
    assert not _secondary_sentence(
        q, "شرط اول: عاقل بودن، روزه از طرف دیوانه صحیح نیست.")
    assert not _secondary_sentence(
        q, "به‌طور کلی در شرایط کار سخت و خشن که روزه گرفتن "
           "مشکل باشد اگر افطار کند اشکالی ندارد و بعدا قضا کند.")
    # historical/anecdote questions keep their narrative
    assert not _anecdote_sentence(
        "داستان شهادت امام رضا چیست؟", DAESH)
    assert not _anecdote_sentence(
        "خاطره‌ای از انصار در موصل تعریف کن", DAESH)

def test_anecdote_pruned_from_body():
    from app.answer import _prune_secondary
    q = "شرایط روزه چیست؟"
    ans = ("بر اساس منابع: شرط اول: عاقل بودن روزه از طرف "
           f"دیوانه صحیح نیست [۱]. {DAESH} [۲]. "
           "شرط دوم: ایمان به خداوند متعال و فرستاده اش [۱].")
    out = _prune_secondary(q, ans)
    assert "داعشی" not in out, out
    assert "شرط اول" in out and "شرط دوم" in out, out

def test_example_zwnj_secondary():
    from app.answer import _secondary_sentence
    assert _secondary_sentence(
        "شرایط روزه چیست؟",
        "به‌عنوان‌مثال: اگر بخواهد نماز صبح روز جمعه را بخواند "
        "در نیت خود مردد است.")

class _Ch:
    def __init__(self, cid, text, title="کتاب"):
        self.id = cid
        self.chunk_id = cid
        self.text = text
        self.title = title

def test_thin_supplement_conditions(monkeypatch=None):
    import app.answer as A
    q = "شرایط صحت نماز چیست؟"
    final = ("بر اساس منابع: مقدمات نماز هفت مورد است: تعداد "
             "نمازها، وقت نمازها، قبله، لباس نمازگزار، مکان "
             "نماز، آنچه سجده بر آن صحیح است، اذان و اقامه [۱].")
    good = _Ch("g1", "هرگاه طهارت نباشد، نماز باطل می‌شود و "
                     "همین‌طور روزه در مواردی که در آن‌ها "
                     "طهارت شرط هست.")
    junk = _Ch("j1", "طهارت در نماز میت شرط نیست و فاصله از "
                     "جنازه در نماز میت جایز نیست.")
    orig = A.search_many
    A.search_many = lambda specs: [[(good, 1.0), (junk, 0.9)]]
    try:
        out = A._thin_supplement(
            q, {"hits": [], "related": []}, final)
    finally:
        A.search_many = orig
    assert out is not None
    text, hits = out
    assert "طهارت نباشد" in text, text
    assert "میت" not in text, text
    assert len(hits) == 1 and hits[0][0].id == "g1"

def test_thin_supplement_gheybat_no_fabricated_kafara():
    import app.answer as A
    q = "حکم غیبت چیست و کفاره آن چیست؟"
    final = ("بر اساس منابع: یعنی موضوع غیبت عبارت است از "
             "اینکه برادرت را با چیزی ذکر کنی که کراهت داشته "
             "باشد، در حالی که شرع اجازه نداده است [۱].")
    good = _Ch("g2", "غیبت حرام است و منظور، یاد کردن عیب "
                     "پنهان مؤمن در غیابش می‌باشد.")
    other = _Ch("j2", "کفاره قسم اطعام ده مسکین است و اگر "
                      "نتواند سه روز روزه بگیرد.")
    occult = _Ch("j3", "در عصر غیبت کبری، امام مهدی غیبتی "
                       "دارد که باید انجام شود.")
    orig = A.search_many
    A.search_many = lambda specs: [[(good, 1.0),
                                    (other, 0.9),
                                    (occult, 0.8)]]
    try:
        out = A._thin_supplement(
            q, {"hits": [], "related": []}, final)
    finally:
        A.search_many = orig
    assert out is not None
    text, hits = out
    assert "غیبت حرام است" in text, text
    assert "اطعام" not in text, text
    assert "کبری" not in text, text

def test_thin_supplement_skips_substantial_and_refusal():
    import app.answer as A
    assert A._thin_supplement(
        "شرایط صحت نماز چیست؟", {"hits": []},
        "بر اساس منابع: " + "نماز " * 200) is None
    assert A._thin_supplement(
        "شرایط صحت نماز چیست؟", {"hits": []},
        A.NOT_FOUND) is None
