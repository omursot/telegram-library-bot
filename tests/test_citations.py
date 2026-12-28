import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import answer
from app.answer import _cite_label, _classify_question_uri
from app.store import Chunk


def _chunk(**kw):
    base = dict(chunk_id="c1", source_id="s1", title="", author="",
                source_type="url", uri="", page=None, section="",
                chunk_index=0, text="متن")
    base.update(kw)
    return Chunk(**base)


def main():
    # URL classification: متشابهات vs پاسخ‌های روشنگرانه, with volumes
    assert _classify_question_uri(
        "https://ahmedalhasan.com/fa/d/season/question-164") == ("MOT", 4, 164)
    assert _classify_question_uri(
        "https://ahmedalhasan.com/fa/d/season/question-155") == ("MOT", 4, 155)
    assert _classify_question_uri(
        "https://ahmedalhasan.com/fa/d/season/question-155-jm") == ("CLR", 2, 155)
    assert _classify_question_uri(
        "https://ahmedalhasan.com/fa/d/question/question-669") == ("CLR", 7, 669)
    assert _classify_question_uri(
        "https://ahmedalhasan.com/fa/d/question/clear-answers-7-649") == ("CLR", 7, 649)
    assert _classify_question_uri("https://example.com/x") is None

    # citation labels must name the book, never a bare «پرسش N»
    answer._qbook_cache = {
        "s-mot": ("MOT", 4, 164),
        "s-clr": ("CLR", 7, 669),
    }
    label = _cite_label(1, _chunk(
        source_id="s-mot",
        title="پرسش ۱۶۴: آیه‌ی ﴿فَلَا أُقْسِمُ بِمَوَاقِعِ النُّجُومِ﴾ .",
        uri="https://ahmedalhasan.com/fa/d/season/question-164",
        section="أما مواقع النجوم في السماء ففيها آية من آيات الله سبحانه "
                "وتعالى، فالنجوم السبعة الدالة على نجمة الجدي في السماء "
                "يمثلون آل محمد (علیهم السلام)"))
    assert "کتاب «متشابهات (جلد چهارم)»" in label, label
    assert "پرسش ۱۶۴" in label, label
    assert "أما مواقع النجوم" not in label, label  # junk section dropped

    label = _cite_label(2, _chunk(
        source_id="s-clr",
        title="پرسش ۶۶۹ ستاره‌ی مشرقی که مجوس را به عیسی هدایت کرد چه بود",
        uri="https://ahmedalhasan.com/fa/d/question/clear-answers-7-669"))
    assert "کتاب «پاسخ‌های روشنگرانه (جلد هفتم)»" in label, label
    assert "پرسش ۶۶۹" in label, label

    # a book chunk keeps its book title and shows its پرسش heading
    label = _cite_label(3, _chunk(
        source_id="s-book", title="متشابهات (جلد 4)", source_type="url",
        uri="https://ahmedalhasan.org/fa/Library/BookContent/38",
        section="پرسش 160: آیه‌ی «إِنَّا عَرَضْنَا الْأَمَانَةَ عَلَى "
                "السَّمَاوَاتِ وَالْأَرْضِ وَالْجِبَالِ»"))
    # v109: the site's Latin-digit volume becomes the Persian word
    # form (owner rule: one numbering style, Persian digits/words)
    assert "کتاب «متشابهات (جلد چهارم)»" in label, label
    assert "پرسش ۱۶۰" in label, label

    # one numbering style everywhere (owner rule): Persian digits, shown
    # once — never "[1]" Latin, never a doubled "[۱] [1]"
    import re as _re
    label = _cite_label(1, _chunk(
        source_id="s-mot",
        title="پرسش ۱۶۴: آیه‌ی ﴿فَلَا أُقْسِمُ بِمَوَاقِعِ النُّجُومِ﴾ .",
        uri="https://ahmedalhasan.com/fa/d/season/question-164", page=183))
    assert label.startswith("[۱] "), label
    assert not _re.search(r"\[[0-9]+\]", label), label
    assert label.count("[") == 1, label
    assert "صفحه ۱۸۳" in label, label
    # related topics (i=0) carry no number prefix
    label0 = _cite_label(0, _chunk(source_id="s-mot", title="پرسش ۱۶۴",
                                   uri="https://ahmedalhasan.com/fa/d/season/question-164"))
    assert not label0.startswith("["), label0
    # inline answer citations are rewritten to Persian digits too
    from app.answer import _check_citations
    out = _check_citations("پاسخ [1] و [2] و [9]", 2)
    assert out == "پاسخ [۱] و [۲] و ", out

    # chapter (season) sources must name their book too (owner rule):
    # «مقدمۀ سوم: قبله» cites شرائع الإسلام, never the bare chapter
    from app.answer import _book_display, _chapter_book_index
    assert _book_display("شرائع الإسلام جلد اول کتاب نماز") == \
        ("شرائع الإسلام (جلد اول)", "کتاب نماز")
    assert _book_display("الرسالة الجزء الثالث | رسالت جلد سوم") == \
        ("رسالت (جلد سوم)", "")
    answer._chapter_cache = {
        "s-qibla": ("شرائع الإسلام (جلد اول)", "کتاب نماز"),
    }
    label = _cite_label(1, _chunk(
        source_id="s-qibla", title="مقدمۀ سوم: قبله",
        uri="https://ahmedalhasan.com/fa/d/season/third-prefix-qibla"))
    assert "کتاب «شرائع الإسلام (جلد اول)»" in label, label
    assert "کتاب نماز — مقدمۀ سوم: قبله" in label, label
    # the real index maps every season source to a book
    answer._chapter_cache = None
    from app.store import source_rows
    idx = _chapter_book_index()
    qidx = answer._question_book_index()
    season = [(sid, t, u) for sid, t, u in source_rows()
              if "/d/season/" in (u or "")]
    assert season and all(sid in idx or sid in qidx
                          for sid, _, _ in season)
    qibla = [sid for sid, _, u in season
             if u.endswith("third-prefix-qibla")]
    assert qibla and "شرائع الإسلام" in idx[qibla[0]][0], idx.get(qibla[0])

    # the season->book mapping ships beside the code, not under data/:
    # on Railway /app/data is the volume mount and shadows the image's
    # data/ dir, so a mapping file there vanishes at runtime (the
    # 2026-12-15 live failure: «مقدمۀ سوم: قبله» cited with no book)
    shipped = os.path.join(os.path.dirname(answer.__file__),
                           "season_books.json")
    assert os.path.isfile(shipped), shipped
    assert len(idx) > 1000, len(idx)

    # sources ingested with the nav title «پرش به محتوا …» cite their
    # real book names, and the nav text never reaches a label
    junk = [(sid, t, u) for sid, t, u in source_rows()
            if "پرش به محتوا" in (t or "")]
    assert junk, "expected the two BookContent nav-title sources"
    for sid, t, u in junk:
        label = _cite_label(1, _chunk(source_id=sid, title=t, uri=u))
        assert "پرش به محتوا" not in label, label
        assert "کتاب «" in label, label
    by_uri = {u: _cite_label(1, _chunk(source_id=sid, title=t, uri=u))
              for sid, t, u in junk}
    assert any("عقاید اسلام" in v for v in by_uri.values()), by_uri
    assert any("پیک صفحه" in v for v in by_uri.values()), by_uri

    # English nav-header chunks (ahmedalhasan.org/en: title + "Skip to
    # content ... Home Quran Library Topics ...", no body) must never
    # be selected or quoted as evidence — one was cited on 2026-12-16
    from app.answer import _is_nav_junk, _evidence_quote
    from app.retrieval import _is_nav_chunk
    nav_text = ("شواهد على كتابة الوصية ليلة وفاة النبي تقرير الامام علي "
                "عن كتابة الوصية لطلحة ووجود شهود عليها - Ahmed Al-Hassan "
                "Skip to content Ahmed Al-Hassan Home Quran Library "
                "Topics All topics Savior of Mankind About العربية "
                "English فارسی")
    assert _is_nav_chunk(nav_text)
    assert _is_nav_junk(nav_text)
    assert _is_nav_chunk("پرش به محتوا درباره سید احمد الحسن")
    # a body chunk that only mentions the phrase later stays eligible
    body = ("متن اصلی مقاله درباره وصیت پیامبر است و در ادامه بحث "
            "می‌شود. " * 12) + "skip to content"
    assert not _is_nav_chunk(body)
    assert not _is_nav_chunk("وصیت پیامبر در شب وفاتش نوشته شد")
    # the real nav chunk from the library is filtered, its sibling
    # body chunk from the same article is not
    from app.store import get_chunk
    nav = get_chunk("1037adad096af5f9")
    sib = get_chunk("ec8973f93b7f3306")
    assert nav is not None and _is_nav_chunk(nav.text), nav
    assert sib is not None and not _is_nav_chunk(sib.text), sib
    q = _evidence_quote("وصیت پیامبر در شب وفاتش", nav)
    assert "Skip to" not in q, q

    # Persian ahmedalhasan.com header chunks (audio-player line +
    # site menu, then a download-links line; no body) ranked first
    # for «حکم نماز مسافر» on 2026-12-16 and their header text was
    # quoted as an answer line — 3,432 such chunks in the library
    fa_nav = ("پرونده ای برای پخش موجود نیست. 00:00 فصل پنجم: نماز "
              "مسافر | جوانان احمد الحسن جوانان احمد الحسن خانه "
              "سخنرانی ها دیدار ها انصار امام مهدی بیشتر FA "
              "شرائع الإسلام جلد اول کتاب نماز ·")
    assert _is_nav_chunk(fa_nav)
    assert _is_nav_junk(fa_nav)
    assert _is_nav_chunk("دانلود PDF دانلود صوتی فهرست مطالب "
                         "جوانان احمد الحسن 2026")
    assert _is_nav_junk("دانلود PDF دانلود صوتی فهرست مطالب "
                        "جوانان احمد الحسن 2026")
    # the real header chunk of «فصل پنجم: نماز مسافر» is filtered;
    # its body sibling (the actual fiqh text) is not
    fa_nav_chunk = get_chunk("52a351e7559e8060")
    fa_body = get_chunk("cb3cd310421fdf43")
    assert fa_nav_chunk is not None and _is_nav_chunk(fa_nav_chunk.text)
    assert fa_body is not None and not _is_nav_chunk(fa_body.text)
    q = _evidence_quote("حکم نماز مسافر در شرائع الإسلام چیست؟",
                        fa_nav_chunk)
    assert "پرونده" not in q and "جوانان احمد الحسن" not in q, q

    # Arabic "skip to content" header chunks (ahmedalhasan.org/ar:
    # title + «انتقل إلى المحتوى ... الصفحة الرئيسية القرآن المكتبة
    # المواضيع ...», no body; 171 in the library) — same defect class
    ar_nav = get_chunk("2e1c1ca2b2f0931f")   # مدة حكم السفياني, chunk 0
    ar_body = get_chunk("6c5a012a763a263a")  # its body sibling
    assert ar_nav is not None and _is_nav_chunk(ar_nav.text)
    assert ar_nav is not None and _is_nav_junk(ar_nav.text)
    assert ar_body is not None and not _is_nav_chunk(ar_body.text)
    q = _evidence_quote("مدة حكم السفياني", ar_nav)
    assert "انتقل" not in q and "الصفحة الرئيسية" not in q, q

    # Book title/TOC pages are not evidence for content questions:
    # on 2026-12-16 «حکم نماز مسافر در شرائع الإسلام چیست؟» was
    # answered from شرائع ج1 p.1 and ج2 p.5 (title/TOC), quoting
    # reversed TOC text («اإلسالم شرائع…»), while the نماز مسافر
    # chapter itself never surfaced.
    from app.retrieval import _is_title_toc_chunk, search
    from app.answer import _is_reversed_text
    for cid in ("6cfdfc1b6bbd88bf",   # شرائع ج1 p.1 imprint/title
                "15f73e3c4c83bcd9",   # شرائع ج1 p.5 TOC bullets
                "8705af00cee09d10",   # شرائع ج2 p.5 reversed TOC
                "847d15034e0b8421",   # شرايع فارسی p.5 dot-leader TOC
                "c16bebf0ec7ebcfa",   # شرايع فارسی p.10 TOC
                "1edd5edfd3ccc111"):  # دستور ما قرآن p.1 title
        c = get_chunk(cid)
        assert c is not None and _is_title_toc_chunk(c), cid
    for cid in ("d29ccf64d4357086",   # شرايع فارسی p.177 ruling text
                "12255d36e755d6e9",   # شرائع ج1 p.73 ruling text
                "578c2b19a3461ce6"):  # p.3 intro prose
        c = get_chunk(cid)
        assert c is not None and not _is_title_toc_chunk(c), cid
    toc = get_chunk("8705af00cee09d10")
    assert _is_reversed_text(toc.text)
    assert not _is_reversed_text(
        "قال الإمام المهدي عليه السلام إن الصلاة عمود الدين")
    assert not _is_reversed_text("نماز را کامل بخواند و عامل به آن باشد")
    q = _evidence_quote("حکم نماز مسافر در شرائع الإسلام چیست؟", toc)
    assert q == "", q  # reversed TOC text is never quoted
    # the نماز مسافر ruling chapter surfaces in retrieval and no
    # title/TOC chunk rides along in the results
    hits = search("حکم نماز مسافر در شرائع الإسلام چیست؟", 24)
    hit_ids = [c.id for c, _ in hits]
    assert "d29ccf64d4357086" in hit_ids, hit_ids
    assert not any(_is_title_toc_chunk(c) for c, _ in hits), hit_ids
    q = _evidence_quote("حکم نماز مسافر در شرائع الإسلام چیست؟",
                        get_chunk("d29ccf64d4357086"))
    assert "مسافر" in q and "نماز" in q, q

    # Web-book TOC chunks carry no page number and come in running
    # text: number-dense («51 مکروهات نماز: 152 بخش سوم: سایر
    # نمازها 154…»), dash-separated, or numbered-question indexes.
    # One was the sole kept hit for «نماز شب چگونه است؟» on
    # 2026-12-17 and was quoted verbatim as the answer.
    for cid in ("3830dc1b5acfd3bb",   # احکام نورانی number-dense TOC (live culprit)
                "919d0d7af4b81705",   # احکام نورانی dash-separated TOC
                "b712725fea461a4b",   # احکام نورانی number-dense TOC, long
                "d8f01aa4190c0055",   # پرسش index (entries end in ؟)
                "3032b9555972fecb"):  # فهرست مقدمه heading listing
        c = get_chunk(cid)
        assert c is not None and _is_title_toc_chunk(c), cid
    for cid in ("78784f312c691c4e",   # وقت نماز شب content
                "0cfd991b2d336c36",   # نماز شب یازده رکعت content
                "d6f611f4dee5b5fe",   # ruling content, footnote-heavy
                "04557e9e7a04b49d",   # hadith enumeration prose (اول/دوم/سوم)
                "a87b49a538aaca93"):  # ارکان هدایت p.183 content
        c = get_chunk(cid)
        assert c is not None and not _is_title_toc_chunk(c), cid
    # a short complete ruling sentence on an opening page is prose,
    # not title material (the near-empty-page rule must not eat it)
    assert not _is_title_toc_chunk(_chunk(
        page=1,
        text="در کتاب شرایع بیان داشتم که هر کس که مدت سفرش بیش از حضور "
             "در وطنش باشد، باید در سفر، نماز را تمام بخواند و روزه بگیرد، "
             "چه سفر او برای کار باشد و یا برای غیر آن."))
    web_toc = get_chunk("3830dc1b5acfd3bb")
    assert _evidence_quote("نماز شب چگونه است؟", web_toc) == ""
    from app.answer import _extractive_answer
    _txt, _used = _extractive_answer(
        "نماز شب چگونه است؟", [(web_toc, 1.0)], judged=True)
    assert not _used, _txt  # a TOC-only pool never quotes the TOC
    # the نماز شب content surfaces in retrieval; no TOC rides along
    hits = search("نماز شب چگونه است؟", 24)
    hit_ids = [c.id for c, _ in hits]
    assert ("78784f312c691c4e" in hit_ids
            or "0cfd991b2d336c36" in hit_ids), hit_ids
    assert "3830dc1b5acfd3bb" not in hit_ids, hit_ids
    assert not any(_is_title_toc_chunk(c) for c, _ in hits), hit_ids
    q = _evidence_quote("نماز شب چگونه است؟",
                        get_chunk("78784f312c691c4e"))
    assert "نماز شب" in q, q

    # --- fuller merged source passages (2026-12-17) -------------------
    from app import store as _store
    from app.answer import _sentence_excerpt, merged_passage
    from app.store import get_chunk

    def _mk(cid, idx, page, text):
        return Chunk(chunk_id=cid, source_id="s-pass", title="کتاب تست",
                     author="", source_type="pdf", uri="", page=page,
                     section="", chunk_index=idx, text=text)

    s_a = "نماز مسافر در سفر شکسته است. شرط اول قصد سفر است."
    s_b = "شرط دوم پیمودن مسافت شرعی است. شرط سوم آن است که سفر برای کار حرام نباشد."
    s_c = ("اگر مسافر به طور اتفاقی نماز را شکسته بخواند نمازش صحیح است. "
           "در حائر نیز حق انتخاب دارد.")
    s_d = "مسئله بعدی درباره نماز در وطن است. وطن جایی است که انسان در آن سکونت دارد."
    s_e = "پایان فصل نماز مسافر است. فصل بعدی درباره روزه است."
    pchunks = [
        _mk("p0", 0, 10, "پرونده ای برای پخش موجود نیست. 00:00 کتاب تست | جوانان احمد الحسن خانه سخنرانی ها"),
        _mk("p1", 1, 10, s_a + " " + s_b),
        # chunker overlap: repeats the previous chunk's tail sentences
        _mk("p2", 2, 10, "مسافت شرعی است. شرط سوم آن است که سفر برای کار حرام نباشد. " + s_c),
        _mk("p3", 3, 11, "11 ......... انتشارات انصار امام مهدی ـ کتاب تست " + s_d),
        _mk("p4", 4, 11, s_e),
    ]
    _orig_range = _store.get_chunks_range
    _store.get_chunks_range = lambda sid, lo, hi: [
        c for c in pchunks if lo <= c.chunk_index <= hi]
    try:
        p = merged_passage(
            pchunks[2],
            "اگر مسافر به طور اتفاقی نماز را شکسته بخواند نمازش صحیح است.")
    finally:
        _store.get_chunks_range = _orig_range
    assert "پرونده ای برای پخش" not in p["text"], p["text"][:200]  # nav neighbor skipped
    assert "انتشارات انصار" not in p["text"]  # page furniture stripped
    assert "مسئله بعدی درباره نماز در وطن است" in p["text"]  # its sentence kept
    assert p["text"].count("شرط سوم آن است") == 1, p["text"]  # overlap deduped
    assert p["text"].startswith("نماز مسافر در سفر شکسته است"), p["text"][:80]
    assert p["text"].rstrip().endswith("فصل بعدی درباره روزه است.")
    assert p["pages"] == (10, 11), p["pages"]
    assert p["mark"] and p["text"][p["mark"][0]:p["mark"][1]] == p["mark_text"]
    assert "شکسته بخواند" in p["mark_text"]
    lbl = _cite_label(1, pchunks[2], pages=p["pages"])
    assert "صفحه ۱۰ تا ۱۱" in lbl, lbl
    assert "صفحه ۱۰ تا ۱۱" not in _cite_label(1, pchunks[2])  # single-page form unchanged

    # cap trimming keeps the cited sentences and ends at a boundary
    long_chunks = [
        _mk(f"L{i}", i, 20, " ".join(
            f"جمله شماره {i}-{j} درباره نماز مسافر و احکام سفر است."
            for j in range(30)))
        for i in range(6)]
    long_chunks[3] = _mk("L3", 3, 20,
                         "جمله شاهد درباره نماز مسافر است. " + long_chunks[3].text)
    _store.get_chunks_range = lambda sid, lo, hi: [
        c for c in long_chunks if lo <= c.chunk_index <= hi]
    try:
        p2 = merged_passage(long_chunks[3], "جمله شاهد درباره نماز مسافر است.")
    finally:
        _store.get_chunks_range = _orig_range
    assert len(p2["text"]) <= 5400, len(p2["text"])
    assert "جمله شاهد درباره نماز مسافر است." in p2["text"]
    assert p2["text"].rstrip().endswith(".")
    assert p2["mark"] and p2["text"][p2["mark"][0]:p2["mark"][1]] == p2["mark_text"]

    # excerpts never cut mid-sentence
    ex = _sentence_excerpt(
        "جمله اول کامل است. جمله دوم هم کامل و طولانی است و ادامه دارد. جمله سوم.",
        cap=70)
    assert ex == "جمله اول کامل است. جمله دوم هم کامل و طولانی است و ادامه دارد.", ex

    # --- dash-numbered topic indexes + fragment heads (2026-12-17) ---
    # «موضوع‌های نزدیک» for نماز شب was headed by a web TOC chunk
    # («ته است 3- نماز خواندن در پوستین 4- …»): single-digit item
    # markers, no colons/page numbers/sentences — every older TOC
    # rule missed it. It and its sibling index chunks must flag.
    from app.retrieval import _is_title_toc_chunk as _toc
    for _cid in ("93af3cac117589f2", "ef0c67502ee2aeaa",
                 "55fc24f4945d686e", "2edd9450855f6f65"):
        assert _toc(get_chunk(_cid)), _cid
    # genuine content stays unflagged: نماز شب chunks, نماز مسافر
    # p.177, footnote-heavy endnotes, پرسش/پاسخ prose
    for _cid in ("78784f312c691c4e", "0cfd991b2d336c36",
                 "d29ccf64d4357086", "5980e13280770f8b",
                 "b0583e25f5ce26a2"):
        assert not _toc(get_chunk(_cid)), _cid
    # a genuine numbered ruling list (full sentences per item) is
    # content, not a listing
    _ruling = _chunk(text=(
        "شرایط نماز مسافر چند چیز است. 1- اعتبار مسافت: مسافت شرعی "
        "هشت فرسخ است و کمتر از آن نماز تمام خوانده می‌شود. "
        "2- قصد طی مسافت: مسافر باید قصد پیمودن مسافت را داشته باشد "
        "و اگر قصد نکند نمازش تمام است. 3- سفر برای کار حرام نباشد: "
        "اگر سفر برای گناه باشد نماز تمام خوانده می‌شود. 4- شغل او "
        "سفر نباشد: کسی که شغلش سفر است نماز را تمام می‌خواند. "
        "5- به حد ترخص برسد: تا به حد ترخص نرسد نماز تمام است. "
        "6- وطن را ترک کند: با ترک وطن احکام سفر جاری می‌شود. "
        "7- اقامت ده روز قصد نکند: با قصد اقامت نماز تمام است. "
        "8- سفر او مباح باشد: سفر مکروه نیز حکم سفر را دارد."))
    assert not _toc(_ruling)

    # displayed text never opens with a sentence fragment
    from app.answer import _is_fragment_head
    assert _is_fragment_head("ته است 3- نماز خواندن در پوستین 4- نماز خواندن در ابریشم")
    assert _is_fragment_head("ن نماز عشا تا ناپدید شدن سرخی سمت مغرب، وقت باقی‌مانده باشد.")
    assert _is_fragment_head("باقی باشد، و اگر فراموش کرده باشد در وقت، نیازی به تکرار ندارد.")
    assert _is_fragment_head("ی که آنجاست نمازش تمام است.")
    assert _is_fragment_head("گردد و وقت آن مانند وقت نماز ظهر طول می‌کشد.")
    assert not _is_fragment_head("نماز شب یازده رکعت است (چهار نماز دورکعتی نافله شب و دو رکعت شفع و یک رکعت وتر).")
    assert not _is_fragment_head("در حضَر، سی‌وچهار رکعت است.")
    assert not _is_fragment_head("آن است که نماز جمعه با شرایط آن واجب می‌شود.")
    assert not _is_fragment_head("واجب است نماز جمعه به جماعت خوانده شود.")
    # excerpts skip a leading fragment to the first complete sentence
    ex2 = _sentence_excerpt(
        "باقی باشد، و اگر فراموش کرده باشد در وقت، نیازی به تکرار ندارد. "
        "اگر مسافر به طور اتفاقی نماز را شکسته بخواند نمازش صحیح است.")
    assert ex2.startswith("اگر مسافر"), ex2
    # merged passage of a fragment-headed cited chunk starts clean
    _store.get_chunks_range = lambda sid, lo, hi: [
        c for c in pchunks if lo <= c.chunk_index <= hi]
    try:
        _frag_chunks = [
            _mk("f0", 0, 30, "باقی باشد، و اگر فراموش کرده باشد در وقت، نیازی به تکرار ندارد. "
                             "اگر مسافر نماز را شکسته بخواند نمازش صحیح است."),
        ]
        _store.get_chunks_range = lambda sid, lo, hi: _frag_chunks
        pf = merged_passage(_frag_chunks[0],
                            "اگر مسافر نماز را شکسته بخواند نمازش صحیح است.")
    finally:
        _store.get_chunks_range = _orig_range
    assert pf["text"].startswith("اگر مسافر"), pf["text"][:80]
    assert pf["mark"] and "شکسته بخواند" in pf["mark_text"]

    # نماز شب related topics: no TOC/nav chunks, excerpts start at
    # sentence boundaries (local no-judge path)
    from app.answer import answer_question
    from app.retrieval import _is_nav_chunk as _nav
    _res = answer_question("نماز شب چگونه است؟", mode="fast")
    _rel_ids = [c.id for c, _ in _res.get("related") or []]
    assert "93af3cac117589f2" not in _rel_ids, _rel_ids
    assert "ef0c67502ee2aeaa" not in _rel_ids, _rel_ids
    for _ch, _sc in _res.get("related") or []:
        assert not _toc(_ch) and not _nav(_ch.text), _ch.chunk_id
        _ex = _sentence_excerpt(_ch.text)
        assert not _is_fragment_head(_ex), (_ch.chunk_id, _ex[:80])

    # real library: شرايع p.177 passage spans its neighboring pages, clean
    c177 = get_chunk("d29ccf64d4357086")
    p3 = merged_passage(
        c177, _evidence_quote("حکم نماز مسافر در شرائع الإسلام چیست؟", c177))
    # v115 final boundary pass drops the mid-sentence
    # tail piece from p.182, so the passage ends at 181
    assert p3["pages"] == (175, 181), p3["pages"]
    assert "پرونده ای برای پخش" not in p3["text"]
    assert len(p3["text"]) > len(c177.text), (len(p3["text"]), len(c177.text))
    assert p3["mark"] and "مسافر" in p3["mark_text"], p3["mark_text"]
    assert "صفحه ۱۷۵ تا ۱۸۱" in _cite_label(1, c177, pages=p3["pages"])

    print("CITATION TESTS PASSED")


if __name__ == "__main__":
    main()
