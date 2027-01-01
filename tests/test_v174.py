import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import answer as A

Q_GH = "حکم غیبت کردن چیست و کفاره آن چیست؟"
# other kafaras with no subtype token (local v173 body)
assert A._other_kafara_sentence(Q_GH, "چهارم: کفارۀ رتبه‌بندی شدۀ قابل اختیار کفارۀ مردی که کنیزش را بر خود حرام کرده باشد و سپس با او هم‌بستر شود.")
assert A._other_kafara_sentence(Q_GH, "کفارۀ مردی که پیراهنش را در سوگ زن یا فرزندش پاره کند.")
assert A._other_kafara_sentence(Q_GH, "مسئلۀ سوم: اگر در مدت انتظار یا بعد از آن نزدیکی کند باید کفاره بپردازد.")
# v188: generic استغفار medium not bound to غیبت is another
# kafara (روزه chapter; library has no کفاره غیبت at all);
# topic-bound medium stands
assert A._other_kafara_sentence(Q_GH, "اگر کفاره‌اش را بدهد پس از ادا کردن دیگر چیزی بر عهده‌اش نیست، حتی اگر کفارۀ او استغفار بوده باشد.")
assert not A._other_kafara_sentence(Q_GH, "غیبت حرام است و کفاره آن استغفار و حلالیت طلبیدن است.")
# قسم kafara unaffected
Q_Q = "اگر قسم بخورم و بعد قسمم را بشکنم، چه کفاره‌ای باید بدهم؟"
assert not A._other_kafara_sentence(Q_Q, "کفاره شکستن قسم اطعام ده مسکین یا پوشاندن آنان است و اگر نتوانست سه روز روزه می‌گیرد.")

Q_N = "شرایط صحت نماز چیست؟"
assert A._secondary_sentence(Q_N, "از دیگر شروط صحت نماز است.")
assert A._secondary_sentence(Q_N, "جایز است امام بر بالای زمین شیب‌دار قرار گیرد و جماعت صحیح است.")
assert A._secondary_sentence(Q_N, "همۀ نافله ها را نشسته بخواند، ولی ایستاده خواندن بهتر است.")
assert A._secondary_sentence(Q_N, "متعه هفتاد شرط دارد، هر کس یکی از آنها را به عمل نیاورد به خودش ستم روا داشته است.")
assert not A._secondary_sentence(Q_N, "مقدمات نماز هفت مورد است: وقت و قبله و لباس و مکان و طهارت و ستر عورت و نیت.")
assert A._conditions_enumeration(Q_N, "مقدمات نماز هفت مورد است: وقت و قبله و لباس و مکان.")
# supplement terms front مقدمات
terms = A._missing_facet_terms(Q_N, ["head_missing"], "از دیگر شروط صحت نماز است.")
assert terms[:2] == ["مقدمات", "طهارت"], terms
print("test_v174 ok")
assert A._other_kafara_sentence(Q_GH, "المسألة الثالثة: إذا وطأ في مدة التربص أو بعد المدة لزمته الكفارة.")
assert A._conditions_enumeration(Q_N, "مقدمات نماز هفت تاست: تعداد نمازها، وقت نمازها، قبله، لباس نمازگزار، مکان نماز، آنچه سجده بر آن صحیح است، اذان و اقامه.")
print("test_v174b ok")
