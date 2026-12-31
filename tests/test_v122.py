"""v122: enumeration evidence, direct heads, body prune."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.answer import (_conditions_enumeration, _head_direct_first,
                        _is_interrogative_sentence,
                        _other_kafara_sentence, _prune_secondary,
                        _secondary_sentence, _sentence_qualifies,
                        _synonym_expansions)

HAJJ = "شرایط وجوب حج چیست و استطاعت یعنی چه؟"
assert _conditions_enumeration(
    HAJJ, "حجةالاسلام با وجود پنج شرط واجب می‌شود: اول: بلوغ.")
assert _sentence_qualifies(
    HAJJ, "حجةالاسلام با وجود پنج شرط واجب می‌شود: اول: بلوغ "
          "و کامل‌شدن عقل بر کودک و دیوانه واجب نیست.")
assert not _conditions_enumeration(
    "شرایط صحت روزه چیست؟",
    "شرایط ذبح پنج شرط دارد: اول: مسلمان بودن ذبح‌کننده.")
print("enumeration ok")

assert _is_interrogative_sentence(
    "پرسش۱۵۲/ کسی که مکانی را اجاره می‌کند چه حکمی دارد؟")
assert not _is_interrogative_sentence(
    "اجاره دادن خانه برای کار حرام جایز نیست و پول آن حرام است.")
KAF = "اگر قسم بخورم و بعد قسمم را بشکنم، چه کفاره‌ای باید بدهم؟"
assert _other_kafara_sentence(KAF, "کفاره قتل عمدی شصت مسکین است.")
assert not _other_kafara_sentence(
    KAF, "کفاره قسم اطعام ده مسکین است.")
assert _secondary_sentence(
    "تفسیر سوره کوثر چیست و کوثر یعنی چه؟",
    "شبکه الکوثر این برنامه را پخش کرد.")
print("secondary ok")

body = ("بر اساس منابع: کفارۀ قسم اطعام ده فقیر است [۱]. "
        "کفاره قتل عمدی شصت مسکین است [۲]. "
        "اگر نتوانست سه روز روزه می‌گیرد [۱]. "
        "قسم باید با نیت باشد [۳].")
out = _prune_secondary(KAF, body)
assert "شصت مسکین" not in out and "اطعام ده فقیر" in out, out
print("prune ok")

CASES = [
 ("حکم خوردن گوشت خرگوش چیست؟",
  "بر اساس منابع: حکم خوردن غذای حلال در فر گوشت خوک چیست [۵]؟ "
  "خوردن گوشت خرگوش مکروه است [۲]. خرگوش از حیوانات حرام‌گوشت شمرده شده است [۳].",
  "خرگوش مکروه"),
 ("حکم نماز مسافر چیست؟",
  "بر اساس منابع: کسی که در تعداد رکعت‌های نماز دورکعتی شک کند باید آن را تکرار کند [۱]. "
  "مسافر نماز را شکسته می‌خواند و دو رکعت می‌خواند [۲]. شرایط سفر شش شرط دارد [۳].",
  "شکسته"),
 ("تفسیر سوره فیل چیست؟",
  "بر اساس منابع: همچنین فیل و لایلاف آیا بسم الله بین این دو است [۱]؟ "
  "سوره فیل درباره اصحاب فیل است که خداوند آنان را به هلاکت رساند [۲]. آیات آن از ابابیل سخن می‌گوید [۳].",
  "اصحاب فیل"),
]
for q, a, want in CASES:
    out = _head_direct_first(q, _prune_secondary(q, a))
    head = out.split(".")[0]
    assert want in head, (q, head)
    print("head ok:", q[:30])

exp = _synonym_expansions(HAJJ)
assert any("شرایط وجوب حج" in e for e in exp[:5]), exp
exp = _synonym_expansions("شهادت حضرت فاطمه چگونه اتفاق افتاد؟")
assert any("فاطمه" in e for e in exp[:4]), exp
assert not any("اتفاق" in e for e in exp[:4]), exp
print("expansions ok")
print("test_v122 PASS")
