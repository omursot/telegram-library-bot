"""Server-side Persian read-aloud (Reza, 2026-12-31 night):
the voice lives in the software, not on the phone — his phone
has no Persian voice to install, so device TTS is a dead end.
Microsoft Edge neural fa-IR voice via edge-tts (free, no key;
external service dependency — if it is unreachable the endpoint
fails honestly and the UI says so, never a Hindi fallback)."""
import asyncio
import hashlib
import os
import re
import threading

VOICE = os.environ.get("TTS_VOICE", "fa-IR-FaridNeural")
_CACHE_DIR = os.environ.get("TTS_CACHE_DIR", "/tmp/tts_cache")
_CACHE_MAX_FILES = 240
_SEM = threading.BoundedSemaphore(2)


def clean_tts_text(t: str) -> str:
    t = re.sub(r"\[[0-9۰-۹٠-٩]+\]", " ", t or "")
    t = t.replace("**", " ").replace("«", " ").replace("»", " ")
    t = re.sub(r"^\s*بر اساس منابع\s*[:：]\s*", "", t)
    return re.sub(r"\s+", " ", t).strip()[:800]


async def _synth(text: str) -> bytes:
    import edge_tts
    proxy = (os.environ.get("HTTPS_PROXY")
             or os.environ.get("https_proxy") or None)
    comm = edge_tts.Communicate(text, VOICE, proxy=proxy)
    data = b""
    async for ch in comm.stream():
        if ch["type"] == "audio":
            data += ch["data"]
    return data


def synthesize(text: str) -> bytes:
    text = clean_tts_text(text)
    if not text:
        return b""
    key = hashlib.sha256((VOICE + "|" + text).encode()).hexdigest()
    os.makedirs(_CACHE_DIR, exist_ok=True)
    path = os.path.join(_CACHE_DIR, key + ".mp3")
    if os.path.exists(path) and os.path.getsize(path) > 1000:
        os.utime(path)
        with open(path, "rb") as f:
            return f.read()
    if not _SEM.acquire(timeout=20):
        raise RuntimeError("tts busy")
    try:
        if os.path.exists(path) and os.path.getsize(path) > 1000:
            with open(path, "rb") as f:
                return f.read()
        data = asyncio.run(asyncio.wait_for(_synth(text), 30))
        if len(data) < 1000:
            raise RuntimeError("tts empty")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        # cap cache: drop oldest beyond limit (disk is tight)
        try:
            files = sorted(
                (os.path.join(_CACHE_DIR, f)
                 for f in os.listdir(_CACHE_DIR)
                 if f.endswith(".mp3")),
                key=os.path.getmtime)
            for old in files[:max(0, len(files) - _CACHE_MAX_FILES)]:
                os.remove(old)
        except Exception:
            pass
        return data
    finally:
        _SEM.release()
