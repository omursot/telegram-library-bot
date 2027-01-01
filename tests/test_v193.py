"""v193: binding anchors — head/body/evidence must bind the
question's specific noun anchor(s), not only its common or
act words (طلا/ارث دختر/تقیه/اخلاص/فلق fresh set v153)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A


def test_binding_anchors_specific_nouns():
    bind = dict(A._binding_anchors("حکم پوشیدن طلا برای مرد چیست؟"))
    assert bind.get("طلا") == 1.0
    assert bind.get("پوشیدن", 0) < 1.0  # act facet, weak
    assert "مرد" not in bind and "حکم" not in bind
    bind2 = dict(A._binding_anchors("حکم ارث دختر چیست؟"))
    assert bind2.get("ارث") == 1.0 and bind2.get("دختر") == 1.0
    assert dict(A._binding_anchors(
        "تفسیر سوره فلق چیست؟")).get("فلق") == 1.0


def test_generic_ruling_does_not_qualify_or_head():
    q = "حکم پوشیدن طلا برای مرد چیست؟"
    generic = "پوشیدن گردن بند برای مردان جایز است."
    direct = "پوشیدن طلا برای مردان حرام است."
    assert not A._sentence_qualifies(q, generic)
    assert A._sentence_qualifies(q, direct)
    assert A._direct_head_score(q, direct) > \
        A._direct_head_score(q, generic) + 5
    out = A._head_direct_first(
        q, "بر اساس منابع: " + generic + " [۱]. " + direct + " [۲].")
    assert out.index("طلا") < out.index("گردن")


def test_partial_coverage_demoted():
    q = "حکم ارث دختر چیست؟"
    partial = "وصیت بر اموال واجب نیست و آیه‌های ارث آن را نسخ نکرده است [۱]."
    full = "سهم دختر از ارث اگر تنها باشد نصف ترکه است [۱]."
    assert A._direct_head_score(q, full) > \
        A._direct_head_score(q, partial) + 5


def test_incidental_concessive_mention_not_head():
    q = "حکم تقیه چیست؟"
    incidental = ("با تیغ جایز نیست حتی اگر از روی تقیه باشد "
                  "ولی اگر منظور شما ماشین باشد جایز است [۱].")
    direct = ("تقیه به معنی انجام کار با احتیاط می‌باشد و "
              "در اسلام از مهم‌ترین عبادت‌ها محسوب می‌شود [۲].")
    assert A._incidental_only(q, incidental, ["تقیه"])
    assert not A._incidental_only(q, direct, ["تقیه"])
    assert A._direct_head_score(q, direct) > \
        A._direct_head_score(q, incidental) + 5
    # conditional subject is not incidental
    assert not A._incidental_only(
        "شرایط نذر چیست؟",
        "اگر نذر کند به حج برود نذر او منعقد می‌شود [۱].",
        ["نذر"])


def test_surah_concept_and_recitation_not_head():
    q = "تفسیر سوره اخلاص چیست؟"
    concept = "مراد از این کلمات اخلاص در عبادت خداوند سبحان می‌باشد [۱]."
    recite = "پس سوره اخلاص را 3 مرتبه بخوان و صلوات بفرست [۳]."
    verse = "سوره اخلاص یعنی خداوند یکتا و صمد است [۱]."
    assert A._direct_head_score(q, verse) > \
        A._direct_head_score(q, concept) + 5
    assert A._direct_head_score(q, verse) > \
        A._direct_head_score(q, recite) + 5


def test_muawwidhatayn_material_not_refused():
    q = "تفسیر سوره فلق چیست؟"
    body = ("بر اساس منابع: هر شب با معوذتین (سورۀ ناس و فلق) "
            "او را محافظت کن [۲].")
    assert A._final_topic_guard(q, body, body) == body
    write_it = "در کاغذی سفید معوذتین (سوره‌های فلق و انس) را بنویس [۲]."
    assert A._direct_head_score(q, body) > \
        A._direct_head_score(q, write_it) + 5


def test_other_chapter_ruling_demoted():
    q = "حکم خوابیدن بعد از نماز صبح چیست؟"
    other = ("اگر بعد از خوابیدن بیدار شد و بعد از اذان صبح "
             "بیدار شد، روزه‌اش باطل است [۱].")
    direct = "خوابیدن بعد از نماز صبح مکروه است [۱]."
    assert A._direct_head_score(q, direct) > \
        A._direct_head_score(q, other) + 5


def test_conditions_shape_must_bind_topic():
    q = "شرایط قضاوت چیست؟"
    narrative = ("عیسی حکومت نکرد و بین مردم قضاوت ننمود و "
                 "برای ایشان شرایط اقامه عدل فراهم نشد [۱].")
    direct = "شرایط قضاوت عدالت و اجتهاد و علم قاضی است [۱]."
    assert A._direct_head_score(q, direct) > \
        A._direct_head_score(q, narrative) + 5


def test_body_prune_drops_generic_only():
    q = "شرایط نذر چیست؟"
    ans = ("بر اساس منابع: اگر در هنگام نذر شرط کند که نذر را "
           "بر هم بزند می‌تواند چنین کند [۱]. نذر با قصد قربت "
           "منعقد می‌شود و صیغه آن شرط است [۲]. دوم: "
           "نهی‌از‌منکر تأثیری داشته باشد [۳].")
    out = A._prune_secondary(q, ans)
    assert "نهی" not in out and "نذر" in out


def test_principle_and_frequent_anchor_answers_stand():
    # facet principle binds no literal topic, still heads
    # over a generic اجاره ruling (binding gate exempts it)
    q = "حکم اجاره خانه برای کار حرام چیست؟"
    assert A._direct_head_score(
        q, "یاری ظالم و معاونت بر گناه جایز نیست [۱].") > \
        A._direct_head_score(
            q, "رضاع شیر دادن است و او می‌تواند اجاره کند "
               "و اجرت بگیرد و جایز است [۱].")
    # بادمجان short honest material still qualifies
    assert A._sentence_qualifies(
        "حکم خوردن بادمجان چیست؟",
        "خوردن بادمجان در روایات ستوده شده و مکروه نیست.")


def test_logic_version_bumped():
    assert A._ANSWER_LOGIC_VERSION == 250
