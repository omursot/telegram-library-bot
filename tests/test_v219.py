import os, sys
sys.path.insert(0, os.path.expanduser("~/workspace/goals/goal/files/telegram-rag-bot"))
import app.answer as A
ans = ("بر اساس منابع: شب قدر شب نزول قرآن است [۱]. "
       "سپس در بیان فضیلت‌های این شب خواهیم گفت [۲]. "
       "در این مقاله سعی ما بر شناخت شب قدر است [۳]. "
       "در این شب سرنوشت بندگان نوشته می‌شود [۱].")
out = A._drop_author_meta_sentences(ans)
assert "خواهیم گفت" not in out and "در این مقاله" not in out, out
assert "سرنوشت بندگان" in out and "نزول قرآن" in out, out
print("test_v219 ok")
