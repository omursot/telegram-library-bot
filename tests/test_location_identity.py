"""Location/identity head: present identity over historical
narrative and region-scoped direction (قبله کجاست)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

IDENT = ("مراد از قبله، جهت کعبه است نه خود ساختمان و اگر "
         "ساختمان از بین رفت باید در جهت کعبه نماز گزارد [۲].")
HIST = ("چنانچه در روایت فوق آمده پیامبر (ص) سفارش نمودند که "
        "صورت براء بن معرور را به‌سمت پیامبر (ص) که در مکه بود "
        "قرار دهند، درحالی‌که آن زمان قبلۀ مسلمانان بیت المقدس بود [۱]!")
CHANGE = ("سید احمدالحسن در خصوص تغییر جهت قبله روایتی از امام "
          "باقر(ع) می‌آورند که فرموده‌اند: هنگامی که رسول خدا در "
          "مکه بود، خداوند به او دستور داد که در نمازش به‌سمت "
          "بیت المقدس رو کند [۱].")
REGION = "قبلۀ اهل عراق بین جنوب و غرب واقع می شود [۱]."
GENERIC = ("قبله مکانی است که مسلمانان به‌سوی آن رو کرده و در "
           "پیشگاه پروردگار عالم به خضوع و خشوع مشغول می‌شوند [۱].")


def test_identity_sentence():
    assert A._location_identity_sentence("قبله کجاست", IDENT)
    assert A._location_identity_sentence(
        "قبله مسلمانان کجاست", "قبله، جهت کعبه است [۱].")
    assert not A._location_identity_sentence(
        "قبله مسلمانان کجاست", GENERIC)
    assert not A._location_identity_sentence(
        "قبله مسلمانان کجاست", HIST)


def test_historical_secondary_unless_asked():
    q = "قبله مسلمانان کجاست"
    assert A._secondary_sentence(q, HIST)
    assert A._secondary_sentence(q, CHANGE)
    assert not A._secondary_sentence(q, IDENT)
    # history / another community asked: material stands
    assert not A._historical_location_narrative(
        "قبله قبل از تغییر کجا بود", HIST)
    assert not A._historical_location_narrative(
        "قبله یهود کجاست", HIST)
    assert not A._historical_location_narrative(
        "تغییر قبله چگونه بود", CHANGE)


def test_identity_outranks_historical_and_region():
    for q in ("قبله کجاست", "قبله مسلمانان کجاست"):
        assert A._direct_head_score(q, IDENT) > \
            A._direct_head_score(q, HIST)
        assert A._direct_head_score(q, IDENT) > \
            A._direct_head_score(q, REGION)
        assert A._direct_head_score(q, IDENT) > \
            A._direct_head_score(q, GENERIC)


def test_region_asked_keeps_region_direction_direct():
    q = "قبله اهل عراق کجاست"
    assert not A._region_scoped_location(q, REGION)
    assert A._direct_head_score(q, REGION) > \
        A._direct_head_score(q, IDENT)
