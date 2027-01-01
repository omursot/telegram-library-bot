"""Public web front-end for the library Q&A (same process as the bot).

Visitors ask a question and get an answer grounded only in the library,
with exact citations — the same engine and fast/deep modes as Telegram.
Answers are computed one at a time (512MB host cap) behind a job queue:
POST /api/ask -> {job_id}; GET /api/job/{id} -> status/result.

Optional gate: set APP_ACCESS_CODE to require a shared code for asking.
"""
import hashlib
import json as _json
import os
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .answer import (NOT_FOUND, _chunk_lang, _cite_label, _evidence_quote,
                     _release_memory, answer_question, display_clean,
                     full_text_page, merged_passage, qa_prefix,
                     _with_qa_prefix,
                     translate_full_text_page, translate_passages)
from .store import (create_job, get_chunk, get_job, get_web_result,
                    job_finish, job_start, log_qa, put_web_result,
                    requeue_unfinished_jobs)

app = FastAPI(title="Library Q&A", docs_url=None, redoc_url=None)
# v116: job/fulltext payloads are 40-80KB of Persian JSON; without
# compression every poll/fulltext transfer was raw and disconnects
# (IncompleteRead) hit all of them under memory/disk pressure
# (2026-12-28). Gzip cuts them roughly 4-6x.
app.add_middleware(GZipMiddleware, minimum_size=1024)

_WEB_DIR = os.path.join(os.path.dirname(__file__), "..", "web")
# One job at a time (v109, 2026-12-20): two concurrent fresh builds
# plus their passage builds pushed anon memory to ~880MB on the
# 512MB host and the process restarted mid-answer, losing jobs.
# Jobs persist in SQLite (store.web_jobs): a restart requeues the
# unfinished ones instead of dropping the visitor's question.
_executor = ThreadPoolExecutor(max_workers=1)
import sys as _sys
try:
    _sys.setswitchinterval(0.001)  # v169: heavy pure-Python
    # extract stages starved the event loop at anon ~440MB;
    # poll responses stalled in edge waves (11 disconnects /
    # 10 targeted questions, live v168, same boot_id)
except Exception:
    pass
# v120 in-memory job registry: poll used to open a fresh SQLite
# connection + SELECT + JSON encode + gzip per poll, competing
# for the GIL with the heavy job (195 poll disconnects in one
# morning, 2026-12-30). Poll now returns prebuilt bytes.
# v122: the done payload is also pre-gzipped once here —
# GZipMiddleware was recompressing 40-80KB on the event loop
# for every poll of a finished job, and clients polling every
# 2.5s multiplied edge requests (hundreds of disconnects and
# wall-clock gaps up to 160s over answer time, live v142).
_JOB_REGISTRY: dict[str, tuple[float, bytes, bytes | None]] = {}
# v167 poll stability: boot identity proves restart waves in
# live measurement (201 disconnects, v166: waves, one job
# wall 415s vs answer 28s — transport/backoff, not compute)
_BOOT_ID = uuid.uuid4().hex[:12]
_BOOT_AT = time.time()

def _registry_put(job_id: str, payload: dict):
    try:
        raw = _json.dumps(payload, ensure_ascii=False).encode()
        gz = None
        if len(raw) >= 1024:
            import gzip as _gz
            gz = _gz.compress(raw, compresslevel=6)
        _now_r = time.time()
        for _k_r in list(_JOB_REGISTRY):
            _ent_r = _JOB_REGISTRY[_k_r]
            if _now_r - _ent_r[0] > 900 and \
                    b'"running"' not in _ent_r[1][:80] and \
                    b'"queued"' not in _ent_r[1][:80]:
                _JOB_REGISTRY.pop(_k_r, None)
        _reg_bytes = sum(len(v[1]) + len(v[2] or b"")
                         for v in _JOB_REGISTRY.values())
        if _reg_bytes > 4_000_000 or len(_JOB_REGISTRY) > 200:
            # evict oldest finished only: dropping a queued/
            # running entry sends its poller to the DB fallback
            # and a 0.3s re-poll hammer (v167)
            _evicted = 0
            for k in list(_JOB_REGISTRY):
                if _evicted >= 100:
                    break
                _raw_k = _JOB_REGISTRY[k][1][:80]
                if b'"running"' in _raw_k or b'"queued"' in _raw_k:
                    continue
                _JOB_REGISTRY.pop(k, None)
                _evicted += 1
        _JOB_REGISTRY[job_id] = (time.time(), raw, gz)
    except Exception:
        pass
_hits_by_ip: dict[str, deque] = defaultdict(deque)
_deep_by_ip: dict[str, deque] = defaultdict(deque)
_RATE_WINDOW = 3600
_RATE_MAX = 30
_RATE_DEEP_MAX = 10


class AskIn(BaseModel):
    question: str
    mode: str = "fast"
    # client-generated idempotency key: a retry after a
    # disconnected POST reuses it and joins the same job
    request_id: str = ""


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _rate_ok(ip: str, mode: str) -> bool:
    now = time.time()
    q = _hits_by_ip[ip]
    while q and now - q[0] > _RATE_WINDOW:
        q.popleft()
    if len(q) >= _RATE_MAX:
        return False
    if mode == "deep":
        dq = _deep_by_ip[ip]
        while dq and now - dq[0] > _RATE_WINDOW:
            dq.popleft()
        if len(dq) >= _RATE_DEEP_MAX:
            return False
        dq.append(now)
    q.append(now)
    return True


def _job_deadline_s(mode: str) -> float:
    try:
        return float(os.getenv("ANSWER_DEADLINE_S", "") or 0) \
            or (240.0 if mode == "deep" else 120.0)
    except Exception:
        return 240.0 if mode == "deep" else 120.0


def _run_job(job_id: str, question: str, mode: str):
    job_start(job_id)
    _registry_put(job_id, {"status": "running", "mode": mode,
                           "started": time.time(), "attempts": 1})
    try:
        import time as _time
        _tj0 = _time.perf_counter()
        result = answer_question(question, mode=mode,
                                 deadline_s=_job_deadline_s(mode))
        _t_ans = _time.perf_counter() - _tj0
        hits = result["hits"]
        body = result["answer"]
        related_hits = result.get("related") or []
        # «موضوع‌های نزدیک» never shows nav-header or title/TOC
        # chunks (a dash-numbered topic index headed the نماز شب
        # related list on 2026-12-17, opening mid-word)
        from .retrieval import _is_nav_chunk, _is_title_toc_chunk
        related_hits = [(ch, sc) for ch, sc in related_hits
                        if not _is_nav_chunk(ch.text)
                        and not _is_title_toc_chunk(ch)]
        _tt0 = _time.perf_counter()
        # Passages only for cited sources; related topics ship
        # label+quote and their complete text loads on tap via
        # /api/fulltext (building 5 extra merged passages +
        # translations per question was pure latency, 2026-12-27)
        passages = {ch.chunk_id: merged_passage(
            ch, _evidence_quote(question, ch))
            for ch, _ in hits}
        _t_passages = _time.perf_counter() - _tt0
        # v116: passage translations are not shipped (the UI
        # loads «متن کامل» on tap and translates that page);
        # translating every Arabic passage per question cost
        # time, disk and shipped elided text (2026-12-28)
        translations = {}
        print(f"timing job={job_id[:8]} mode={mode} answer={_t_ans:.2f}s "
              f"passages={_t_passages:.2f}s "
              f"translate={_time.perf_counter() - _tt0 - _t_passages:.2f}s "
              f"total={_time.perf_counter() - _tj0:.2f}s", flush=True)
        def _src(i, ch):
            p = passages.get(ch.chunk_id) or {
                "pages": (ch.page, ch.page) if ch.page else None,
                "text": "", "mark": None, "mark_text": None}
            _quote = display_clean(_evidence_quote(question, ch))
            # Q&A completeness (Reza, 2026-12-29): when the
            # source/related item is the answer half of a book
            # Q&A unit, the displayed quote carries the full
            # question first, never the answer alone
            try:
                _quote = _with_qa_prefix(_quote, ch)
                # Q&A both ways (Reza 2026-12-29 + daily
                # 2026-12-31 نماز قضا source was question-only):
                # a quote carrying only the book question must
                # also carry its answer from the passage
                _pass_text = (p.get("text") or "")
                if _pass_text and (
                        len(_quote) < 220
                        or _quote.rstrip().endswith(("؟", "?"))):
                    from app.answer import split_sentences as _ss
                    _have = _quote
                    _extra = [x.strip() for x in _ss(_pass_text)
                              if x.strip() and x.strip()[:60]
                              not in _have]
                    # prefer sentences after the answer marker
                    _ans_part = [x for x in _extra
                                 if not x.rstrip().endswith(("؟", "?"))]
                    for _x in (_ans_part or _extra)[:3]:
                        if len(_quote) >= 700:
                            break
                        _quote = (_quote + " " + _x).strip()
            except Exception:
                pass
            d = {
                "n": i,
                "label": _cite_label(i, ch, pages=p["pages"]).split("\n")[0],
                "quote": _quote,
                "chunk_id": ch.chunk_id,
                "lang": _chunk_lang(ch),
                # v116: no inline source text. The UI renders
                # label+quote and loads «متن کامل» on tap via
                # /api/fulltext; shipping 30-56KB of merged text
                # in every job payload (and storing it in
                # web_jobs + web_result_cache) was pure transfer
                # and disk cost. mark_text still locates the
                # cited sentence inside the full text.
                "mark_text": p["mark_text"],
            }
            if d["lang"] == "ar":
                d["translation"] = True  # full text translates on tap
            return d
        sources = [_src(i, ch) for i, (ch, _sc) in enumerate(hits, start=1)]
        # a related topic whose passage collapsed to a fragment
        # (live 2026-12-25: 56-char related text) is not a topic
        related = [d for d in (_src(0, ch) for ch, _sc in related_hits)
                   if len(d["quote"] or "") >= 40]
        # identical related quotes dedupe (ابراهیم daily
        # 2026-12-31: 5 identical related topics)
        _seen_q: set = set()
        _rel_dedup = []
        for _d in related:
            _qk = " ".join((_d["quote"] or "").split())[:240]
            if len(_qk) >= 60 and _qk in _seen_q:
                continue
            _seen_q.add(_qk)
            _rel_dedup.append(_d)
        related = _rel_dedup
        try:
            log_qa(0, question, body, [ch.chunk_id for ch, _ in hits])
        except Exception:
            pass
        from .answer import _cache_key, _rss_mb
        _payload = {
            "answer": body, "sources": sources, "related": related,
            "found": result.get("found", bool(hits)),
            "timing": {"answer_s": round(_t_ans, 1),
                       "passages_s": round(_t_passages, 1),
                       "translate_s": round(
                           _time.perf_counter() - _tt0 - _t_passages, 1),
                       "stages": result.get("_stages") or {},
                       "anon_mb": round(_rss_mb())}}
        job_finish(job_id, result=_payload)
        _registry_put(job_id, {"status": "done", "mode": mode,
                               **_payload})
        # rendered-payload cache for instant repeats; only real
        # answers/refusals, never an empty found payload
        # degraded (LLM 429/timeout) answers never enter the
        # rendered cache: repeats must rebuild, not replay the
        # bad answer (2026-12-28)
        if not result.get("degraded") and (
                (not _payload["found"]) or (body and sources)):
            put_web_result(_cache_key(question, mode), _payload)
    except Exception as e:
        print(f"web job failed: {e}", flush=True)
        job_finish(job_id, error="در پردازش سؤال خطایی پیش آمد؛ کمی بعد دوباره تلاش کن.")
        _registry_put(job_id, {"status": "error",
                               "error": "در پردازش سؤال خطایی پیش آمد؛ کمی بعد دوباره تلاش کن."})
    finally:
        _release_memory()


def _warm_up():
    """Pay the one-time costs (FTS index build after a fresh boot,
    embedding scan page faults, title caches) in the background so
    the first visitor's question is not the one that waits for them.
    Runs real dummy searches; a cache-miss question arriving early
    blocks on the same warm-up via answer_question -> wait_warm."""
    try:
        from .retrieval import warm_retrieval
        from .store import library_version
        library_version()  # answer-cache key material; ~seconds cold
        warm_retrieval()
        _release_memory()
        print("warm-up done", flush=True)
    except Exception as e:
        print(f"warm-up failed: {e}", flush=True)

@app.on_event("startup")
def _startup():
    try:
        import anyio
        anyio.to_thread.current_default_thread_limiter(
        ).total_tokens = 8  # v120: bound GIL contenders
    except Exception:
        pass
    try:
        from .store import prune_disk, recover_disk_space
        recover_disk_space()
        prune_disk()
    except Exception as e:
        print(f"prune_disk failed: {e}", flush=True)
    threading.Thread(target=_warm_up, daemon=True).start()
    # Restart resilience: questions a dead process left queued or
    # running are requeued (attempts capped in the store), so a
    # restart delays an answer instead of losing it.
    for _jid, _q, _m in requeue_unfinished_jobs():
        print(f"requeue job {_jid[:8]} after restart", flush=True)
        _registry_put(_jid, {"status": "queued", "mode": _m,
                             "queued": time.time()})
        _executor.submit(_run_job, _jid, _q, _m)

@app.get("/")
def index():
    return FileResponse(os.path.join(_WEB_DIR, "index.html"))


@app.get("/manifest.json")
def manifest():
    return FileResponse(os.path.join(_WEB_DIR, "manifest.json"),
                        media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    return FileResponse(os.path.join(_WEB_DIR, "sw.js"),
                        media_type="application/javascript")


@app.get("/fonts/{name}")
def font_file(name: str):
    path = os.path.join(_WEB_DIR, "fonts", os.path.basename(name))
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="یافت نشد.")
    return FileResponse(path, media_type="font/woff2")


@app.get("/icons/{name}")
def icon(name: str):
    path = os.path.join(_WEB_DIR, "icons", os.path.basename(name))
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="یافت نشد.")
    return FileResponse(path, media_type="image/png")


@app.get("/.well-known/assetlinks.json")
def assetlinks():
    # Filled with the Android signing fingerprint once the APK is built;
    # until then an empty list keeps the TWA verification harmless.
    from fastapi.responses import JSONResponse
    path = os.path.join(_WEB_DIR, "assetlinks.json")
    if os.path.exists(path):
        return FileResponse(path, media_type="application/json")
    return JSONResponse([])


@app.get("/api/health")
def health():
    # diagnostics for live measurement (no secrets): logic
    # versions, phrase asset state, anon memory vs 512MB cap
    out = {"ok": True, "boot_id": _BOOT_ID,
           "uptime_s": round(time.time() - _BOOT_AT),
           "registry": len(_JOB_REGISTRY),
           "queued": sum(1 for v in _JOB_REGISTRY.values()
                         if b'"queued"' in v[1][:80]),
           "running": sum(1 for v in _JOB_REGISTRY.values()
                          if b'"running"' in v[1][:80])}
    try:
        from . import answer as _A
        from . import retrieval as _R
        out["logic"] = _A._ANSWER_LOGIC_VERSION
        out["display"] = _A._DISPLAY_LOGIC_VERSION
        out["anon_mb"] = round(_A._rss_mb())
        import shutil as _sh
        from .store import db_path as _dbp
        _du = _sh.disk_usage(os.path.dirname(os.path.abspath(_dbp())))
        out["disk_free_mb"] = round(_du.free / 1048576)
        out["db_mb"] = round(os.path.getsize(_dbp()) / 1048576)
        _wal = _dbp() + "-wal"
        out["wal_mb"] = (round(os.path.getsize(_wal) / 1048576)
                         if os.path.exists(_wal) else 0)
        from .store import RECOVER_RESULT as _rr
        out["recover"] = _rr
        _dir = os.path.dirname(os.path.abspath(_dbp()))
        out["data_files"] = {
            f: round(os.path.getsize(os.path.join(_dir, f))
                     / 1048576, 1)
            for f in sorted(os.listdir(_dir))
            if os.path.isfile(os.path.join(_dir, f))}
        asset = _R._phrase_asset
        out["phrase_asset"] = bool(asset)
        if asset:
            out["phrase_bi"] = int(len(asset["bi"]))
            out["phrase_tokdf"] = int(len(asset["tokdf"]))
    except Exception as e:
        out["diag_err"] = type(e).__name__
    return out


# Latest Android APK release. The app checks this on launch and prompts
# the user to update when its installed versionCode is older. For each
# new APK: build it, upload it as a GitHub release asset, then bump
# these three values in the same commit (see APK_RELEASE.md).
APP_VERSION = {
    "versionCode": 7,
    "versionName": "1.6",
    "apkUrl": "https://github.com/omursot/telegram-library-bot/releases/download/apk-v1.6/yamani-library.apk",
}


@app.get("/api/app-version")
def app_version():
    return APP_VERSION


class TtsIn(BaseModel):
    text: str


# TTS robustness (2026-12-31 night): the synthesis itself lives
# in app/tts.py (fa-IR voice, hash cache in /tmp); this layer
# bounds abuse and races around it — per-IP rate, input size
# (never silently truncate a long text mid-sentence), a
# singleflight lock per cleaned text (identical concurrent
# requests share one synthesis instead of racing the same
# cache tmp file / duplicating the external call), MP3
# validation with corrupt-cache eviction, one fast-failure
# retry, and a byte cap on the /tmp cache.
_tts_by_ip: dict[str, deque] = defaultdict(deque)
_TTS_RATE_MAX = 240          # chunks per IP per hour
_TTS_CACHE_MAX_BYTES = 32 * 1024 * 1024
_tts_locks: dict[str, list] = {}
_tts_locks_guard = threading.Lock()
_tts_pruned_at = 0.0


def _tts_rate_ok(ip: str) -> bool:
    now = time.time()
    q = _tts_by_ip[ip]
    while q and now - q[0] > _RATE_WINDOW:
        q.popleft()
    if len(q) >= _TTS_RATE_MAX:
        return False
    q.append(now)
    if len(_tts_by_ip) > 10000:  # bound the IP table itself
        for old_ip in [k for k, v in _tts_by_ip.items()
                       if not v or now - v[-1] > _RATE_WINDOW]:
            _tts_by_ip.pop(old_ip, None)
    return True


@contextmanager
def _tts_singleflight(key: str):
    with _tts_locks_guard:
        ent = _tts_locks.get(key)
        if ent is None:
            ent = _tts_locks[key] = [threading.Lock(), 0]
        ent[1] += 1
    if not ent[0].acquire(timeout=70):
        with _tts_locks_guard:
            ent[1] -= 1
            if ent[1] <= 0:
                _tts_locks.pop(key, None)
        raise RuntimeError("tts busy")
    try:
        yield
    finally:
        ent[0].release()
        with _tts_locks_guard:
            ent[1] -= 1
            if ent[1] <= 0:
                _tts_locks.pop(key, None)


def _tts_valid_mp3(data: bytes) -> bool:
    return len(data) > 1000 and (
        data[:3] == b"ID3"
        or (data[0] == 0xFF and data[1] & 0xE0 == 0xE0))


def _tts_cache_path(cleaned: str) -> str:
    from .tts import VOICE, _CACHE_DIR
    key = hashlib.sha256((VOICE + "|" + cleaned).encode()).hexdigest()
    return os.path.join(_CACHE_DIR, key + ".mp3")


def _tts_prune_cache():
    """Byte cap on the hash cache (tts.py caps file count only)
    plus stale .tmp cleanup; throttled, best-effort, and never
    deletes a file touched in the last two minutes (it may be
    the one just synthesized / being read)."""
    global _tts_pruned_at
    now = time.time()
    if now - _tts_pruned_at < 30:
        return
    _tts_pruned_at = now
    try:
        from .tts import _CACHE_DIR
        entries = []
        total = 0
        for name in os.listdir(_CACHE_DIR):
            path = os.path.join(_CACHE_DIR, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if name.endswith(".tmp"):
                if now - st.st_mtime > 3600:
                    os.remove(path)
                continue
            if name.endswith(".mp3"):
                entries.append((st.st_mtime, st.st_size, path))
                total += st.st_size
        entries.sort()
        for mtime, size, path in entries:
            if total <= _TTS_CACHE_MAX_BYTES:
                break
            if now - mtime < 120:
                continue
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass
    except Exception:
        pass


@app.post("/api/tts")
def tts(body: TtsIn, request: Request,
        x_access_code: str = Header(default="")):
    """Persian read-aloud audio synthesized on the server
    (voice embedded in the software; no phone voice/install
    needed — Reza, 2026-12-31 night). On any failure the
    answer is an honest Persian message, never a fallback
    voice in another language."""
    from fastapi.responses import Response as _Resp
    from .tts import clean_tts_text, synthesize
    code = os.getenv("APP_ACCESS_CODE", "")
    if code and x_access_code != code:
        raise HTTPException(status_code=401,
                            detail="کد دسترسی لازم است.")
    raw = body.text or ""
    if len(raw) > 2000:
        raise HTTPException(
            status_code=400,
            detail="متن برای خواندن طولانی است.")
    cleaned = clean_tts_text(raw)
    if not cleaned:
        raise HTTPException(status_code=400, detail="متنی نیست.")
    if len(cleaned) >= 800:
        # clean_tts_text truncates at 800 mid-sentence, so a
        # cleaned text at the cap may already be cut; the UI
        # sends <=340-char sentence chunks, so refuse instead
        # of reading a silently truncated text
        raise HTTPException(
            status_code=400,
            detail="متن برای خواندن طولانی است.")
    if not _tts_rate_ok(_client_ip(request)):
        raise HTTPException(
            status_code=429,
            detail="درخواست صدا زیاد شده؛ کمی بعد دوباره تلاش کن.",
            headers={"Retry-After": "60"})
    key = hashlib.sha256(cleaned.encode()).hexdigest()
    data = b""
    try:
        with _tts_singleflight(key):
            for attempt in range(2):
                t0 = time.time()
                try:
                    data = synthesize(cleaned)
                except Exception as e:
                    if str(e) == "tts busy":
                        raise HTTPException(
                            status_code=503,
                            detail="صدا الان شلوغ است؛ چند لحظه بعد دوباره «پخش پاسخ» را بزن.",
                            headers={"Retry-After": "5"})
                    # one retry, only for a fast failure (a slow
                    # one already burned the 30s synth timeout;
                    # the UI may retry and hit the cache)
                    if attempt == 0 and time.time() - t0 < 8:
                        print(f"tts retry after: {e}", flush=True)
                        time.sleep(0.8)
                        continue
                    print(f"tts failed: {e}", flush=True)
                    raise HTTPException(
                        status_code=503,
                        detail="صدا در این لحظه ساخته نشد؛ کمی بعد دوباره «پخش پاسخ» را بزن.")
                if _tts_valid_mp3(data):
                    break
                # empty/corrupt audio (e.g. a damaged cache
                # file): evict it and synthesize once more
                print("tts invalid audio, evicting cache entry",
                      flush=True)
                try:
                    os.remove(_tts_cache_path(cleaned))
                except Exception:
                    pass
                data = b""
                if attempt == 1:
                    raise HTTPException(
                        status_code=503,
                        detail="صدا در این لحظه ساخته نشد؛ کمی بعد دوباره «پخش پاسخ» را بزن.")
    except RuntimeError:
        raise HTTPException(
            status_code=503,
            detail="صدا الان شلوغ است؛ چند لحظه بعد دوباره «پخش پاسخ» را بزن.",
            headers={"Retry-After": "5"})
    _tts_prune_cache()
    return _Resp(content=data, media_type="audio/mpeg",
                 headers={"Cache-Control": "private, max-age=86400",
                          "ETag": '"' + key[:32] + '"'})


@app.post("/api/ask")
def ask(payload: AskIn, request: Request, x_access_code: str = Header(default="")):
    code = os.getenv("APP_ACCESS_CODE", "")
    if code and x_access_code != code:
        raise HTTPException(status_code=401, detail="کد دسترسی لازم است.")
    question = (payload.question or "").strip()
    if len(question) < 3:
        raise HTTPException(status_code=400, detail="سؤال را کامل‌تر بنویس.")
    if len(question) > 500:
        raise HTTPException(status_code=400, detail="سؤال خیلی طولانی است (حداکثر ۵۰۰ حرف).")
    mode = "deep" if payload.mode == "deep" else "fast"
    # Idempotency (v116): a disconnected POST whose job was still
    # created must not duplicate on retry. The client sends a
    # request_id per ask; the job_id derives from it. Without one,
    # an identical queued/running question still dedupes in store.
    rid = (payload.request_id or "").strip()[:128]
    job_id = (hashlib.sha256(rid.encode()).hexdigest()[:32]
              if rid else uuid.uuid4().hex)
    from .store import find_active_job
    active = find_active_job(question, mode)
    if active:
        return {"job_id": active, "mode": mode, "deduped": True}
    if not _rate_ok(_client_ip(request), mode):
        raise HTTPException(status_code=429, detail="تعداد سؤال‌ها در این ساعت زیاد شده؛ کمی بعد دوباره تلاش کن.")
    job_id, created = create_job(job_id, question, mode)
    if not created:
        return {"job_id": job_id, "mode": mode, "deduped": True}
    # instant repeat: rendered payload replays without queueing
    # behind a heavy fresh build on the single worker
    try:
        from .answer import _cache_key
        _cached = get_web_result(_cache_key(question, mode))
    except Exception:
        _cached = None
    if _cached:
        _cached = dict(_cached)
        _t = dict(_cached.get("timing") or {})
        _t["web_cache"] = True
        _cached["timing"] = _t
        job_finish(job_id, result=_cached)
        _registry_put(job_id, {"status": "done", "mode": mode,
                               **_cached})
        return {"job_id": job_id, "mode": mode, "cached": True}
    # queued jobs live in the registry too (v167): a poller
    # whose job is still queued used to miss the registry,
    # break the long-poll instantly and re-poll every 0.3s
    _registry_put(job_id, {"status": "queued", "mode": mode,
                           "queued": time.time()})
    _executor.submit(_run_job, job_id, question, mode)
    return {"job_id": job_id, "mode": mode}


@app.get("/api/job/{job_id}")
async def job(job_id: str, request: Request, wait: float = 0.0):
    from fastapi.responses import Response as _Resp
    # long-poll (v122): hold a running job's poll server-side
    # up to `wait` seconds (capped 20) instead of the client
    # re-asking every 2.5s through the edge; the wait is an
    # asyncio sleep, costing no thread or GIL while the heavy
    # job runs. Old clients without `wait` behave as before.
    if wait and wait > 0:
        import asyncio as _aio
        _deadline = time.time() + min(float(wait), 20.0)
        while time.time() < _deadline:
            ent = _JOB_REGISTRY.get(job_id)
            if ent is None or b'"running"' not in ent[1][:80] \
                    and b'"queued"' not in ent[1][:80]:
                break
            await _aio.sleep(0.25)
    ent = _JOB_REGISTRY.get(job_id)
    if ent is not None and b'"running"' in ent[1][:80]:
        # stale-running reaper on the registry-hit path too
        # (v167): a wedged job returned "running" forever,
        # blocking the single worker and joining new asks
        try:
            _started = _json.loads(ent[1]).get("started") or 0
            _mode_r = _json.loads(ent[1]).get("mode", "fast")
        except Exception:
            _started, _mode_r = 0, "fast"
        if _started and time.time() - _started > \
                _job_deadline_s(_mode_r) + 180:
            _err = {"status": "error",
                    "error": "پاسخ این سؤال بیش از حد طول کشید؛ دوباره بپرس."}
            try:
                job_finish(job_id, error=_err["error"])
            except Exception:
                pass
            _registry_put(job_id, _err)
            ent = _JOB_REGISTRY.get(job_id)
    if ent is not None:
        _accepts_gz = "gzip" in request.headers.get(
            "accept-encoding", "")
        if ent[2] is not None and _accepts_gz:
            return _Resp(
                content=ent[2], media_type="application/json",
                headers={"Cache-Control": "no-store",
                         "Content-Encoding": "gzip",
                         "Vary": "Accept-Encoding"})
        return _Resp(content=ent[1], media_type="application/json",
                     headers={"Cache-Control": "no-store"})
    # registry miss (post-restart): DB fallback off the event
    # loop (sync SQLite busy_timeout blocked polls, v169)
    import asyncio as _aio2
    j = await _aio2.to_thread(get_job, job_id)
    if not j:
        return {"status": "error",
                "error": "این سؤال پیدا نشد؛ دوباره بپرس."}
    if j.get("status") == "running" and j.get("started"):
        limit = _job_deadline_s(j.get("mode", "fast")) + 180
        if time.time() - j["started"] > limit:
            await _aio2.to_thread(
                job_finish, job_id,
                error="پاسخ این سؤال بیش از حد طول کشید؛ دوباره بپرس.")
            j = await _aio2.to_thread(get_job, job_id) or j
    if j.get("status") in ("done", "error"):
        _registry_put(job_id, j)
    return j


@app.get("/api/chunk/{chunk_id}")
def chunk(chunk_id: str):
    ch = get_chunk(chunk_id)
    if not ch:
        raise HTTPException(status_code=404, detail="یافت نشد.")
    p = merged_passage(ch)
    return {"label": _cite_label(0, ch, pages=p["pages"]).split("\n")[0],
            "text": p["text"]}


_FULLTEXT_SEM = threading.BoundedSemaphore(1)

@app.get("/api/fulltext/{chunk_id}")
def fulltext(chunk_id: str, cursor: int | None = None):
    """Complete reading unit (section/پرسش/chapter) containing the
    chunk, one page at a time — «متن کامل» is actually complete,
    paginated only for response size (2026-12-25)."""
    if not _FULLTEXT_SEM.acquire(timeout=20):
        raise HTTPException(status_code=503,
                            detail="سرور شلوغ است؛ کمی بعد دوباره تلاش کن.")
    try:
        return _fulltext_inner(chunk_id, cursor)
    finally:
        _FULLTEXT_SEM.release()
        _release_memory()

def _fulltext_inner(chunk_id: str, cursor: int | None = None):
    ch = get_chunk(chunk_id)
    if not ch:
        raise HTTPException(status_code=404, detail="یافت نشد.")
    page = full_text_page(ch, cursor)
    out = {"label": _cite_label(0, ch).split("\n")[0],
           "lang": _chunk_lang(ch), **page}
    if out["lang"] == "ar":
        tr = translate_full_text_page(ch, page)
        if tr:
            out["translation"] = tr
    return out
