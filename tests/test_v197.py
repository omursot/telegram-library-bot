"""v197 fresh12 heads: recipient vs obligation, other-subtype
tax, person-bound qada, historical narrative, specific-case
head, measure definition, slaughter conditions, surah masad
synonym expansions, black-clothing synonym."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def _better(q, good, bad):
    assert A._direct_head_score(q, good) > \
        A._direct_head_score(q, bad), (
            A._direct_head_score(q, good),
            A._direct_head_score(q, bad))


def test_recipient_not_obligation():
    _better("شرایط وجوب خمس چیست؟",
            "خمس در سود تجارت پس از گذشت یک سال واجب "
            "می‌گردد و شرایط وجوب آن بلوغ و عقل است [۱].",
            "ششم: یکی از شروط استحقاق خمس، مؤمن بودن است، "
            "ولی عدالت شرط نیست [۱].")


def test_other_subtype_tax():
    _better("زکات گندم چقدر است؟",
            "زکات در غلات چهارگانه گندم و جو و خرما و کشمش "
            "با رسیدن به حدنصاب واجب می‌گردد [۱].",
            "برای هر پنج شتر یک گوسفند به‌عنوان زکات پرداخت "
            "می‌شود و این کار تا بیست‌وپنج شتر ادامه "
            "می‌یابد [۱].")


def test_person_bound_qada():
    _better("نماز قضای پدر بر پسر بزرگ واجب است؟",
            "آنچه از پدر قضا شده است را پسر بزرگ باید قضا "
            "کند و وجوب از پسر بزرگتر ساقط نمی‌شود [۱].",
            "قضای نماز واجبی که فوت شده واجب است، فرقی "
            "نمی‌کند عمدا فوت شده باشد یا از روی سهو [۱].")


def test_historical_not_ruling():
    _better("حکم پوشیدن لباس سیاه برای مرد چیست؟",
            "پوشیدن لباس مشکی در طول سال، نه مستحب است و "
            "نه مکروه [۱].",
            "پوشیدن لباس سیاه (رنگ رسمی عباسیان) را کنار "
            "گذاشت و آن را با لباس سبز جایگزین کرد [۱].")


def test_specific_case_not_definition():
    _better("حکم طلاق خلع چیست؟",
            "خلع عبارت است از طلاق دادن در برابر دریافت "
            "عوض همراه با تنفر زن از مرد [۱].",
            "خلع کردن زن حامله‌ای که خون می‌بیند صحیح است، "
            "همانطور که طلاق دادن او صحیح است [۱].")
    _better("آب کر چیست و چه حکمی دارد؟",
            "آب کر مقدار معینی از آب است که اندازه و حجم "
            "آن در شرع مشخص شده است [۱].",
            "در حالت اختیار نمی‌توان میزان آب کر را با "
            "کیلوگرم تعیین نمود اما در حال اضطرار اشکالی "
            "ندارد [۱].")


def test_slaughter_conditions():
    _better("شرایط ذبح شرعی چیست؟",
            "از شرایط ذبح شرعی رو به قبله بودن ذبیحه و "
            "بریدن رگ‌ها با آهن و نام خدا بردن است [۱].",
            "در مورد محصولات حیوانی، اگر در کشور اسلامی "
            "تولید شده باشد الزاما به معنی ذبح شرعی نیست "
            "[۱].")


def test_masad_synonym_expansions():
    ex = A._synonym_expansions("تفسیر سوره مسد چیست؟")
    assert any("ابولهب" in e for e in ex[:6])
