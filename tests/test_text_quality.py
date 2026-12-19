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
    _evidence_quote, _glyph_damage_count, _is_footer_junk,
    _is_fragment_head, _is_furniture_sentence, _is_sentence_junk,
    _is_strong_fragment_head, _join_items, _merged_sentences,
    _related_excerpt, _seam_drop, _seam_hard_count,
    _display_pieces_clean, _sentence_readable, _strip_toc_tail,
    _word_order_hard_signals,
    answer_question, display_clean, merged_passage, _sent_key)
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
        assert not _seam_drop(s), (kind, q, ch.chunk_id, s[:130])
        assert _glyph_damage_count(s) == 0, \
            (kind, q, ch.chunk_id, s[:130])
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


LIVE16 = [
    "نماز در هواپیما چگونه خوانده می‌شود؟", "شرایط روزه چیست؟",
    "زکات فطره چقدر است؟", "تفسیر آیه ولایت چیست؟",
    "نشانه‌های یمانی چیست؟", "سجده بر مهر چه حکمی دارد؟",
    "داستان موسی و خضر چیست؟", "خوردن میگو چه حکمی دارد؟",
    "ولایت امام علی چگونه ثابت می‌شود؟",
    "نماز قضای پدر بر عهده چه کسی است؟", "تفسیر سوره اخلاص چیست؟",
    "سود بانکی چه حکمی دارد؟", "قیمت طلا امروز چقدر است؟",
    "نماز شب چگونه است؟", "حکم نماز مسافر در شرائع الإسلام چیست؟",
    "زیتون در قرآن یعنی چی؟",
]


def _assert_display_clean(kind, q, text):
    """Every sentence of a displayed text passes the round-2
    invariants: no fragment head, readable, no seam drop, no
    unrepaired glyph damage."""
    sents = [s for s in split_sentences(text or "") if s.strip()]
    assert sents, (kind, q, "empty displayed text")
    assert not _is_fragment_head(sents[0]), \
        (kind, q, sents[0][:110])
    for s in sents:
        assert _sentence_readable(s), (kind, q, s[:130])
        assert not _seam_drop(s), (kind, q, s[:130])
        assert _glyph_damage_count(s) == 0, (kind, q, s[:130])


def test_live16_pool():
    """Judge-path coverage: the live judge can only select chunks
    from the retrieval pool, so every displayable pool chunk's
    passage/quote/excerpt must be clean — not just the chunks
    the local extractive path happens to pick. This is the gap
    the 2026-12-17 live re-measurement exposed."""
    from app.retrieval import search
    for q in LIVE16:
        pool = search(q, top_k=24)
        r = answer_question(q, mode="fast")
        seen = set()
        chunks = []
        for ch, _ in pool + (r.get("hits") or []) \
                + (r.get("related") or []):
            if ch.chunk_id not in seen:
                seen.add(ch.chunk_id)
                chunks.append(ch)
        for ch in chunks:
            if _is_nav_chunk(ch.text) or _is_title_toc_chunk(ch):
                continue
            if not _displayable(ch):
                continue
            _check_passage("live16", q, ch)
            _check_quote("live16", q, ch)
            _assert_display_clean(
                "live16-passage", q,
                merged_passage(ch, _evidence_quote(q, ch))["text"])
            _assert_display_clean(
                "live16-excerpt", q, _related_excerpt(ch))
    print("TEXT QUALITY LIVE16 POOL PASSED")


def test_live_payload_fixture():
    """Recorded live payloads (2026-12-17, pre-round-2 deploy):
    running their displayed texts through display cleaning must
    yield clean texts — the exact defect sentences Reza saw must
    be repaired or dropped, never passed through. The fixture
    carries the defect sentences verbatim from the 2026-12-17
    live re-measurement (each followed by its chunk's next
    sentences, as displayed) plus the retrieval-pool chunk texts
    the live judge selects from for the 16 baseline questions
    (a full live harvest timed out: the live job queue was
    saturated, every job exceeding its 900s cap). Passage-head
    cleaning (drop_leading_fragment) is applied because live
    displayed texts are passages, whose heads are cleaned the
    same way."""
    import json
    path = os.path.join(os.path.dirname(__file__),
                        "live_payloads_20261217.json")
    if not os.path.exists(path):
        print("live payload fixture missing; skipped")
        return
    data = json.load(open(path, encoding="utf-8"))
    bad_heads = ("رج شده", "اخت کنم", "بوده فجر", "که کسانی",
                 "بیان بداند", "سر هم روزه", "نی یا", "تر خدای",
                 "از سه روز", "في العالج", "أن أو")
    checked = 0
    for entry in data:
        q = entry["question"]
        for text in entry["texts"]:
            items = _display_sentences(text, drop_leading_fragment=True)
            if not items:
                continue
            cleaned = " ".join(s for s, _ in items)
            _assert_display_clean("fixture", q, cleaned)
            for bh in bad_heads:
                assert not cleaned.startswith(bh), (q, bh,
                                                     cleaned[:110])
            assert "نمی ساعت" not in cleaned, (q, cleaned[:160])
            assert "کاال" not in cleaned and "زی اد" not in cleaned, \
                (q, cleaned[:160])
            checked += 1
    assert checked >= 20, checked
    print("TEXT QUALITY LIVE PAYLOAD FIXTURE PASSED")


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
    # DF-based detectors need the FTS vocabulary warm (production
    # warms it at boot before any display cleaning runs)
    from app.retrieval import warm_retrieval
    warm_retrieval()
    # mechanism checks run outside a question: reset the
    # per-question cleaning mode/budget so direct display calls
    # see the full-cleaning behaviour they assert on
    from app.answer import _clean_budget_reset
    _clean_budget_reset()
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
    assert items and any("بازمی" in s.replace("\u200c", "")
                         and "گردد" in s for s, _ in items), items
    assert all(_word_order_hard_signals(s) == 0 for s, _ in items), items
    assert not _displayable(get_chunk("c422a47f21795ea7"))
    assert _displayable(get_chunk("67ce4b60287fd190"))

    # word-tail fragments («ماز» = tail of «نماز») never open a text
    assert _is_fragment_head("ماز را شکسته می خواند.")
    assert not _is_fragment_head("نماز را شکسته می‌خواند.")
    assert not _is_fragment_head("روز قیامت نزدیک است و مردم غافل‌اند.")

    # answer-quality battery round (2026-12-17): word tails with
    # sparse bigram context, spliced sentences, reversed fixed
    # pairs, page-number heads and glued verbs never display
    from app.answer import _seam_hard_count, _glyph_damage_count
    assert _is_fragment_head(
        "ظور یکی از سه کفارۀ افطار عمدی روزۀ رمضان است.")
    assert not _is_fragment_head(
        "منظور یکی از سه کفارۀ افطار عمدی روزۀ رمضان است.")
    assert _is_fragment_head(
        "111 واشکارمیباشد الزم است که توجه داشته باشیم که یمانی "
        "وصی امام بوده است.")
    assert _glyph_damage_count(
        "واشکارمیباشد الزم است که توجه داشته باشیم") >= 1
    assert _seam_hard_count(
        "اگر فردی در وطنش بود و وقت نماز آغاز شد و او سفر را "
        "شروع کرد 1 .حدود (حائر) که نمازگزار بین شکسته خواندن "
        "و کامل خواندن حق انتخاب دارد 25 متر از تمام جهات قبر "
        "شریف است.") >= 2
    assert _seam_hard_count(
        "در (ص) خدا رسول که همان‌گونه سپس از ولایت پیامبر خدا "
        "(ص) ولایت امام علی (ع) مشتق حدیث غدیر اشاره فرمود.") >= 2
    assert _seam_hard_count(
        "گفته می‌شود که رسول خدا (ص) فرمود همان‌گونه که در حدیث "
        "غدیر اشاره شده است ولایت علی ثابت است.") < 2
    assert _seam_hard_count(
        "اگر مسافر به نیت شکسته نماز خود را آغاز کند و امر "
        "اقامت برایش محرز شود، باید نمازش را کامل بخواند.") < 2
    # footnote splice after a preposition and نمی severed from
    # its verb by quote debris (نماز مسافر / نماز میت answers,
    # 2026-12-17 answer-quality battery)
    assert _seam_hard_count(
        "کسی که مجبور است در حال راه رفتن نماز بخواند نیز به 1 "
        ".مانند اسب و شتر و همچنین ماشین و هواپیما و سایر وسایل "
        "نقلیۀ جدید.") >= 2
    assert _seam_hard_count(
        "دریافت اجرت برای نمازی که به نیابت از میت خوانده می شود "
        "باطل «قربة الی الله سبحان دیده نمی » شود و اگر دستمزدی "
        "وجود نداشته باشد چنین شخصی به نیابت از میت نمازی نمی "
        "« خواند؛") >= 2
    assert _seam_hard_count(
        "نماز میت دیده نمی‌شود و در تمام اوقات خواندن آن مناسب "
        "است مگر زمانی که وقت نماز واجب تنگ شده باشد.") < 2
    # footnote fused by a dotted word and a verbless chapter
    # listing never display (نماز مسافر answer, 2026-12-17)
    assert _seam_hard_count(
        "اما اگر در حین نماز بفهمد خطا کرده نیست. نماز تکرار به "
        "ی نیاز است، در هر صورت و به هر جهتی که ایستاده است "
        "بهسمت قبله برمی گردد (شرح شرائع الإسلام، 1، ص 119) 2 "
        ".یعنی آن را با ماده ای خاص نرم میکنند و رطوبت و بوی بد "
        "آن را از بین میبرند و برای استفاده آماده میکنند.") >= 2
    assert _seam_hard_count(
        "اعمال نماز قطع‌کننده‌های نماز سایر نمازها (غیر از "
        "نمازهای یومیه و نافله‌ها) خلل واقع‌شده در نماز قضای "
        "نمازها نماز جماعت نماز خوف و مطارده نماز مسافر به اذن "
        "خداوند متعال این مبحث‌ها و احکام متعلق به آن‌ها به "
        "ترتیب تقدیم خواهد شد.") >= 2
    assert _seam_hard_count(
        "نماز مسافر در سفر شکسته خوانده می‌شود و نماز جماعت و "
        "نماز جمعه نیز احکام خاص خود را دارند و باید رعایت "
        "شوند.") < 2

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

    # ---- round 2 (2026-12-17 live re-measurement) ----
    # word-tail fragment heads («رج» of «خارج», «اخت» of «پرداخت»,
    # «نی» of «یعنی»), idiom tails, suffix-only and participle
    # openings, comparative-less از-phrases
    for frag in (
            "رج شده اند باطل می شود.",
            "اخت کنم که از طریق این معاملات وجوهی دریافت می‌کنم.",
            "نی یا هرکس دیگری باید منبع معتبر داشته باشد.",
            "سر هم روزه بگیرد و بعد از آن نماز بخواند.",
            "بوده فجر صادق، بیست دقیقه پس از اذان آن‌ها است.",
            "از سه روز نمی‌شود.",
            "تر خدای سبحان و متعال و وحی الهی است.",
            "که کسانی آنان از جهت کعبه خارج گردند آیا نماز صحیح است؟"):
        assert _is_fragment_head(frag), frag
        assert _is_strong_fragment_head(frag), frag
    for keep in (
            "آن است که نماز واجب است.",
            "در حضر، سی‌وچهار رکعت است.",
            "نماز شب یازده رکعت است.",
            "زمانی که اذان شهر را بشنود نمازش تمام است.",
            "گفته می‌شود که نماز شب ثواب بسیاری دارد.",
            "روز قیامت نزدیک است و مردم غافل‌اند."):
        assert not _is_fragment_head(keep), keep
        assert _sentence_readable(keep), keep
        assert not _seam_drop(keep), keep

    # clause-order scrambles are unreadable or seam-dropped, and
    # never survive display cleaning
    scramble = ("بیان بداند نمازش شروع از پیش مکلف است شایسته که را "
                "مقدماتی نماز، اعمال و واجبات")
    assert _seam_hard_count(scramble) >= 2, scramble
    assert not _sentence_readable(scramble)
    assert _seam_drop(scramble)
    assert _display_sentences(scramble + ".") == []
    assert _seam_hard_count("شایسته است که مکلف پیش از شروع نمازش "
                            "مقدمات آن را بداند.") == 0
    assert _seam_hard_count("اگر مسافر قصد اقامت ده روز کند نمازش "
                            "را تمام می‌خواند.") == 0
    assert _seam_hard_count("واجب است نماز جمعه به جماعت خوانده "
                            "شود.") == 0
    assert _seam_hard_count(
        "پرسش: اگر شکستن نماز بر او واجب شود آیا باید نمازش را "
        "تکرار کند؟") == 0

    # glyph damage: نمی+نoun repairs to نیم, split words merge,
    # letter swaps repair — all context-validated
    items = _display_sentences(
        "پاسخ: شما مجاز هستی، اما اگر نمی ساعت از زوال گذشته باشد "
        "بهتر است نماز فریضه را بخوانی.")
    assert items and "نیم ساعت" in items[0][0], items
    assert _glyph_damage_count(
        "به علاوه اگر قیمت کاال بیش از اندازه زی اد باشد نیز "
        "اشکال دارد.") >= 2
    items = _display_sentences(
        "به علاوه اگر قیمت کاال بیش از اندازه زی اد باشد نیز "
        "اشکال دارد.")
    assert items and "کالا" in items[0][0] \
        and "زیاد" in items[0][0], items
    assert _glyph_damage_count(
        "قیمت کالا بیش از اندازه زیاد باشد نیز اشکال دارد.") == 0

    # Arabic scrambles: conjunction stacking and detached suffix
    # pronouns drop; clean Arabic stays
    assert _display_sentences(
        "أن أو الجمعة، صلاة لخطبة تكون صحيحة.") == []
    assert _display_sentences(
        "في العالج تناول ه من تتطلب العلاج الطبي.") == []
    assert _seam_hard_count("حكى عن أحمد بن الحسين في عدة موارد") == 0
    assert _seam_hard_count(
        "قد تعرض بعضهم لبيان حكم الصلاة في السفر") == 0
    items = _display_sentences("حكى عن أحمد بن الحسين في عدة موارد.")
    assert items and items[0][0].startswith("حكى عن أحمد"), items

    # a footnote line after our own elision marker is not a
    # verbless topic list («… - انجیل متی: اصحاح بیست و یک.»,
    # پیوست ۵ حجر الاسود, live16 2026-12-17); a dash with prose
    # before it still is
    assert not _seam_drop("… - انجیل متی: اصحاح بیست و یک.")
    assert _display_pieces_clean("… - انجیل متی: اصحاح بیست و یک.")
    assert _seam_drop(
        "طهارت نماز روزه اعتکاف) - احکام شرعی عبادات.")

    # nouns beginning with می are not می-verbs: «از میقات احرام
    # ببندد» (شرائع الإسلام, حج تمتع) is clean prose and its
    # chunk must display its own cited sentence
    assert _seam_hard_count("از میقات احرام ببندد.") == 0
    assert _seam_hard_count(
        "کیفیت حج تمتّع: اینکه برای عمرۀ تمتّع از میقات احرام "
        "ببندد، سپس وارد مکه شود و هفت مرتبه دور خانۀ کعبه "
        "طواف کند.") == 0
    assert _seam_drop("یکی از ندارد.")

    # numbered-item marker dots are not sentence ends: a
    # dash-numbered topic index («5. جبیره و مانع 6. متولی وضو
    # 7. لمس نوشتار…») is TOC, while numbered rulings with real
    # sentences stay prose (احکام وضو, 2026-12-17)
    from app.retrieval import _toc_features as _tf
    _idx = ("ی که در وضو کفایت می‌کند. 5. جبیره و مانع و مسائل "
            "مربوط به آن 6. متولی وضو 7. لمس نوشتار قرآن و "
            "اسمای مطهر توسط محدث. 8. دائم‌الحدث -سنّت‌های وضو "
            "-احکام وضو -4. غسل -اول: غسل جنابت سبب جنابت "
            "احکام جُنُب چگونگی غسل جنابت -دوم: حیض احکام حائض "
            "-سوم: استحاضه اقسام استحاضه احکام مستحاضه -چهارم: "
            "نفاس -پنجم: احکام اموات احتضار غسل‌دادن کفن‌کردن "
            "میت نماز بر میت تدفین غسل‌های مستحب غسل توبه "
            "-3-طهارت با خاک 1. جاهایی که تیمم صحیح است "
            "2. آنچه تیمم بر آن جایز است 3. چگونگی تیمم "
            "4. احکام تیمم -4- نجاسات و احکام آن‌ها")
    _pn, _co, _hd, _se, _ds, _qm, _nm = _tf(_idx)
    assert _nm >= 8 and _se <= 4, (_nm, _se)
    _ruling = ("مسئله ۱. نماز مسافر در سفر شرعی قصر است و "
               "مسافر باید نماز چهار رکعتی را دو رکعت بخواند. "
               "مسئله ۲. اگر سفر کمتر از مسافت شرعی باشد نماز "
               "تمام خوانده می‌شود و روزه نیز صحیح است.")
    _pn2, _co2, _hd2, _se2, _ds2, _qm2, _nm2 = _tf(_ruling)
    assert _se2 >= 2, (_nm2, _se2)
    print("TEXT QUALITY MECHANISMS PASSED")


if __name__ == "__main__":
    test_mechanisms()
    test_live_payload_fixture()
    test_live16_pool()
    test_battery()
