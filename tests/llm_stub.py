"""Deterministic LLM stub for local verification of the LLM path.

The Gemini key lives only in Railway, so the local battery
historically exercised only the extractive path — which is how
v109 shipped with an LLM-path completeness failure (empty/fragment
answers cached live, 2026-12-21). This stub stands in for the
model at the _llm_client seam:

- understand: anchors/expansions from the deterministic synonym
  machinery (what a competent model would return);
- judge: scores blocks by evidence-sentence qualification;
- compose (ADVERSARIAL, mimicking v109's live failure modes):
  picks the best sentence per source block, paraphrases lightly,
  shifts citation numbers on half the sentences, omits the
  single best sentence in ~30% of questions, and appends one
  uncited claim sentence. The pipeline's renumbering,
  grounding and completeness-rescue machinery must still
  deliver a complete, correctly-cited answer;
- entailment: semantic similarity verdicts;
- repair: returns the previous answer unchanged (exercises the
  strip path).

Optional latency mode (STUB_LATENCY=1) sleeps per stage to
simulate live model latency for the 512MB/1CPU sim.
"""
import hashlib
import json
import os
import re
import time

from app import answer as A
from app.chunking import split_sentences
from app.normalize import content_tokens, topical_tokens

_LATENCY = os.getenv("STUB_LATENCY") == "1"


def _sleep(kind):
    if not _LATENCY:
        return
    time.sleep({"understand": 2.0, "judge": 4.0, "answer": 8.0,
                "entailment": 3.0, "repair": 5.0,
                "expand": 2.0}.get(kind, 1.0))


def _question_of(user: str) -> str:
    m = re.search(r"سؤال:\s*(.+)", user or "")
    return m.group(1).strip() if m else ""


def _blocks(user: str):
    """[(index, text)] from '[i] (title)\\n<focused>' blocks."""
    out = []
    parts = re.split(r"(?:^|\n)\[(\d+)\]\s*", user or "")
    # parts: [prefix, idx, body, idx, body, ...]
    for i in range(1, len(parts) - 1, 2):
        body = parts[i + 1]
        # focused text follows the (title...) header line
        nl = body.find("\n")
        text = body[nl + 1:] if nl >= 0 else body
        out.append((int(parts[i]), text.strip()))
    return out


def _understand(user):
    _sleep("understand")
    q = _question_of(user)
    anchors = sorted(A._anchor_tokens(q))
    expansions = A._synonym_expansions(q)[:2]
    return json.dumps({
        "intent": q,
        "criteria": "پاسخ باید حکم یا پاسخ اصلی سؤال را با شرایط و استثناهایش روشن کند",
        "anchors": anchors[:8],
        "expansions": expansions,
    }, ensure_ascii=False)


def _judge(user):
    _sleep("judge")
    q = _question_of(user)
    anchors = A._anchor_tokens(q)
    out = []
    for idx, text in _blocks(user):
        sents = [s for s in split_sentences(text) if s.strip()]
        score = 0
        best_qual = False
        best_ov = 0
        block_ov = 0
        sent_anchor_verb = False
        for s in sents:
            toks = set(content_tokens(s))
            ov = len(anchors & toks)
            best_ov = max(best_ov, ov)
            block_ov += ov
            if ov >= 1 and any(A._is_verbish(t) for t in toks):
                sent_anchor_verb = True
            try:
                if A._sentence_qualifies(q, s):
                    best_qual = True
            except Exception:
                pass
        if best_qual or best_ov >= 2:
            score = 3
        elif sent_anchor_verb or block_ov >= 3:
            score = 2
        elif best_ov >= 1:
            score = 1
        out.append({"i": idx, "s": score})
    return json.dumps(out)


def _entailment(user):
    _sleep("entailment")
    out = []
    parts = re.split(r"(?:^|\n)\[(\d+)\]\s*ادعا:\s*", user or "")
    for i in range(1, len(parts) - 1, 2):
        idx = int(parts[i])
        body = parts[i + 1]
        claim, _, src = body.partition("متن منبع:")
        claim = claim.strip()
        sents = [s for s in split_sentences(src) if s.strip()]
        ok = False
        if sents:
            try:
                from app.embeddings import sentence_scores
                ok = max(sentence_scores(claim, sents)) >= 0.5
            except Exception:
                ctoks = set(content_tokens(claim))
                union = set(content_tokens(src))
                ok = bool(ctoks) and len(ctoks & union) / len(ctoks) >= 0.45
        out.append({"i": idx, "ok": bool(ok)})
    return json.dumps(out)


def _paraphrase(s: str) -> str:
    s = s.strip()
    s = re.sub(r"^و\s+", "", s)
    s = s.replace("می‌شود", "می‌گردد").replace("می شود", "می‌گردد")
    s = s.replace(" است.", " می‌باشد.").replace(" است ", " می‌باشد ")
    return s


def _compose(user, adversarial=True):
    _sleep("answer")
    q = _question_of(user)
    context = user.split("متن منابع:")[-1]
    blocks = _blocks(context)
    if not blocks:
        return "در منابع موجود پیدا نشد."
    qtoks = set(topical_tokens(q)) | A._anchor_tokens(q)
    picks = []  # (block_idx, sentence, score)
    for idx, text in blocks:
        best, best_sc = None, -1
        for s in split_sentences(text):
            s = s.strip()
            if len(content_tokens(s)) < 4:
                continue
            if not A._sentence_readable(s) or A._seam_drop(s):
                continue
            toks = set(content_tokens(s))
            sc = len(qtoks & toks) * 2
            if A._has_quantity_numeral(s):
                sc += 1
            try:
                if A._sentence_qualifies(q, s):
                    sc += 3
            except Exception:
                pass
            if sc > best_sc:
                best, best_sc = s, sc
        if best is not None and best_sc > 0:
            picks.append((idx, best, best_sc))
    if not picks:
        return "در منابع موجود پیدا نشد."
    picks.sort(key=lambda p: p[0])
    n = max(i for i, _ in blocks)
    omit_best = adversarial and (
        int(hashlib.sha256(q.encode()).hexdigest(), 16) % 10 < 3)
    best_sc = max(p[2] for p in picks)
    out = []
    omitted = False
    for idx, sent, sc in picks:
        if omit_best and not omitted and sc == best_sc \
                and len(picks) > 2:
            omitted = True
            continue
        cite = idx
        if adversarial and idx % 2 == 0 and n > 1:
            cite = idx + 1 if idx < n else 1  # wrong number
        sent = _paraphrase(sent)
        sent = re.sub(r"\[[0-9۰-۹٠-٩]+\]", "", sent).strip()
        if not sent.rstrip().endswith((".", "؟", "!")):
            sent += "."
        out.append(sent[:-1].rstrip() + f" [{cite}]" + sent[-1])
    if adversarial:
        out.append("این موضوع در کتاب‌های دیگر دعوت نیز بررسی شده است.")
    return " ".join(out)


def _repair(user):
    _sleep("repair")
    m = re.search(r"پاسخ قبلی:\n(.*?)\n\nجمله‌های بدون پشتیبانی:",
                  user or "", re.S)
    return m.group(1).strip() if m else _compose(user)


def _dispatch(system: str, user: str) -> str:
    system = system or ""
    user = user or ""
    if "داور پشتیبانی ادعا" in system:
        return _entailment(user)
    if "پاسخ قبلی جمله‌هایی داشت" in system:
        return _repair(user)
    if "سؤال کاربر را برای جست‌وجو" in system:
        return _understand(user)
    if '"s":3' in user or '"s": 3' in user:
        return _judge(user)
    if "پاسخ قبلی به دلیل نداشتن ارجاع معتبر رد شد" in system:
        return _compose(user, adversarial=True)
    if "متن منابع:" in user:
        return _compose(user, adversarial=True)
    if "ترجمه" in system or "ترجمه" in user[:200]:
        # translation calls: echo the source text block
        return user.split("\n")[-1]
    return _compose(user, adversarial=True)


class _Msg:
    def __init__(self, content):
        self.content = content


class _Choice:
    def __init__(self, content):
        self.message = _Msg(content)


class _Resp:
    def __init__(self, content):
        self.choices = [_Choice(content)]


class _Completions:
    def create(self, model=None, temperature=None, max_tokens=None,
               messages=None):
        system = messages[0]["content"] if messages else ""
        user = messages[1]["content"] if len(messages) > 1 else ""
        return _Resp(_dispatch(system, user))


class _Chat:
    completions = _Completions()


class FakeClient:
    chat = _Chat()

    def with_options(self, **kw):
        return self


def install_stub():
    A._llm_client_cache = (FakeClient(), "stub-model")


def uninstall_stub():
    A._llm_client_cache = None
