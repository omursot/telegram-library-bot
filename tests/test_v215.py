import os, sys
sys.path.insert(0, os.path.expanduser(
    "~/workspace/goals/goal/files/telegram-rag-bot"))
import app.answer as A

# source vocabulary synonyms (v215)
assert "شرط‌بندی" in A._SYNONYMS["قمار"]
assert "میسر" not in A._SYNONYMS["قمار"]  # میسّر = possible
assert "خریدوفروش" in A._SYNONYMS["بیع"]
assert "پوشش" in A._SYNONYMS["حجاب"]

# event gloss is not a positive definition
assert not A._positive_definition_sentence(
    "حجاب یعنی چه؟",
    "«و کان بینهما حجاب یتلأ لأ» یعنی حجاب در یک لحظه "
    "برداشته می‌شد و در لحظه‌ای دیگر برمی‌گشت.")
assert A._positive_definition_sentence(
    "شفاعت یعنی چه؟",
    "شفاعتشان در روز قیامت به اثبات رسیده است و اجماع "
    "نظر دارند.")

# era homonym / metaphysical hijab homonym
assert A._homonym_only(
    "تفسیر سوره عصر چیست؟",
    "دوران حکمرانی او عصر طلایی نامیدند.", {"عصر"})
assert not A._homonym_only(
    "تفسیر سوره عصر چیست؟",
    "منظور از انسان در سوره عصر، جنس انسان است.", {"عصر"})
assert A._homonym_only(
    "حجاب یعنی چه؟",
    "این همان مقام محمود است که پیامبر به آن دست یافت.",
    {"حجاب"})
assert not A._homonym_only(
    "حجاب یعنی چه؟",
    "حدود شرعی پوشش و حجاب زن شامل پوشاندن صورت نمی‌شود.",
    {"حجاب"})
assert not A._homonym_only(
    "حجاب‌های ظلمت و نور چیست؟",
    "خداوند را هفتاد حجاب است از نور و ظلمت.", {"حجاب"})

# author-meta secondary, meaning clause survives composite
# raw meta rule false-refused عصر (v214/v215): clause-level
# prune only, composite stays evidence until composition
pruned = A._prune_secondary(
    "تفسیر سوره عصر چیست؟",
    "بر اساس منابع: اما در این عالم، منظور از انسان، جنس "
    "انسان می‌باشد [۱]؛ آنچه در تفسیر سوره‌ی والعصر بیان "
    "داشتم، در مرتبه‌ی عالی از قرآن بود [۲]؛ یعنی در "
    "جایی که غیر از محمد، علی و فاطمه وجود دیگری نیست "
    "[۲].")
assert "بیان داشتم" not in pruned, pruned
assert "فاطمه" in pruned, pruned

# interleaved nominal heading splice
assert A._has_interleaved_heading(
    "جنس پوشش نباید نازک باشد که زوم و حدود حجاب در "
    "اسلام مهدی اول :فرمودند پوشانيدن صورت بر زن واجب "
    "نيست.")
assert not A._has_interleaved_heading(
    "پوشانیدن صورت بر زن واجب نیست و بقیه‌ی اعضا باید "
    "پوشانیده شود.")
print("test_v215 ok")
