"""v179: لمس principle is not secondary for دست دادن,
neighbouring namahram rulings (آرایش/حجاب/خلوت) are, and
thin-supplement conditions vocabulary is topic-general
(توبه: پشیمانی/ندامت/عزم/ترک), not prayer-only."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

Q = "حکم دست دادن با نامحرم چیست؟"

def test_lams_principle_not_secondary():
    from app.answer import _secondary_sentence, _direct_head_score
    s = ("نگاه و لمس کردن اعضایی از بدن زن است که بر "
         "نامحرم حرام است.")
    assert not _secondary_sentence(Q, s)
    assert _direct_head_score(Q, s) > _direct_head_score(
        Q, "آرایشکردن صورت و خارج شدن با آن در برابر "
           "نامحرم و غیر شوهر جایز نیست.")

def test_neighbouring_namahram_rulings_secondary():
    from app.answer import _secondary_sentence
    assert _secondary_sentence(
        Q, "آرایشکردن صورت و خارج شدن با آن در برابر "
           "نامحرم و غیر شوهر جایز نیست.")
    assert _secondary_sentence(
        Q, "هیچ مردی با زن نامحرم خلوت نکند و با او "
           "شوخی نکند.")
    # v190: مؤمن مصافحه (مستحب) is a neighbouring subtype
    # for the نامحرم ruling, not its answer
    assert _secondary_sentence(
        Q, "مصافحه و دست دادن مؤمن و دعا برایش مستحب است.")
    assert not _secondary_sentence(
        Q, "دست دادن با نامحرم جایز نیست و حرام است.")

class _Ch:
    def __init__(self, cid, text, title="کتاب"):
        self.id = cid
        self.chunk_id = cid
        self.text = text
        self.title = title

def test_thin_supplement_towbe_conditions():
    import app.answer as A
    q = "توبه چگونه است و شرایط آن چیست؟"
    final = ("بر اساس منابع: همچنین آیه روشن می کند که "
             "ایمان و توبۀ آنها با شرایط پذیرش تحقق "
             "می یابد [۲].")
    good = _Ch("g1", "شرایط توبه پشیمانی از گناه و عزم "
                     "بر ترک آن و بازگشت به سوی خداوند "
                     "متعال است.")
    junk = _Ch("j1", "شرایط صحت نماز طهارت و قبله و ستر "
                     "عورت و وقت نماز است.")
    orig = A.search_many
    A.search_many = lambda specs: [[(good, 1.0), (junk, 0.9)]]
    try:
        out = A._thin_supplement(
            q, {"hits": [], "related": []}, final)
    finally:
        A.search_many = orig
    assert out is not None
    text, hits = out
    assert "پشیمانی از گناه" in text, text
    assert "قبله" not in text, text

def test_vehicle_prayer_secondary_and_expansions():
    from app.answer import _secondary_sentence, _synonym_expansions
    q = "حکم خواندن نماز در هواپیما و قطار در حال حرکت چیست؟"
    assert _secondary_sentence(
        q, "خواندن قضای نمازهای یومیه در هر زمان جایز است.")
    assert not _secondary_sentence(
        q, "نماز در قطار، هواپیما یا هر وسیلۀ نقلیه جایز است.")
    assert any("مرکب" in e for e in _synonym_expansions(q))

def test_daily_expansions():
    from app.answer import _synonym_expansions
    assert any("عطر" in e for e in _synonym_expansions(
        "حکم استفاده از عطر و ادکلن دارای الکل چیست؟"))
    assert any("همزه" in e for e in _synonym_expansions(
        "تفسیر سوره همزه چیست؟"))
    assert any("ربا" in e for e in _synonym_expansions(
        "حکم قرض دادن پول با شرط گرفتن سود چیست؟"))
