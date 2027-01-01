"""v224: who-is identity zero-bound floor, description-shape
supplement specs, whois head repair, temporal-event guard
(logic 292)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_temporal_event_not_description():
    q = "سفیانی کیست؟"
    assert not A._identity_description(
        q, "سفيانی در ماه رجب خواهد بود.")
    # lineage predicate in the same sentence still counts
    assert A._identity_description(
        q, "سفیانی ملعون از وادی یابس خواهد بود و او از "
           "فرزندان عتبة بن ابو سفیان است.")
    assert A._identity_description(
        "یمانی کیست؟",
        "یمانی موعود یکی از علائم حتمی مهم ظهور امام "
        "مهدی‌(ع) است.")


def test_whois_head_identity():
    assert not A._whois_head_identity(
        "سفیانی کیست؟",
        "بر اساس منابع: یهود و سفیانی همزمان در بیت المقدس "
        "شکست می خورند [۱].")
    assert A._whois_head_identity(
        "سفیانی کیست؟",
        "بر اساس منابع: سفیانی از فرزندان عتبه بن ابی "
        "سفیان است [۱].")
    assert A._whois_head_identity(
        "دجال کیست؟",
        "بر اساس منابع: امریکا آن مسیح دجال است [۱].")
    # non who-is inert
    assert A._whois_head_identity(
        "قبله کجاست؟",
        "بر اساس منابع: مراد از قبله، جهت کعبه است [۱].")


def test_possessive_subject_not_referent():
    assert not A._identity_referent_named(
        "دجال کیست؟",
        "دشمن اصلی حضرت طبق احادیث، دجال و نیروهای دجال "
        "هستند که در مغرب زمین مستقر هستند.")
    assert A._identity_referent_named(
        "دجال کیست؟",
        "امریکا آن مسیح دجال است که در زمین می‌چرخد.")
