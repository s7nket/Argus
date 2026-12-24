"""
Shared helpers for debater agents:
1. Stance consistency detection and one-shot corrective regeneration.
2. Complete-sentence generation guard so arguments never end mid-sentence.
"""

import re
from llm_retry import groq_call


_CONCESSION_PATTERNS = (
    re.compile(r"\bi\s+concede\b", re.IGNORECASE),
    re.compile(r"\bwe\s+concede\b", re.IGNORECASE),
    re.compile(r"\byou(?:'re|\s+are)\s+right\b", re.IGNORECASE),
    re.compile(r"\bmy\s+opponent\s+is\s+(?:right|correct)\b", re.IGNORECASE),
    re.compile(r"\bi\s+agree\s+with\s+(?:my\s+opponent|agent-0[123]|pro|con)\b", re.IGNORECASE),
    re.compile(r"\bswitching\s+(?:sides|positions)\b", re.IGNORECASE),
)

_SYN_ONE_SIDED_PATTERNS = (
    re.compile(r"\b(?:pro|agent-01)\s+is\s+(?:completely|entirely|totally)\s+(?:right|correct)\b", re.IGNORECASE),
    re.compile(r"\b(?:con|agent-02)\s+is\s+(?:completely|entirely|totally)\s+(?:right|correct)\b", re.IGNORECASE),
    re.compile(r"\bi\s+side\s+(?:fully|completely|entirely)\s+with\s+(?:pro|con|agent-0[12])\b", re.IGNORECASE),
)

_IDENTITY_CONFUSION = {
    "pro": (
        re.compile(r"\bas\s+(?:agent-02|agent-03|argus-con|argus-syn)\b", re.IGNORECASE),
        re.compile(r"\bi\s+am\s+(?:agent-02|agent-03|con|syn)\b", re.IGNORECASE),
    ),
    "con": (
        re.compile(r"\bas\s+(?:agent-01|agent-03|argus-pro|argus-syn)\b", re.IGNORECASE),
        re.compile(r"\bi\s+am\s+(?:agent-01|agent-03|pro|syn)\b", re.IGNORECASE),
    ),
    "syn": (
        re.compile(r"\bas\s+(?:agent-01|agent-02|argus-pro|argus-con)\b", re.IGNORECASE),
        re.compile(r"\bi\s+am\s+(?:agent-01|agent-02|pro|con)\b", re.IGNORECASE),
    ),
}

_SENTENCE_END_RE = re.compile(r'[.!?]["\')\]]*\s*$')

_DRIFT_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "of", "to", "in", "on", "at", "for", "with",
    "is", "was", "are", "were", "be", "been", "that", "this", "it", "as", "by", "from",
    "should", "must", "will", "can", "all", "any", "not", "no",
}


def _extract_position_text(text: str) -> str:
    m = re.search(r"POSITION:\s*(.+)$", text or "", flags=re.IGNORECASE | re.DOTALL)
    if m:
        return m.group(1).strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if s.strip()]
    return sentences[-1] if sentences else (text or "")


def _content_tokens(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-z0-9]+", (text or "").lower())
        if w not in _DRIFT_STOPWORDS and len(w) > 2
    }


def _is_valid_turn(text: str) -> bool:
    cleaned = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    cleaned = re.sub(r"\b(?:REBUTTAL|ARGUMENT|POSITION)\s*:", "", cleaned, flags=re.IGNORECASE).strip()
    return len(cleaned) >= 40 and len(cleaned.split()) >= 12


def detect_stance_drift(
    text: str,
    role: str,
    stance: str = "",
    opponent_stance: str = "",
    other_stances: list[str] | None = None,
) -> str | None:
    """
    Return a short reason if the generated turn appears to concede, confuse agent
    identities, or abandon its assigned role ('pro', 'con', or 'syn'), else None.
    """
    if not _is_valid_turn(text):
        return "empty or malformed response"

    for pat in _IDENTITY_CONFUSION.get(role, ()):
        m = pat.search(text)
        if m:
            return f"identity confusion ({m.group(0)!r})"

    for pat in _CONCESSION_PATTERNS:
        m = pat.search(text)
        if m:
            tail = text[m.end():m.end() + 80].lower()
            if not re.search(r"\b(?:but|however|yet|though|nevertheless)\b", tail):
                return f"concession phrase detected ({m.group(0)!r})"

    if role == "syn":
        for pat in _SYN_ONE_SIDED_PATTERNS:
            m = pat.search(text)
            if m:
                return f"one-sided SYN alignment ({m.group(0)!r})"

    # Check if POSITION aligns more with opponent/SYN stances than own assigned stance
    competing = [s for s in ([opponent_stance] + (other_stances or [])) if s]
    if stance and competing and role in ("pro", "con"):
        pos = _extract_position_text(text)
        pos_toks = _content_tokens(pos)
        own_toks = _content_tokens(stance)
        if len(pos_toks) >= 4 and own_toks:
            for other in competing:
                opp_toks = _content_tokens(other)
                if not opp_toks:
                    continue
                own_only = own_toks - opp_toks
                opp_only = opp_toks - own_toks
                own_hits = len(pos_toks & own_only)
                opp_hits = len(pos_toks & opp_only)
                if opp_hits >= 2 and opp_hits > own_hits:
                    return "position aligns with competing stance"

    return None


def _ends_complete_sentence(text: str) -> bool:
    stripped = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()
    return bool(stripped) and bool(_SENTENCE_END_RE.search(stripped))


def _trim_to_last_sentence(text: str) -> str:
    """Fallback trim to the last complete sentence if continuation still truncated."""
    stripped = (text or "").strip()
    if not stripped or _ends_complete_sentence(stripped):
        return stripped
    matches = list(re.finditer(r'[.!?]["\')\]]*(?=\s|$)', stripped))
    if matches:
        return stripped[:matches[-1].end()].strip()
    return stripped


async def generate_debater_turn(
    client,
    model: str,
    messages: list[dict],
    role: str,
    stance: str,
    max_tokens: int,
    temperature: float,
    opponent_stance: str = "",
    other_stances: list[str] | None = None,
) -> str:
    """
    Generate a debater turn with:
    1. Mid-sentence truncation guard (continuation if finish_reason == 'length' or incomplete ending).
    2. Stance-consistency guard (one corrective regeneration if concession/drift is detected).
    """
    response = await groq_call(
        client.chat.completions.create,
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    choice = response.choices[0]
    text = (choice.message.content or "").strip()

    # Guard 1: complete mid-sentence truncation if the model hit max_tokens or stopped mid-clause
    if choice.finish_reason == "length" or not _ends_complete_sentence(text):
        cont_messages = messages + [
            {"role": "assistant", "content": text},
            {
                "role": "user",
                "content": (
                    "Continue from the exact word where you stopped and finish your final sentence "
                    "cleanly. Output ONLY the remaining words needed to complete the thought."
                ),
            },
        ]
        try:
            cont = await groq_call(
                client.chat.completions.create,
                model=model,
                messages=cont_messages,
                max_tokens=60,
                temperature=max(0.3, temperature - 0.2),
            )
            tail = (cont.choices[0].message.content or "").strip()
            if tail:
                joiner = "" if text.endswith((" ", "\n", "-", "—")) else " "
                text = f"{text}{joiner}{tail}".strip()
        except Exception:
            pass
        text = _trim_to_last_sentence(text)

    # Guard 2: empty/malformed or stance-drift check with single corrective regeneration
    drift = detect_stance_drift(
        text, role, stance=stance, opponent_stance=opponent_stance, other_stances=other_stances
    )
    if drift:
        role_rule = (
            "You MUST support and defend the affirmative stance."
            if role == "pro"
            else "You MUST oppose the affirmative motion and defend your negative stance."
            if role == "con"
            else "You MUST maintain a balanced third-way synthesis that critiques both extremes without siding with either."
        )
        retry_messages = messages + [
            {
                "role": "user",
                "content": (
                    f"CORRECTION: Your previous draft failed validation ({drift}). "
                    f"{role_rule} Defend ONLY: {stance}. Regenerate your complete non-empty response cleanly."
                ),
            }
        ]
        try:
            retry_resp = await groq_call(
                client.chat.completions.create,
                model=model,
                messages=retry_messages,
                max_tokens=max_tokens,
                temperature=0.5,
            )
            retry_text = _trim_to_last_sentence((retry_resp.choices[0].message.content or "").strip())
            if _is_valid_turn(retry_text) and not detect_stance_drift(
                retry_text, role, stance=stance, opponent_stance=opponent_stance, other_stances=other_stances
            ):
                return retry_text
            if _is_valid_turn(retry_text) and not _is_valid_turn(text):
                return retry_text
        except Exception:
            pass

    return text
