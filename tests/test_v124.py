import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from app.answer import _prune_secondary, _secondary_sentence, _direct_head_score
# TOC listing is secondary
toc = "مبحث اول: متن وصیت و دلایل آن. مبحث دوم: پاسخ به اشکالات و شبهات مطرح شده."
assert _secondary_sentence("وصیت رسول خدا به چه کسانی اشاره دارد؟", toc)
# prune never collapses a substantial answer below 700
q = "آیا توسل به امامان شرک است؟"
body = " ".join(["توسل به امامان در منابع جایز دانسته شده و شرک نیست و برای آن دلایل قرآنی و روایی فراوانی ذکر شده است [۱]."] * 8)
out = _prune_secondary(q, "بر اساس منابع: " + body)
assert len(out) >= 700, len(out)
# conditions head binding: other-topic conditions score lower
good = "شرایط صحت نماز عبارت است از وضو و قبله و ستر و وقت و نیت که بدون آنها نماز صحیح نیست."
bad = "شرایط سفر آن است که مسافت هشت فرسخ باشد و قصد سفر داشته باشد و سفر او معصیت نباشد."
assert _direct_head_score("شرایط صحت نماز چیست؟", good) > _direct_head_score("شرایط صحت نماز چیست؟", bad)
# names-list head
names = "وصیت به علی بن ابی طالب و پس از او حسن و حسین و مهدی و احمد اشاره دارد."
assert _direct_head_score("وصیت رسول خدا به چه کسانی اشاره دارد و نام چه کسانی آمده است؟", names) > 6
print("test_v124 ok")
