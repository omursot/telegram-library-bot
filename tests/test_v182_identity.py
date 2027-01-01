"""v182: identity-recognition facet — «نشانه‌های شناخت
یمانی موعود در روایات چیست و از کجا می‌توان او را
شناخت؟» headed with generic نشانه‌های ظهور/قائم material
(خسف بیداء، قتل نفس زکیه) and قانون معرفت حجت sat
mid-answer (speed-watch 2027-01-01, live v170). General
mechanism for every figure: expansions + head scoring +
secondary pruning + facet terms prefer recognition signs
of THAT figure (قانون معرفت حجت، وصیت، پرچم) over generic
ظهور signs; a plain نشانه‌های ظهور question is untouched."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

Q = ("نشانه‌های شناخت یمانی موعود در روایات چیست و از کجا "
     "می‌توان او را شناخت؟")
# verbatim watchdog head/body sentences (2027-01-01)
ZUHUR_HEAD = (
    "بنابراین اگر قرار باشد نشانه‌های ظهور به شناخت شخصیت "
    "موعود کمکی کند، آن نشانه‌های صریحی که پیشاپیش و در "
    "آستانهٔ ظهور یا هم‌زمان با پروسهٔ ظهور و قیام قائم (ع) "
    "هستند به این مسئله کمک می‌کنند، نه هر پیشگویی ثبت شده "
    "ای در کتب روایی و تاریخی که دانستیم بسیاری از آن‌ها "
    "اساسا هیچ ارتباطی با ظهور و زمان ظهور و شخصیت مهدی "
    "موعود ندارند.")
KHASF = (
    "دو علامت دیگر یعنی خسف بیداء و قتل نفس زکیه، ظاهرا "
    "نشانه‌های زمان ظهور هستند و ما نسبت به آن‌ها تکلیف "
    "مشخصی نداریم، مگر اینکه بعدا متوجه شویم حجت‌های معصوم "
    "خدا دربارۀ آن‌ها امر یا نهی مشخصی داشته باشند.")
QANUN = (
    "امکان بداء و تقیه و تشابه در همۀ نشانه‌ها و نصوص دینی "
    "وجود دارد، مگر در سنت قطعی و تبدیل ناپذیر الهی برای "
    "شناخت شخصیت موعود یا قانون معرفت حجت یا روش امام شناسی.")
YAMANI_SIGN = ("یمانی موعود با وصیت و پرچم هدایت شناخته "
               "می‌شود و پرچم او هدایتگرترین پرچم‌هاست.")
TRIAD = "حجت خدا با وصیت و علم و پرچم شناخته می‌شود."


def test_figure_detection_general():
    import app.answer as A
    assert A._identity_recognition_figure(Q) == "یمانی"
    assert A._identity_recognition_figure(
        "چگونه می‌توان قائم را شناخت؟") == "قائم"
    assert A._identity_recognition_figure(
        "از کجا بشناسیم که امام مهدی ظهور کرده است؟") == "مهدی"
    assert A._identity_recognition_figure(
        "راه شناخت امام چیست؟") == "امام"
    assert A._identity_recognition_figure(
        "شناخت یمانی چگونه است؟") == "یمانی"
    # not identity-recognition: plain ظهور signs / figure
    # attribute / fiqh questions stay untouched
    assert A._identity_recognition_figure(
        "نشانه‌های ظهور چیست؟") is None
    assert A._identity_recognition_figure(
        "پرچم یمانی چه ویژگی دارد؟") is None
    assert A._identity_recognition_figure(
        "حکم نماز مسافر چیست؟") is None


def test_expansions_front_recognition_vocabulary():
    import app.answer as A
    exp = A._synonym_expansions(Q)
    assert exp[:2] == ["قانون معرفت حجت یمانی",
                       "نشانه‌های شناخت یمانی"], exp
    assert "یمانی وصیت پرچم علم" in exp[:4], exp
    exp_q = A._synonym_expansions("چگونه می‌توان قائم را شناخت؟")
    assert exp_q[0] == "قانون معرفت حجت قائم", exp_q
    # plain ظهور question gets no recognition expansions
    assert not any("قانون معرفت" in e for e in
                   A._synonym_expansions("نشانه‌های ظهور چیست؟"))


def test_head_prefers_recognition_over_zuhur_signs():
    import app.answer as A
    assert A._recognition_sign_sentence(Q, QANUN)
    assert A._recognition_sign_sentence(Q, YAMANI_SIGN)
    assert A._recognition_sign_sentence(Q, TRIAD)
    assert A._generic_zuhur_sign_sentence(Q, ZUHUR_HEAD)
    assert A._generic_zuhur_sign_sentence(Q, KHASF)
    # generic موعود/قائم wording does not bind a یمانی ask
    assert not A._recognition_sign_sentence(Q, ZUHUR_HEAD)
    for rec in (QANUN, YAMANI_SIGN, TRIAD):
        for gen in (ZUHUR_HEAD, KHASF):
            assert A._direct_head_score(Q, rec) > \
                A._direct_head_score(Q, gen) + 10, (rec, gen)
    # ظهور sign naming the figure's own recognition is kept
    own = ("ظهور یمانی از نشانه‌های حتمی ظهور است و پرچم او "
           "پرچم هدایت است.")
    assert A._recognition_sign_sentence(Q, own)
    assert not A._secondary_sentence(Q, own)


def test_zuhur_signs_secondary_and_pruned():
    import app.answer as A
    assert A._secondary_sentence(Q, ZUHUR_HEAD)
    assert A._secondary_sentence(Q, KHASF)
    assert not A._secondary_sentence(Q, QANUN)
    assert A._facet_carrying(Q, QANUN)
    assert A._facet_carrying(Q, YAMANI_SIGN)
    body = ("بر اساس منابع: " + ZUHUR_HEAD + " " + KHASF
            + " " + QANUN + " " + YAMANI_SIGN)
    out = A._head_direct_first(Q, A._prune_secondary(Q, body))
    assert "خسف بیداء" not in out, out
    assert "نشانه‌های ظهور به شناخت" not in out, out
    head = out.split("بر اساس منابع:")[1].strip()
    assert head.startswith("امکان بداء") or \
        "قانون معرفت حجت" in head.split(".")[0], out
    # explicitly asking ظهور signs too keeps them in the body
    both = "نشانه‌های ظهور و نشانه‌های شناخت یمانی چیست؟"
    assert not A._secondary_sentence(both, KHASF)
    assert A._direct_head_score(both, QANUN) > \
        A._direct_head_score(both, KHASF)
    # plain ظهور question: خسف sentence is the answer, kept
    qz = "نشانه‌های ظهور امام مهدی چیست؟"
    assert not A._secondary_sentence(qz, KHASF)


def test_other_figures_and_arabic():
    import app.answer as A
    qq = "چگونه می‌توان قائم را شناخت؟"
    assert A._recognition_sign_sentence(
        qq, "قائم با وصیت پیامبر و پرچم شناخته می‌شود.")
    assert A._secondary_sentence(qq, KHASF)
    qm = "از کجا بشناسیم که امام مهدی ظهور کرده است؟"
    assert A._recognition_sign_sentence(
        qm, "مهدی با وصیت و علم و پرچم شناخته می‌شود.")
    assert A._recognition_sign_sentence(
        Q, "قانون معرفة الحجة هو الوصية والراية والعلم.")
    # recognition sentence qualifies as evidence outright
    assert A._sentence_qualifies(Q, TRIAD)


def test_missing_facet_terms_supplement_recognition():
    import app.answer as A
    terms = A._missing_facet_terms(Q, ["head_missing"], "")
    assert terms[:2] == ["قانون", "وصیت"], terms
    # non-identity questions keep their own supplement terms
    terms_z = A._missing_facet_terms(
        "نشانه‌های ظهور چیست؟", ["head_missing"], "")
    assert "قانون" not in terms_z, terms_z
