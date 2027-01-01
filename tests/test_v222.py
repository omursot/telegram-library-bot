"""v222: enumeration block assembly (خمس seven items),
named-surah thin supplement (اخلاص), who-is fame/warning
filler (دجال)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_whois_meta_filler():
    q = "دجال کیست؟"
    assert A._whois_meta_filler(
        q, "کلمه دجال را کمتر کسي است که نشنیده باشد!")
    assert A._whois_meta_filler(
        q, "و علت اشتهار جهانی دجال نیز در همینجا نهفته است، "
           "یعنی مطرح شدن آن در کتابهای مقدس ادیان!")
    assert A._whois_meta_filler(
        q, "خداوند هیچ پیامبری را مبعوث نفرمود مگر اینکه "
           "امتش را از دجال بر حذر داشته است.")
    # identity equation stands
    assert not A._whois_meta_filler(
        q, "امریکا آن مسیح دجال است که در زمین می‌چرخد تا "
           "آن را پر از فساد و تباهی کند.")
    # bare-predicate description stands (class C)
    assert not A._whois_meta_filler(
        q, "فرمود ،دجال شکارچی شکار است.")
    # fame-asking question exempt
    assert not A._whois_meta_filler(
        "چرا دجال مشهور است؟",
        "کلمه دجال را کمتر کسی است که نشنیده باشد!")
    # non who-is exempt
    assert not A._whois_meta_filler(
        "حکم دجال چیست؟",
        "کلمه دجال را کمتر کسی است که نشنیده باشد!")


def test_enumeration_block_khums():
    from app.store import get_chunks_by_ids
    chs = get_chunks_by_ids(["6b62de5dbbabf416"])
    if not chs:
        return  # test library without the book
    block = A._enumeration_block("شرایط وجوب خمس چیست؟", chs)
    assert block is not None
    opener, seq, _ch = block
    assert "هفت مورد" in opener
    assert len(seq) == 7
    joined = " ".join(t for t, _ in seq)
    for w in ("غنایم", "معادن", "گنج", "غواصی",
              "سود تجارت", "ذمّی", "حلال"):
        assert w in joined, w
    # neighbouring-section items must not splice in
    assert "مستحقِ خمس" not in joined
    assert "زکات برده" not in joined


def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 290
