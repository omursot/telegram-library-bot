"""v186 heads: interpretation intent + quoted-verse gates (کوثر).

«سوره کوثر در مورد چیست؟» / «تفسیر سوره کوثر چیست؟» refused
locally although روز حسین جلد سوم answers it («…کوثر را عطا
کردیم، یعنی نهری در بهشت»): the meaning word lists never
matched در مورد/تفسیر phrasings, the vocalised verse token
«أَعْطَيْنَاكَ» (6 distributed marks) tripped the diacritic-
soup gate, and the 3 quoted verse tokens made the Persian
sentence Arabic-dominant. شبکه/حوض الکوثر are homonyms for
every کوثر-meaning question, and a tafsir body must bind the
named surah/topic itself.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A
from app.store import Chunk

NAHR = ("پس این آیه نازل شد: (إِنَّا أَعْطَيْنَاكَ الْكَوْثَرَ) "
        "(به‌راستی ما به تو کوثر را عطا کردیم)، یعنی نهری در بهشت؛")
FATIMA = ("به مضمون سوره «کوثر» فاطمه زهرا چشمه جوشان برای ادامه "
          "دودمان پیامبر و خیر کثیر در طول قرون و اعصار شد.")


def test_interpretation_intent_phrasings():
    for q in ("سوره کوثر در مورد چیست؟", "تفسیر سوره کوثر چیست؟",
              "موضوع سوره کوثر چیست؟", "کوثر یعنی چه؟",
              "معنای سوره کوثر چیست؟", "سوره فیل درباره چیست؟"):
        assert A._interpretation_intent(q), q
    # recitation fiqh is not interpretation
    assert not A._interpretation_intent(
        "در نماز سوره کوثر بخوانم جایز است؟")
    assert not A._interpretation_intent("حکم دست دادن با نامحرم چیست؟")


def test_vocalised_verse_sentence_readable_and_persian():
    assert A._sentence_readable(NAHR)
    assert not A._arabic_dominant(NAHR)
    # stacked-mark soup is still debris
    assert not A._sentence_readable(
        "این جمله نصََََّّّّح خراب است و خوانا نیست اصلا.")


def test_kowsar_homonyms_secondary():
    for q in ("سوره کوثر در مورد چیست؟", "کوثر یعنی چه؟"):
        assert A._secondary_sentence(
            q, "او در شبکۀ الکوثر حضور نیافت و شارون هلاک شد.")
        assert A._secondary_sentence(
            q, "تا اینکه بر حوض کوثر بر رسول الله بازگردند.")
        assert not A._secondary_sentence(q, NAHR)
        assert not A._secondary_sentence(q, FATIMA)
    # explicitly asking about the channel stands
    assert not A._homonym_only(
        "شبکه الکوثر چیست؟", "شبکۀ الکوثر برنامه دارد.", {"کوثر"})


def test_tafsir_body_binding():
    q = "سوره کوثر در مورد چیست؟"
    assert A._secondary_sentence(
        q, "مستندات به‌صورت ضبط‌شده موجود است و در سایت ما قرار دارد.")
    assert A._secondary_sentence(
        q, "قریش آن گاه که بر سر کسی که سنگ را بردارد اختلاف کردند.")
    # framing anchor قرآن must not bind the body
    assert A._secondary_sentence(
        "کوثر در قرآن یعنی چه؟",
        "این روایات تأکید کرده‌اند که قرآن از عترت جدا نمی‌شود.")


def test_thin_supplement_interpretation(monkeypatch=None):
    ch = Chunk(chunk_id="k1", source_id="src-k1",
               title="روز حسین، جلد سوم", author="",
               source_type="pdf", uri="", page=60, section="",
               chunk_index=95, text=NAHR)
    orig = A.search_many
    A.search_many = lambda specs: [[(ch, 1.0)]] * len(specs)
    try:
        out = A._thin_supplement(
            "سوره کوثر در مورد چیست؟",
            {"hits": [], "related": []},
            "بر اساس منابع: کوثر وارد می شوم و مردانی می رسند [۱].")
    finally:
        A.search_many = orig
    assert out, "نهر sentence must supplement a thin tafsir body"
    assert "نهری در بهشت" in out[0]
    # direct sentence opens, weak fragment head does not
    assert out[0].index("نهری در بهشت") < out[0].index("وارد می شوم")


def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 249
