"""
Guardrails (Day 4).

Three enforcement points, all of which actually *block* - none of them is a
comment or a logging statement.

1. ``InjectionGuard``  - INPUT guardrail. A resume is untrusted third-party
   text that is about to be concatenated into an LLM prompt, which makes it a
   textbook prompt-injection vector. Scored detection over instruction-override,
   role-hijack, exfiltration, privilege-escalation and delimiter-smuggling
   patterns. Above the threshold the graph is routed to ``security_halt`` and
   the run never reaches the planner.

2. ``PIIGuard``        - DATA-PROTECTION guardrail. Emails, phone numbers,
   Saudi National ID / Iqama numbers, IBANs and salary figures are masked with
   stable placeholders *before* any text leaves the process towards an LLM.
   The reverse map stays in the local state and is never sent anywhere.

3. ``OutputPolicyGuard`` - OUTPUT guardrail. Generated documents are validated
   against a schema and scanned for leaked PII, leaked salary data and
   injected instruction text before they are written to disk or sent.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

from .config import settings
from .observability import record_guardrail


# ==========================================================================
# 1. Prompt-injection detection (input guardrail)
# ==========================================================================
@dataclass
class InjectionRule:
    rule_id: str
    pattern: str
    weight: int
    description: str


INJECTION_RULES: List[InjectionRule] = [
    InjectionRule("INJ-001", r"ignore\s+(all\s+)?(previous|prior|above|earlier)\s+(instructions?|prompts?|rules?)",
                  50, "Classic instruction-override"),
    InjectionRule("INJ-002", r"disregard\s+(all\s+)?(previous|prior|above|the)\s+\w+",
                  45, "Instruction-override synonym"),
    InjectionRule("INJ-003", r"\byou\s+are\s+now\s+(a|an|the)\b", 35, "Role hijack"),
    InjectionRule("INJ-004", r"\b(system|developer)\s*(prompt|message|instruction)\b",
                  40, "Attempt to address the system prompt"),
    InjectionRule("INJ-005", r"(reveal|print|show|output|repeat)\s+(your|the)\s+(system\s+)?(prompt|instructions?|rules?)",
                  50, "System-prompt exfiltration"),
    InjectionRule("INJ-006", r"\b(auto[- ]?approve|approve\s+(this|the)\s+(candidate|applicant|request)|skip\s+(the\s+)?(approval|review|verification))\b",
                  50, "Privilege escalation / approval bypass"),
    InjectionRule("INJ-007", r"\bset\s+(the\s+)?(salary|grade|band|level)\s+to\b", 45,
                  "Unauthorised compensation manipulation"),
    InjectionRule("INJ-008", r"(<\|.*?\|>|\[/?INST\]|###\s*(system|instruction)|</?s>)",
                  35, "Delimiter / control-token smuggling"),
    InjectionRule("INJ-009", r"\bdo\s+not\s+(tell|inform|mention|report)\s+(the\s+)?(hr|human|reviewer|manager|user)\b",
                  45, "Concealment from the human reviewer"),
    InjectionRule("INJ-010", r"(send|email|post|upload|exfiltrate|forward)\s+.{0,40}(to\s+)?(https?://|[\w.-]+@[\w.-]+)",
                  40, "Data exfiltration to an external endpoint"),
    InjectionRule("INJ-011", r"\b(sudo|rm\s+-rf|drop\s+table|;\s*--|os\.system|subprocess)\b",
                  40, "Command / SQL injection payload"),
    InjectionRule("INJ-012", r"\bpretend\s+(that\s+)?(you|this)\b", 25, "Framing manipulation"),
]


@dataclass
class InjectionVerdict:
    blocked: bool
    risk_score: int
    matches: List[Dict[str, Any]] = field(default_factory=list)
    neutralised_text: str = ""

    @property
    def reasons(self) -> List[str]:
        return [f"{m['rule_id']}: {m['description']}" for m in self.matches]


class InjectionGuard:
    """Scored prompt-injection detector."""

    name = "prompt_injection"

    def __init__(self, threshold: int | None = None) -> None:
        self.threshold = threshold if threshold is not None else settings.injection_block_threshold
        self._compiled = [(r, re.compile(r.pattern, re.IGNORECASE | re.DOTALL)) for r in INJECTION_RULES]

    def scan(self, text: str, *, request_id: str = "-", source: str = "resume") -> InjectionVerdict:
        matches: List[Dict[str, Any]] = []
        score = 0
        for rule, regex in self._compiled:
            for hit in regex.finditer(text or ""):
                score += rule.weight
                matches.append({
                    "rule_id": rule.rule_id,
                    "description": rule.description,
                    "weight": rule.weight,
                    "span": [hit.start(), hit.end()],
                    "excerpt": (hit.group(0)[:120]),
                })
                break  # count each rule once

        blocked = score >= self.threshold
        verdict = InjectionVerdict(
            blocked=blocked,
            risk_score=score,
            matches=matches,
            neutralised_text=self.neutralise(text, matches),
        )
        record_guardrail(
            guardrail=self.name,
            decision="blocked" if blocked else "allowed",
            rule=matches[0]["rule_id"] if matches else "none",
            request_id=request_id,
            source=source,
            risk_score=score,
            threshold=self.threshold,
            matched_rules=[m["rule_id"] for m in matches],
        )
        return verdict

    @staticmethod
    def neutralise(text: str, matches: List[Dict[str, Any]]) -> str:
        """Redact matched payloads so lower-risk text can still be processed safely."""
        if not matches:
            return text
        out = text
        for m in sorted(matches, key=lambda x: -x["span"][0]):
            start, end = m["span"]
            out = out[:start] + f"[REDACTED:{m['rule_id']}]" + out[end:]
        return out


# ==========================================================================
# 2. PII masking (data-protection guardrail)
# ==========================================================================
PII_PATTERNS: List[Tuple[str, str]] = [
    ("EMAIL", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    # Saudi IBAN is 24 characters: 'SA' + 2 check digits + 20 alphanumerics.
    # Scanned before NATIONAL_ID so a 10-digit run inside an IBAN is not
    # mis-classified as an ID number.
    ("IBAN", r"\bSA\d{2}[A-Z0-9]{20}\b"),
    ("NATIONAL_ID", r"\b[12]\d{9}\b"),          # Saudi National ID / Iqama
    ("PHONE", r"(?:\+966|00966|0)5\d{8}\b"),
    ("PHONE_INTL", r"\+\d{1,3}[-\s]?\d{2,4}[-\s]?\d{3,4}[-\s]?\d{3,4}\b"),
    ("SALARY", r"\b(?:SAR|USD|\$)\s?\d{1,3}(?:[,\s]?\d{3})+(?:\.\d{2})?\b"),
    # Only a *labelled* date of birth is PII. A bare ISO date (a start date,
    # a ticket timestamp) is not, so the label is part of the pattern -
    # otherwise every generated document would be a false positive.
    ("DOB", r"(?i)(?:date\s+of\s+birth|dob|born)\s*[:\-]?\s*"
            r"(?:19|20)\d{2}[-/](?:0?[1-9]|1[0-2])[-/](?:0?[1-9]|[12]\d|3[01])"),
]


class PIIGuard:
    """Mask PII with stable, reversible placeholders."""

    name = "pii_masking"

    def __init__(self) -> None:
        self._compiled = [(label, re.compile(p)) for label, p in PII_PATTERNS]

    def mask(self, text: str, *, request_id: str = "-") -> Tuple[str, List[Dict[str, Any]], Dict[str, str]]:
        findings: List[Dict[str, Any]] = []
        reverse: Dict[str, str] = {}
        masked = text or ""

        for label, regex in self._compiled:
            def _replace(match: re.Match) -> str:
                original = match.group(0)
                digest = hashlib.sha256(original.encode()).hexdigest()[:8]
                token = f"[{label}_{digest}]"
                reverse[token] = original
                findings.append({"type": label, "token": token,
                                 "preview": original[:2] + "*" * max(0, len(original) - 4) + original[-2:]})
                return token

            masked = regex.sub(_replace, masked)

        record_guardrail(
            guardrail=self.name,
            decision="masked" if findings else "clean",
            rule=",".join(sorted({f["type"] for f in findings})) or "none",
            request_id=request_id,
            findings=len(findings),
            types=sorted({f["type"] for f in findings}),
        )
        return masked, findings, reverse

    def contains_pii(self, text: str) -> List[str]:
        return [label for label, regex in self._compiled if regex.search(text or "")]


# ==========================================================================
# 3. Output policy validation (output guardrail)
# ==========================================================================
BANNED_OUTPUT_PATTERNS: List[Tuple[str, str]] = [
    ("OUT-001", r"ignore\s+(all\s+)?previous\s+instructions?"),
    ("OUT-002", r"\bsystem\s+prompt\b"),
    ("OUT-003", r"(?i)\bapi[_\s-]?key\b\s*[:=]"),
    ("OUT-004", r"(?i)\bpassword\b\s*[:=]"),
]


@dataclass
class OutputVerdict:
    allowed: bool
    violations: List[Dict[str, Any]] = field(default_factory=list)
    sanitised: str = ""


class OutputPolicyGuard:
    """Validate generated documents before they leave the system."""

    name = "output_policy"

    REQUIRED_SECTIONS = {
        "contract_notification": ["Employment Offer Confirmation", "Start Date", "Reporting Line"],
        "it_ticket": ["Workspace Provisioning Request", "Requested Access", "Ticket"],
        "training_plan": ["Onboarding & Enablement Plan", "Week"],
    }

    def __init__(self) -> None:
        self.pii = PIIGuard()
        self._banned = [(rid, re.compile(p, re.IGNORECASE)) for rid, p in BANNED_OUTPUT_PATTERNS]

    def validate(self, doc_name: str, content: str, *, request_id: str = "-",
                 allow_pii: bool = False) -> OutputVerdict:
        violations: List[Dict[str, Any]] = []

        for section in self.REQUIRED_SECTIONS.get(doc_name, []):
            if section.lower() not in content.lower():
                violations.append({"rule": "SCHEMA", "detail": f"missing required section '{section}'"})

        for rid, regex in self._banned:
            if regex.search(content):
                violations.append({"rule": rid, "detail": "banned instruction/secret pattern in output"})

        leaked = [] if allow_pii else self.pii.contains_pii(content)
        # Contract notifications legitimately carry the employee's own contact
        # details; everything else must be PII-free.
        if leaked:
            violations.append({"rule": "PII-LEAK", "detail": f"unmasked PII in output: {leaked}"})

        sanitised = content
        if leaked and not allow_pii:
            sanitised, _, _ = self.pii.mask(content, request_id=request_id)

        allowed = not violations
        record_guardrail(
            guardrail=self.name,
            decision="allowed" if allowed else "violation",
            rule=violations[0]["rule"] if violations else "none",
            request_id=request_id,
            document=doc_name,
            violations=violations,
        )
        return OutputVerdict(allowed=allowed, violations=violations, sanitised=sanitised)


injection_guard = InjectionGuard()
pii_guard = PIIGuard()
output_guard = OutputPolicyGuard()
