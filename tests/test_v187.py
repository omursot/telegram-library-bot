"""v187: qualifying-sentence guarantee, refusal cache,
غیبت homonym, مسئلة neighbour, opinion head."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

NAHR = ("پس این آیه نازل شد: (إِنَّا أَعْطَيْنَاكَ الْكَوْثَرَ) "
        "(به‌راستی ما به تو کوثر را عطا کردیم)، یعنی نهری در بهشت؛")


def test_ghibat_homonym_secondary():
    q = "کفاره غیبت چیست؟"
    assert A._secondary_sentence(
        q, "و تعطیلی احکام شرعی در زمان غیبت جایز نیست.")
    assert A._secondary_sentence(
        q, "پس علما در عصر غیبت همان ولایت مطلق را دارند.")
    assert not A._secondary_sentence(
        q, "غیبت حرام است و منظور، یاد کردن عیب پنهان مؤمن در غیابش می‌باشد.")
    # occultation question keeps occultation material
    assert not A._secondary_sentence(
        "در عصر غیبت امام مهدی وظیفه چیست؟",
        "در عصر غیبت باید منتظر ظهور بود.")


def test_masala_neighbour_secondary():
    q = "کفاره غیبت چیست؟"
    assert A._secondary_sentence(
        q, "مسئلة دوم: مدت انتظار در زن آزاد یا کنیز چهار ماه است.")
    assert not A._secondary_sentence(
        q, "مسئلة دوم: کفاره غیبت استغفار برای غیبت‌شونده است.")


def test_opinion_not_definition_head():
    q = "رجعت چیست؟"
    opinion = ("محسن امین: رجعت از نظر او چیزی نیست که اعتقاد "
               "به آن واجب باشد یا عدم اعتقاد به آن زیانی برساند.")
    defin = "رجعت، روزی دیگر و جهانی مستقل است."
    assert A._direct_head_score(q, defin) > \
        A._direct_head_score(q, opinion)


def test_refusal_not_cached(monkeypatch=None):
    stored = {}
    import app.store as S
    orig = S.put_cached_answer
    S.put_cached_answer = lambda k, v: stored.update({k: v})
    try:
        A._to_cache("سؤال بی‌پاسخ چیست؟", "fast",
                    {"answer": A.NOT_FOUND, "hits": [],
                     "related": [], "found": False})
    finally:
        S.put_cached_answer = orig
    assert not stored


def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 250
