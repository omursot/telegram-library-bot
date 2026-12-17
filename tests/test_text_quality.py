"""Text-quality regression battery (2026-12-17 systemic sweep).

Reza reported that «منابع» and «موضوع‌های نزدیک» texts were
generally broken — starting mid-text, words scrambled — and asked
for a general fix that never repeats across questions. This suite
runs a diverse question battery through the full local pipeline
and asserts display invariants for EVERY shown text (source
passages, evidence quotes, related excerpts):

- starts at a complete sentence (no fragment head)
- every sentence passes the display readability gate (no reversed
  or scrambled sentences, no furniture/footer/nav junk)
- passage sentences follow source reading order (chunk origins
  non-decreasing), no duplicated overlap sentences
- ends at a sentence boundary (unless the source itself ends)
- no TOC/nav chunk leaks into sources or related topics
- answer citation numbers match the source cards shown
- the cited sentence's highlight span matches the passage text

Unit tests below pin the mechanisms: alignment overlap dedup
(including overlaps spanning >3 sentences and hard-split merges),
reversal repair of char-reversed runs, elision markers for
unrepairable interior drops, and the presentation-form TOC rules.
"""
import re
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.answer import (
    _TERMINAL_PUNCT_RE, _display_sentences, _displayable,
    _evidence_quote, _is_footer_junk, _is_fragment_head,
    _is_furniture_sentence, _is_sentence_junk, _join_items,
    _merged_sentences, _related_excerpt, _sentence_readable,
    _strip_toc_tail, _word_order_hard_signals, answer_question,
    display_clean, merged_passage, _sent_key)
from app.chunking import split_sentences
from app.retrieval import _is_nav_chunk, _is_title_toc_chunk
from app.store import Chunk, get_chunk, get_chunks_range

QUESTIONS = [
    "نماز شب چگونه است؟", "حکم نماز مسافر در شرائع الإسلام چیست؟",
    "زیتون در قرآن یعنی چی؟", "ستاره قطبی چیه؟", "وصیت پیامبر چیست؟",
    "حکم روزه مسافر چیست؟", "شرایط نماز جمعه چیست؟", "حکم خمس چیست؟",
    "زکات به چه چیزهایی تعلق می‌گیرد؟", "حج تمتع چگونه است؟",
    "احکام وضو چیست؟", "حکم تیمم چیست؟", "نماز آیات چگونه خوانده می‌شود؟",
    "حکم ازدواج موقت چیست؟", "طلاق چگونه است؟", "حکم ارث زن چیست؟",
    "مهدی موعود کیست؟", "نشانه‌های ظهور چیست؟", "یمانی کیست؟",
    "سفیانی کیست؟", "دجال کیست؟", "رجعت چیست؟",
    "تفسیر سوره حمد چیست؟", "معنای آیه نور چیست؟",
    "قصه حضرت یوسف در قرآن چیست؟", "غدیر خم چه بود؟",
    "حادثه کربلا چگونه بود؟", "امام حسین چرا قیام کرد؟",
    "شبهات شیعه درباره دعوت مهدوی چیست؟", "احمد الحسن کیست؟",
    "حکم نماز قضا چیست؟", "سجده سهو چگونه است؟", "حکم شک در نماز چیست؟",
    "قیمت بیت کوین امروز چقدر است؟", "آب و هوای تهران امروز چطور است؟",
    "حکم خوردن گوشت خرگوش چیست؟", "حکم موسیقی چیست؟",
    "شرایط مرجع تقلید چیست؟", "ولایت فقیه چیست؟", "حکم ربا چیست؟",
]


def _check_passage(kind, q, ch):
    m = _merged_sentences(ch)
    sents, origins = m["sentences"], m["origins"]
    assert sents, (kind, q, ch.chunk_id, "empty passage")
    assert not _is_fragment_head(sents[0]), \
        (kind, q, ch.chunk_id, sents[0][:110])
    # overlap duplicates (same sentence twice from neighbouring
    # chunks within a short window) are defects; genuine repeats
    # far apart in a book (footnote refs, salawat) are not
    seen = {}
    for i, (s, o) in enumerate(zip(sents, origins)):
        assert _sentence_readable(s), (kind, q, ch.chunk_id, s[:130])
        assert not _is_furniture_sentence(s) and not _is_footer_junk(s) \
            and not _is_sentence_junk(s), (kind, q, ch.chunk_id, s[:130])
        k = _sent_key(s)
        if len(k) >= 25:
            if k in seen:
                j, jo = seen[k]
                assert not (abs(o - jo) <= 2 and i - j <= 6), \
                    (kind, q, ch.chunk_id, "overlap duplicate", s[:110])
            seen[k] = (i, o)
    assert all(b >= a for a, b in zip(origins, origins[1:])), \
        (kind, q, ch.chunk_id, "reading order", origins)
    assert any(m["cited_flags"]), \
        (kind, q, ch.chunk_id, "no cited sentences")
    if not _TERMINAL_PUNCT_RE.search(sents[-1].rstrip()):
        nxt = get_chunks_range(ch.source_id, m["hi_idx"] + 1, m["hi_idx"] + 1)
        assert not nxt, (kind, q, ch.chunk_id, "ends mid-sentence",
                         sents[-1][-90:])
    p = merged_passage(ch, _evidence_quote(q, ch))
    if p["mark"]:
        assert p["text"][p["mark"][0]:p["mark"][1]] == p["mark_text"], \
            (kind, q, ch.chunk_id, "mark span")
    return p


def _check_quote(kind, q, ch):
    qt = _evidence_quote(q, ch)
    assert qt, (kind, q, ch.chunk_id, "empty quote")
    assert not _is_fragment_head(qt), (kind, q, ch.chunk_id, qt[:110])
    assert _TERMINAL_PUNCT_RE.search(qt.rstrip()), \
        (kind, q, ch.chunk_id, qt[-90:])
    for s in split_sentences(qt):
        assert _sentence_readable(s), (kind, q, ch.chunk_id, s[:130])


def test_battery():
    for q in QUESTIONS:
        r = answer_question(q, mode="fast")
        hits = r.get("hits") or []
        rel = r.get("related") or []
        nums = set()
        for mm in re.findall(r"\[([۰-۹0-9]+)\]", r.get("answer") or ""):
            n = mm
            for i, d in enumerate("۰۱۲۳۴۵۶۷۸۹"):
                n = n.replace(d, str(i))
            nums.add(int(n))
        if hits:
            assert nums and max(nums) <= len(hits) and min(nums) >= 1, \
                (q, "citation mismatch", sorted(nums), len(hits))
        for ch, _ in hits:
            assert not _is_nav_chunk(ch.text) and not _is_title_toc_chunk(ch), \
                (q, ch.chunk_id, "toc/nav source")
            _check_passage("source", q, ch)
            _check_quote("source", q, ch)
        for ch, _ in rel:
            assert not _is_nav_chunk(ch.text) and not _is_title_toc_chunk(ch), \
                (q, ch.chunk_id, "toc/nav related")
            _check_passage("related", q, ch)
            _check_quote("related", q, ch)
            ex = _related_excerpt(ch)
            assert not _is_fragment_head(ex), (q, ch.chunk_id, ex[:110])
            assert _TERMINAL_PUNCT_RE.search(ex.rstrip()), \
                (q, ch.chunk_id, ex[-90:])
            for s in split_sentences(ex):
                assert _sentence_readable(s), (q, ch.chunk_id, s[:130])
    print("TEXT QUALITY BATTERY PASSED")


def _mk(cid, idx, text, page=10):
    return Chunk(chunk_id=cid, source_id="s-tq", title="کتاب تست",
                 author="", source_type="pdf", uri="", page=page,
                 section="", chunk_index=idx, text=text)


def test_mechanisms():
    # overlap spanning more than three short sentences dedups fully
    head = [(s, 0, False, False) for s in [
        "جمله نخست درباره نماز است.", "جمله دوم درباره روزه است.",
        "جمله سوم درباره حج است.", "جمله چهارم درباره زکات است.",
        "جمله پنجم درباره خمس است."]]
    tail = [(s, 1, False, True) for s in [
        "سوم درباره حج است.", "جمله چهارم درباره زکات است.",
        "جمله پنجم درباره خمس است.", "جمله ششم درباره جهاد است."]]
    joined = _join_items(list(head), list(tail))
    texts = [s for s, _, _, _ in joined]
    assert texts == [s for s, _, _, _ in head] + ["جمله ششم درباره جهاد است."], texts

    # hard-split sentence merges by character overlap
    a = "اگر مسافر قصد اقامت ده روز کند و در وطن خود بماند نمازش را"
    b = "قصد اقامت ده روز کند و در وطن خود بماند نمازش را تمام می‌خواند."
    joined = _join_items([(a, 0, False, False)], [(b, 1, False, True)])
    assert joined[0][0] == ("اگر مسافر قصد اقامت ده روز کند و در وطن خود "
                            "بماند نمازش را تمام می‌خواند."), joined

    # char-reversed run is repaired by reversal
    rev = ("ار شزامن دیاب ایآ ،دناوخب لماک ار زامن ًادمع و دوش بجاو وا "
           "رب زامن نتسکش رگا :شسرپ تکرار کند؟")
    items = _display_sentences(rev)
    assert items and "پرسش" in items[0][0], items
    assert all(_sentence_readable(s) for s, _ in items), items

    # unrepairable interior sentence drops with a gap marker flag
    mixed = ("نماز مسافر در سفر شکسته است. "
             "χ ι c است»؛ و این جمله خراب است و خوانا نیست اصلا هیچ. "
             "شرط سفر قصد اقامت نداشتن است.")
    items = _display_sentences(mixed)
    assert items[0][0].startswith("نماز مسافر"), items
    assert all(_sentence_readable(s) for s, _ in items), items

    # footer junk never displays
    foot = ("حکم نماز مسافر شکستن نماز است. "
            "مقالات مشابه مقالاتی که شاید با این مقاله مرتبط باشند. "
            "#قائم #وصی کلمات کلیدی : #نماز")
    items = _display_sentences(foot)
    assert [s for s, _ in items] == ["حکم نماز مسافر شکستن نماز است."], items

    # Arabic nouns sharing verb prefixes are not scramble seams
    assert _word_order_hard_signals("حكى عن أحمد بن الحسين في عدة موارد") == 0
    assert _word_order_hard_signals("ذكر في ترجمة الخيبري عن ابن الغضائري") == 0
    assert _word_order_hard_signals("لا يوجد دليل على أساسه") == 0
    assert _word_order_hard_signals("في يكون ذلك على المترتب") >= 1
    assert _word_order_hard_signals("عن عن أبيه عن جده") >= 1  # «عن عن»

    # a clean Arabic chunk is displayed as written, never "repaired"
    ch = get_chunk("2f365bb2c0e2761e")  # بطلان علم الرجال
    items = _display_sentences(_strip_toc_tail(display_clean(ch.text)))
    assert items and items[0][0].startswith("قد تعرض"), items

    # short reversed clauses and dot-leader runs never display
    assert not _sentence_readable("به هداهم الله لأن( )١(.")
    assert _is_furniture_sentence("قال اصبر وكف .........")
    assert _is_fragment_head(":منه أفضل أبوه.")

    # doubled-alef extraction artifact is normalized
    items = _display_sentences("قال االله تعالى في كتابه الكريم العظيم الجليل.")
    assert items and "االله" not in items[0][0], items

    # chunk-level scramble: repairable chunks display, clean
    # sentences of mixed chunks survive, unrepairable chunks gate out
    ch = get_chunk("d353eae9b042c2f0")
    items = _display_sentences(_strip_toc_tail(display_clean(ch.text)))
    assert items and any("بازمیگردد" in s for s, _ in items), items
    assert all(_word_order_hard_signals(s) == 0 for s, _ in items), items
    assert not _displayable(get_chunk("c422a47f21795ea7"))
    assert _displayable(get_chunk("67ce4b60287fd190"))

    # word-tail fragments («ماز» = tail of «نماز») never open a text
    assert _is_fragment_head("ماز را شکسته می خواند.")
    assert not _is_fragment_head("نماز را شکسته می‌خواند.")
    assert not _is_fragment_head("روز قیامت نزدیک است و مردم غافل‌اند.")

    # running heads and overlap fragments do not reach the passage:
    # the four-places sentence appears once, whole, and the passage
    # opens at a complete sentence
    ch = next(c for c in __import__("app.store", fromlist=["iter_chunks"]).iter_chunks()
              if c.chunk_id.startswith("e4320231"))
    mp = merged_passage(ch)
    assert not mp["text"].startswith("ماز"), mp["text"][:120]
    assert mp["text"].count("کوفه") == 1, mp["text"][:400]
    assert "احکام شریعتدر" not in mp["text"], mp["text"][:400]

    # word-order reversed شرايع الإسلام sentences are repaired or
    # dropped, never displayed scrambled (2026-12-17 sweep)
    items = _display_sentences(
        "شرط ششم بر مسافر جایز نیست تا زمانی که صدای اذان شهر را "
        "میشنود نمازش را بشکند یا در اگر البته کند.")
    assert items and items[0][0].endswith("بشکند."), items
    items = _display_sentences(
        "هجرت مکان آن از که هرچند میشود، محسوب او وطن محل آن "
        "شرایط، این تمام وجود .با 1 مکانی ساکن باشد، تا زمانی که "
        "آنجاست نمازش تمام است.")
    assert items and items[0][0].startswith("با وجود تمام این شرایط"), items
    items = _display_sentences(
        "واقع غربی جنوب جهت در عراق مردم قبلۀ تشخیص دهد، شمال و "
        "جنوب را تشخیص خواهد داد.")
    assert items and items[0][0].startswith("تشخیص قبلۀ مردم عراق"), items
    assert _word_order_hard_signals("هجرت مکان آن از که هرچند میشود") >= 1
    assert _word_order_hard_signals("واقع غربی جنوب جهت در عراق") >= 1
    assert _word_order_hard_signals("در جهت جنوب غربی واقع است") == 0

    # clean sentences are never dropped or reversed by the n-gram gate
    items = _display_sentences(
        "نماز مسافر در سفر شکسته است و شرط آن قصد اقامت نداشتن است.")
    assert items and items[0][0].startswith("نماز مسافر در سفر"), items

    # fragment heads: word tails, split ezafe, citation tails
    assert _is_fragment_head("انی که در حکم وطنش است عبور نکند.")
    assert not _is_fragment_head("زمانی که اذان شهر را بشنود نمازش تمام است.")
    assert _is_fragment_head("خانها ی برای سکونت باشد.")
    assert _is_fragment_head("(احکامالشریعة بین السائل و المجیب جزء دوم.")
    assert _is_fragment_head("ادی، آیت‌الکرسی را هفت مرتبه بخوان.")
    assert _is_fragment_head("را جدی ستار بتواند کسی اگر میشود.")

    # presentation-form TOC chunk flags; genuine content does not
    assert _is_title_toc_chunk(get_chunk("195543e0eb74dbd9"))
    assert not _is_title_toc_chunk(get_chunk("78784f312c691c4e"))
    assert not _is_title_toc_chunk(get_chunk("d29ccf64d4357086"))
    print("TEXT QUALITY MECHANISMS PASSED")


if __name__ == "__main__":
    test_mechanisms()
    test_battery()
