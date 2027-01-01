import os, sys
sys.path.insert(0, os.path.expanduser("~/workspace/goals/goal/files/telegram-rag-bot"))
import app.answer as A
# referent equation vs bare predicate/filler
q = "دجال کیست؟"
assert A._identity_referent_named(q, "امریکا آن مسیح دجال است که در زمین می‌چرخد")
assert not A._identity_referent_named(q, "دجال شکارچی شکار است")
assert not A._identity_referent_named(q, "کلمه دجال را کمتر کسی است که نشنیده باشد")
assert A._direct_head_score(q, "امریکا آن مسیح دجال است که در زمین می‌چرخد") > \
    A._direct_head_score(q, "دجال شکارچی شکار است")
# ritual-use secondary under tafsir, kept when asked
q2 = "تفسیر سوره اخلاص چیست؟"
ist = "اگر خواستی با کتاب خدا استخاره بگیری پس سوره اخلاص را 3 مرتبه بخوان و 3 صلوات بفرست"
assert A._secondary_sentence(q2, ist)
assert not A._secondary_sentence("فضیلت خواندن سوره اخلاص چیست؟", ist)
# alt-name tafsir piece binds
alt = "از این رو سوره‌ی توحید «قل هو» است و باقی سوره شرح و توضیح آن می‌باشد"
assert not A._secondary_sentence(q2, alt)
# facet recall expansions خمس
ex = A._synonym_expansions("شرایط وجوب خمس چیست؟")
assert any("شامل مورد" in e and "خمس" in e for e in ex), ex
assert not any(e.startswith("شرایط صحت") for e in ex), ex
print("test_v221 ok")
