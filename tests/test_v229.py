"""v229 complete-enumeration no-pad + qualified opener, موارد
شامل shape, diversify high-score pre-fill (logic 297)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_mavared_shamel_opener_is_enumeration():
    q = "شرایط وجوب خمس چیست؟"
    assert A._conditions_enumeration(
        q, "آنچه به آن خمس تعلق می‌گیرد، که شامل هفت مورد است:")
    assert A._conditions_enumeration(
        q, "آنچه خمسش واجب است، که هفت مورد است:")


def test_logic_version():
    assert A._ANSWER_LOGIC_VERSION == 297
