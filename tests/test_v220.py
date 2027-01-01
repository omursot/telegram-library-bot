import os, sys
sys.path.insert(0, os.path.expanduser("~/workspace/goals/goal/files/telegram-rag-bot"))
import app.answer as A
# موارد enumeration is conditions-bound (خمس seven items)
q = "شرایط وجوب خمس چیست؟"
s = "محور دوم: در آنچه خمسش واجب است، که هفت مورد است: اول: غنایم"
assert A._conditions_enumeration(q, s), "موارد enum"
assert A._conditions_bound_sentence(q, s), "موارد bound"
# neighbouring topic موارد does not bind
assert not A._conditions_enumeration(q, "در آنچه زکاتش واجب است، که نه مورد است")
# reverse identity names who
assert A._identity_named("دجال کیست؟", "امریکا آن مسیح دجال است که در زمین می‌چرخد")
assert A._identity_named("دجال کیست؟", "امریکا آن دجال تک‌چشم است")
# narrated question tail is interrogative
assert A._is_interrogative_sentence(
    "حضرت در جواب مفصل فسادهایی را برشمرد که مشخصات عصر دجال می باشد و فرمود آنگاه که این فسادها آشکار شود: یا أمیرالمومنین متی یخرج الدجال؟")
# expansions name موارد / alt surah / who-is phrasings
ex = A._synonym_expansions(q)
assert any("موارد" in e and "خمس" in e for e in ex), ex
ex2 = A._synonym_expansions("تفسیر سوره اخلاص چیست؟")
assert any("توحید" in e for e in ex2), ex2
ex3 = A._synonym_expansions("دجال کیست؟")
assert any("دجال همان" in e for e in ex3), ex3
q2 = "تفسیر سوره اخلاص چیست؟"
virtue = "اما کلام امیر المؤمنین (ع) در مرتبه‌ی اخلاص در توحید یعنی بالاترین درجات توحید می‌باشد"
gloss = "«صمد» یعنی کاملی که در او هیچ نقص، خلل و عیبی نیست"
named = "مخاطبان اصلی سوره‌ی توحید، انسان‌های ژرف‌اندیشی هستند"
assert A._direct_head_score(q2, gloss) > A._direct_head_score(q2, virtue)
assert A._direct_head_score(q2, named) > A._direct_head_score(q2, virtue)
print("test_v220 ok")
