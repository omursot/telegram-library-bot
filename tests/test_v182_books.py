"""v182: books-before-articles in evidence/sentence selection
and Persian-first related topics.

Watchdog 2027-01-01 «نشانه‌های شناخت یمانی…» cited 7/8 articles
with the one book near the end, and its 4th related topic was
raw Arabic of unclear relevance. Owner priority (Persian first,
books before articles, Ahmed Al-Hassan/Ansar books first) must
weigh selection itself, not only final display order — without
ever dropping the only answering article or fabricating."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A
from app.store import Chunk

_FA = ("یمانی موعود نشانه‌هایی دارد که در کتاب‌ها آمده است و "
       "پژوهشگران چگونگی شناخت او را گام‌به‌گام بررسی کرده‌اند.")
_AR = ("إنّ اليمانيّ الموعود له علامات كثيرة مذكورة في الكتب "
       "ويعرف بها المؤمنون الذين ينتظرون ظهوره في آخر الزمان.")


def _ch(cid, book=False, author="", text=_FA, title=None):
    return Chunk(chunk_id=cid, source_id="src-" + cid,
                 title=title or ("کتاب " + cid), author=author,
                 source_type="pdf" if book else "url",
                 uri="" if book else "https://example.org/" + cid,
                 page=3 if book else None, section="",
                 chunk_index=0, text=text)


def test_priority_bonus_orders_books_before_articles():
    ahmed = _ch("b1", book=True, author="سید احمد الحسن")
    ansar = _ch("b2", book=True, author="نویسنده انصار")
    article = _ch("a1")
    ar_book = _ch("b3", book=True, text=_AR)
    ar_article = _ch("a2", text=_AR)
    assert A._priority_bonus(ahmed) > A._priority_bonus(ansar)
    assert A._priority_bonus(ansar) > A._priority_bonus(article)
    assert A._priority_bonus(article) > A._priority_bonus(ar_article)
    assert A._priority_bonus(ar_book) > A._priority_bonus(ar_article)
    # a book beats an article across languages too (the cited
    # set must not stay article-dominated when a book answers)
    assert A._priority_bonus(ar_book) > A._priority_bonus(article)


def test_select_judged_caps_articles_when_books_qualify():
    # watchdog shape: a wall of score-3 articles, qualifying
    # books at score 2 — books survive, articles capped, the
    # highest-ranked articles keep their slots
    pool = [(_ch(f"a{i}"), 0.9 - i * 0.01) for i in range(7)]
    pool += [(_ch("b1", book=True, author="سید احمد الحسن"), 0.5),
             (_ch("b2", book=True), 0.4)]
    scores = {i: 3 for i in range(7)}
    scores[7] = scores[8] = 2
    kept = A._select_judged(pool, scores, {"یمانی"}, limit=10)
    ids = [c.id for c, _ in kept]
    assert "b1" in ids and "b2" in ids, ids
    articles = [i for i in ids if i.startswith("a")]
    assert len(articles) == 3, ids          # max(2, 10//3)
    assert articles == ["a0", "a1", "a2"], ids


def test_select_judged_one_book_still_caps_but_keeps_articles():
    pool = [(_ch(f"a{i}"), 0.9) for i in range(7)]
    pool.append((_ch("b1", book=True), 0.5))
    scores = {i: 3 for i in range(7)}
    scores[7] = 2
    kept = A._select_judged(pool, scores, {"یمانی"}, limit=10)
    ids = [c.id for c, _ in kept]
    assert "b1" in ids, ids
    assert len([i for i in ids if i.startswith("a")]) == 5, ids


def test_select_judged_never_drops_only_answering_articles():
    # no qualifying book: no cap at all
    pool = [(_ch(f"a{i}"), 0.9) for i in range(7)]
    pool.append((_ch("b1", book=True), 0.5))   # book only mentions
    scores = {i: 3 for i in range(7)}
    scores[7] = 1
    kept = A._select_judged(pool, scores, {"یمانی"}, limit=10)
    assert [c.id for c, _ in kept] == [f"a{i}" for i in range(7)]


def test_select_judged_priority_breaks_score_ties():
    pool = [(_ch("a1"), 0.9),
            (_ch("b1", book=True, author="سید احمد الحسن"), 0.8),
            (_ch("b2", book=True), 0.7)]
    kept = A._select_judged(pool, {0: 2, 1: 2, 2: 2},
                            {"یمانی"}, limit=10)
    assert [c.id for c, _ in kept] == ["b1", "b2", "a1"]


def test_article_sentence_cap_only_when_book_evidence_qualifies():
    hits = [(_ch("a1"), 0.9), (_ch("b1", book=True), 0.5)]
    # picked tuples: (sentence, hit_index, score, overlap, sim)
    strong_book = [("جمله مقاله", 0, 3.0, 3, 0.8),
                   ("جمله کتاب یک", 1, 2.0, 2, 0.5),
                   ("جمله کتاب دو", 1, 2.0, 1, 0.6)]
    assert A._article_sentence_cap(strong_book, hits, 11) == 3
    assert A._article_sentence_cap(strong_book, hits, 5) == 2
    # weak book sentences do not qualify: articles uncapped
    weak_book = [("جمله مقاله", 0, 3.0, 3, 0.8),
                 ("اشاره کتاب", 1, 0.5, 1, 0.2),
                 ("اشاره دیگر", 1, 0.4, 0, 0.3)]
    assert A._article_sentence_cap(weak_book, hits, 11) is None
    # no book at all: the only answering article is never capped
    assert A._article_sentence_cap(strong_book[:1], hits, 11) is None


def test_related_persian_first_arabic_only_when_insufficient():
    fa = [(_ch(f"f{i}"), 0.9) for i in range(3)]
    ar = [(_ch(f"r{i}", text=_AR), 0.95) for i in range(2)]
    out = A._related_language_order(ar + fa)
    assert [c.id for c, _ in out] == ["f0", "f1", "f2"], out
    # v183: two Persian topics already drop raw Arabic;
    # one Persian only: Arabic fills, after the Persian item
    out = A._related_language_order(ar + fa[:2])
    assert [c.id for c, _ in out] == ["f0", "f1"], out
    out = A._related_language_order(ar + fa[:1])
    assert [c.id for c, _ in out] == ["f0", "r0", "r1"], out
    # no Persian at all: Arabic related survives
    out = A._related_language_order(ar)
    assert [c.id for c, _ in out] == ["r0", "r1"], out


def test_related_books_before_articles_within_persian():
    rel = [(_ch("a1"), 0.99),
           (_ch("b1", book=True, author="سید احمد الحسن"), 0.5),
           (_ch("b2", book=True), 0.6)]
    out = A._related_language_order(rel)
    assert [c.id for c, _ in out] == ["b1", "b2", "a1"], out


def test_ensure_related_drops_raw_arabic_beside_persian():
    fa_texts = [
        "یمانی موعود پرچمی دارد و نشانه‌های او در پژوهش‌های گوناگون بررسی شده است و پیروانش او را می‌شناسند.",
        "شناخت یمانی از راه وصیت پیامبر و پرچم او ممکن است و کتاب‌های بسیاری چگونگی آن را شرح داده‌اند.",
        "در روایت‌ها آمده است که یمانی مردم را به حق دعوت می‌کند و گمراهی در پیروی از او نیست و هدایت با اوست.",
    ]
    related = [(_ch(f"f{i}", text=t, title=f"موضوع فارسی {i}"), 0.9)
               for i, t in enumerate(fa_texts)]
    related.append((_ch("r0", text=_AR, title="موضوع عربي"), 0.95))
    result = {"found": True,
              "hits": [(_ch("h1", book=True), 1.0)],
              "related": related}
    out = A._ensure_related("نشانه‌های شناخت یمانی موعود چیست؟", result)
    ids = [c.id for c, _ in out["related"]]
    assert "r0" not in ids, ids
    assert len(ids) == 3, ids


if __name__ == "__main__":
    for _n, _f in sorted(list(globals().items())):
        if _n.startswith("test_"):
            _f(); print(_n, "ok")
    print("test_v182_books ok")
