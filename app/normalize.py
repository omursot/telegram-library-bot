import re
import unicodedata
from functools import lru_cache

# Persian / Arabic normalization so search works across ي/ی, ك/ک, diacritics, etc.
_MAP = {
    "ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه", "ؤ": "و", "إ": "ا", "أ": "ا",
    "ٱ": "ا", "ۀ": "ه", "‌": " ", "\u200c": " ", "\u200d": " ",
    "ﷲ": "الله",
}
_DIACRITICS = re.compile(r"[\u064B-\u0652\u0670\u0640]")
# one translate pass instead of 13 replace passes, precompiled
# regexes instead of re-module cache lookups (604k calls per 3
# heavy questions, profile 2027-01-01); no _MAP value is itself
# a _MAP key, so the single pass equals the sequential replaces
_TRANS = {ord(k): v for k, v in _MAP.items()}
_NON_WORD = re.compile(r"[^\w\s\u0600-\u06FF]", flags=re.UNICODE)
_WS = re.compile(r"\s+")

def normalize(text: str) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text).translate(_TRANS)
    text = _DIACRITICS.sub("", text)
    text = text.lower()
    text = _NON_WORD.sub(" ", text)
    text = _WS.sub(" ", text).strip()
    return text

_EDGE_PUNCT = "؟?،؛.:«»()[]{}\"'«»…ـ"

@lru_cache(maxsize=8192)
def _tokenize_cached(text: str) -> tuple:
    out = []
    for t in normalize(text).split():
        t = t.strip(_EDGE_PUNCT)
        if len(t) > 1:
            out.append(t)
    return tuple(out)

def tokenize(text: str) -> list[str]:
    # sentence tokenization repeats across extract/ground/prune
    # stages of one question (speed, 2026-12-31)
    if len(text or "") > 4000:
        return list(_tokenize_cached.__wrapped__(text))
    return list(_tokenize_cached(text or ""))

# Very small stopword list (fa/ar/en) - keep meaning words for BM25
STOP = set("""و در به از که این آن را با برای است می شود شده بود خواهد کرد کند کنند
the a an and or of to in is are was were be been for on with as by at from""".split())

def content_tokens(text: str) -> list[str]:
    return [t for t in tokenize(text) if t not in STOP]

# Time words are weak topical signal too ("امروز" appears in half the library).
QWORDS_TIME = {"امروز", "دیروز", "فردا", "اکنون", "الان", "حالا", "امروزه", "امسال", "پارسال"}

# Question words carry no topical signal; the relevance gate ignores them so a
# question like «قیمت بیت‌کوین چقدر است؟» cannot match a chunk only via «چقدر».
QWORDS = set("""چقدر چیست چرا چگونه آیا چه کی کجا چند کدام کیست هستند بودم
معنای معنی مفهوم تعریف نحوه چگونگی طریقه
ما هو هي هل لماذا كيف متى أين كم من أي معنى مفهوم""".split())

def topical_tokens(text: str) -> list[str]:
    return [t for t in content_tokens(text) if t not in QWORDS and t not in QWORDS_TIME]

def compound_parts(text: str) -> list[set[str]]:
    """ZWNJ compounds in the raw text (بیت‌کوین، بنی‌اسرائیل) as token sets.
    A compound is one lexeme: matching only one part (بیت in بیت‌المال)
    must not count as matching the compound (بیت‌کوین = Bitcoin)."""
    out = []
    for raw in text.split():
        if "\u200c" in raw:
            parts = set(content_tokens(raw))
            if len(parts) >= 2:
                out.append(parts)
    return out

def effective_overlap(qset: set[str], compounds: list[set[str]], doc_tokens: set[str]) -> int:
    matched = qset & doc_tokens
    for parts in compounds:
        if not parts <= doc_tokens:
            matched -= parts
    return len(matched)
