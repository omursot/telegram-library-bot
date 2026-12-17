import re

def split_sentences(text: str) -> list[str]:
    # Urdu/Arabic full-stop variants are sentence boundaries too
    text = (text or "").replace("۔", ".").replace("․", ".")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    parts = re.split(r"(?<=[.!؟?؛\n])\s+", text)
    return [p.strip() for p in parts if p.strip()]

def chunk_text(text: str, max_chars: int = 950, overlap_chars: int = 160) -> list[str]:
    """Sentence-aware chunks. Page/section boundaries are handled by caller,
    so a chunk never mixes two pages -> page citations stay exact."""
    sentences = split_sentences(text)
    if not sentences:
        return []
    chunks, cur = [], ""
    for s in sentences:
        if len(s) > max_chars:  # very long sentence: hard split
            if cur:
                chunks.append(cur.strip()); cur = ""
            for i in range(0, len(s), max_chars - overlap_chars):
                chunks.append(s[i:i + max_chars].strip())
            continue
        if len(cur) + len(s) + 1 <= max_chars:
            cur = (cur + " " + s).strip()
        else:
            chunks.append(cur.strip())
            tail = cur[-overlap_chars:] if overlap_chars else ""
            cur = (tail + " " + s).strip()
    if cur.strip():
        chunks.append(cur.strip())
    return [c for c in chunks if len(c) >= 40] or chunks
