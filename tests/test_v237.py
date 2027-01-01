"""v237: facet-definition head over parent enumeration (logic 309)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

Q = "شرایط استطاعت حج چیست؟"
LIST = (
    "بر اساس منابع: حجة الاسلام با وجود پنج شرط واجب می‌شود: "
    "اول: بلوغ و کامل شدن عقل بر کودک و دیوانه واجب نیست [۱]. "
    "دوم: آزاد بودن (برده نبودن) بر برده واجب نیست [۱]. "
    "سوم: زاد و راحله اسباب سفر برای کسی شرط است که باید مسافرت کند [۲]. "
    "چهارم: مخارج خانواده تا زمان بازگشتن از حج را داشته باشد [۲]. "
    "پنجم: پیمودن راه امکان‌پذیر باشد؛ سالم‌بودن و خالی‌بودن مسیر از مانع [۲]."
)
DEF = "فرمود: هر کس توشه و مرکب دارد مستطیع حج است [۳]."


def test_facet_definition_sentence():
    assert A._facet_definition_sentence(Q, DEF)
    assert A._facet_definition_sentence(
        Q, "استطاعت حج یعنی توانایی انجام حج و داشتن زاد و راحله است.")
    # generic توانایی alone binds nothing
    assert not A._facet_definition_sentence(
        Q, "توانایی تشخیص حق از باطل برای مؤمن لازم است.")
    # specific conditional case is body, not definition head
    assert not A._facet_definition_sentence(
        Q, "اگر استطاعت ندارد و خود را به سختی بیندازد و به حج برود، "
           "این حج به عنوان حج واجبش حساب می‌شود.")
    # ordinal item never heads as definition
    assert not A._facet_definition_sentence(
        Q, "سوم: زاد و راحله اسباب سفر است و مستطیع حج باید آن را داشته باشد.")
    # neighbour act never widens
    assert not A._facet_definition_sentence(
        "شرایط نیابت حج چیست؟", DEF)


def test_facet_head_missing():
    assert A._facet_head_missing(Q, LIST)
    assert not A._facet_head_missing(Q, LIST.replace(
        "بر اساس منابع: ", "بر اساس منابع: " + DEF + " "))
    # parent question itself: opener is the asked head
    assert not A._facet_head_missing("شرایط وجوب حج چیست؟", LIST)
    assert not A._facet_head_missing("شرایط نیابت حج چیست؟", LIST)


def test_article_framing_meta_dropped():
    out = A._drop_author_meta_sentences(
        "بر اساس منابع: هدف پرداختن به آیۀ آخر سورۀ تکاثر است "
        "و نعمت عظیمی که درباره‌اش بازخواست می‌شویم [۱]. "
        "منظور از این آیه فقط حسین بن علی است [۲].")
    assert out.startswith("بر اساس منابع: منظور از این آیه")
    out2 = A._drop_author_meta_sentences(
        "بر اساس منابع: گفتیم چگونگی آن را در سؤالات بعدی "
        "خواهیم خواند [۱]. سجده سهو پس از سلام نماز است [۲].")
    assert out2.startswith("بر اساس منابع: سجده سهو")


def test_manzur_clause_stands_without_surah_name():
    q = "تفسیر سوره تکاثر چیست؟"
    final = "بر اساس منابع: منظور از این آیه فقط حسین بن علی ع است [۲]؛"
    pre = ("بر اساس منابع: هدف پرداختن به آیۀ آخر سورۀ تکاثر "
           "است [۱]. " + final.split(": ", 1)[1])
    assert A._final_topic_guard(q, pre, final) == final
    assert A._drop_author_meta_sentences(pre) == final


def test_example_parenthesis_and_prevention_ruling_not_head():
    q = "حکم خوردن گوشت خوک چیست؟"
    ans = (
        "بر اساس منابع: اگر متعلق به اهل ذمه باشد (مثل آشکارا "
        "گناه نکردن ـ‌همانند خوردن خوک و نوشیدن شراب) تعرض به "
        "آن‌ها جایز نیست و به کار بردن آن به‌عنوان مسجد جایز "
        "است [۱]. خوردن هرگونه خوردنی که در آن فرآورده‌ای از "
        "خوک وجود داشته باشد جایز نیست [۲]. بر مرد واجب است "
        "که او را از خوردن شراب و گوشت خوک منع کند [۳].")
    out = A._head_direct_first(q, ans)
    assert out.startswith(
        "بر اساس منابع: خوردن هرگونه خوردنی")


def test_head_direct_first_promotes_definition():
    out = A._head_direct_first(Q, LIST + " " + DEF)
    assert out.startswith("بر اساس منابع: " + DEF)
    # complete parent list preserved after the definition
    for item in ("اول:", "دوم:", "سوم:", "چهارم:", "پنجم:"):
        assert item in out
    # definition already first: untouched, list not promoted back
    headed = LIST.replace(
        "بر اساس منابع: ", "بر اساس منابع: " + DEF + " ")
    assert A._head_direct_first(Q, headed) == headed
    # uncited definition never promoted to head; supplement
    # must fetch the cited copy instead
    uncited = DEF.replace(" [۳]", "")
    assert A._facet_head_missing(Q, LIST + " " + uncited)
    assert not A._head_direct_first(
        Q, LIST + " " + uncited).startswith(
            "بر اساس منابع: فرمود")
    # parent question keeps opener head even with definition in body
    out2 = A._head_direct_first(
        "شرایط وجوب حج چیست؟", LIST + " " + DEF)
    assert "پنج شرط واجب می‌شود" in out2.split("[۱]")[0]
