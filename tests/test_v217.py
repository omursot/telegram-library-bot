import os, sys
sys.path.insert(0, os.path.expanduser(
    "~/workspace/goals/goal/files/telegram-rag-bot"))
import app.answer as A

# facet-bound enumeration: وجوب enumeration beats subtype
q = "شرایط وجوب حج چیست؟"
good = "حجة الاسلام با وجود پنج شرط واجب می‌شود: اول: بلوغ و کامل شدن عقل"
sub = "این نوع حج چهار شرط دارد: نیت در ماه‌های مخصوص اعمال حج باشد"
assert A._direct_head_score(q, good) > A._direct_head_score(q, sub), (
    A._direct_head_score(q, good), A._direct_head_score(q, sub))
# subtype's own question keeps its enumeration direct, other
# subtype penalised
q2 = "شرایط حج تمتع چیست؟"
assert A._direct_head_score(q2, sub) > A._direct_head_score(
    q2, "حج قران سه شرط دارد: نیت کند، آن را در ماه‌های حج انجام دهد")
print("test_v217 ok")
