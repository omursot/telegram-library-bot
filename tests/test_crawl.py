import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.crawl import wanted, norm_url, detect_lang, title_key
from app.ingest import extract_html_sections

BOOK_HTML = """
<html><head><title>متن کتاب</title></head><body>
<p>نام کتاب: سرگردانی یا مسیر به‌سوی خدا</p>
<p>نویسنده: سید احمدالحسن</p>
<p>کد کتاب: 2/116</p>
<p>فهرست, تقدیم 7, پیشگفتار 13, سرگردانی بنی‌اسرائیل 17, سرگردانی در امت اسلام 29</p>
<h3>-تقدیم</h3><p>متن تقدیم کتاب که به اندازه کافی طولانی است تا یک بخش واقعی شمرده شود و در کتابخانه بیاید.</p>
<h3>-پیشگفتار</h3><p>متن پیشگفتار کتاب که آن هم به اندازه کافی طولانی است تا یک بخش واقعی شمرده شود و بیاید.</p>
<h3>-سرگردانی بنی‌اسرائیل</h3><p>بنی‌اسرائیل چهل سال در صحرای سینا سرگردان شدند و این متن برای تست بخش‌بندی فصل‌ها نوشته شده است.</p>
<a href="https://almahdyoon.co/wp-content/uploads/2022/08/book.pdf">دانلود</a>
</body></html>
"""

def main():
    assert wanted("https://almahdyoon.co/books/some-book")
    assert wanted("https://www.varesin.org/article/1")
    assert wanted("https://ahmedalhasan.com/files/book.pdf")
    assert not wanted("https://example.com/books")
    assert not wanted("https://almahdyoon.co/img/cover.jpg")
    assert not wanted("https://varesin.org/login")
    assert not wanted("https://almahdyoon.co/ir/index.php?threads/1")  # forum excluded
    assert norm_url("https://almahdyoon.co/books/") == "https://almahdyoon.co/books"
    assert detect_lang("این یک متن فارسی است که گچ پژ دارد و برای تست نوشته شده است") == "fa"
    assert detect_lang("هذا نص عربي للاختبار فقط بدون حروف فارسية خاصة هنا") == "ar"
    assert detect_lang("This is an English test sentence for language detection only") == "en"
    assert detect_lang("anything", "https://almahdyoon.co/fa/books") == "fa"
    assert detect_lang("", "", "متشابهات جلد سوم دوزبانه عربی‌فارسی") == "ar-fa"
    # same book, different sites/prefixes -> same dedupe key
    assert title_key("کتاب «سرگردانی یا راه به سوی خدا»", "fa") == title_key("سرگردانی یا راه به سوی خدا", "fa")
    assert title_key("سرگردانی", "fa") != title_key("سرگردانی", "ar")
    # heading sections + TOC printed pages + metadata
    title, sections, links, meta = extract_html_sections(BOOK_HTML)
    assert title == "سرگردانی یا مسیر به‌سوی خدا", title
    assert meta.get("author") == "سید احمدالحسن", meta
    assert meta.get("code") == "2/116", meta
    by_head = {s[1]: s for s in sections}
    assert by_head["تقدیم"][0] == 7, sections
    assert by_head["پیشگفتار"][0] == 13, sections
    assert by_head["سرگردانی بنی‌اسرائیل"][0] == 17, sections
    assert any(l.endswith("book.pdf") for l in links)
    print("CRAWL TESTS PASSED")

if __name__ == "__main__":
    main()
