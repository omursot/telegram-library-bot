"""v211: منظور tafsir sentence, bibliographic/citation heads,
conditions enumeration ordinal, definition praise head."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_manzur_tafsir_not_secondary():
    q = "تفسیر سوره عصر"
    s = "اما در این عالم، منظور از انسان، جنس انسان می‌باشد"
    assert not A._secondary_sentence(q, s)

def test_arabic_book_title_not_head():
    q = "تفسیر سوره عصر"
    title = ("التفسیر والمفسرون (بحث تفصيلي عن نشأة التفسیر "
             "وتطوره، وألوانه ومذاهبه، من عصر النبي")
    direct = "اما در این عالم، منظور از انسان، جنس انسان می‌باشد"
    assert A._direct_head_score(q, direct) > \
        A._direct_head_score(q, title)

def test_citation_opening_not_head():
    q = "شرایط امام جمعه چیست؟"
    cite = ("(وسائل‌الشیعه: ج۷، ص۳۰۱ –ابواب نماز جمعه و آداب "
            "آن، باب اول) جمعه فریضۀ واجب است")
    enum = ("پنجم: شروط امام‌جمعه: ۱- کامل بودن عقل ۲- ایمان "
            "۳- عدالت ۴- ولادت پاک ۵- مرد باشد")
    assert A._direct_head_score(q, enum) > \
        A._direct_head_score(q, cite)

def test_definition_praise_not_head():
    q = "معنای تواضع چیست؟"
    praise = ("احمدالحسن در درون خودش متواضع است و این تواضع "
              "در اعمالش نمایان است، معذرت می‌خواهم")
    gloss = "در زمین فروتنی و تواضع پیشه کنید تا در آسمان بلندی یابید"
    assert A._direct_head_score(q, gloss) > \
        A._direct_head_score(q, praise)
