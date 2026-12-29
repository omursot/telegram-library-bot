import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import answer as A


def main():
    # conditions expansions are topic-bound, never generic alone
    exps = A._synonym_expansions("شرایط صحت روزه چیست؟")
    assert "شرایط روزه" in exps, exps
    assert "ارکان روزه" in exps, exps
    assert "شرط" not in exps and "شروط" not in exps, exps
    exps = A._synonym_expansions("شرایط طلاق چیست؟")
    assert "شرایط طلاق" in exps, exps
    assert "شرط" not in exps, exps
    exps = A._synonym_expansions("نماز شب چگونه است؟")
    assert any("شفع" in e and "وتر" in e for e in exps), exps
    # supplement terms for conditions/method failures
    terms = A._missing_facet_terms(
        "شرایط صحت روزه چیست؟", ["conditions_missing"],
        "هنگام نیت باید شرایط برقرار باشد")
    assert "مبطلات" in terms or "امساک" in terms, terms
    terms = A._missing_facet_terms(
        "نماز شب چگونه است؟", ["method_missing"],
        "یازده رکعت نماز شب")
    assert terms == ["شفع", "وتر"], terms
    # Q&A section detection
    assert A._QA_SECTION_RE.search("پرسش/ 405: تفسیر این آیات چیست؟")
    assert A._QA_SECTION_RE.search("پرسش 258: سوال در مورد وضو")
    assert not A._QA_SECTION_RE.search("فصل اول: ارکان روزه")
    print("V118 TESTS PASSED")


if __name__ == "__main__":
    main()
