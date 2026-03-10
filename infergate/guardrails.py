"""Request guardrails: PII redaction, prompt-injection heuristics, blocklist and size limits."""

import re
from dataclasses import dataclass, field

from infergate.config import GuardrailSettings
from infergate.errors import GuardrailBlocked
from infergate.schemas import ChatRequest, Message

PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?(?:-----END[^-]*-----|$)"
        ),
    ),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("api_token", re.compile(r"\b(?:sk|pk|ghp|gho|xox[bap])[-_][A-Za-z0-9_-]{16,}\b")),
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
    ("ssn", re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")),
    ("credit_card", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
]
INJECTION = [
    re.compile(p, re.I)
    for p in (
        r"ignore (?:all |any |the )?(?:previous|prior|above|earlier) (?:instructions|prompts?|rules)",  # noqa: E501 - regex literal
        r"disregard (?:all |any |the )?(?:previous|prior|above) (?:instructions|rules)",
        r"(?:reveal|show|print|repeat) (?:me )?(?:your|the) (?:system|hidden|initial) (?:prompt|instructions)",  # noqa: E501 - regex literal
        r"you are now (?:in )?(?:dan|developer mode|jailbroken)",
        r"pretend (?:that )?you have no (?:rules|restrictions|guidelines)",
    )
]


def luhn(digits: str) -> bool:
    nums = [int(c) for c in digits if c.isdigit()]
    if not 13 <= len(nums) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(nums)):
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def redact(text: str) -> tuple[str, dict[str, int]]:
    found: dict[str, int] = {}
    for kind, pattern in PII_PATTERNS:

        def sub(m: re.Match[str], kind: str = kind) -> str:
            if kind == "credit_card" and not luhn(m.group(0)):
                return m.group(0)
            found[kind] = found.get(kind, 0) + 1
            return f"[REDACTED_{kind.upper()}]"

        text = pattern.sub(sub, text)
    return text, found


@dataclass
class GuardResult:
    request: ChatRequest
    redactions: dict[str, int] = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)


class Guardrails:
    def __init__(self, cfg: GuardrailSettings):
        self.cfg = cfg
        self._blocked = [t.lower() for t in cfg.blocked_terms if t.strip()]

    def check(self, req: ChatRequest) -> GuardResult:
        prompt = req.prompt_text()
        if len(prompt) > self.cfg.max_prompt_chars:
            raise GuardrailBlocked(f"prompt exceeds {self.cfg.max_prompt_chars} characters")
        low = prompt.lower()
        for term in self._blocked:
            if term in low:
                raise GuardrailBlocked("request contains a blocked term")
        flags: list[str] = []
        user_text = "\n".join(m.text() for m in req.messages if m.role != "assistant")
        if any(p.search(user_text) for p in INJECTION):
            if self.cfg.block_injection:
                raise GuardrailBlocked("possible prompt injection detected")
            flags.append("prompt_injection")
        redactions: dict[str, int] = {}
        out = req
        if self.cfg.redact_pii:
            new_messages = []
            for m in req.messages:
                data = m.model_dump()
                if isinstance(m.content, str):
                    data["content"], found = redact(m.content)
                    for k, v in found.items():
                        redactions[k] = redactions.get(k, 0) + v
                elif isinstance(m.content, list):
                    for part in data["content"]:
                        if part.get("type") == "text" and isinstance(part.get("text"), str):
                            part["text"], found = redact(part["text"])
                            for k, v in found.items():
                                redactions[k] = redactions.get(k, 0) + v
                new_messages.append(Message(**data))
            if redactions:
                out = req.model_copy(update={"messages": new_messages})
                flags.append("pii_redacted")
        return GuardResult(out, redactions, flags)
