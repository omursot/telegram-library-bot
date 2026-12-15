import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["LIBRARY_DB"] = os.path.join(os.path.dirname(__file__), "test_library.db")

from app.answer import answer_question, compose_answer_text
from app.ingest import ingest_file

def main():
    if os.path.exists(os.environ["LIBRARY_DB"]):
        os.remove(os.environ["LIBRARY_DB"])
    sample = os.path.join(os.path.dirname(__file__), "..", "data", "sources", "sample-fa.md")
    sid, n = ingest_file(sample, title="نمونه منبع تست", author="تست")
    assert n >= 2, n
    r = answer_question("بدن انسان چند درصد آب دارد؟")
    text, hits = r["answer"], r["hits"]
    full = compose_answer_text("بدن انسان چند درصد آب دارد؟", r)
    print(full)
    assert hits, "no hits"
    assert "[۱]" in text and "فصل اول" in full and "📚 منابع" in full and "متن کامل منبع" in full, "citation/section missing"
    assert "شصت درصد" in text, "expected fact missing"
    r2 = answer_question("قیمت بیت‌کوین امروز چقدر است؟")
    text2 = r2["answer"]
    print("\n--- unrelated ---\n", text2)
    assert "پیدا نشد" in text2, "should refuse unrelated question"
    print("\nALL TESTS PASSED")

if __name__ == "__main__":
    main()
