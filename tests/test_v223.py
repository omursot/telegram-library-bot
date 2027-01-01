"""v223: who-is description identity (سفیانی), body filler
classes (یمانی/مهدی اول), referent tightening, عصر
final-gate-equivalence speed guard (logic 291)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_identity_description():
    q = "سفیانی کیست؟"
    assert A._identity_description(
        q, "سفیانی از فرزندان عتبه بن ابی سفیان است.")
    assert A._identity_description(
        q, "و اما سفیانی، پس او مردی منحرف و جنایتکار است "
           "که حقیقت خود را نمی‌داند.")
    assert A._identity_description(
        q, "سفیانی یکی از علائم حتمی ظهور امام مهدی (ع) است.")
    assert A._identity_description(
        q, "سفیانی نماد جبهه‌ی باطلی است که مقابل یمانی "
           "می‌ایستد.")
    # ezafe modifier is not subject position
    assert not A._identity_description(
        q, "خدای سفیانی‌ها در آسمان است.")
    assert not A._identity_description(
        q, "امر سفیانی از جانب خدا حتمی است.")
    assert not A._identity_description(
        "دجال کیست؟",
        "کلمه دجال را کمتر کسی است که نشنیده باشد!")
    # asker echo
    assert not A._identity_description(
        q, "اگر شما یمانی هستی پس سفیانی کیست؟")
    assert A._identity_description(
        "یمانی کیست؟",
        "یمانی حجتی است که عصمت او منصوص می‌باشد و یمانی "
        "زمینه‌ساز امام مهدی (ع) است.")
    # non who-is inert
    assert not A._identity_description(
        "حکم سفیانی چیست؟",
        "سفیانی از فرزندان عتبه بن ابی سفیان است.")


def test_referent_tightening():
    # group equation is not a referent naming
    assert not A._identity_referent_named(
        "یمانی کیست؟",
        "اصحاب الیمین که همان اصحاب یمانی هستند، ظرف بیست "
        "و هفت حرف علم می‌باشند.")
    # common-noun subject + negated copula
    assert not A._identity_referent_named(
        "یمانی کیست؟",
        "پرچم یمانی نیست آن پرچم هدایت است.")
    assert not A._identity_referent_named(
        "مهدی اول کیست؟",
        "اینها صفات یمانی منصور و صفات مهدی اول میباشد.")
    # real equations stand
    assert A._identity_referent_named(
        "دجال کیست؟",
        "امریکا آن مسیح دجال است که در زمین می‌چرخد.")
    assert A._identity_referent_named(
        "مهدی اول کیست؟",
        "یمانی و مهدی اول و اولین انصار، همگی شخصیت "
        "یکسانی هستند.")


def test_whois_body_filler():
    q = "یمانی کیست؟"
    assert A._whois_body_filler(
        q, "وصی = الیمانی = 16 ، بعد از حساب کردن آن دو با "
           "جمع کوچک")
    assert A._whois_body_filler(
        q, "معرفی کامل قبلی عکس مشترک پروفایل یمانیون در "
           "ساعت 24 امشب طوفان دوم نوح در راه است!")
    assert A._whois_body_filler(
        q, "تنها به ذکر روایت زیر بسنده می‌کنیم: قبل قیام "
           "القائم خمس علامات محتومات: الیمانی و السفیانی")
    assert A._whois_body_filler(
        "سفیانی کیست؟",
        "خدای سفیانی‌ها در ثلث پایانی شب به دنیا فرود "
        "می‌آید.")
    assert A._whois_body_filler("سفیانی کیست؟",
                                "مگر با سفیانی!")
    assert A._whois_body_filler(
        "مهدی اول کیست؟",
        "یعنی شما در نشر علمی که مهدی اول آورده است شرکت "
        "می‌جویی.")
    assert A._whois_body_filler(
        "مهدی اول کیست؟",
        "در اول مهدی برای شده ذکر اسم اولین بنابراین است.")
    # identity material stands
    assert not A._whois_body_filler(
        q, "یمانی حجتی است که عصمت او منصوص می‌باشد.")
    assert not A._whois_body_filler(
        "مهدی اول کیست؟",
        "یمانی و مهدی اول و اولین انصار، همگی شخصیت "
        "یکسانی هستند.")
    # exemptions
    assert not A._whois_body_filler(
        "نشانه‌های ظهور چیست؟",
        "پیش از قیام قائم پنج نشانه حتمی است: یمانی، "
        "سفیانی، صیحه آسمانی.")
    assert not A._whois_body_filler(
        "حکم بیت‌کوین چیست؟",
        "وصی = الیمانی = 16 ، بعد از حساب کردن آن دو با "
        "جمع کوچک")


def test_logic_version():
    assert A._ANSWER_LOGIC_VERSION == 291
