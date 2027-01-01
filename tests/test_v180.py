"""v180: direct-principle heads — vehicle prayer (مرکب),
دست دادن (لمس), قرض با سود (ربا), عطر الکلی (پاک/الکل),
شرایط توبه (پشیمانی/عزم); neighbouring نماز/نامحرم rulings
and hadith-conflict discussion never head."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

def test_vehicle_head():
    from app.answer import _secondary_sentence, _direct_head_score
    q = "حکم خواندن نماز در هواپیما و قطار در حال حرکت چیست؟"
    good = ("جایز است مسافر در هنگام ضرورت چیزی از فرایض را "
            "بر مرکب به جا آورد و باید رو به قبله کند.")
    bad = ("برای مردان پوشیدن لباسی از ابریشم خالص و نماز "
           "خواندن با آن، جز در حال جنگ جایز نیست.")
    assert not _secondary_sentence(q, good)
    assert _secondary_sentence(q, bad)
    assert _direct_head_score(q, good) > _direct_head_score(q, bad)

def test_dast_dadan_head():
    from app.answer import _secondary_sentence, _direct_head_score, _sentence_qualifies
    q = "حکم دست دادن با نامحرم چیست؟"
    good = "نگاه و لمس کردن اعضایی از بدن زن بر نامحرم حرام است."
    bad = "ظاهر کردن دو کف دست و پنجه پا و صورت زن جایز است و اشکال ندارد."
    assert not _secondary_sentence(q, good)
    assert _secondary_sentence(q, bad)
    assert _direct_head_score(q, good) > _direct_head_score(q, bad)
    assert _sentence_qualifies(q, good)

def test_qarz_head():
    from app.answer import _direct_head_score
    q = "حکم قرض دادن پول با شرط گرفتن سود چیست؟"
    good = "قرض با بهره ربا و حرام است."
    bad = ("در نگاه اولیه بین این دو روایت تعارض وجود دارد ولی "
           "برای این که گرفتن در قرض صحیح نیست.")
    assert _direct_head_score(q, good) > _direct_head_score(q, bad)

def test_atr_qualifies():
    from app.answer import _direct_head_score, _sentence_qualifies
    q = "حکم استفاده از عطر و ادکلن دارای الکل چیست؟"
    s = ("پاک است مگر اینکه الکل استفاده شده در آن از نوع "
         "الکلی باشد که اهل گناه برای مست کردن استفاده می‌کنند.")
    assert _sentence_qualifies(q, s)
    assert _direct_head_score(q, s) > 0

def test_towbe_head():
    from app.answer import _direct_head_score, _sentence_qualifies
    q = "شرایط توبه چیست؟"
    good = "توبه یعنی پشیمانی از گناه و عزم بر ترک آن و بازگشت به سوی خدا."
    bad = "همچنین آیه روشن می کند که ایمان و توبه آنها با شرایط پذیرش تحقق می یابد."
    assert _direct_head_score(q, good) > _direct_head_score(q, bad)
    assert _sentence_qualifies(q, good)
