"""v213: conditions attendance/sermon/form-detail/scattered
ordinal, fragment conditional, narrative/other-prayer body."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_attendance_sermon_secondary():
    q = "شرایط امام جمعه چیست؟"
    assert A._secondary_sentence(q, "در صورتی‌که از اقامۀ نماز جمعه مطلع باشند، حضور پیدا کردن واجب است")
    assert A._secondary_sentence(q, "اگر شروط نماز جمعه از جمله مسافت برای شما محقق شود، حضور یافتن در نماز بر شما واجب می‌گردد")
    assert A._secondary_sentence(q, "امام‌جمعه باید خطبه یا نماز را طولانی نکند و بر مؤمنان آسان بگیرند")
    assert not A._secondary_sentence(q, "پنجم: شروط امام‌جمعه: ۱- کامل بودن عقل ۲- ایمان ۳- عدالت")

def test_form_detail_and_negated_ordinal():
    q = "شرایط صحت عقد ازدواج چیست؟"
    assert A._secondary_sentence(q, "بهتر است لفظ ایجاب و قبول با فعل ماضی بیان شود مثل اینکه بگوید زوجنیها")
    assert A._secondary_sentence(q, "دوم: برای ازدواج دختر رشیده حاضر بودن ولی یا اجازۀ او شرط نیست")
    assert not A._secondary_sentence(q, "در عقد ازدواج، حضور دو شاهد شرط است و یا آنکه ازدواج مشهور گردد")

def test_fragment_conditional_and_listing():
    assert A._secondary_sentence("حکم قمار چیست؟", "اگر حرامی مانند شرط‌بندی و قمار، همراهش نباشد")
    assert A._secondary_sentence("حجاب یعنی چه؟", "-پرسش 28: حجاب‌های نور و ظلمت و تفاوت میان آن‌ها")
    assert not A._secondary_sentence("حکم قمار چیست؟", "قمار حرام است و جایز نیست")

def test_narrative_and_other_prayer():
    assert A._secondary_sentence("حکم خوردن گوشت گاو چیست؟", "موسی نیز خواست گاوی را ذبح کنند تا از طریق آن، قاتل شناخته شود")
    assert A._secondary_sentence("نماز آیات چگونه خوانده می‌شود؟", "مکروه است بر یک جنازه دو بار نماز خوانده شود")
    assert not A._secondary_sentence("حکم خوردن گوشت گاو چیست؟", "حکم گاو میش هندی حلال است")

def test_v214_meta_biblio_virtue():
    assert A._secondary_sentence("تفسیر سوره عصر چیست؟", "التفسیر والمفسرون (بحث تفصيلي عن نشأة التفسیر وتطوره، وألوانه")
    assert A._secondary_sentence("نماز شب چگونه خوانده می‌شود؟", "بر تو باد بعضی از نمازهای مستحبی به‌خصوص نماز غفیله و نماز شب و در هیچ حالتی آن را ترک نکن، زیرا ثواب آن بسیار بزرگ و عظیم است")
    assert not A._secondary_sentence("نماز شب چگونه خوانده می‌شود؟", "نماز شب، هشت رکعت است، به اضافۀ دو رکعت شفع و یک رکعت وتر")
