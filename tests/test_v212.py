"""v212: supplement entry — numbered conditions enumeration not
conditional fragment, single ordinal item not enumeration,
مستحب not مست, موقت و دائم general, منظور meaning vocab."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

ENUM = ("پنجم: شروط امام‌جمعه: ۱- کامل بودن عقل ۲- ایمان "
        "۳- عدالت ۴- ولادت پاک (مشروع) ۵- مرد باشد، اگر در "
        "مأمومین مردی وجود داشته باشد.")

def test_numbered_conditions_not_fragment():
    assert not A._fragment_head_round2(ENUM)

def test_single_ordinal_not_enumeration():
    q = "شرایط صحت عقد ازدواج چیست؟"
    s = "دوم: هر شرطی که ضمن عقد ازدواج موقت گذاشته شود لازم است"
    assert not A._conditions_enumeration(q, s)
    assert A._conditions_enumeration("شرایط امام جمعه چیست؟", ENUM)

def test_mostahab_not_mast():
    q = "شرایط صحت عقد ازدواج چیست؟"
    s = ("اگر عقد ازدواج مستحب باشد شاهد گرفتن شرط است و "
         "اشهار آن لازم می‌باشد")
    assert not A._secondary_sentence(q, s)

def test_movaqqat_va_daem_general():
    q = "شرایط صحت عقد ازدواج چیست؟"
    s = "در ازدواج موقت و دائم، ایجاب و قبول شرط است"
    assert not A._secondary_sentence(q, s)

def test_manzur_meaning_vocab():
    assert "منظور" in A._MEANING_VOCAB
