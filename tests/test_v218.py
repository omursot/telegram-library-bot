import os, sys
sys.path.insert(0, os.path.expanduser("~/workspace/goals/goal/files/telegram-rag-bot"))
import app.answer as A
# conditional-announcement head fronts verbatim ruling clause
ans = ("بر اساس منابع: اگر فکر می‌کند کسی با شرط بندی بازی می‌کند، بر او است که "
       "اعلامیه ای نصب کند و در آن بیان کند شرط بندی از نظر شرعی جایز نیست [۱]. "
       "اگر در آن شرط‌بندی مطرح نباشد جایز است [۲].")
out = A._head_direct_first("حکم قمار چیست؟", ans)
assert out.startswith("بر اساس منابع: شرط بندی از نظر شرعی جایز نیست [۱]."), out[:120]
# synonym phrase match for ZWNJ synonym
assert A._syn_match("شرط بندی از نظر شرعی جایز نیست", A._SYNONYMS["قمار"])
print("test_v218 ok")
