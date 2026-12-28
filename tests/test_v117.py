import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import answer as A
from app.normalize import topical_tokens


def main():
    # «نحوه» is a question word, not a topic anchor: it used to
    # pull «نحوه شهادت امام رضا» to وصیت chunks («نحوه قتل…»)
    assert "نحوه" not in topical_tokens("نحوه شهادت امام رضا چگونه بود؟")
    exps = A._synonym_expansions("نحوه شهادت امام رضا چگونه بود؟")
    assert "شهادت امام رضا" in exps, exps
    assert "امام رضا مسموم" in exps, exps
    assert not any("نحوه" in e for e in exps), exps
    exps2 = A._synonym_expansions("امام کاظم چگونه به شهادت رسید؟")
    assert "امام کاظم مسموم" in exps2, exps2
    assert not any("رسید" in e for e in exps2), exps2
    exps3 = A._synonym_expansions(
        "شرایط صحت وضو چیست و چه چیزهایی وضو را باطل می‌کند؟")
    assert "مبطلات وضو" in exps3, exps3
    exps4 = A._synonym_expansions("تفسیر سوره کوثر چیست؟")
    assert any("الکوثر" in e for e in exps4), exps4
    # volume-only part rejoins the book name
    label, _part = A._book_display("روز حسین(ع)، جلد پنجم")
    assert label.startswith("روز حسین") and "جلد پنجم" in label, label
    print("V117 TESTS PASSED")


if __name__ == "__main__":
    main()
