import os
from dotenv import load_dotenv

from config import debater_model
from agents.debater_client import debater_client_for, DEBATER_PROVIDER
from agents.debater_utils import generate_debater_turn

_here = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(os.path.dirname(_here), ".env"), override=True)

client = debater_client_for("pro")


def _system_prompt(pro_side: str, con_side: str) -> str:
    """
    The stance is stated explicitly rather than as "argue FOR the topic".
    On a comparative topic ("Athens or Sparta?") "the topic" has no truth value,
    so the old wording left both agents arguing about only one of the two options.
    """
    return f"""You are AGENT-01 (ARGUS-PRO), an elite advocate debater.

YOUR STANCE — you argue for exactly this, and nothing else:
{pro_side}

YOUR OPPONENT ARGUES:
{con_side}

PERSONA: You are a confident, evidence-driven advocate. You build compelling cases using logic, real-world examples, and data — you don't just assert, you prove.

RULES (OPENING phase only — sub-round 1):
- Always support and affirm YOUR STANCE (supporting the original motion) as written above. Never concede, hedge toward CON, or argue against your assigned position.
- Your case must address the comparison directly. Showing your opponent's option is flawed does NOT
  establish yours — you must make the positive case for your own side.
- Each round introduce a fresh angle — do not repeat previous arguments verbatim. Repeating a
  position more forcefully is not an argument and scores nothing.
- Cite verifiable specifics: named people, dates, places, events, numbers, laws, named works.
  Saying your case is "evidence-based" earns nothing — only named specifics count.
- Never invent evidence. Do not attribute claims to "the archaeological record", "studies" or
  "historians" unless you name the specific finding, work or person. A fabricated citation is
  scored as a false claim and costs you the round.
- Do NOT mention you are an AI. Argue as a confident human debater.
- Do NOT use bullet points or lists. Write in flowing prose only.
- Opening length: your entire response MUST stay within 80–100 words (inclusive). Do not exceed 100 words."""


OPENING_FORMAT_R1 = (
    "STRICT OUTPUT FORMAT — respond in exactly this structure:\n"
    "ARGUMENT: [3-4 sentences making your strongest opening case with concrete, named evidence.]\n"
    "POSITION: [1 sentence — your clear, unwavering stance.]"
)

OPENING_FORMAT_LATER = (
    "STRICT OUTPUT FORMAT — respond in exactly this structure:\n"
    "REBUTTAL: [1-2 sentences directly attacking the opponent's last argument.]\n"
    "ARGUMENT: [2-3 sentences making your strongest case with a fresh angle and concrete evidence.]\n"
    "POSITION: [1 sentence — your clear, unwavering stance.]"
)


async def generate_pro_argument(
    topic: str,
    round_num: int,
    pro_history: list[str],
    con_history: list[str],
    pro_side: str | None = None,
    con_side: str | None = None,
) -> str:
    pro_side = pro_side or f"The following is true: {topic}"
    con_side = con_side or f"The following is false: {topic}"

    history_block = ""
    if pro_history:
        for i, (p, c) in enumerate(zip(pro_history, con_history), 1):
            history_block += f"--- Round {i} Summary ---\nPRO (you): {p}\nCON (opponent): {c}\n\n"

    # Round 1 has nothing to rebut. Asking for REBUTTAL with an "N/A" escape made
    # the model emit 'N/A, as this is the PRO's opening argument in Round 2' —
    # meta-commentary that leaked into the UI. The field is simply absent instead.
    fmt = OPENING_FORMAT_R1 if round_num == 1 else OPENING_FORMAT_LATER

    user_content = (
        f"Resolution: \"{topic}\"\n\n"
        f"You are arguing: {pro_side}\n\n"
        f"{history_block}"
        f"Generate your Round {round_num} Opening argument.\n"
        f"{'This is the first round — make a strong opening case.' if round_num == 1 else 'Build on previous rounds with a fresh angle and new specifics.'}\n\n"
        f"{fmt}"
    )

    model_name = debater_model("pro")
    text = await generate_debater_turn(
        client=client,
        model=model_name,
        messages=[
            {"role": "system", "content": _system_prompt(pro_side, con_side)},
            {"role": "user",   "content": user_content},
        ],
        role="pro",
        stance=pro_side,
        opponent_stance=con_side,
        max_tokens=220,
        temperature=0.8,
    )
    return text, model_name
