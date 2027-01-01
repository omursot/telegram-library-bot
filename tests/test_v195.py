"""v195: oath exclamation / untranslated Arabic body /
conditions specific-case body secondary; surah protection
head (قسم/نصر/نذر/فلق local v155)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_oath_exclamation_secondary():
    q = "شرایط صحت قسم چیست؟"
    assert A._secondary_sentence(
        q, "به خدا قسم ارکان هدایت ویران شد [۱]!")
    # oath sentence carrying condition vocabulary stays
    assert not A._secondary_sentence(
        q, "قسم برائت به شرط تصدیق دعوت خورده می‌شود و "
           "شرط آن پذیرش دعوت است [۱].")


def test_arabic_body_dropped_only_when_persian_enough():
    q = "تفسیر سوره نصر چیست؟"
    fa = ("نصر و پیروزی با اوست و خداوند بنده‌ای را برمی‌گزیند "
          "که اصل و نسبش مجهول است و پیروزی همراه اوست و این "
          "معنای سوره نصر است که در منابع آمده است [۱]. "
          "فتح مبین در چندین مورد در کتاب تفسیر سوره فاتحه و "
          "کتاب متشابهات آمده و پیروزی و یاری خداوند را بیان "
          "می‌کند و این همان نصر الهی است [۲]. "
          "یاری خداوند و پیروزی او بر دشمنان از معناهای روشن "
          "این سوره است و در منابع دعوت یمانی به آن اشاره "
          "شده و تفسیر آن را بیان کرده‌اند [۳]. "
          "پس معنای نصر در این سوره پیروزی و یاری خداوند است "
          "و فتح مبین همان پیروزی آشکار است که در منابع "
          "دعوت یمانی بیان شده است [۳].")
    ar = ("إذ نزلت عليه سورة النصر: فسبح بحمد ربك "
          "واستعد للقاء الله [۴].")
    out = A._prune_secondary(q, "بر اساس منابع: " + fa + " " + ar)
    assert "إذ نزلت" not in out
    # thin body keeps its Arabic evidence (no false refusal)
    thin = A._prune_secondary(
        q, "بر اساس منابع: نصر و پیروزی با اوست [۱]. " + ar)
    assert "إذ نزلت" in thin
    # Persian prose quoting a verse is not Arabic-dominant
    assert not A._arabic_dominant(
        "پس این آیه نازل شد: (إِنَّا أَعْطَيْنَاكَ الْكَوْثَرَ) "
        "یعنی نهری در بهشت که به پیامبر عطا شده است [۱].")


def test_conditions_case_body_secondary():
    q = "شرایط نذر چیست؟"
    assert A._secondary_sentence(
        q, "دوم: وقتی نذر کند به حج برود، اگر نیتش حجة "
           "الاسلام باشد، این دو با هم ادغام می‌شوند [۲].")
    assert A._secondary_sentence(
        q, "چهارم: اگر فردی نذر کند تنها یک روز معتکف شود، "
           "نذر او منعقد نمی‌شود [۳].")
    # the same case is body material when حج is asked
    assert not A._secondary_sentence(
        "شرایط نذر حج چیست؟",
        "دوم: وقتی نذر کند به حج برود، اگر نیتش حجة "
        "الاسلام باشد، این دو با هم ادغام می‌شوند [۲].")


def test_falaq_protection_head_beats_writing():
    q = "تفسیر سوره فلق چیست؟"
    writing = ("در کاغذی سفید با گلاب و زعفران، فاتحه، "
               "معوذتین (سوره‌های فلق و ناس) و آیة الکرسی "
               "را بنویس [۱].")
    protection = ("همیشه آیة الکرسی و سوره فلق را برای دفع "
                  "حسد قرائت کن، به خصوص هنگام فجر و غروب "
                  "تا خداوند تو را موفق دارد [۱].")
    assert A._direct_head_score(q, protection) > \
        A._direct_head_score(q, writing) + 10
