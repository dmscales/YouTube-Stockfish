"""Claude-powered lead matching: plan searches from a plain-English brief, then judge each channel.

Optional. Needs `pip install anthropic` and an Anthropic API key (ANTHROPIC_API_KEY, or the
Settings tab of the website). Without it the tool still works, but matching is keyword-only.
"""

from __future__ import annotations

import json
import os

MODEL = os.environ.get("LEADFINDER_MODEL", "claude-opus-5-5")


class AIError(RuntimeError):
    pass


def available() -> tuple[bool, str]:
    """(usable, reason) without making a network call."""
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False, "Install the AI package first: python -m pip install anthropic"
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return False, "Add an Anthropic API key on the Settings tab."
    return True, ""


_NULLABLE_INT = {"anyOf": [{"type": "integer"}, {"type": "null"}]}
_NULLABLE_STR = {"anyOf": [{"type": "string"}, {"type": "null"}]}

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "ideal_lead": {"type": "string"},
        "queries": {"type": "array", "items": {"type": "string"}},
        "min_subs": _NULLABLE_INT,
        "max_subs": _NULLABLE_INT,
        "countries": {"type": "array", "items": {"type": "string"}},
        "language": _NULLABLE_STR,
        "active_days": _NULLABLE_INT,
    },
    "required": ["ideal_lead", "queries", "min_subs", "max_subs", "countries", "language", "active_days"],
    "additionalProperties": False,
}

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string"},
                    "fit_score": {"type": "integer"},
                    "fit_reason": {"type": "string"},
                    "summary": {"type": "string"},
                    "audience": {"type": "string"},
                    "offers": {"type": "string"},
                    "pitch_angle": {"type": "string"},
                },
                "required": ["channel_id", "fit_score", "fit_reason", "summary", "audience", "offers", "pitch_angle"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}

PLAN_SYSTEM = """You plan YouTube searches for a lead-generation tool. The user describes the creators they want as clients. Produce:
- ideal_lead: one sentence restating exactly who qualifies.
- queries: 12-20 distinct YouTube search phrases (2-6 words each) that the target creators would use in their own video titles. Vary the angle: topics they teach, problems they solve, formats ("day in the life", "how I", "my first"), and synonyms. Do not include channel names. Avoid phrases that mostly surface big media brands, news or celebrities unless the user wants those.
- min_subs / max_subs: only if the user states or clearly implies a size; otherwise null.
- countries: ISO 3166 two-letter codes only if the user names a location; otherwise empty.
- language: ISO 639-1 code only if implied (e.g. "English-speaking"); otherwise null.
- active_days: only if the user states how recently they must have posted; otherwise null.
If queries to avoid are listed, return only new queries that differ from them and reach creators those queries missed."""

JUDGE_SYSTEM = """You qualify YouTube channels as sales leads. For each channel you get its public data. Judge it strictly against the user's description of their ideal lead.

fit_score (0-100): 85-100 = clearly matches every stated requirement; 70-84 = matches the core requirements with minor doubt; 40-69 = partly relevant; below 40 = wrong niche, wrong type of channel (for example a brand, news outlet, compilation or reupload channel when the user wants individual creators), or a stated requirement is clearly not met. Base the score only on the data given; do not assume facts that are not there.
fit_reason: one sentence naming the specific evidence for the score.
summary: 2-3 plain sentences on who runs the channel, what they make videos about, and their format.
audience: who watches, in a few words.
offers: what they sell or how they make money (course, coaching, community, agency services, sponsors, affiliate links, merch, none visible), from the links and descriptions. Say "none visible" if there is no evidence.
pitch_angle: 1-2 sentences on the most promising angle for reaching out, tied to something specific from their channel. If the user says what they sell, connect it to that.
Return one result for every channel, using its exact channel_id."""


class AI:
    def __init__(self, api_key: str | None = None, model: str = MODEL):
        try:
            import anthropic
        except ImportError as e:
            raise AIError("The anthropic package isn't installed: python -m pip install anthropic") from e
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
        self.model = model
        self.calls = 0

    def check(self) -> None:
        """Cheap credential check (no tokens billed)."""
        try:
            self.client.models.retrieve(self.model)
        except self._anthropic.AuthenticationError as e:
            raise AIError("Anthropic rejected that API key.") from e
        except self._anthropic.APIError as e:
            raise AIError(f"Couldn't reach the Anthropic API: {e}") from e

    def _json(self, system: str, user: str, schema: dict, effort: str = "medium") -> dict:
        a = self._anthropic
        try:
            resp = self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            )
        except a.AuthenticationError as e:
            raise AIError("Anthropic rejected the API key. Update it on the Settings tab.") from e
        except a.PermissionDeniedError as e:
            raise AIError(f"The Anthropic key can't use {self.model}: {e.message}") from e
        except a.RateLimitError as e:
            raise AIError("Anthropic rate limit reached. Try again in a minute.") from e
        except a.APIStatusError as e:
            raise AIError(f"Anthropic API error ({e.status_code}): {e.message}") from e
        except a.APIConnectionError as e:
            raise AIError("Couldn't reach the Anthropic API. Check the internet connection.") from e
        self.calls += 1
        if resp.stop_reason == "refusal":
            raise AIError("The model declined this request.")
        if resp.stop_reason == "max_tokens":
            raise AIError("The model's answer was cut off.")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise AIError("The model returned malformed JSON.") from e

    def plan(self, description: str, offer: str = "", avoid: list[str] | None = None, found: list[str] | None = None) -> dict:
        parts = [f"Ideal lead description:\n{description.strip()}"]
        if offer.strip():
            parts.append(f"What the user sells:\n{offer.strip()}")
        if avoid:
            parts.append("Queries already used (avoid these):\n" + "\n".join(f"- {q}" for q in avoid))
        if found:
            parts.append("Channels already accepted (find more like these):\n" + "\n".join(f"- {t}" for t in found[:30]))
        plan = self._json(PLAN_SYSTEM, "\n\n".join(parts), PLAN_SCHEMA)
        plan["queries"] = [q.strip() for q in plan.get("queries", []) if q.strip()]
        plan["countries"] = [c.strip().upper() for c in plan.get("countries", []) if len(c.strip()) == 2]
        return plan

    def judge(self, description: str, offer: str, channels: list[dict]) -> dict[str, dict]:
        if not channels:
            return {}
        user = (f"Ideal lead description:\n{description.strip()}\n\n"
                + (f"What the user sells:\n{offer.strip()}\n\n" if offer.strip() else "")
                + "Channels:\n" + json.dumps(channels, ensure_ascii=False, indent=1))
        out = self._json(JUDGE_SYSTEM, user, JUDGE_SCHEMA)
        return {r["channel_id"]: r for r in out.get("results", [])}
