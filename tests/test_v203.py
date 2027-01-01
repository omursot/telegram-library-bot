"""v203: definition head — positive definitional sentence
preferred, commentator-attribution opening secondary,
pronoun-tail garble fragment pruned. General shapes, no
question-specific hacks."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

Q = "شفاعت یعنی چه؟"
COMMENTATOR = ("بعضی از مفسران شفاعت در این آیه را، به شفاعت باطلی که "
               "مشرکان از سوی بت‌هایشان و اولیایشان یعنی دشمنان خدا که "
               "لعنت خدا بر همگی‌شان باد، مدعی بودند، تأویل می‌نمایند [۱].")
POSITIVE = ("شفاعت در روز قیامت ثابت شده است و همۀ مسلمین بر اینکه "
            "رسول خدا در روز قیامت شفاعت‌کننده است و شفاعتش مورد "
            "قبول است، اجماع نظر دارند [۲].")

def test_commentator_opening_secondary_for_definition():
    assert A._secondary_sentence(Q, COMMENTATOR)

def test_positive_definition_stays_and_outscores():
    assert not A._secondary_sentence(Q, POSITIVE)
    assert A._positive_definition_sentence(Q, POSITIVE)
    assert not A._positive_definition_sentence(Q, COMMENTATOR)
    assert A._direct_head_score(Q, POSITIVE) > \
        A._direct_head_score(Q, COMMENTATOR) + 10

def test_commentator_kept_when_asked_for_their_view():
    assert not A._secondary_sentence(
        "نظر مفسران درباره شفاعت چیست؟", COMMENTATOR)

def test_commentator_that_defines_stays():
    s = "مفسران گفته‌اند شفاعت یعنی واسطه شدن نزد خداوند برای مؤمنان [۱]."
    assert not A._secondary_sentence(Q, s)

def test_garble_tail_fragment_secondary():
    s = "و شود می گرفته بیعت نیز فرزندانش از اول یا یشان است [۳]."
    assert A._garble_fragment_sentence(s)
    assert A._secondary_sentence(Q, s)
    assert not A._garble_fragment_sentence(POSITIVE)

def test_prune_opens_with_definitional_clause():
    ans = ("بر اساس منابع: " + COMMENTATOR + " "
           "در این آیه، عبارت شفاعت بعد از عبارت آسمان‌ها و زمین "
           "آمده است، یعنی پس از عبارت دنیا و آخرت؛ و شفاعتشان "
           "در روز قیامت به اثبات رسیده است و همۀ مسلمین بر "
           "اینکه رسول خدا شفاعت‌کننده است، اجماع نظر دارند [۱]. "
           "خداوند شفاعت مرا نصیبشان نفرماید [۲].")
    out = A._head_direct_first(Q, A._prune_secondary(Q, ans))
    assert "بعضی از مفسران" not in out
    assert "یشان" not in out
    assert out.startswith("بر اساس منابع: شفاعتشان در روز قیامت")

def test_other_definition_questions():
    # توسل / رجعت: same general shapes
    assert A._positive_definition_sentence(
        "توسل یعنی چه؟",
        "توسل به آن حضرت و واسطه‌نمودن آن بزرگوار برای همۀ امور "
        "دنیا و آخرت است [۱].")
    assert A._positive_definition_sentence(
        "رجعت یعنی چه؟",
        "مراد از رجعت، روزی دیگر و جهانی مستقل است [۱].")
    assert A._secondary_sentence(
        "رجعت یعنی چه؟",
        "برخی از علما رجعت در این روایت را به قیامت تأویل می‌کنند [۱].")
