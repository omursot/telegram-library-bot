"""v230 enum TOC guard, other-act-governed anchor, reverse
synonym symmetry, verbless آنچه-tail (logic 298)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_other_act_governed_anchor_secondary():
    q = "شرایط توبه چیست؟"
    assert A._secondary_sentence(
        q, "اگر کسی ایمان بیاورد و غسل توبه را به‌جا نیاورده "
           "باشد، عباداتش صحیح است ولی واجب است آن را به‌جا آورد")
    assert A._secondary_sentence(
        q, "فرقی ندارد که همۀ غسل‌ها واجب باشد یا مستحب، اگر "
           "کسی می‌خواهد غسل جمعه و توبه را هم انجام دهد یک "
           "غسل کافی است")
    # controls: other act asked / prerequisite stated
    assert not A._secondary_sentence(
        "حکم غسل توبه چیست؟",
        "اگر کسی ایمان بیاورد و غسل توبه را به‌جا نیاورده "
        "باشد، عباداتش صحیح است ولی واجب است آن را به‌جا آورد")
    assert not A._secondary_sentence(
        "شرایط صحت نماز چیست؟",
        "طهارت شرط صحت نماز است و بدون وضو نماز باطل می‌شود")


def test_reverse_synonym_binding():
    assert "مسافر" in A._anchor_forms("سفر")
    q = "حکم روزه در سفر چیست؟"
    good = ("روزۀ مسافری که باید نماز را شکسته بخواند با علم "
            "به حکم در ماه رمضان صحیح نیست و باید آن را قضا کند")
    frag = "روزۀ واجب در حین سفر به جز آن چه استثنا شده است"
    assert A._direct_head_score(q, good) > \
        A._direct_head_score(q, frag) + 10


def test_verbless_anche_tail():
    assert A._is_verbless_head_fragment(
        "روزۀ واجب در حین سفر به جز آن چه استثنا شده است")
    assert not A._is_verbless_head_fragment(
        "غیبت عبارت است از یاد کردن عیب پنهان مؤمن")


def test_heading_debris_seam():
    assert A._seam_hard_count(
        "***1 مقدمات نماز پیش از بیان واجبات و اعمال نماز") >= 2


def test_logic_version():
    assert A._ANSWER_LOGIC_VERSION == 298
