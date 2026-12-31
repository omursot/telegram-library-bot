import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.answer import (_secondary_sentence, _prune_secondary,
                        _anchor_tokens, _synonym_expansions,
                        _direct_head_score, _is_interrogative_sentence)

q = "تفسیر سوره کوثر چیست و کوثر یعنی چه؟"
assert _secondary_sentence(q, "وی همچنین گفت: شارون که در آن زمان نخست‌وزیر اسرائیل بود و شبکه را دید.")
body = ("بر اساس منابع: پس این آیه نازل شد: (إنا أعطيناك الكوثر) یعنی نهری در بهشت [۳]؛ "
        "وی همچنین گفت: شارون که در آن زمان نخست‌وزیر اسرائیل بود و آن را انکار کرد [۱]. "
        "کوثر خیر کثیر و فراوان است که خداوند به پیامبر عطا کرد [۲].")
out = _prune_secondary(q, body)
assert "شارون" not in out, out
# query naming the marker exempts
assert not _secondary_sentence("شارون و شبکه الکوثر چه گفتند؟",
                               "شارون گفت شبکه الکوثر چنین است.")
# aux verb not an anchor
assert "بریم" not in _anchor_tokens("تفسیر سوره ناس چیست و به چه کسی پناه می‌بریم؟")
ex = _synonym_expansions("تفسیر سوره ناس چیست و به چه کسی پناه می‌بریم؟")
assert ex and ex[0] == "ناس پناه", ex
assert not any("الناس" in e for e in ex), ex
# ejare principle expansions first
ex2 = _synonym_expansions("حکم اجاره دادن خانه برای کار حرام چیست؟")
assert "یاری ظالم جایز نیست" in ex2[:5], ex2
assert "کرایه" in ex2[:6], ex2
# bank interrogative secondary; principle outscores bank
assert _is_interrogative_sentence(
    "پرسش: اجاره ماهانه اصل وام سود بانکی حلال است یا حرام؟")
qe = "حکم اجاره دادن خانه برای کار حرام چیست؟"
bank = "شخص اجاره ماهانه اصل وام را به بانک می‌پردازد و این کار حرام است."
prin = "یاری ظالم در ستمش جایز نیست و اجاره دادن وسیله به او نیز همین حکم را دارد."
assert _direct_head_score(qe, prin) > _direct_head_score(qe, bank), (
    _direct_head_score(qe, prin), _direct_head_score(qe, bank))
print("test_v123 ok")

from app.answer import _missing_facet_terms
_mt = _missing_facet_terms("حکم اجاره دادن خانه برای کار حرام چیست؟",
                           ["head_missing"], "اجاره‌بها به همان مبلغ است")
assert _mt[:2] == ["یاری", "ظالم"], _mt
_mt2 = _missing_facet_terms("تفسیر سوره کوثر چیست و کوثر یعنی چه؟",
                            ["interpretation_thin"],
                            "کوثر یعنی نهری در بهشت است")
assert "فاطمه" in _mt2 and "خیر" in _mt2, _mt2
print("test_v146 ok")
