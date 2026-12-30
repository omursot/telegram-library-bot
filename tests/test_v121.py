"""v121: intent-direct head, kafara/surah/method floors, QA units."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.answer import _head_direct_first, qa_question_text
from app.store import get_chunk

CASES = [
 ("اگر قسم بخورم و بعد قسمم را بشکنم، چه کفاره‌ای باید بدهم؟",
  "بر اساس منابع: اما کفاره ای ندارد و اگر به باطل قسم بخورد استغفار کافی است [۱]. "
  "کفاره شکستن قسم اطعام ده مسکین یا پوشاندن آنان است [۲]. قسم باید با نیت باشد [۳].",
  "اطعام ده مسکین"),
 ("تفسیر سوره کوثر چیست و کوثر یعنی چه؟",
  "بر اساس منابع: وی گفت شارون نخست‌وزیر اسرائیل بود و کوثر را ذکر کرد [۴]. "
  "کوثر یعنی خیر کثیر و مراد از آن فاطمه است [۲]. سوره کوثر سه آیه دارد [۳].",
  "خیر کثیر"),
 ("نماز شب را چطور باید خواند و چند رکعت است؟",
  "بر اساس منابع: مثلاً چهار رکعت می‌خواند و سپس می‌خوابید [۵]. "
  "نماز شب یازده رکعت است: هشت رکعت نافله و دو شفع و یک وتر [۲]. وقت آن نیمه شب است [۳].",
  "یازده رکعت"),
 ("ستاره قطبی چیه؟",
  "بر اساس منابع: بنابراین او نشانه‌هایی که با آنها جهت قبله را تشخیص دهد جمع می‌نماید [۱]. "
  "ستاره قطبی همان جُدی است و بر امام مهدی دلالت دارد [۴]. ستارگان دیگر نزدیک آن هستند [۲].",
  "جُدی"),
]
for q, a, want in CASES:
    out = _head_direct_first(q, a)
    head = out.split(".")[0]
    assert want in head, (q, head)
    print("head ok:", q[:30])

for cid in ("e4af700d22ade9a7", "a0730b945b920e2d",
            "544d3a9f10eb6400"):
    ch = get_chunk(cid)
    if ch is None:
        print("skip missing chunk", cid); continue
    qt = qa_question_text(ch)
    assert "پرسش" in qt, (cid, qt[:120])
    print("qa ok:", cid, qt[:60])
print("test_v121 PASS")
