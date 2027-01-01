"""v167: semantic ranking, composite refinement, stem forms."""
from app.answer import (_direct_head_score, _head_direct_first,
                        _prune_secondary, _stem_forms,
                        _synonym_expansions)


def test_stem_forms_copula():
    assert "ربا" in _stem_forms({"رباست"})
    assert "غیبت" in _stem_forms({"غیبتش"})
    assert "شرایط" in _stem_forms({"شرایطش"})


def test_riba_direct_sentence_scores():
    q = "حکم ربا و سود بانکی چیست؟"
    direct = "اگر پولی را قرض دهد و شرط کند که با زیادی برگرداند، این زیادی رباست و حرام است."
    neighbour = "شما می‌توانی آن را از طریق حساب‌های بانکی به برخی مؤمنان برسانی."
    assert _direct_head_score(q, direct) > _direct_head_score(q, neighbour)


def test_composite_piece_refined():
    q = "تفسیر سوره فیل چیست و اصحاب فیل چه کسانی بودند؟"
    ans = ("بر اساس منابع: سوم: سوره ضحی و لم نشرح یک سوره است "
           "همچنین سوره فیل و لا یلاف قریش در قرائت نماز؛ "
           "خدای تعالی در سوره فیل هلاکت سپاه حبشه و اصحاب فیل "
           "را یادآوری کرده است [۱]. اصحاب فیل با پرندگان ابابیل "
           "و سنگ‌های سجیل نابود شدند و کعبه حفظ شد [۱]. "
           "ابرهه با سپاه فیل برای ویرانی کعبه آمده بود [۱].")
    out = _prune_secondary(q, ans)
    assert "هلاکت سپاه حبشه" in out
    assert "قرائت نماز" not in out.split("هلاکت")[0] or \
        out.index("هلاکت") < 120


def test_head_riba_not_bank_account():
    q = "حکم ربا و سود بانکی چیست؟"
    ans = ("بر اساس منابع: شما می‌توانی آن را از طریق حساب‌های "
           "بانکی به برخی مؤمنان برسانی [۱]. اگر پولی را قرض دهد "
           "و شرط زیادی کند، این زیادی رباست و حرام است [۲]. "
           "گرفتن سود ربوی از بانک حرام است [۲].")
    out = _head_direct_first(q, _prune_secondary(q, ans))
    assert "رباست" in out.split(".")[0] or "حرام" in out.split(".")[0]


def test_conditions_namaz_head():
    q = "شرایط صحت نماز چیست؟"
    ans = ("بر اساس منابع: نماز عید با وجود امام با همان شرایط "
           "نماز جمعه واجب می‌شود [۱]. شرایط سفر شش شرط دارد و "
           "نماز در سفر شکسته می‌شود [۲]. شرایط صحت نماز عبارت "
           "است از طهارت از حدث و خبث، قبله، وقت، ستر عورت و "
           "نیت [۳]. نماز بدون وضو صحیح نیست [۳].")
    out = _head_direct_first(q, _prune_secondary(q, ans))
    assert "شرایط صحت نماز عبارت" in out.split(".")[0]


def test_definitional_expansions_general():
    ex = _synonym_expansions("برزخ یعنی چه و وضعیت انسان پس از مرگ چگونه است؟")
    assert any("برزخ یعنی" in e for e in ex)
    ex2 = _synonym_expansions("تفسیر سوره همزه چیست و همزه و لمزه یعنی چه؟")
    assert any("همزة" in e or "همزه" in e for e in ex2)


def test_ghibat_kafara_pair_front():
    ex = _synonym_expansions("حکم غیبت کردن چیست و کفاره آن چیست؟")
    assert ex and "غیبت" in ex[0] and "کفاره" in ex[0]
