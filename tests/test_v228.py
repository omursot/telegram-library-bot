"""v228 atomic conditions enumeration, method-unit completion,
prim binding anchor, facet dedupe/lazy-wide/prefilter, search
memo across top_k (logic 296)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A
import app.retrieval as R

NAZR_PIECES = [
    "دو شرط دارد: شرط اول: کامل بودن عقل [۱]؛",
    "پس نذر کودک یا دیوانه صحیح نیست [۱].",
    "شرط دوم: آزاد بودن [۱]؛",
    "پس نذر برده فقط با اجازه مولایش صحیح است و اگر مولایش "
    "به او اجازه نذر را داد و او نیز نذر نمود، حج بر او واجب "
    "است و به‌جا آوردن حج برایش جایز است حتی اگر مولایش او "
    "را نهی کند؛ و حکم زن شوهر‌دار نیز به همین صورت است [۱].",
    "چهارم: اگر فردی نذر کند تنها یک روز معتکف شود، "
    "اعتکافش صحیح نیست [۶].",
]


def test_atomic_enum_merges_complete_list():
    out = A._atomic_enum_pieces(list(NAZR_PIECES))
    assert len(out) == 2, out
    assert out[0].startswith("دو شرط دارد")
    assert "شرط دوم" in out[0] and "پس نذر کودک" in out[0]
    assert out[1].startswith("چهارم")
    assert A._is_enum_unit(out[0])


def test_atomic_enum_splits_glued_neighbour():
    glued = ("مسئلۀ سوم: کسی که حجة‌الاسلام بر او واجب شده، "
             "نمی‌تواند به‌جای کس دیگری حج به‌جا آورد و کسی که "
             "به‌واسطۀ نذر حج بر او واجب شده نیز حکمش چنین "
             "است.( (۷۸) ) دو شرط دارد [۱]: شرط اول: کامل "
             "بودن عقل؛")
    out = A._atomic_enum_pieces(
        [glued] + list(NAZR_PIECES[1:]))
    assert out[0].startswith("مسئلۀ سوم"), out
    assert "دو شرط" not in out[0]
    assert out[1].startswith("دو شرط دارد")
    assert "شرط دوم" in out[1]


def test_atomic_enum_scattered_ordinals_stay():
    pieces = ["چهارم: بعد از اینکه هزینه‌ها کسر شود [۱].",
              "هفتم: حلال وقتی با حرام مخلوط شده باشد [۲].",
              "دوم: گنج و استخراج معدن [۳]."]
    assert A._atomic_enum_pieces(pieces) == pieces
    # incomplete opener sequence does not merge
    pieces2 = ["پنج شرط دارد: شرط اول: بلوغ [۱]؛",
               "شرط دوم: عقل [۱]؛",
               "مسئلۀ اول: حکم دیگری است و شرح آن چنین است [۲]."]
    assert A._atomic_enum_pieces(pieces2) == pieces2


def test_atomic_enum_bare_sequence():
    pieces = ["اول: غنایم جنگی است [۱]؛",
              "دوم: گنج است [۱]؛",
              "سوم: معدن است [۱]؛",
              "چهارم: غواصی است [۱].",
              "جمله دیگری درباره خمس و زکات است [۲]."]
    out = A._atomic_enum_pieces(pieces)
    assert len(out) == 2 and A._is_enum_unit(out[0]), out


def test_prune_keeps_list_whole_and_drops_cases():
    ans = ("بر اساس منابع: اگر در هنگام نذر شرط کند که هر "
           "وقت خواست، نذر را بر هم بزند و از نیت خود "
           "برگردد، می‌تواند چنین کند و قضا ندارد [۳]؛ "
           + " ".join(NAZR_PIECES))
    out = A._prune_secondary("شرایط نذر چیست؟", ans)
    assert "دو شرط دارد" in out, out
    assert "شرط اول: کامل بودن عقل" in out
    assert "شرط دوم: آزاد بودن" in out
    # the stipulation case never sits inside the list
    i1 = out.index("شرط اول")
    i2 = out.index("پس نذر کودک")
    assert "شرط کند" not in out[i1:i2], out


def test_head_moves_list_whole():
    ans = ("بر اساس منابع: اگر در هنگام نذر شرط کند که هر "
           "وقت خواست، نذر را بر هم بزند، می‌تواند چنین کند "
           "و قضا ندارد [۳]؛ " + " ".join(NAZR_PIECES[:4]))
    out = A._head_direct_first("شرایط نذر چیست؟", ans)
    body = out.split("بر اساس منابع: ", 1)[-1]
    assert body.startswith("دو شرط دارد"), out
    i1 = out.index("شرط اول")
    i2 = out.index("پس نذر کودک")
    assert "شرط کند" not in out[i1:i2], out


def test_secondary_specific_cases():
    q = "شرایط نذر چیست؟"
    assert A._secondary_sentence(
        q, "مسئلۀ سوم: کسی که حجة‌الاسلام بر او واجب شده، "
           "به‌واسطۀ نذر حج بر او واجب شده نیز حکمش چنین است.")
    assert A._secondary_sentence(
        q, "اگر در هنگام نذر شرط کند که هر وقت خواست، نذر "
           "را بر هم بزند و از نیت خود برگردد، می‌تواند "
           "چنین کند و قضا ندارد.")
    assert A._secondary_sentence(
        q, "مسائل سه‌گانه: اول: اگر بی‌هیچ قید و شرط خاصی "
           "نذر کند که به حج برود و مانعی برایش پیش بیاید آن "
           "حج را تا وقتی مانع برطرف شود به تأخیر می‌اندازد.")
    # the enumeration unit itself is not secondary
    unit = A._atomic_enum_pieces(list(NAZR_PIECES))[0]
    assert not A._secondary_sentence(q, unit)
    # مسئلۀ of the asked chapter stays
    assert not A._secondary_sentence(
        "شرایط حج چیست؟",
        "مسئلۀ سوم: کسی که حجة‌الاسلام بر او واجب شده، "
        "حج بر او واجب است و شرط آن استطاعت است.")


def test_method_unit_completion(monkeypatch):
    items = [
        "پس از دو سجده، تشهد و سلام بگوید. روش دوم: تکبیرهای "
        "هفت‌گانه را بگوید، سپس حمد و یک آیه از یک سوره را "
        "بخواند، سپس تکبیر بگوید و رکوع کند، سپس برخیزد و "
        "به همین ترتیب تا پنج مرتبه ادامه دهد؛",
        "سپس بعد از رکوع پنجم تکبیر بگوید و به سجده برود و "
        "دو سجده به‌جا آورد؛ سپس برای رکعت دوم برخیزد و مثل "
        "رکعت اول انجام دهد و پس از دو سجده، تشهد و سلام "
        "بگوید.",
        "مثالی برای روش دوم: در رکعت اول حمد و سوره توحید را "
        "می‌خواند.",
    ]
    monkeypatch.setattr(
        A, "_merged_sentences",
        lambda ch: {"sentences": items})
    s = ("روش دوم: تکبیرهای هفت‌گانه را بگوید، سپس حمد و یک "
         "آیه از یک سوره را بخواند، سپس تکبیر بگوید و رکوع "
         "کند، سپس برخیزد و به همین ترتیب تا پنج مرتبه "
         "ادامه دهد؛")
    out = A._complete_method_unit(object(), s)
    assert out.endswith("تشهد و سلام بگوید."), out
    assert "مثالی" not in out
    # terminal candidate untouched; non-method untouched
    assert A._complete_method_unit(
        object(), "روش دوم: دو رکعت است و سلام بگوید.") == \
        "روش دوم: دو رکعت است و سلام بگوید."
    assert A._complete_method_unit(
        object(), "نماز عید دو رکعت است؛") == \
        "نماز عید دو رکعت است؛"


def test_search_memo_across_top_k(monkeypatch):
    calls = []

    class C:
        def __init__(self, i):
            self.id = f"c{i}"
            self._sem = 0.0

    def fake_fresh(specs):
        calls.append(list(specs))
        return [[(C(i), 1.0 - i / 100)
                 for i in range(k)] for _q, k in specs]

    monkeypatch.setattr(R, "_search_many_fresh", fake_fresh)
    monkeypatch.setattr(R, "_SEARCH_MEMO", {})
    big = R.search_many([("نماز آیات روش دوم", 24)])
    assert len(big[0]) == 24 and len(calls) == 1
    small = R.search_many([("نماز آیات روش دوم", 12)])
    assert small[0] == big[0][:12]
    assert len(calls) == 1  # sliced, not re-searched
    # larger k than stored re-searches and replaces
    bigger = R.search_many([("نماز آیات روش دوم", 36)])
    assert len(bigger[0]) == 36 and len(calls) == 2
    again = R.search_many([("نماز آیات روش دوم", 14)])
    assert again[0] == bigger[0][:14] and len(calls) == 2


def test_facet_lazy_wide_and_prefilter(monkeypatch):
    # a strong hits candidate means the wide search never runs
    searched = []

    def fake_search_many(specs):
        searched.append(specs)
        return [[] for _ in specs]

    monkeypatch.setattr(A, "search_many", fake_search_many)

    class Ch:
        def __init__(self, cid, text, title="", section=""):
            self.id = cid
            self.chunk_id = cid
            self.text = text
            self.title = title
            self.section = section

    strong = Ch(
        "s1",
        "غیبت حرام است و منظور از غیبت یاد کردن عیب پنهان "
        "مؤمن در غیابش می‌باشد و این گناه بزرگی است.")
    monkeypatch.setattr(
        A, "_merged_sentences",
        lambda ch: {"sentences": [strong.text]})
    monkeypatch.setattr(
        A, "merged_passage",
        lambda ch, q: {"text": strong.text})
    monkeypatch.setattr(
        A, "_evidence_quote", lambda q, ch: strong.text)
    monkeypatch.setattr(
        A, "_ground_citations", lambda q, cand: cand)
    result = {"answer": "بر اساس منابع: غیبت گناه است [۱].",
              "hits": [(strong, 1.0)], "related": [],
              "found": True}
    out = A._facet_supplement(
        "حکم غیبت چیست؟", result, ["حرام"])
    assert out is not None
    assert searched == [], searched  # wide never searched


def test_logic_version():
    assert A._ANSWER_LOGIC_VERSION == 296
