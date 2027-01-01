"""v236: imam arrangement, garble tail, facet-parent enum (logic 304)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

Q_IMAM = "شرایط امام جماعت چیست؟"
HAEL = "در صورت وجود حائل بین امام و مأموم، نمازجماعت صحیح نخواهد بود، مگر آنکه زن باشد."
SAF = "یازده: اگر زنان در صف آخر باشند و قصد ملحق شدن به جماعت داشته باشند، زن‌ها عقب‌تر بروند."

def test_imam_arrangement_secondary():
    assert A._secondary_sentence(Q_IMAM, HAEL)
    assert A._secondary_sentence(Q_IMAM, SAF)
    # genuine imam conditions stay
    assert not A._secondary_sentence(
        Q_IMAM, "زن نمی‌تواند امام جماعت شود و امام باید مرد باشد.")
    assert not A._secondary_sentence(
        Q_IMAM, "امام جماعت باید دارای این شرایط باشد: ایمان، عدالت، عقل، حلال‌زاده بودن، و بلوغ.")
    assert not A._secondary_sentence(
        Q_IMAM, "لازم نیست امام جماعت نیت امامت داشته باشد.")
    # asking the congregation's validity keeps حائل
    assert not A._secondary_sentence("شرایط صحت نماز جماعت چیست؟", HAEL)

def test_qasd_collocation_bound():
    assert not A._conditions_bound_sentence(Q_IMAM, SAF)
    # نذر قصد قربت still binds; توبه items still bind
    assert A._conditions_bound_sentence(
        "شرایط نذر چیست؟", "نذر باید با قصد قربت انجام شود.")
    assert A._conditions_bound_sentence(
        "شرایط توبه چیست؟",
        "توبه با پشیمانی و ندامت و قصد بازگرداندن دارایی‌ها محقق می‌شود.")

RISH = ("بر مکلف واجب است که از تراشیدن ریش هایش اجتناب کند، چون عملی "
        "حرام و از گناهان صغیره است که سبب دوری از خدا و سلب توفیق ود شمی [۳].")

def test_garble_tail():
    assert A._garble_fragment_sentence(RISH)
    assert A._secondary_sentence("حکم تراشیدن ریش چیست؟", RISH)
    clean = RISH.replace("ود شمی", "می‌شود")
    assert not A._garble_fragment_sentence(clean)
    # enumeration opener ending in short nouns stays
    assert not A._garble_fragment_sentence(
        "شرایط وجوب این عبادت عبارت‌اند از بلوغ و عقل و اسلام و حریت و حج و صوم.")
    # honorific tail stays
    assert not A._garble_fragment_sentence(
        "این حکم از امام صادق علیه السلام نقل شده و در کتاب‌های معتبر آمده است و همه فقها بر آن اتفاق دارند علیه السلام.")

def test_facet_parent():
    assert A._facet_parent_anchor("شرایط استطاعت حج چیست؟") == "حج"
    assert A._facet_parent_anchor("شرایط نیابت حج چیست؟") is None
    assert A._facet_parent_anchor("شرایط وجوب حج چیست؟") is None

def test_gather_whole_list_partial():
    opener = "حجة الاسلام با وجود پنج شرط واجب می‌شود: اول: بلوغ و کامل شدن عقل."
    pieces = [
        "سوم: زاد و راحله اسباب سفر برای کسی شرط است که باید مسافرت کند.",
        opener,
        "مادر در محرم کردن فرزند ولایت دارد. دوم: آزاد بودن برده نبودن.",
        "چهارم: مخارج خانواده تا زمان بازگشتن از حج را داشته باشد.",
    ]
    out = A._atomic_enum_pieces(pieces, "شرایط استطاعت حج چیست؟")
    joined = " ".join(out)
    # items gathered into one unit even though پنجم missing
    unit = [p for p in out if "پنج شرط" in p]
    assert unit and "سوم:" in unit[0] and "دوم:" in unit[0] \
        and "چهارم:" in unit[0]
    assert "ولایت دارد" in joined  # glued prefix kept separately
