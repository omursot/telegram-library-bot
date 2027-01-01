"""v192: کجاست question word, method/location shape qualifies
(قبله کجاست / نماز شب چگونه false refusals), rare-topic final
guard (حکم بیت کوین shipped بیت المال junk), location head."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_kjast_is_question_word():
    assert "کجاست" not in A._anchor_tokens("قبله کجاست؟")
    assert "قبله" in A._anchor_tokens("قبله کجاست؟")


def test_location_shape_qualifies():
    assert A._sentence_qualifies(
        "قبله کجاست؟",
        "مراد از قبله، جهت کعبه است نه خود ساختمان و اگر "
        "ساختمان از بین رفت باید در جهت کعبه نماز گزارد.")
    assert A._sentence_qualifies(
        "قبله کجاست؟",
        "قبلۀ مردم عراق در جهت جنوب غربی واقع می‌شود و "
        "مردم شام به‌سوی رکن شامی نماز می‌خوانند.")


def test_method_shape_qualifies():
    assert A._sentence_qualifies(
        "نماز شب چگونه است؟",
        "نماز شب، هشت رکعت است، به اضافۀ دو رکعت شفع و "
        "یک رکعت وتر؛ مانند نماز صبح بعد از هر دو رکعت "
        "سلام می‌دهی.")


def test_location_head_beats_facing_ruling():
    q = "قبله کجاست؟"
    direct = ("مراد از قبله، جهت کعبه است نه خود ساختمان "
              "و اگر ساختمان از بین رفت باید در جهت کعبه "
              "نماز گزارد [۱].")
    facing = ("بهتر است در نوافل رو به قبله بود و واجب "
              "است پشت به قبله نباشد [۱].")
    assert A._direct_head_score(q, direct) > \
        A._direct_head_score(q, facing)
    out = A._head_direct_first(
        q, "بر اساس منابع: " + facing + " " + direct)
    assert out.index("مراد از قبله") < out.index("نوافل")


def test_rare_topic_guard_refuses_homonym_junk():
    _orig = A._token_df
    A._token_df = lambda t: 34 if t == "کوین" else 20000
    try:
        _rare_guard_body()
    finally:
        A._token_df = _orig


def _rare_guard_body():
    junk = ("بر اساس منابع: بنابراین اگر گفته است به بیت "
            "المال برسانید باید چنین کنید [۱]. ولی در مورد "
            "جامعه اگر مقدار زیادی از اموال بیت المال نزد "
            "شما جمع شده است می‌توانید سرپرستی یتیمان کنید.")
    assert A._final_topic_guard(
        "حکم بیت کوین چیست؟", junk, junk) == A.NOT_FOUND


def test_rare_topic_guard_stands_when_topic_present():
    _orig = A._token_df
    A._token_df = lambda t: {"خرگوش": 28, "بانکی": 13}.get(t, 20000)
    try:
        _rare_stands_body()
    finally:
        A._token_df = _orig


def _rare_stands_body():
    ok = ("بر اساس منابع: حکم خوردن گوشت خرگوش مکروه "
          "است و خرگوش‌سانان در شمار حیوانات مکروه‌اند [۱].")
    assert A._final_topic_guard(
        "حکم خوردن گوشت خرگوش چیست؟", ok, ok) == ok
    # base/synonym form stands: بانکی answered as بانک/ربا
    ok2 = ("بر اساس منابع: سود ربوی بانک حرام است و ربا "
           "در معاملات بانکی جایز نیست [۱].")
    assert A._final_topic_guard(
        "سود بانکی چیست؟", ok2, ok2) == ok2


def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 249
