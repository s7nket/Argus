"""
Retrieval-grounded claim verification.

The judge's evidence score used to be whatever the scoring model said it was.
A debater who wrote "as the archaeological record clearly shows" could be scored
as evidence-based by a model that never checked whether anything was actually
shown. The extraction pass in judge_agent caught some of this, but extraction is
still the same model grading its own reading.

This module closes the loop: every specific a debater cited is matched against a
retrieval corpus and labelled SUPPORTED / REFUTED / NEI by an entailment check
that is independent of the scorer. The result bounds the evidence score from
above — the judge cannot award grounding it cannot find — and a claim the corpus
actively contradicts is penalised as fabrication.

NEI is deliberately not punished. A corpus that has nothing to say about a claim
is a gap in the corpus, not a fault of the debater, so the ceiling only tightens
in proportion to how much the corpus could actually adjudicate. As the corpus
grows, verification coverage rises and the ceiling binds more often — which is
the quantity worth reporting.
"""

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

import config
from debate.vector_store import get_vector_store
from llm_retry import groq_call

logger = logging.getLogger("argus.verifier")

SUPPORTED = "SUPPORTED"
REFUTED = "REFUTED"
NEI = "NEI"

METHOD_LOCAL = "Local"
METHOD_WEB = "AI Web Verification"


@dataclass
class ClaimVerdict:
    claim: str
    label: str = NEI
    confidence: float = 0.0
    evidence: list[dict] = field(default_factory=list)
    verification_method: str = METHOD_LOCAL
    source_url: str = ""
    excerpt: str = ""

    def as_dict(self) -> dict:
        return {
            "claim": self.claim,
            "label": self.label,
            "confidence": round(self.confidence, 2),
            "verification_method": self.verification_method,
            "source_url": self.source_url,
            "excerpt": self.excerpt,
            "evidence": [
                {"text": e.get("text", "")[:240], "source": (e.get("metadata") or {}).get("source", "")}
                for e in self.evidence
            ],
        }


# ── Retrieval ────────────────────────────────────────────────────────────────

def retrieve_for_claim(claim: str, top_k: int | None = None) -> list[dict]:
    """
    Passages the corpus offers for a claim, filtered by distance.

    Chroma returns its nearest neighbours whether or not they are relevant, so an
    unfiltered top-k always looks like evidence. Anything beyond the distance
    threshold is treated as the corpus having no opinion.
    """
    vs = get_vector_store()
    if not vs.is_available:
        return []
    hits = vs.query_evidence(query=claim, top_k=top_k or config.VERIFIER_TOP_K)
    return [h for h in hits if h.get("distance", 99.0) <= config.RETRIEVAL_MAX_DISTANCE]


# ── Entailment backends ──────────────────────────────────────────────────────
#
# Three backends, selected by NLI_BACKEND. They differ in cost and in what they
# require to be installed, not in their contract: each maps (claim, passages) to
# a label and a confidence.
#
#   groq    — default. No local model, no torch, reuses the existing API key.
#   local   — cross-encoder NLI (deberta-v3-small). Deterministic and free per
#             call, so this is the one to use for paper eval runs; needs torch.
#   lexical — no dependencies at all. Content-word overlap. A floor, not a method.

_NLI_PROMPT = """You are a fact-checking entailment classifier. You are given claims made in a debate and, for each, passages retrieved from a reference corpus.

For each claim decide, using ONLY the passages provided:
- SUPPORTED: the passages state or directly imply the claim.
- REFUTED: a passage positively CONTRADICTS the claim — it asserts something that cannot be true
  at the same time as the claim (wrong date, wrong number, wrong attribution, opposite outcome).
- NEI: the passages do not settle it either way.

ABSENCE IS NOT CONTRADICTION. This is the most common mistake — do not make it. If the passages
simply do not mention the claim, or mention the general subject without addressing this specific
point, the answer is NEI. A true claim the corpus happens not to cover is NEI, never REFUTED.
REFUTED accuses the debater of stating a falsehood and is penalised as fabrication, so use it only
when you can point to the exact contradicting words.

To return REFUTED you MUST fill "contradicted_by" with the VERBATIM sentence from the passages
that does the contradicting. If you cannot quote one, the label is NEI.

Judge only against the passages. Do not use outside knowledge — a claim you personally believe is
true but that the passages do not cover is NEI, not SUPPORTED. Vague gestures ("studies show",
"history demonstrates") with no specific named content are NEI.

Return ONLY a JSON array, one object per claim, in the same order:
[{"i": int, "label": "SUPPORTED" | "REFUTED" | "NEI", "confidence": float between 0 and 1,
  "contradicted_by": "verbatim quote, required for REFUTED, else empty string"}]"""


def _strip_json(raw: str) -> str:
    raw = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL)
    raw = raw.replace("```json", "").replace("```", "").strip()
    match = re.search(r"\[\s*\{", raw)
    if match:
        start = match.start()
        end = raw.rfind("]")
        if end > start:
            return raw[start:end + 1]
    start, end = raw.find("["), raw.rfind("]")
    return raw[start:end + 1] if start != -1 and end > start else raw


def _block_for(index: int, claim: str, passages: list[dict]) -> str:
    ev = "\n".join(f"  - {p.get('text', '')[:config.NLI_PASSAGE_CHARS]}" for p in passages) \
         or "  (no passages retrieved)"
    return f"[{index}] CLAIM: {claim}\nPASSAGES:\n{ev}"


def _chunk_items(items: list[tuple[str, list[dict]]]) -> list[list[int]]:
    """
    Split claims into batches that fit the per-request token budget.

    A single call per round was fine against the 11-document seed corpus, whose
    entries were one sentence each. Wikipedia passages are ~180 words, so the
    same 12 claims produced a 7389-token request against a 6000 TPM ceiling and
    failed with 413 — the verification channel silently degraded to all-NEI
    exactly when the corpus finally got good enough to be useful.

    Budgeting on characters is crude but robust; the alternative is a tokenizer
    dependency for a limit that only needs to be approximately right.
    """
    budget = config.NLI_CHARS_PER_REQUEST
    chunks: list[list[int]] = []
    current: list[int] = []
    size = 0
    for i, (claim, passages) in enumerate(items):
        block = len(_block_for(i, claim, passages))
        if current and size + block > budget:
            chunks.append(current)
            current, size = [], 0
        current.append(i)
        size += block
    if current:
        chunks.append(current)
    return chunks


async def _entail_groq(items: list[tuple[str, list[dict]]]) -> list[tuple[str, float, str]]:
    """
    Entailment over the claims of one round, in as few calls as the token budget
    allows. Chunks run sequentially rather than concurrently: they share one TPM
    bucket, so firing them together only converts a size error into a rate limit.
    """
    from agents.judge_agent import groq_client  # shared client, shared key

    out: list[tuple[str, float, str]] = [(NEI, 0.0, "")] * len(items)
    chunks = _chunk_items(items)
    if len(chunks) > 1:
        logger.info(f"NLI split into {len(chunks)} requests to stay under the token budget")

    for chunk in chunks:
        blocks = [_block_for(i, items[i][0], items[i][1]) for i in chunk]
        response = await groq_call(
            groq_client.chat.completions.create,
            model=config.NLI_MODEL,
            messages=[
                {"role": "system", "content": _NLI_PROMPT},
                {"role": "user", "content": "\n\n".join(blocks) + "\n\nReturn ONLY the JSON array."},
            ],
            max_tokens=700,
            temperature=0,
        )
        try:
            parsed = json.loads(_strip_json(response.choices[0].message.content))
        except Exception as e:
            # One malformed chunk leaves its claims at NEI rather than losing the
            # whole round's verification.
            logger.warning(f"NLI chunk unparseable, leaving {len(chunk)} claim(s) at NEI: {e}")
            continue

        for row in parsed:
            if not isinstance(row, dict):
                continue
            i = int(row.get("i", -1))
            label = str(row.get("label", NEI)).strip().upper()
            if i in chunk and label in (SUPPORTED, REFUTED, NEI):
                out[i] = (label, float(row.get("confidence", 0.0) or 0.0),
                          str(row.get("contradicted_by", "") or ""))
    return out


_local_pipe = None


def _load_local_nli():
    global _local_pipe
    if _local_pipe is None:
        from transformers import pipeline  # type: ignore[import-not-found]  # imported lazily — torch is optional
        _local_pipe = pipeline("text-classification", model=config.NLI_LOCAL_MODEL, top_k=None)
    return _local_pipe


async def _entail_local(items: list[tuple[str, list[dict]]]) -> list[tuple[str, float, str]]:
    """
    Cross-encoder NLI, premise=passage, hypothesis=claim. A claim is SUPPORTED if
    any single passage entails it, REFUTED if any contradicts it and none entail.
    """
    pipe = _load_local_nli()

    def run() -> list[tuple[str, float, str]]:
        out = []
        for claim, passages in items:
            if not passages:
                out.append((NEI, 0.0, ""))
                continue
            best_e, best_c, best_c_text = 0.0, 0.0, ""
            for p in passages:
                text = p.get("text", "")
                scores = {s["label"].lower(): s["score"] for s in pipe({"text": text, "text_pair": claim})[0]}
                best_e = max(best_e, scores.get("entailment", 0.0))
                if scores.get("contradiction", 0.0) > best_c:
                    best_c, best_c_text = scores["contradiction"], text
            if best_e >= config.NLI_ENTAIL_THRESHOLD:
                out.append((SUPPORTED, best_e, ""))
            elif best_c >= config.NLI_CONTRADICT_THRESHOLD:
                # The cross-encoder scores contradiction directly against a
                # specific premise, so the premise itself is the citation.
                out.append((REFUTED, best_c, best_c_text))
            else:
                out.append((NEI, max(best_e, best_c), ""))
        return out

    return await asyncio.get_running_loop().run_in_executor(None, run)


_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "of", "to", "in", "on", "at", "for", "with",
    "is", "was", "are", "were", "be", "been", "that", "this", "it", "as", "by", "from",
}


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9']+", (text or "").lower()) if w not in _STOPWORDS and len(w) > 2}


async def _entail_lexical(items: list[tuple[str, list[dict]]]) -> list[tuple[str, float, str]]:
    """Overlap fallback. Cannot detect contradiction, so it never returns REFUTED."""
    out = []
    for claim, passages in items:
        cw = _content_words(claim)
        if not cw or not passages:
            out.append((NEI, 0.0, ""))
            continue
        best = max(len(cw & _content_words(p.get("text", ""))) / len(cw) for p in passages)
        out.append((SUPPORTED, best, "") if best >= config.LEXICAL_SUPPORT_RATIO else (NEI, best, ""))
    return out


_BACKENDS = {"groq": _entail_groq, "local": _entail_local, "lexical": _entail_lexical}


# ── Refutation confirmation ──────────────────────────────────────────────────

_CONFIRM_PROMPT = """You are checking ONE claim against ONE set of reference passages. A previous pass flagged this claim as contradicted. Your job is to confirm or reject that flag.

Answer CONFIRM only if a passage states something that CANNOT be true at the same time as the claim — a different date for the same event, a different number for the same quantity, a different person credited for the same act, or the opposite outcome. You must quote the exact contradicting words.

Answer REJECT in every other case, including:
- the passages do not mention the claim at all
- the passages discuss the general subject but not this specific point
- the claim is broader, narrower, or differently worded than a passage but not inconsistent with it
- the claim is plausible and the passages simply do not address it
- you believe the claim is false from your own knowledge, but no passage says so

Being unable to find a contradiction is the normal outcome. REJECT is the safe answer and is expected most of the time.

Return ONLY JSON: {"decision": "CONFIRM" | "REJECT", "quote": "verbatim contradicting words, empty if REJECT"}"""


async def _confirm_refutation(claim: str, passages: list[dict]) -> tuple[bool, str]:
    """
    Re-check a single refutation in isolation.

    Two independent problems make a batch-screened REFUTED untrustworthy:

    1. False positives. Against a 2298-document corpus the batch pass still
       labelled true claims as refuted ~17% of the time — "Athens paid jurors so
       the poor could serve" and "rent control reduces long-run rental supply"
       are both defensible and neither is contradicted by anything retrieved.
       A refutation costs the debater a fabrication penalty and has been observed
       flipping a round's winner.

    2. Context dependence. The batch pass scores many claims in one prompt, so a
       claim's label shifts with whichever other claims happen to share the call
       — the same claim was observed flipping REFUTED/SUPPORTED between runs.
       That is a reproducibility problem for any published number.

    Checking one claim alone removes the shared context and forces the model to
    justify the accusation on its own terms. SUPPORTED and NEI are left alone:
    only the punitive label earns the extra call, so the cost is proportional to
    how often the system accuses someone rather than to corpus size.
    """
    from agents.judge_agent import groq_client

    evidence = "\n".join(f"  - {p.get('text', '')[:config.NLI_PASSAGE_CHARS]}" for p in passages)
    if not evidence:
        return False, ""

    try:
        response = await groq_call(
            groq_client.chat.completions.create,
            model=config.NLI_MODEL,
            messages=[
                {"role": "system", "content": _CONFIRM_PROMPT},
                {"role": "user", "content": f"CLAIM: {claim}\n\nPASSAGES:\n{evidence}\n\nReturn ONLY the JSON object."},
            ],
            max_tokens=200,
            temperature=0,
        )
        raw = response.choices[0].message.content or ""
        raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL)
        raw = raw.replace("```json", "").replace("```", "").strip()
        start, end = raw.find("{"), raw.rfind("}")
        parsed = json.loads(raw[start:end + 1]) if start != -1 and end > start else {}
    except Exception as e:
        # An unavailable confirmer must not be able to create a refutation.
        logger.warning(f"refutation confirmation failed, rejecting: {e}")
        return False, ""

    confirmed = str(parsed.get("decision", "")).strip().upper() == "CONFIRM"
    return confirmed, str(parsed.get("quote", "") or "")


# ── Secondary AI Web Verification Fallback (Groq browser_search) ─────────────

_WEB_VERIFY_PROMPT = """You are a strict fact-checking verifier with access to browser_search.
You MUST use browser_search to search for reliable online sources (government, academic, Wikipedia, established news/institutions) and verify the claim ONLY from the retrieved web pages.
NEVER verify a claim from your own memory or model knowledge alone.
If no reliable source is found, or the retrieved pages do not clearly settle the claim, return NEI.

IMPORTANT: The ONLY available tool is browser_search. Never call any tool named "JSON" or "json".
Write your final answer as plain assistant text containing a single valid JSON object:
{
  "label": "SUPPORTED" | "REFUTED" | "NEI",
  "confidence": float between 0 and 1,
  "source_url": "exact https:// URL of the reliable source used, or empty string if NEI",
  "excerpt": "short verbatim quote from the retrieved source supporting or refuting the claim, or empty string if NEI"
}"""

_WEB_VERIFY_CACHE: dict[str, dict] = {}
_WEB_EXHAUSTED_KEYS: dict[str, float] = {}
_web_clients: dict[str, Any] = {}
_web_sem_loop = None
_web_sem: asyncio.Semaphore | None = None
_RETRY_WAIT_RE = re.compile(r"try again in\s+(?:(\d+)m)?([\d.]+)s", re.IGNORECASE)


def _get_web_semaphore() -> asyncio.Semaphore:
    global _web_sem_loop, _web_sem
    loop = asyncio.get_running_loop()
    if _web_sem is None or _web_sem_loop is not loop:
        _web_sem_loop = loop
        _web_sem = asyncio.Semaphore(max(1, config.WEB_VERIFY_MAX_CONCURRENCY))
    return _web_sem


def _get_web_keys() -> list[str]:
    seen: set[str] = set()
    keys: list[str] = []
    for var in ("WEB_VERIFY_API_KEY", "JUDGE_GROQ_API_KEY", "GROQ_API_KEY_3", "GROQ_API_KEY_2", "GROQ_API_KEY"):
        val = (os.getenv(var) or "").strip()
        if val and val not in seen:
            seen.add(val)
            keys.append(val)
    return keys


def _active_web_keys(keys: list[str]) -> list[str]:
    now = time.monotonic()
    return [k for k in keys if _WEB_EXHAUSTED_KEYS.get(k, 0.0) <= now]


def _all_web_keys_exhausted() -> bool:
    keys = _get_web_keys()
    return bool(keys) and not _active_web_keys(keys)


def _mark_web_key_exhausted(key: str, err_text: str) -> None:
    m = _RETRY_WAIT_RE.search(err_text or "")
    if m:
        wait_s = float(m.group(1) or 0) * 60.0 + float(m.group(2))
        wait_s = max(60.0, min(3600.0, wait_s))
    else:
        wait_s = 600.0
    _WEB_EXHAUSTED_KEYS[key] = time.monotonic() + wait_s


def _lookup_web_cache(claim: str) -> dict | None:
    norm = _normalise(claim)
    if norm in _WEB_VERIFY_CACHE:
        return dict(_WEB_VERIFY_CACHE[norm])
    toks = _content_words(claim)
    if len(toks) >= 4:
        for k, val in _WEB_VERIFY_CACHE.items():
            k_toks = _content_words(k)
            if len(k_toks) >= 4:
                inter = len(toks & k_toks)
                if (inter / len(toks | k_toks)) >= 0.60 or (inter / min(len(toks), len(k_toks))) >= 0.75:
                    return dict(val)
    return None


def _get_web_client(key: str | None = None):
    if key is None:
        keys = _get_web_keys()
        if not keys:
            return None
        key = keys[0]
    if key not in _web_clients:
        from groq import AsyncGroq
        _web_clients[key] = AsyncGroq(api_key=key, timeout=config.WEB_VERIFY_TIMEOUT, max_retries=0)
    return _web_clients[key]


_WEB_SEARCH_NLI_PROMPT = """You are a strict fact-checking verifier. You are given a claim and online web passages retrieved from Wikipedia/web search.
Verify the claim ONLY using the retrieved web passages below.
NEVER verify a claim from your own memory or model knowledge alone.
If the retrieved passages do not clearly support or contradict the claim, return NEI.

Return ONLY a valid JSON object:
{
  "label": "SUPPORTED" | "REFUTED" | "NEI",
  "confidence": float between 0 and 1,
  "source_url": "exact https:// URL from the retrieved passages used, or empty string if NEI",
  "excerpt": "short verbatim quote from the retrieved passage supporting or refuting the claim, or empty string if NEI"
}"""


async def _fetch_web_passages(claim: str) -> list[dict]:
    """Retrieve real online passages + URLs via Wikipedia API for non-browser_search models."""
    import httpx
    import urllib.parse

    query = " ".join(_content_words(claim) or re.findall(r"[A-Za-z0-9]+", claim)[:8])[:160]
    if not query:
        return []

    headers = {"User-Agent": "ArgusDebateBot/1.0 (https://github.com/s7nket/Argus)"}
    passages: list[dict] = []
    try:
        async with httpx.AsyncClient(timeout=min(10.0, config.WEB_VERIFY_TIMEOUT), follow_redirects=True, headers=headers) as http:
            r = await http.get(
                "https://en.wikipedia.org/w/api.php",
                params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": 3},
            )
            if r.status_code != 200:
                return []
            hits = (r.json().get("query") or {}).get("search") or []
            titles = [h.get("title") for h in hits if h.get("title")]
            if not titles:
                return []
            r2 = await http.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "prop": "extracts",
                    "exintro": 1,
                    "explaintext": 1,
                    "titles": "|".join(titles[:3]),
                    "format": "json",
                },
            )
            if r2.status_code == 200:
                pages = ((r2.json().get("query") or {}).get("pages") or {}).values()
                for p in pages:
                    title = p.get("title") or ""
                    extract = (p.get("extract") or "").strip()
                    if title and extract:
                        url = f"https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
                        passages.append({"url": url, "text": extract[:1200]})
            if not passages:
                for h in hits[:3]:
                    title = h.get("title") or ""
                    snip = re.sub(r"<[^>]+>", "", h.get("snippet") or "").strip()
                    if title and snip:
                        url = f"https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
                        passages.append({"url": url, "text": snip})
    except Exception as e:
        print(f"[Verifier] Web passage fetch failed ({type(e).__name__}): {str(e)[:120]}", flush=True)
    return passages


def _extract_tool_urls_and_text(executed_tools: Any) -> tuple[list[str], str]:
    urls: list[str] = []
    chunks: list[str] = []
    for t in executed_tools or []:
        out = getattr(t, "output", None)
        if out:
            chunks.append(str(out))
        sr = getattr(t, "search_results", None)
        for item in (getattr(sr, "results", None) or []):
            u = getattr(item, "url", None)
            if u:
                urls.append(str(u))
            c = getattr(item, "content", None)
            if c:
                chunks.append(str(c))
    return urls, "\n".join(chunks)


async def _verify_claim_web(claim: str) -> dict:
    """
    Secondary verification via Groq openai/gpt-oss-120b + browser_search.
    Returns dict(label, confidence, source_url, excerpt, verification_method).
    Never raises; retains NEI on missing evidence, missing search execution, or API failure.
    """
    cache_key = _normalise(claim)
    cached = _lookup_web_cache(claim)
    if cached is not None:
        return cached

    fallback = {
        "label": NEI,
        "confidence": 0.0,
        "source_url": "",
        "excerpt": "",
        "verification_method": METHOD_LOCAL,
    }

    if not config.WEB_VERIFY_ENABLED:
        return fallback

    all_keys = _get_web_keys()
    if not all_keys:
        fallback["error"] = "no_api_key"
        return fallback

    keys = _active_web_keys(all_keys)
    if not keys:
        fallback["error"] = "quota_exhausted"
        fallback["quota_exhausted"] = True
        return fallback

    sem = _get_web_semaphore()
    response = None
    last_err = ""
    tool_retried = False
    idx = 0
    uses_browser_search = config.WEB_VERIFY_MODEL.startswith("openai/gpt-oss")

    web_passages: list[dict] = []
    if not uses_browser_search:
        web_passages = await _fetch_web_passages(claim)
        if not web_passages:
            return fallback
        passages_block = "\n\n".join(
            f"[{i + 1}] URL: {p['url']}\nEXCERPT: {p['text']}" for i, p in enumerate(web_passages)
        )
        messages = [
            {"role": "system", "content": _WEB_SEARCH_NLI_PROMPT},
            {"role": "user", "content": f"CLAIM: {claim}\n\nRETRIEVED WEB PASSAGES:\n{passages_block}\n\nReturn ONLY the JSON object."},
        ]
    else:
        messages = [
            {"role": "system", "content": _WEB_VERIFY_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Verify this claim using browser_search:\n{claim}\n\n"
                    "Respond in plain assistant text formatted as a single JSON object (do NOT call a JSON tool)."
                ),
            },
        ]

    while idx < len(keys):
        client = _get_web_client(keys[idx])
        try:
            async with sem:
                kwargs: dict[str, Any] = {
                    "model": config.WEB_VERIFY_MODEL,
                    "messages": messages,
                    "max_tokens": 500,
                    "temperature": 0,
                }
                if uses_browser_search:
                    kwargs["tools"] = [{"type": "browser_search"}]
                    kwargs["reasoning_effort"] = "low"
                response = await asyncio.wait_for(
                    client.chat.completions.create(**kwargs),
                    timeout=config.WEB_VERIFY_TIMEOUT,
                )
            break
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:140]}"
            msg_l = str(e).lower()
            is_daily_quota = ("tokens per day" in msg_l or "requests per day" in msg_l or "upgrade to dev tier" in msg_l or "401" in msg_l or "invalid_api_key" in msg_l)
            if is_daily_quota:
                _mark_web_key_exhausted(keys[idx], str(e))
            is_key_or_quota = ("429" in msg_l or "rate_limit" in msg_l or "401" in msg_l or "invalid_api_key" in msg_l)
            if is_key_or_quota and idx < len(keys) - 1:
                print(f"[Verifier] Web key {idx} rate/auth limited, rotating to backup key {idx + 1}", flush=True)
                idx += 1
                continue
            is_bad_tool_call = uses_browser_search and ("attempted to call tool" in msg_l or "tool call validation failed" in msg_l)
            if is_bad_tool_call and not tool_retried:
                tool_retried = True
                print("[Verifier] Invalid tool call (e.g. 'JSON') — retrying once with plain-text JSON reminder", flush=True)
                messages = messages + [{
                    "role": "user",
                    "content": "Do NOT call a tool named JSON. Only call browser_search, then reply in plain text with the JSON object.",
                }]
                continue
            print(f"[Verifier] Web verification error ({type(e).__name__}) — retaining NEI: {str(e)[:140]}", flush=True)
            fallback["error"] = last_err
            return fallback

    if response is None:
        fallback["error"] = last_err or "no_response"
        return fallback

    msg = response.choices[0].message
    if uses_browser_search:
        executed_tools = getattr(msg, "executed_tools", None) or []
        tool_urls, tool_text = _extract_tool_urls_and_text(executed_tools)
        # Never verify using model knowledge alone: require actual browser_search execution.
        if not executed_tools:
            logger.info("Web verification did not execute browser_search; retaining NEI")
            return fallback
    else:
        tool_urls = [p["url"] for p in web_passages]
        tool_text = "\n".join(p["text"] for p in web_passages)

    raw = re.sub(r"<think>.*?</think>", "", msg.content or "", flags=re.DOTALL)
    raw = raw.replace("```json", "").replace("```", "").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return fallback

    try:
        parsed = json.loads(raw[start:end + 1])
    except Exception:
        return fallback

    label = str(parsed.get("label", NEI)).strip().upper()
    if label not in (SUPPORTED, REFUTED, NEI):
        label = NEI

    conf = float(parsed.get("confidence", 0.0) or 0.0)
    source_url = str(parsed.get("source_url", "") or "").strip()
    excerpt = str(parsed.get("excerpt", "") or "").strip()

    if not source_url.startswith(("http://", "https://")) and tool_urls:
        source_url = tool_urls[0]

    # Enforce source URL + excerpt presence and numeric grounding for SUPPORTED/REFUTED.
    if label in (SUPPORTED, REFUTED):
        if not source_url.startswith(("http://", "https://")) or not excerpt:
            label, conf = NEI, 0.0
        elif label == SUPPORTED:
            claim_nums = set(re.findall(r"\b\d+(?:\.\d+)?%?\b", claim or ""))
            if claim_nums:
                evidence_nums = set(re.findall(r"\b\d+(?:\.\d+)?%?\b", f"{excerpt}\n{tool_text}"))
                if not claim_nums.issubset(evidence_nums):
                    logger.info("Web SUPPORTED downgraded to NEI: numbers absent from retrieved web text")
                    label, conf = NEI, 0.0

    result = {
        "label": label,
        "confidence": conf if label != NEI else 0.0,
        "source_url": source_url if label != NEI else "",
        "excerpt": excerpt[:300] if label != NEI else "",
        "verification_method": METHOD_WEB if label != NEI else METHOD_LOCAL,
    }
    _WEB_VERIFY_CACHE[cache_key] = dict(result)
    return result


# ── Public API ───────────────────────────────────────────────────────────────

async def verify_claims(claims: list[str]) -> list[ClaimVerdict]:
    """
    Label each claim against the corpus. Never raises: a verification channel that
    can take the whole judge down with it would be worse than no channel, so any
    backend failure degrades to all-NEI, which leaves scoring exactly as it was
    before this module existed.
    """
    cleaned = [c.strip() for c in claims if isinstance(c, str) and c.strip()]
    if not cleaned:
        return []

    # Retrieval is synchronous and CPU-bound — it embeds the query, then scans
    # every vector in the corpus. Called directly it blocks the event loop for
    # the whole round, which starves the WebSocket feeding the UI and, on a
    # small instance, the host's own health check: Render killed a container
    # mid-debate with "health check failed (timed out after 5 seconds) while
    # running your code", taking the debate down with it.
    #
    # to_thread hands each lookup to the default executor, so the loop keeps
    # serving while the search runs.
    passages = await asyncio.gather(*(asyncio.to_thread(retrieve_for_claim, c) for c in cleaned))
    items = list(zip(cleaned, passages))
    backend = _BACKENDS.get(config.NLI_BACKEND, _entail_groq)

    try:
        labels = await backend(items)
    except Exception as e:
        logger.warning(f"NLI backend '{config.NLI_BACKEND}' failed, defaulting to NEI: {e}")
        labels = [(NEI, 0.0, "")] * len(items)

    verdicts = [
        ClaimVerdict(claim=c, **_guard_verdict(c, lab, conf, quote, ps), evidence=ps)
        for (c, ps), (lab, conf, quote) in zip(items, labels)
    ]

    # Second, isolated pass over refutations only. The batch screen is sensitive
    # to which other claims shared its prompt, and refutation is the one label
    # that penalises a debater, so it alone has to survive being re-checked on
    # its own. Confirmations are independent, so they run together.
    if config.CONFIRM_REFUTATIONS:
        flagged = [i for i, v in enumerate(verdicts) if v.label == REFUTED]
        if flagged:
            results = await asyncio.gather(
                *(_confirm_refutation(verdicts[i].claim, verdicts[i].evidence) for i in flagged),
                return_exceptions=True,
            )
            for i, outcome in zip(flagged, results):
                confirmed = isinstance(outcome, tuple) and outcome[0]
                if not confirmed:
                    logger.info(f"refutation rejected on isolated re-check: {verdicts[i].claim[:70]}")
                    verdicts[i].label = NEI
                    verdicts[i].confidence = 0.0

    locally_verified = sum(1 for v in verdicts if v.label in (SUPPORTED, REFUTED))
    web_attempts = 0
    web_verified = 0
    api_errors = 0

    # Hybrid fallback: only when local ChromaDB + NLI leaves a claim at NEI
    if config.WEB_VERIFY_ENABLED:
        nei_indices = [i for i, v in enumerate(verdicts) if v.label == NEI]
        web_attempts = len(nei_indices)
        if nei_indices:
            web_results = await asyncio.gather(
                *(_verify_claim_web(verdicts[i].claim) for i in nei_indices),
                return_exceptions=True,
            )
            for i, res in zip(nei_indices, web_results):
                if isinstance(res, Exception):
                    api_errors += 1
                    continue
                if isinstance(res, dict):
                    if res.get("error"):
                        api_errors += 1
                    if res.get("label") in (SUPPORTED, REFUTED):
                        web_verified += 1
                        verdicts[i].label = res["label"]
                        verdicts[i].confidence = res.get("confidence", 0.0)
                        verdicts[i].verification_method = res.get("verification_method", METHOD_WEB)
                        verdicts[i].source_url = res.get("source_url", "")
                        verdicts[i].excerpt = res.get("excerpt", "")
                        if res.get("excerpt"):
                            verdicts[i].evidence = [{
                                "text": res["excerpt"],
                                "metadata": {"source": res.get("source_url") or METHOD_WEB},
                            }]

    remaining_nei = sum(1 for v in verdicts if v.label == NEI)
    for v in verdicts:
        print(
            f"[Verifier][Claim] label={v.label} | method={v.verification_method} | "
            f"url={v.source_url or '-'} | claim={v.claim[:90]}",
            flush=True,
        )
    print(
        f"[Verifier] total={len(verdicts)} | local_verified={locally_verified} | "
        f"web_attempts={web_attempts} | web_verified={web_verified} | "
        f"remaining_nei={remaining_nei} | api_errors={api_errors}",
        flush=True,
    )

    return verdicts


def _guard_verdict(claim: str, label: str, confidence: float, quote: str, passages: list[dict]) -> dict:
    """
    Validate both SUPPORTED and REFUTED against retrieved passages:
    - SUPPORTED claims containing specific numbers/years not present in any
      retrieved passage are downgraded to NEI (prevents rewarding wrong study
      years or fabricated statistics on a superficially matching passage).
    - REFUTED claims require a verbatim contradicting quote present in a
      retrieved passage.
    """
    if label == SUPPORTED:
        if not passages:
            return {"label": NEI, "confidence": 0.0}
        claim_nums = set(re.findall(r"\b\d+(?:\.\d+)?%?\b", claim or ""))
        if claim_nums:
            passage_blob = " ".join(p.get("text", "") for p in passages)
            passage_nums = set(re.findall(r"\b\d+(?:\.\d+)?%?\b", passage_blob))
            if not claim_nums.issubset(passage_nums):
                logger.info(f"SUPPORTED downgraded to NEI: numbers {claim_nums - passage_nums} absent from passages")
                return {"label": NEI, "confidence": 0.0}
        return {"label": SUPPORTED, "confidence": confidence}
    return _guard_refutation(label, confidence, quote, passages)


def _guard_refutation(label: str, confidence: float, quote: str, passages: list[dict]) -> dict:
    """
    Refutation carries a burden of proof; support does not.

    A REFUTED label accuses a debater of fabricating, costs them a penalty on top
    of the ceiling, and has been observed flipping a round's winner — all from a
    backend conflating "the corpus does not mention this" with "the corpus says
    this is false". A true claim the corpus simply does not cover must be NEI.

    So REFUTED survives only when the backend can point at the contradicting text
    AND that text actually came from a retrieved passage. Anything else is
    downgraded to NEI, which is inert. The asymmetry is deliberate: a missed
    fabrication costs a little precision, an invented one corrupts the verdict.
    """
    if label != REFUTED:
        return {"label": label, "confidence": confidence}

    quoted = _normalise(quote)
    if not quoted:
        logger.info("REFUTED downgraded to NEI: no contradicting text supplied")
        return {"label": NEI, "confidence": 0.0}

    # The quote has to be traceable to something actually retrieved — otherwise
    # the backend is refuting from its own parametric memory, not the corpus.
    if not any(quoted in _normalise(p.get("text", "")) for p in passages):
        logger.info(f"REFUTED downgraded to NEI: quote not found in retrieved passages: {quote[:80]!r}")
        return {"label": NEI, "confidence": 0.0}

    return {"label": REFUTED, "confidence": confidence}


def _normalise(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9\s]", " ", (text or "").lower()).split())


def grounding_report(verdicts: list[ClaimVerdict]) -> dict[str, Any]:
    """
    Turn labels into the two numbers that touch the score: a ceiling on evidence,
    and a fabrication penalty.

    The ceiling is a function of precision over ADJUDICABLE claims only — those
    the corpus supported or refuted. Claims it could not reach (NEI) are excluded
    from the denominator, so a thin corpus produces a loose ceiling rather than a
    uniformly crushed score. With zero adjudicable claims the ceiling is 10.0 and
    this module is a no-op by construction.
    """
    n = len(verdicts)
    supported = sum(1 for v in verdicts if v.label == SUPPORTED)
    refuted = sum(1 for v in verdicts if v.label == REFUTED)
    adjudicable = supported + refuted

    if n == 0:
        cap, precision = 10.0, None
    else:
        # Unverified (NEI) citations must not be rewarded above the grounding
        # floor, while only REFUTED claims incur the fabrication penalty.
        verified_ratio = supported / n
        precision = (supported / adjudicable) if adjudicable > 0 else 0.0
        cap = round(config.GROUNDING_FLOOR + (10.0 - config.GROUNDING_FLOOR) * verified_ratio, 1)

    return {
        "claims_checked": n,
        "supported": supported,
        "refuted": refuted,
        "nei": n - adjudicable,
        # Share of claims the corpus could rule on. Rises with corpus size and is
        # the headline number for how much of the score is actually grounded.
        "coverage": round(adjudicable / n, 2) if n else 0.0,
        "precision": round(precision, 2) if precision is not None else None,
        "evidence_cap": cap,
        "fabrication_penalty": round(min(config.FABRICATION_MAX_PENALTY,
                                         refuted * config.FABRICATION_WEIGHT), 1),
        "verification_sources": sorted({v.verification_method for v in verdicts}) if verdicts else [METHOD_LOCAL],
        "web_quota_exhausted": _all_web_keys_exhausted(),
        "verdicts": [v.as_dict() for v in verdicts],
    }
