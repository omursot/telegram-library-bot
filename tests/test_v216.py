import os, sys
sys.path.insert(0, os.path.expanduser(
    "~/workspace/goals/goal/files/telegram-rag-bot"))
import app.answer as A

# ZWNJ synonyms match (were dead: normalize folds ZWNJ to
# space, so the compound never exists as a token)
for x in ("شرط‌بندی", "شاه‌میگو", "بت‌ها", "بانک‌ها",
          "زمینه‌سازی"):
    assert A._syn_match(x + " است.", {x}), x
assert A._syn_match("شرط بندی جایز نیست.", {"شرط‌بندی"})
assert A._binding_coverage(
    "حکم قمار چیست؟",
    "شرط‌بندی از نظر شرعی جایز نیست.")[2] == ["قمار"]
assert A._direct_head_score(
    "حکم قمار چیست؟",
    "شرط‌بندی از نظر شرعی جایز نیست.") > 0

# conditions-bound: narrative via broad synonym is not a
# conditions statement; topic + requirement/item is
assert not A._conditions_bound_sentence(
    "شرایط صحت بیع چیست؟",
    "مأمون با بنی‌عباس معامله کرد و به آنان امان داد.")
assert A._conditions_bound_sentence(
    "شرایط صحت بیع چیست؟",
    "در بیع، مالک بودن فروشنده شرط است.")
# definition bypass closed for conditions questions
assert not A._sentence_qualifies_raw(
    "شرایط صحت بیع چیست؟",
    "مأمون با بنی‌عباس معامله کرد و این کار او بود و "
    "ادامه داشت و مردم از آن سخن گفتند.")
# general conditions junk guard refuses unbound body
assert A._final_topic_guard(
    "شرایط صحت بیع چیست؟",
    "مأمون با بنی‌عباس معامله کرد و به آنان امان داد.",
    "بر اساس منابع: مأمون با بنی‌عباس معامله کرد و به "
    "آنان امان داد [۱].") == A.NOT_FOUND

# author-meta standalone sentence dropped at final gate,
# meaning clause stands
_out = A._drop_author_meta_sentences(
    "منظور از انسان جنس انسان است [۱]. آنچه در تفسیر "
    "سوره والعصر بیان داشتم در مرتبه عالی بود [۲]. "
    "علی و فاطمه نور یکسان هستند [۲].")
assert "بیان داشتم" not in _out and "فاطمه" in _out, _out
print("test_v216 ok")
