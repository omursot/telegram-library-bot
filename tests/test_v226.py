"""v226 whois event narrative, question-echo before ref,
boundary-shift seam (logic 294)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_event_narrative():
    q = "سفیانی کیست؟"
    for s in [
        "یعني سفیاني در شام بخشي از نیروها شکست داده و به مصر عقب میراند و با ایرانیه ا جنگیده و آنها را به عراق پس میراند.",
        "پس اگر چنين شد مردم در آن طمع کرده و سفيانی خروج می‌کند و فرمود: برای بنی‌فلان حکومتی است.",
        "یهود و سفیانی همزمان در بیت المقدس شکست می خورند و با حضرت قرار داد آتش بس می بندد.",
        "هشت ماه بعد از ظهور با شکست نهائی سفیانی، غرب از خاورمیانه عقب نشینی کرده و قرارداد آتش بس هشت ساله امضا می شود.",
        "هفت حادثه قبل از خروج سفیانی در احادیث به وقایعی اشاره شده که قبل از خروج سفیانی اتفاق خواهد افتاد.",
        "کوفه شما چنین چیزی را مطالبه کنی و بگویی سفیانی کجا است؟!",
        "آیا این فرد مجاهد حقی است یا مزدور آمریکایی است، یا همان سفیانی مذکور در احادیث است؟",
    ]:
        assert A._whois_body_filler(q, s), s
    # identity sentences survive
    for s in [
        "سفیانی از فرزندان عتبه بن ابی سفیان است.",
        "و سفیانی یکی از علامت‌های واضح ظهور امام مهدی (ع) است.",
        "و اما سفیانی، پس او مردی منحرف و جنایتکار است که حقیقت خود را نمی داند.",
    ]:
        assert not A._whois_body_filler(q, s), s
    # event question keeps event body
    assert not A._whois_body_filler(
        "سفیانی کی خروج می‌کند؟",
        "سفیانی در ماه رجب خروج می‌کند و در شام شکست می خورد.")

def test_identity_main_clause_exempt():
    assert not A._whois_body_filler(
        "دجال کیست؟",
        "امریکا آن مسیح دجال است که در زمین می‌چرخد و جنگیده است.")
    assert not A._whois_body_filler(
        "خراسانی کیست؟",
        "دومین رهبر قیام و انقلاب شیعی در ایران همان خراسانی مذکور در احادیث می باشد.")
    assert not A._whois_body_filler(
        "یمانی کیست؟",
        "پرچم یمانی، پرچم هدایت است و زمینه‌ساز ظهور امام مهدی است.")
    # event before copula: argumentative, not exempt
    assert A._whois_body_filler(
        "یمانی کیست؟",
        "چرا هنوز که سفیانی و خراسانی خروج نکرده‌اند، یمانی ظاهر شده است؟")

def test_boundary_shift_seam():
    # df-dependent: only fires with phrase asset loaded;
    # shape guard alone must not condemn clean prose
    assert A._seam_hard_count_raw(
        "دومین رهبر قیام و انقلاب شیعی در ایران همان خراسانی مذکور در احادیث می باشد.") < 2

def test_referent_timing_and_garble_fp():
    assert not A._identity_referent_named(
        "سفیانی کیست؟",
        "به عالوه این ظهور کوچک موهومی که پیش از ظهور سفیانی است باید پیش از ظهور یمانی نیز اتفاق بیفتد.")
    assert not A._identity_referent_named(
        "دجال کیست؟",
        "ظهور مهدی با ساختگی و جعلی بهصورت را خود که هایی دجال است.")
    assert A._identity_referent_named(
        "دجال کیست؟", "امریکا آن مسیح دجال است.")
