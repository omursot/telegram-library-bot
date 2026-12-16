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
    assert "کتاب «متشابهات (جلد 4)»" in label, label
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

    print("CITATION TESTS PASSED")


if __name__ == "__main__":
    main()
