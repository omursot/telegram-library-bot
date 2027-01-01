"""v181: transient-DF robustness — when DF lookup is
unavailable (FTS not ready / DB locked under concurrent
load) _token_df returns a neutral huge value; prim-bound
gates (final topic guard, kafara body binding, thin
supplement, definition rescue) must not silently disable
themselves, and verdicts computed under transient DF must
not be memoized. Reproduces the 2027-01-01 unit log
(25/34 under concurrent probes; healthy DF was 34/34)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _neutral_df(A):
    orig = A._token_df
    def neutral(t):
        A._df_transient_trip()
        return 10 ** 9
    A._token_df = neutral
    A._QUALIFIES_CACHE.clear()
    A._DIRECT_CACHE.clear()
    A._RAREST_CACHE.clear()
    return orig


def test_prim_and_guard_under_transient_df():
    import app.answer as A
    orig = _neutral_df(A)
    try:
        assert A._primary_topic_anchor(
            "حکم وقف چیست و شرایط صحت وقف چه چیزهایی است؟") == "وقف"
        q = "حکم وقف چیست و شرایط صحت وقف چه چیزهایی است؟"
        body = ("بر اساس منابع: علت ازدواج موقت در اسلام و "
                "شرایط عمل به آن به سادگی پیش نمی‌آید [۲].")
        assert A._final_topic_guard(q, body, body) == A.NOT_FOUND
        # definition rescue keeps its topic anchor
        assert A._sentence_qualifies_raw(
            "معنای امانت در آیه «إنا عرضنا الأمانة» چیست؟",
            "امانت، امامت و ولایت ولیّ خدا است.")
        # facet-principle sentence still qualifies
        assert A._sentence_qualifies(
            "حکم استفاده از عطر و ادکلن دارای الکل چیست؟",
            "پاک است مگر اینکه الکل استفاده شده در آن از نوع "
            "الکلی باشد که اهل گناه برای مست کردن استفاده می‌کنند.")
        # transient verdicts are not memoized
        assert not A._QUALIFIES_CACHE
        assert not A._RAREST_CACHE
    finally:
        A._token_df = orig


def test_kafara_binding_and_thin_under_transient_df():
    import app.answer as A
    orig = _neutral_df(A)
    try:
        q = "حکم غیبت چیست و کفاره آن چیست؟"
        ans = ("بر اساس منابع: یعنی موضوع غیبت عبارت است از "
               "اینکه برادرت را با چیزی ذکر کنی که کراهت داشته "
               "باشد [۵]. خوردن روغن‌هایی که خوشبو نیست جایز "
               "است اما روغن‌مالی با آن‌ها جایز نیست [۲]. "
               "قیمت گذاری و نیز ساقط کردن آن بر عهده امام است "
               "[۳]. غیبت حرام است و کفاره آن استغفار و حلالیت "
               "طلبیدن است [۶].")
        out = A._prune_secondary(q, ans)
        assert "روغن" not in out and "قیمت" not in out, out
        assert "استغفار" in out, out

        class _Ch:
            def __init__(self, cid, text):
                self.id = cid
                self.chunk_id = cid
                self.text = text
                self.title = "کتاب"
        good = _Ch("g1", "شرایط توبه پشیمانی از گناه و عزم بر "
                         "ترک آن و بازگشت به سوی خداوند متعال است.")
        junk = _Ch("j1", "شرایط صحت نماز طهارت و قبله و ستر "
                         "عورت و وقت نماز است.")
        orig_search = A.search_many
        A.search_many = lambda specs: [[(good, 1.0), (junk, 0.9)]]
        try:
            out = A._thin_supplement(
                "توبه چگونه است و شرایط آن چیست؟",
                {"hits": [], "related": []},
                "بر اساس منابع: همچنین آیه روشن می کند که ایمان "
                "و توبۀ آنها با شرایط پذیرش تحقق می یابد [۲].")
        finally:
            A.search_many = orig_search
        assert out is not None
        assert "پشیمانی از گناه" in out[0], out[0]
        assert "قبله" not in out[0], out[0]
    finally:
        A._token_df = orig
