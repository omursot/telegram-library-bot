import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["LIBRARY_DB"] = os.path.join(os.path.dirname(__file__), "test_modes.db")
os.environ.pop("LLM_API_KEY", None)
os.environ.pop("OPENAI_API_KEY", None)

from app.answer import answer_question
from app.ingest import ingest_file
from app.store import get_mode, set_mode

def main():
    if os.path.exists(os.environ["LIBRARY_DB"]):
        os.remove(os.environ["LIBRARY_DB"])
    sample = os.path.join(os.path.dirname(__file__), "..", "data", "sources", "sample-fa.md")
    ingest_file(sample, title="نمونه منبع تست", author="تست")

    # mode persistence
    assert get_mode(42) == "fast"
    set_mode(42, "deep")
    assert get_mode(42) == "deep"
    set_mode(42, "fast")
    assert get_mode(42) == "fast"

    # fast mode (extractive fallback without an LLM key)
    r = answer_question("بدن انسان چند درصد آب دارد؟", mode="fast")
    text, hits = r["answer"], r["hits"]
    assert hits and "[1]" in text and "شصت درصد" in text, text

    # deep mode (wider retrieval; extractive fallback keeps citations)
    r_d = answer_question("بدن انسان چند درصد آب دارد؟", mode="deep")
    text_d, hits_d = r_d["answer"], r_d["hits"]
    assert hits_d and "[1]" in text_d and "شصت درصد" in text_d, text_d

    # refusal holds in both modes
    for m in ("fast", "deep"):
        r = answer_question("قیمت بیت‌کوین امروز چقدر است؟", mode=m)
        assert "پیدا نشد" in r["answer"], (m, r["answer"])

    print("MODE TESTS PASSED")

if __name__ == "__main__":
    main()
