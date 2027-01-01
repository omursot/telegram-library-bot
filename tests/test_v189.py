"""v189: حکم غیبت head supplement, حلالیت/برائت ذمه remedy
in کفاره body, occultation homonym leak, wide-rescue waste."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_occultation_leak_secondary():
    q = "حکم غیبت چیست؟"
    assert A._secondary_sentence(
        q, "وی ائمۀ هدایت (صلوات الله و سلامه علیهم) در وضعیت غیبت هستند.")
    assert A._secondary_sentence(
        q, "پس داوریها باید به نزد او برده شوند و سر سپردن به حکم او واجب است.")
    # backbiting ruling itself stands
    assert not A._secondary_sentence(
        q, "غیبت حرام است و منظور، یاد کردن عیب پنهان مؤمن در غیابش می‌باشد.")

def test_remedy_shape_recognised():
    q = "کفاره غیبت چیست؟"
    s = ("اما برای بخشش گناه مربوط به بندگان، چاره‌ای جز به دست آوردن "
         "برائت ذمه و اعاده‌ی حقوق به صاحبان آنها نیست.")
    assert A._remedy_principle_sentence(q, s)
    # generic istighfar medium is not the remedy principle
    assert not A._remedy_principle_sentence(
        q, "اگر کفاره‌اش را بدهد دیگر چیزی بر عهده‌اش نیست، حتی اگر کفارۀ او استغفار بوده باشد.")
    # only for kafara questions
    assert not A._remedy_principle_sentence("حکم غیبت چیست؟", s)

def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 248
