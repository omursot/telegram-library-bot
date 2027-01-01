import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_other_kafara_head_secondary():
    from app.answer import _secondary_sentence
    assert _secondary_sentence(
        "حکم غیبت کردن چیست و کفاره آن چیست؟",
        "کفاره در این دو مورد عبارت است از ابتدا آزاد کردن یک بنده، و اگر ناتوان بود دو ماه پی درپی روزه بگیرد، و اگر عاجز بود شصت مسکین را اطعام کند.")


def test_example_and_asker_secondary():
    from app.answer import _secondary_sentence
    assert _secondary_sentence(
        "شرایط صحت نماز چیست؟",
        "در این مثال صحت نماز ظهر متوقف بر خواندن نماز عشا نیست.")
    assert _secondary_sentence(
        "حکم دست دادن مرد با زن نامحرم چیست؟",
        "خواهش می‌کنم برای ما حدود سخن گفتن و تعامل داشتن زن با مرد بیگانه (نامحرم) را مشخص نمایید.")
    assert _secondary_sentence(
        "تفسیر سوره همزه چیست و همزه و لمزه یعنی چه؟",
        "و به معنای اعتقاد سنگین است، درصورتی‌که آیه را با وقف و مخفف کردن همزه بخواند.")
    assert _secondary_sentence(
        "شرایط توبه واقعی چیست و چگونه باید توبه کرد؟",
        "شرط دوم: آزاد بودن؛ ولی اگر فوت کند، قضا نمودن حج به‌جای او واجب نیست.")


def test_final_topic_guard_refuses_topic_absent():
    from app.answer import _final_topic_guard, NOT_FOUND
    q = "حکم وقف چیست و شرایط صحت وقف چه چیزهایی است؟"
    body = "بر اساس منابع: علت ازدواج موقت در اسلام و شرایط عمل به آن به سادگی پیش نمی‌آید [۲]."
    assert _final_topic_guard(q, body, body) == NOT_FOUND
    with_topic = body + " وقف مسجد را نمی‌توان به مدرسه تغییر داد [۱]."
    out = _final_topic_guard(q, with_topic, body)
    assert "وقف مسجد" in out.split(".")[0]


def test_final_guard_facet_exceptions():
    from app.answer import _final_topic_guard, NOT_FOUND
    q = "تفسیر سوره کوثر چیست و کوثر یعنی چه؟"
    body = "بر اساس منابع: فاطمه زهرا خیر کثیر است و نهری در بهشت عطا شده است [۱]."
    assert _final_topic_guard(q, body, body) == body
    q2 = "مهدی اول کیست؟"
    body2 = "بر اساس منابع: احمدالحسن همان مهدی اول و یمانی موعود است [۱]."
    assert _final_topic_guard(q2, body2, body2) == body2
    q3 = "حکم وقف چیست و شرایط صحت وقف چه چیزهایی است؟"
    body3 = "بر اساس منابع: علت ازدواج موقت در اسلام و شرایط عمل به آن [۲]."
    assert _final_topic_guard(q3, body3, body3) == NOT_FOUND
