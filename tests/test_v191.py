"""v191: definition-shape qualifies (وصیت false refusal),
quantity/surah direct heads, khums-subtype and surah-homonym
neighbours, near-duplicate twin, final-gate waste cuts."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_definition_shape_qualifies_frequent_anchors():
    # every anchor library-frequent (no rare/specific token):
    # the sim floor refused every sentence before v191
    assert A._sentence_qualifies(
        "وصیت پیامبر چیست؟",
        "این وصیت سند محکم اثبات و معرفی همه جانشینان "
        "پیامبر (ص) تا روز قیامت است؛")
    assert A._sentence_qualifies(
        "وصیت پیامبر چیست؟",
        "پیامبر اکرم(ص) چون دیگر حجج الهی وصیت کردند و "
        "این وصیت در شب وفات ایشان بود.")


def test_definition_shape_guards():
    # compound topic: بیت المال never covers بیت‌کوین anchors
    assert not A._sentence_qualifies(
        "بیت کوین چیست؟",
        "بیت المال برای مسلمانان است و پیامبر آن را "
        "میان مردم تقسیم کرد و این کار واجب بود.")
    # who-is keeps its identity gate: mention is not identity
    assert not A._sentence_qualifies(
        "رئیس جمهور آمریکا کیست؟",
        "رئیس جمهور آمریکا بوش در دعوت خود به او نامه "
        "نوشت و او را به اسلام دعوت کرد.")


def test_quantity_head_amount_beats_enumeration():
    q = "خمس معدن چقدر است؟"
    amount = ("دوم: معادن در مورد معدن، مقدار خمس پس از کم "
              "کردن هزینهها محاسبه میشود [۱].")
    enum = ("چهارم: بعد از اینکه هزینههای مورد نیاز برای "
            "بیرون آوردن گنج و استخراج معدن مانند حفاری و "
            "پاک سازی و غیره کسر شد، آنگاه خمس (آنچه باقی "
            "مانده) واجب خواهد بود [۱].")
    nisab = ("خیر [۲] نصاب و مقدار معینی وجود ندارد، خمس "
             "هرآنچه که از هزینۀ به دست آوردن محصول معدن "
             "اضافه تر باشد کنار گذاشته می‌شود [۳].")
    assert A._direct_head_score(q, amount) > \
        A._direct_head_score(q, enum)
    assert A._direct_head_score(q, amount) > \
        A._direct_head_score(q, nisab)
    out = A._head_direct_first(
        q, "بر اساس منابع: " + enum + " " + amount)
    assert out.index("مقدار خمس") < out.index("چهارم")


def test_khums_subtype_neighbour_secondary():
    q = "خمس معدن چقدر است؟"
    assert A._secondary_sentence(
        q, "سوم: گنج گنج شامل هر مالی میشود که زیر زمین "
           "ذخیره شده باشد.")
    assert A._secondary_sentence(
        q, "دوم: خمس گنج بعد از کنار گذاشتن هزینههای "
           "استخراج همانند آنچه در بخش معادن ذکر شد واجب "
           "میگردد.")
    # mixed sentence ruling on the asked subtype stands
    assert not A._secondary_sentence(
        q, "بعد از اینکه هزینههای بیرون آوردن گنج و "
           "استخراج معدن کسر شد، آنگاه خمس واجب خواهد بود.")


def test_surah_homonym_secondary_and_binding_head():
    q = "تفسیر سوره عصر چیست؟"
    assert A._secondary_sentence(
        q, "و قول دوم: اینکه منظور از آن، روز نزول این آیه "
           "است و روز جمعه بعد از نماز عصر در حجه‌الوداع "
           "این آیه نازل شده است.")
    assert A._secondary_sentence(
        q, "تفسیر او به نام «التفسیر الکاشف» از مشهورترین "
           "تفسیرهای شیعه در عصر حاضر است.")
    assert A._secondary_sentence(
        q, "باید برای نمازهای فرض نیّت کرد، که مقصود از "
           "نمازگزاردن برای ظهر، یا عصر، پس اگر نیّت نکند "
           "نمازش مورد قبول واقع نمیگردد.")
    direct = ("در کتاب متشابهات در تفسیر سوره‌ی عصر شما "
              "فرموده‌ای: (انسان، علی بن ابی‌طالب(ع) است و "
              "او در قیاس با پیامبر خدا(ص) در زیان و خسران "
              "می‌باشد) [۲].")
    assert not A._secondary_sentence(q, direct)
    assert A._direct_head_score(q, direct) > \
        A._direct_head_score(
            q, "و قول دوم: اینکه منظور از آن، روز نزول این "
               "آیه است و بعد از نماز عصر نازل شده است.")


def test_final_guard_explicit_surah_binding():
    direct = ("بر اساس منابع: در کتاب متشابهات در تفسیر "
              "سوره‌ی عصر شما فرموده‌ای: (انسان، علی بن "
              "ابی‌طالب(ع) است و در زیان و خسران می‌باشد) "
              "[۱].")
    assert A._final_topic_guard(
        "تفسیر سوره عصر چیست؟", direct, direct) == direct


def test_near_duplicate_twin_pruned():
    clean = ("در کتاب متشابهات در تفسیر سوره‌ی عصر شما "
             "فرموده‌ای: (انسان، علی بن ابی‌طالب(ع) است و "
             "او در قیاس با پیامبر خدا(ص) در زیان و خسران "
             "می‌باشد) [۱].")
    garbled = ("پرسووش: در کتاب متشابهات در تفسیر سورهی "
               "عصر شما فرمود هی: (انسان، علی بن ابیطالب(ع) "
               "است و او در قیاس با پیامبر خدا(ص) در زیان "
               "و خسران میباشد) [۲].")
    out = A._prune_secondary(
        "تفسیر سوره عصر چیست؟",
        "بر اساس منابع: " + clean + " " + garbled)
    assert "پرسووش" not in out and "متشابهات" in out, out


def test_final_head_direct():
    q = "خمس معدن چقدر است؟"
    assert A._final_head_direct(
        q, "بر اساس منابع: دوم: معادن در مورد معدن، مقدار "
           "خمس پس از کم کردن هزینهها محاسبه میشود [۱].")
    assert not A._final_head_direct(
        "تفسیر سوره عصر چیست؟",
        "بر اساس منابع: و قول دوم: اینکه منظور از آن، روز "
        "نزول این آیه است و بعد از نماز عصر نازل شده است "
        "[۱].")


def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 249
