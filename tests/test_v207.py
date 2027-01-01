"""v207: fresh body cleanup — lecture meta, questioner voice,
historical food prohibition, method nafila edge, chapter
furniture, conditions recommendation, Arabic quotation."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_lecture_meta_and_questioner_voice():
    q = "توکل یعنی چه؟"
    assert A._secondary_sentence(
        q, "سخنرانی امروز ما با عنوان «توکل بر خدا و تأثیر آن بر نفس انسانی» است")
    assert not A._secondary_sentence(
        q, "توکل بر خدا یعنی به‌کار گرفتن اسباب و اعتماد بر خدا")
    q2 = "حکم وام گرفتن از بانک چیست؟"
    assert A._secondary_sentence(
        q2, "سؤالی دارم: وام‌دهنده «سود» برایش اهمیت بسیار دارد")
    assert not A._secondary_sentence(
        q2, "پرداخت سود وام به بانک جایز نیست و حرام محسوب می‌شود")

def test_historical_food_not_ruling():
    q = "حکم خوردن گوشت شتر چیست؟"
    assert A._secondary_sentence(
        q, "آنان به شرایعی که در تورات آمده بود -اعم از حرام بودن خوردن گوشت شتر- ایمان داشتند")
    assert A._secondary_sentence(
        q, "یعقوب خوردن گوشت شتر را بر خود حرام کرده بود")
    assert A._secondary_sentence(
        q, "اگر می‌خواهی ادرار شتر بنوشی بدان که نوشیدن ناپاکی جایز نیست")
    assert not A._secondary_sentence(
        q, "خوردن گوشت شتر حلال است")

def test_method_nafila_edge_and_chapter():
    q = "نماز عید چگونه خوانده می‌شود؟"
    assert A._secondary_sentence(
        q, "همچنین خواندن نافله، قبل و بعد از نماز عید مکروه است")
    assert not A._secondary_sentence(
        q, "چگونگی آن به شرح زیر است: نماز عید دو رکعت است")
    assert A._secondary_sentence(
        q, "فصل دوم: نماز عیدین شامل نماز و سنت های آن است")
    comp = "چگونگی آن به شرح زیر است: نماز عید دو رکعت است"
    edge = "همچنین خواندن نافله قبل و بعد از نماز عید مکروه است"
    assert A._direct_head_score(q, comp) > A._direct_head_score(q, edge) + 3

def test_conditions_recommendation_and_fragment_head():
    q = "شرایط صحت عقد ازدواج چیست؟"
    assert A._secondary_sentence(
        q, "مستحب است که با زن مؤمن ازدواج کند و این مورد در صحت عقد شرط نیست")
    assert not A._secondary_sentence(
        q, "در عقد ازدواج حضور دو شاهد شرط است")
    q2 = "تفسیر سوره فیل چیست؟"
    frag = "زیرا خدای تعالی در سوره فیل نعمت خود را بر قریش یادآوری کرده است"
    direct = "سوره فیل درباره هلاکت سپاه حبشه و اصحاب فیل است"
    assert A._direct_head_score(q2, direct) > A._direct_head_score(q2, frag)

def test_word_salad_and_wine_narrative():
    q = "حکم خوردن گوشت شتر چیست؟"
    assert A._secondary_sentence(
        q, "حضرت فرمود اسرائیل اگر گوشت شتر می خورد درد شدیدی احساس می و نمود حرام خود بر را شتر گوشت پس کرد")
    assert A._secondary_sentence(
        q, "شما تشنۀ شراب از رودخانۀ شرابی که آنجا جاری است مست خواهید شد")
    assert not A._secondary_sentence(q, "خوردن گوشت شتر حلال است و جایز است")

def test_final_guard_no_anchor():
    q = "حکم خوردن گوشت شتر چیست؟"
    junk = "بر اساس منابع: و اگر شخص صحیح عقد کند ازدواج گرفتن اجازه از قبل اضطرار [۱]."
    assert A._final_topic_guard(q, junk, junk) == A.NOT_FOUND
    ok = "بر اساس منابع: خوردن گوشت شتر حلال است [۱]."
    assert A._final_topic_guard(q, ok, ok) == ok
