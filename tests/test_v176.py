"""v176: شرایط نماز body حماد/تشهد, غیبت احرام-kafara tail,
final-restore direct floor, duplicate enumeration."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

Q_NAMAZ = "شرایط صحت نماز چیست؟"
ENUM = ("مقدمات نماز هفت مورد است: تعداد نمازها، وقت نمازها، قبله، "
        "لباس نمازگزار، مکان نماز، آنچه سجده بر آن صحیح است، اذان و اقامه")

def test_conditions_body_binding():
    from app.answer import _prune_secondary
    ans = (f"بر اساس منابع: {ENUM} [۱]. "
           "دو رکعت را به همین منوال خواند و در تشهد در حالت نشسته، "
           "انگشتان دو دستش به هم چسبیده بود [۲]. "
           "وقتی از تشهد فارغ گردید سلام گفت و فرمود: "
           "«ای حماد این‌گونه نماز بگزار» [۲]. "
           "چون صحت نماز متوقف بر امور دیگری است [۴].")
    out = _prune_secondary(Q_NAMAZ, ans)
    assert "مقدمات نماز هفت مورد" in out, out
    assert "حماد" not in out, out
    assert "انگشتان" not in out, out

def test_duplicate_enumeration_containment():
    from app.answer import _prune_secondary
    ans = (f"بر اساس منابع: {ENUM} [۱]. "
           f"{ENUM} [۱]. (۱۵۰) - امام عسکری فرمودند: علامات مؤمن "
           "پنج چیز است: پنجاه‌ویک رکعت نماز و زیارت اربعین [۱].")
    out = _prune_secondary(Q_NAMAZ, ans)
    assert out.count("مقدمات نماز هفت مورد") == 1, out
    assert "علامات مؤمن" not in out, out

def test_gheybat_tail_secondary():
    from app.answer import _secondary_sentence
    q = "حکم غیبت چیست و کفاره آن چیست؟"
    assert _secondary_sentence(
        q, "در مورد پوشیدن لباس دوخته‌شده یا استعمال بوی خوش نیز حکم به‌همین‌صورت است.")
    assert _secondary_sentence(
        q, "اگر به موی صورت یا سرش دست بکشد و مویی از آن فرو افتد، باید یک کف دست غذا اطعام نماید.")
    assert _secondary_sentence(
        q, "اگر درختی که متعلق به حرم است را از ریشه بکند باید آن را برگرداند و اگر خشک شود ضامن نیز هست.")
    # asked-topic definition and medium stand
    assert not _secondary_sentence(
        q, "موضوع غیبت عبارت است از اینکه برادرت را با چیزی ذکر کنی که کراهت داشته باشد.")
    # hajj question keeps ihram material
    assert not _secondary_sentence(
        "کفاره پوشیدن لباس دوخته در احرام حج چیست؟",
        "در مورد پوشیدن لباس دوخته‌شده یا استعمال بوی خوش نیز حکم به‌همین‌صورت است.")

def test_gheybat_head_definition_clause():
    from app.answer import _prune_secondary
    q = "حکم غیبت چیست و کفاره آن چیست؟"
    ans = ("بر اساس منابع: دوم اینکه اساسا داخل در موضوع غیبت حرام نیستند [۴]؛ "
           "یعنی موضوع غیبت عبارت است از اینکه برادرت را با چیزی ذکر کنی "
           "که کراهت داشته باشد، در حالی که شرع اجازه نداده است [۴]. "
           "اگر درختی که متعلق به حرم است را از ریشه بکند ضامن نیز هست [۱].")
    out = _prune_secondary(q, ans)
    assert "دوم اینکه" not in out, out
    assert "عبارت است از" in out, out
    assert "درختی" not in out, out

def test_kafara_body_binding():
    from app.answer import _prune_secondary
    q = "حکم غیبت چیست و کفاره آن چیست؟"
    ans = ("بر اساس منابع: یعنی موضوع غیبت عبارت است از اینکه برادرت را "
           "با چیزی ذکر کنی که کراهت داشته باشد [۵]. "
           "خوردن روغن‌هایی که خوشبو نیست جایز است اما روغن‌مالی با آن‌ها جایز نیست [۲]. "
           "قیمت گذاری و نیز ساقط کردن آن بر عهده امام است [۳]. "
           "غیبت حرام است و کفاره آن استغفار و حلالیت طلبیدن است [۶].")
    out = _prune_secondary(q, ans)
    assert "عبارت است از" in out, out
    assert "روغن" not in out, out
    assert "قیمت گذاری" not in out, out
    assert "استغفار" in out, out
