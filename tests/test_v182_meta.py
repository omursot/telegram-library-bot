"""v182: site metadata inside answer sentences.

Watchdog 2027-01-01 («نشانه‌های شناخت یمانی موعود…»): the live
body carried WordPress furniture inside a sentence — «از ali03131
/ 6 می 2023 رابطهٔ_علائم_ظهور_با_شناخت_منجی_موعود یکی از
مهم‌ترین…» (Latin username, Latin-digit Gregorian date, underscore
title slug) and a «به‌قلم:» author line glued to prose. Such
furniture is stripped to the real sentence in the cleaning gates,
and a sentence still carrying it fails the readable gate.
Legitimate Latin (book names, B12, COVID19) and Persian-digit
dates must survive untouched.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RAW = ("از ali03131 / 6 می 2023 "
       "رابطهٔ_علائم_ظهور_با_شناخت_منجی_موعود یکی از مهم‌ترین و "
       "البته چالشی‌ترین مسائل دکترین مهدویت و منجی‌گرایی در "
       "ادیان مختلف به‌خصوص ادیان ابراهیمی (یهودیت، مسیحیت، "
       "اسلام)، تحلیل علائم ظهور موعود است.")
CLEAN = ("یکی از مهم‌ترین و البته چالشی‌ترین مسائل دکترین "
         "مهدویت و منجی‌گرایی در ادیان مختلف به‌خصوص ادیان "
         "ابراهیمی (یهودیت، مسیحیت، اسلام)، تحلیل علائم ظهور "
         "موعود است.")


def test_watchdog_byline_slug_stripped_to_prose():
    import app.answer as A
    assert A._has_site_metadata(RAW)
    assert A._strip_site_metadata(RAW) == CLEAN
    # unstripped it must not reach the reader; stripped it may
    assert not A._sentence_readable(RAW)
    assert A._sentence_readable(CLEAN)


def test_clean_answer_text_strips_metadata_keeps_citation():
    import app.answer as A
    ans = ("بر اساس منابع: " + RAW[:-1] + " [۲]. نشانه‌های ظهور "
           "موعود در روایات بسیار است و شناخت او از راه وصیت و "
           "علم و پرچم ممکن می‌شود [۳].")
    out = A._clean_answer_text(ans)
    assert "ali03131" not in out and "2023" not in out, out
    assert "_" not in out, out
    assert "یکی از مهم‌ترین" in out and "[۲]" in out, out
    assert "شناخت او از راه وصیت" in out, out


def test_byline_author_line_stripped():
    import app.answer as A
    raw = ("از ali03131 / 1 سپتامبر 2023 به‌قلم: شیخ عباس فتحیه "
           "تاکنون سه رویکرد دربارۀ نشانه‌های ظهور را بررسی "
           "کردیم و با بیان دلایل بطلان رویکرد اول و دوم، به "
           "توضیح هفت پیش‌فرض پرداختیم.")
    out = A._strip_site_metadata(raw)
    assert out.startswith("تاکنون سه رویکرد"), out
    assert "فتحیه" not in out and "به‌قلم" not in out, out
    assert not A._sentence_readable(raw)


def test_byline_variants():
    import app.answer as A
    # WordPress «از کاربرN / date» head
    out = A._strip_site_metadata(
        "از کاربر2 / 15 آگوست 2018 دکتر شیخ محمد عطیه در این "
        "مقاله نشانه‌های ظهور را بررسی کرده است و دلایل آن را "
        "بیان می‌کند.")
    assert out.startswith("دکتر شیخ محمد عطیه"), out
    # date + slug with no author
    out = A._strip_site_metadata(
        "6 می 2023 رابطهٔ_علائم_ظهور_با_شناخت_منجی_موعود یکی از "
        "مهم‌ترین مسائل دکترین مهدویت در ادیان مختلف است.")
    assert out.startswith("یکی از مهم‌ترین"), out
    # byline glued mid-sentence
    out = A._strip_site_metadata(
        "شناخت موعود از راه نشانه‌ها ممکن است از ali03131 / 6 می "
        "2023 رابطهٔ_علائم_ظهور یکی از مهم‌ترین مسائل مهدویت در "
        "ادیان ابراهیمی است.")
    assert "ali03131" not in out and "_" not in out, out
    assert "شناخت موعود" in out and "یکی از مهم‌ترین" in out, out


def test_url_email_domain_stripped():
    import app.answer as A
    raw = ("این سخن در سایت https://almahdyoon.co/article/123 و "
           "نیز www.varesin.org آمده است و معنای آن روشن است.")
    out = A._strip_site_metadata(raw)
    assert "http" not in out and "www" not in out, out
    assert "معنای آن روشن است" in out, out
    assert not A._sentence_readable(raw)
    out = A._strip_site_metadata(
        "برای تماس با سایت info@almahdyoon.co یا نشانی "
        "almahdyoon.co مراجعه کنید تا پاسخ پرسش خود را دریافت "
        "نمایید.")
    assert "@" not in out and ".co" not in out, out


def test_metadata_only_sentence_excluded():
    import app.answer as A
    assert A._strip_site_metadata(
        "رابطهٔ_علائم_ظهور_با_شناخت_منجی_موعود") == ""
    assert A._strip_site_metadata("ali03131") == ""
    ans = ("بر اساس منابع: نشانه‌های ظهور موعود در روایات بسیار "
           "است و شناخت او از راه وصیت ممکن می‌شود [۱]. "
           "از ali03131 / 6 می 2023 رابطهٔ_علائم_ظهور [۲].")
    out = A._clean_answer_text(ans)
    assert "ali03131" not in out and "_" not in out, out
    assert "شناخت او از راه وصیت" in out, out


def test_legitimate_latin_and_persian_digits_untouched():
    import app.answer as A
    for s in (
        # Latin book name + Persian-digit volume/page
        "نام این کتاب The Message است و در جلد ۵ صفحه ۱۲۳ "
        "نشانه‌های ظهور موعود را شرح داده است.",
        # short Latin+digit terms are not usernames
        "ویتامین B12 برای بدن لازم است و کمبود آن موجب خستگی "
        "و ضعف عمومی در انسان می‌شود.",
        "نشانه‌های ظهور در کتاب Bitcoin و بیماری COVID19 در "
        "۲۱ دی ۱۴۰۰ بررسی شد و جلد ۵ صفحه ۱۲۳ آن را شرح "
        "داده است.",
        # author attribution in prose (no colon) is content
        "به قلم سید احمد الحسن، کتاب پاسخ‌های روشنگر بر بستر "
        "امواج نوشته شده است و مسائل بسیاری را پاسخ می‌دهد.",
        # Gregorian date inside prose, not a byline
        "در 6 می 2023 میلادی این مقاله منتشر شد و مردم آن را "
        "خواندند و درباره آن گفتگو کردند.",
    ):
        assert not A._has_site_metadata(s), s
        assert A._strip_site_metadata(s) == s, s
    assert A._sentence_readable(
        "نام این کتاب The Message است و در جلد ۵ صفحه ۱۲۳ "
        "نشانه‌های ظهور موعود را شرح داده است.")
