"""v225 phrase lane, ref-over-desc upgrade, clause salvage,
filler twins (logic 293)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_filler_twins():
    q="دجال کیست؟"
    assert A._whois_meta_filler(q,"علتش هم این است که در تمام کتاب‌های مقدس ادیان از او سخن به میان آمده است و پیامبری نبوده مگر اینکه امتش را نسبت به دجال هشدار داده است!")
    assert A._whois_body_filler(q,"اکبر امر من لدن ادم ٢- دجال بزرگترین فتنه از آدم تا قیامت است")
    assert A._whois_body_filler(q,"این سخن شما که می‌گویی کسی محاسبه کرده که عدد دجال یا وحش برابر است، سخنی باطل است")
    assert not A._whois_body_filler(q,"امریکا آن مسیح دجال است که در زمین می‌چرخد.")

def test_khorasani_shapes():
    q="خراسانی کیست؟"
    assert A._identity_description(q,"پرچم خراسانی هم هدایتگر است.")
    assert A._identity_referent_named(q,"دومین رهبر قیام و انقلاب شیعی در ایران همان خراسانی مذکور در احادیث می باشد.")
    assert A._whois_body_filler(q,"نا سلامتی خراسانی پرچم دار و زمینه ساز قیام امام زمانه")
    assert not A._identity_description(q,"خراسانی و سفیانی و یمانی در یک سال و یک ماه و یک روز است.")
    assert not A._identity_referent_named(q,"جنبش یمانی، جنبش سفیانی و جنبش خراسانی هستند.")

def test_head_referent():
    assert not A._whois_head_referent("دجال کیست؟","بر اساس منابع: دجال بزرگترین پدیده در تاریخ بشر است [۱].")
    assert A._whois_head_referent("دجال کیست؟","بر اساس منابع: امریکا آن مسیح دجال است [۱].")
    assert A._whois_head_identity("دجال کیست؟","بر اساس منابع: دجال بزرگترین پدیده در تاریخ بشر است [۱].")
