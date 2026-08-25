"""Deterministic Escalator logic, with one drafting call to Gemini.

This module is the only place the Escalator touches Firestore and the only
place in this agent that calls a model.

The record of truth is `assertions`: an ordered list in which every entry
pairs a statement with the source it came from — a claim field, a statute
rule in `statutes.rules`, a pure computation over those, a dated imagery
artifact, or an Assessor finding with the `artifact_ids` it was drawn from.
Nothing enters that list that was not read out of Firestore or computed by
the statute module first (CLAUDE.md Rule 1).

Gemini's only job is to format those assertions into prose (Rule 2). It
never computes a date, a duration, or a citation. Because a prose narrative
and a sourced fact list are two representations of the same complaint and
can disagree, the draft is validated against the assertions before it is
stored: it may not contain a currency figure, may not cite a statute
section the claim does not carry, and may not contain a calendar date that
does not appear in the assertions. A draft that fabricates is rejected
rather than filed (Rule 3).

Clients are passed as arguments (never constructed here) so tests can pass
fakes with no network access and no GCP or Vertex AI credential.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

from google.api_core.exceptions import AlreadyExists
from google.cloud.firestore_v1.base_query import FieldFilter

from statutes.rules import compute_deadline, get_rule

logger = logging.getLogger("prothesmia.escalator")

CLAIMS_COLLECTION = "claims"
BREACHES_COLLECTION = "breaches"
FINDINGS_COLLECTION = "findings"
ARTIFACTS_COLLECTION = "artifacts"
ESCALATIONS_COLLECTION = "escalations"
GEMINI_MODEL = "gemini-3.5-flash"

# Reference only — the Escalator is triggered by a push subscription bound
# to this topic (POST /tasks/escalate); it does not publish to it. The
# subscription is created outside this repo (see agents/main.py docstring).
CLOCK_BREACH_TOPIC = "clock.breach"

# TODO(verify): confirm whether the Florida Department of Financial Services
# accepts machine-filed complaints or only a web form. Until verified, the
# Escalator only drafts — a human reviews and files by hand.
FILING_NOTE = (
    "TODO(verify): Florida DFS filing channel (machine-filable API vs. "
    "web-form only) has not been confirmed. This complaint is a draft, one "
    "click from filing, pending human review — it is never auto-filed."
)

_CURRENCY_PATTERNS = [
    re.compile(r"\$\s?\d"),
    re.compile(r"\b\d{1,3}(,\d{3})+(\.\d{2})?\b"),
    re.compile(r"\bUSD\b", re.IGNORECASE),
    re.compile(r"\bdollars?\b", re.IGNORECASE),
    re.compile(r"\bcents?\b", re.IGNORECASE),
]

_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
# Matches the section number in a citation like `Fla. Stat. §627.70131(7)(a)`
# — the numeric run stops at the first subsection paren.
_STATUTE_SECTION_RE = re.compile(r"§\s*([0-9][0-9.]*)")


@dataclass
class EscalationOutcome:
    claim_id: str
    drafted: bool
    citation: str | None = None
    assertion_count: int = 0
    finding_ids: list[str] | None = None


def _to_date(value: object) -> date:
    """Coerce a Firestore-stored value into a plain calendar date."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date()
    if isinstance(value, date):
        return value
    raise TypeError(f"expected datetime/date, got {type(value)!r}")


def _as_midnight_utc(value: date) -> datetime:
    return datetime.combine(value, datetime.min.time(), tzinfo=timezone.utc)


def _contains_currency(text: str) -> bool:
    return any(pattern.search(text) for pattern in _CURRENCY_PATTERNS)


def _section_numbers(citation: str) -> set[str]:
    return {match.rstrip(".") for match in _STATUTE_SECTION_RE.findall(citation)}


def _load_findings(db, claim_id: str) -> list[tuple[str, dict]]:
    """Every finding recorded for this claim, oldest document ID first.

    Queried by `claim_id` rather than read at `findings/{claim_id}:finding`
    so a claim that later carries more than one assessment escalates with
    all of them cited, not just the first.
    """
    query = db.collection(FINDINGS_COLLECTION).where(
        filter=FieldFilter("claim_id", "==", claim_id)
    )
    findings = [(doc.id, doc.to_dict() or {}) for doc in query.stream()]
    findings.sort(key=lambda pair: pair[0])
    return findings


def _artifact_assertion(db, claim_id: str, artifact_id: str) -> dict:
    """One dated-imagery assertion, sourced to the artifact record.

    An artifact a finding names but that cannot be read is a hard failure:
    citing imagery we cannot point at is exactly the fabrication Rule 1
    forbids.
    """
    snap = db.collection(ARTIFACTS_COLLECTION).document(artifact_id).get()
    if not snap.exists:
        logger.error(
            "escalator.artifact_not_found",
            extra={"claim_id": claim_id, "artifact_id": artifact_id},
        )
        raise ValueError(
            f"finding cites artifact {artifact_id}, which does not exist; "
            "refusing to cite imagery that cannot be produced"
        )
    artifact = snap.to_dict() or {}
    capture_date_raw = artifact.get("capture_date")
    if capture_date_raw is None:
        logger.error(
            "escalator.artifact_missing_capture_date",
            extra={"claim_id": claim_id, "artifact_id": artifact_id},
        )
        raise ValueError(
            f"artifact {artifact_id} has no capture_date; imagery without a "
            "capture date cannot be cited"
        )
    capture_date = _to_date(capture_date_raw)
    label = artifact.get("label")
    return {
        "statement": (
            f"Aerial imagery of the parcel labelled '{label}' was captured "
            f"{capture_date.isoformat()}."
        ),
        "source": {
            "kind": "artifact",
            "document": f"{ARTIFACTS_COLLECTION}/{artifact_id}",
            "artifact_id": artifact_id,
            "label": label,
            "capture_date": capture_date.isoformat(),
            "source_url": artifact.get("source_url"),
            "gcs_uri": artifact.get("gcs_uri"),
            "sha256": artifact.get("sha256"),
        },
    }


def _build_assertions(
    db,
    *,
    claim_id: str,
    claim_data: dict,
    rule,
    notice_at: date,
    tolled_days: int,
    deadline_at: date,
    escalated_at: date,
    days_elapsed_past_deadline: int,
    findings: list[tuple[str, dict]],
) -> tuple[list[dict], list[str], list[str]]:
    """Assemble the complaint's fact record. Every entry carries its source."""
    claim_doc = f"{CLAIMS_COLLECTION}/{claim_id}"
    breach_doc = f"{BREACHES_COLLECTION}/{claim_id}:breach"
    assertions: list[dict] = []

    # CLAUDE.md §7: a complaint drafted off a constructed fixture says so,
    # first, before it says anything else.
    if claim_data.get("constructed"):
        assertions.append(
            {
                "statement": (
                    "This claim file is a constructed demonstration fixture, "
                    "not the file of a real policyholder. The statute cited "
                    "below, the FEMA declaration, and the aerial imagery are "
                    "real."
                ),
                "source": {
                    "kind": "claim_field",
                    "document": claim_doc,
                    "field": "constructed",
                    "value": True,
                },
            }
        )

    assertions.append(
        {
            "statement": (
                f"The statutory trigger — {rule.trigger} — occurred on "
                f"{notice_at.isoformat()}."
            ),
            "source": {
                "kind": "claim_field",
                "document": claim_doc,
                "field": "notice_at",
                "value": notice_at.isoformat(),
            },
        }
    )

    statute_statement = (
        f"{rule.citation} requires the insurer to {rule.duty} within "
        f"{rule.days} days of the date on which {rule.trigger}."
    )
    statute_source = {
        "kind": "statute",
        "module": "statutes.rules",
        "rule_id": rule.rule_id,
        "citation": rule.citation,
        "days": rule.days,
        "trigger": rule.trigger,
        "duty": rule.duty,
        # The rule_id is the claim's own, not a default chosen here.
        "rule_id_from": {"document": claim_doc, "field": "rule_id"},
    }
    if rule.superseded_by:
        statute_statement += (
            " This claim is evaluated under the version of the statute in "
            "force at the time of loss; that version has since been "
            f"superseded by {get_rule(rule.superseded_by).citation}."
        )
        statute_source["superseded_by"] = rule.superseded_by
    assertions.append({"statement": statute_statement, "source": statute_source})

    # Tolling is stated either way. A complaint that is silent on tolling
    # invites the carrier's first and most obvious answer (CLAUDE.md §6).
    if tolled_days:
        tolling_statement = (
            f"The claim carries {tolled_days} tolled day(s), which extend the "
            "statutory deadline by that many days. The deadline stated below "
            "already accounts for them."
        )
    else:
        tolling_statement = (
            "No tolled days are recorded on this claim, so the statutory "
            "window ran uninterrupted from the trigger date."
        )
    assertions.append(
        {
            "statement": tolling_statement,
            "source": {
                "kind": "claim_field",
                "document": claim_doc,
                "field": "tolled_days",
                "value": tolled_days,
            },
        }
    )

    assertions.append(
        {
            "statement": f"The statutory deadline was {deadline_at.isoformat()}.",
            "source": {
                "kind": "computation",
                "function": "statutes.rules.compute_deadline",
                "inputs": {
                    "notice_at": notice_at.isoformat(),
                    "rule_id": rule.rule_id,
                    "tolled_days": tolled_days,
                },
                "result": deadline_at.isoformat(),
                "derived_from": [claim_doc],
            },
        }
    )

    assertions.append(
        {
            "statement": (
                f"As of {escalated_at.isoformat()}, "
                f"{days_elapsed_past_deadline} day(s) had elapsed past the "
                "statutory deadline with the claim still recorded as open and "
                f"the insurer's duty to {rule.duty} unmet."
            ),
            "source": {
                "kind": "computation",
                "function": "escalator.service.run_escalation",
                "inputs": {
                    "deadline_at": deadline_at.isoformat(),
                    "as_of": escalated_at.isoformat(),
                },
                "result": days_elapsed_past_deadline,
                "derived_from": [breach_doc],
            },
        }
    )

    finding_ids: list[str] = []
    artifact_ids: list[str] = []
    for finding_id, finding in findings:
        finding_ids.append(finding_id)
        finding_doc = f"{FINDINGS_COLLECTION}/{finding_id}"
        finding_artifact_ids = list(finding.get("artifact_ids") or [])

        for artifact_id in finding_artifact_ids:
            if artifact_id in artifact_ids:
                continue
            artifact_ids.append(artifact_id)
            assertions.append(_artifact_assertion(db, claim_id, artifact_id))

        for observation in finding.get("observations") or []:
            feature = observation.get("feature")
            description = observation.get("description")
            confidence = observation.get("confidence")
            assertions.append(
                {
                    "statement": (
                        f"Observed in that imagery — {feature}: {description} "
                        f"(model confidence {confidence})."
                    ),
                    "source": {
                        "kind": "finding",
                        "document": finding_doc,
                        "finding_id": finding_id,
                        "artifact_ids": finding_artifact_ids,
                        "feature": feature,
                        "confidence": confidence,
                        "model": finding.get("model"),
                    },
                }
            )

        if finding.get("insufficient_evidence"):
            assertions.append(
                {
                    "statement": (
                        "The imagery was insufficient to support a confident "
                        "observation: "
                        f"{finding.get('insufficient_evidence_reason')}"
                    ),
                    "source": {
                        "kind": "finding",
                        "document": finding_doc,
                        "finding_id": finding_id,
                        "artifact_ids": finding_artifact_ids,
                        "insufficient_evidence": True,
                        "model": finding.get("model"),
                    },
                }
            )

    if not findings:
        assertions.append(
            {
                "statement": (
                    "No imagery assessment has been recorded for this claim, "
                    "so this complaint rests on the statutory deadline "
                    "arithmetic alone."
                ),
                "source": {
                    "kind": "absence",
                    "collection": FINDINGS_COLLECTION,
                    "query": f"claim_id == {claim_id}",
                    "matches": 0,
                },
            }
        )

    return assertions, finding_ids, artifact_ids


def _assert_no_currency_in_assertions(assertions: list[dict], claim_id: str) -> None:
    """Rule 3 guard on the sourced record itself, not just the prose.

    Only `statement` is scanned: source values are machine metadata we
    assembled (URLs, hashes, bounding coordinates) and a bbox in a source
    URL trips the thousands-separator pattern on its own.
    """
    for assertion in assertions:
        if _contains_currency(assertion["statement"]):
            logger.error(
                "escalator.assertion_rejected_currency",
                extra={"claim_id": claim_id},
            )
            raise ValueError(
                "sourced assertion contains a currency figure; refusing to "
                "assemble a complaint that asserts a valuation "
                "(CLAUDE.md Rule 3)"
            )


def _build_prompt(*, citation: str, duty: str, assertions: list[dict]) -> str:
    numbered = "\n".join(
        f"{index}. {assertion['statement']}"
        for index, assertion in enumerate(assertions, start=1)
    )
    return (
        "You are drafting a complaint to the Florida Department of Financial "
        "Services on behalf of a policyholder whose insurer has missed a "
        "statutory deadline on a claim.\n\n"
        "Below is the complete verified fact record for this claim. Every "
        "line was read from the claim file, computed by a deterministic "
        "statute module, or observed in dated aerial imagery.\n\n"
        f"{numbered}\n\n"
        "Write the complaint narrative as three to four short paragraphs.\n\n"
        "Binding rules:\n"
        "- Use ONLY the numbered facts above. Do not add, calculate, "
        "estimate, or infer any date, duration, statute number, or fact that "
        "does not appear above.\n"
        f"- Cite the statute exactly as {citation}. Cite no other statute.\n"
        "- Write every date exactly as it appears above, in YYYY-MM-DD form.\n"
        "- Do NOT state, imply, or estimate any dollar figure, damage "
        "valuation, repair cost, or settlement amount. None is provided and "
        "none may appear anywhere in your output.\n"
        "- Report imagery observations as observations, with the stated "
        "confidence. Do not convert them into a conclusion about what the "
        "insurer owes.\n"
        f"- State plainly that the insurer's duty to {duty} was not met by "
        "the deadline, and request that the Department investigate.\n"
        "- If a fact above states that this claim file is a constructed "
        "demonstration fixture, say so in the opening sentence."
    )


def _validate_drafted_text(
    drafted_text: str, *, claim_id: str, citation: str, allowed_dates: set[str]
) -> None:
    """Reject a draft that contradicts or outruns the sourced assertions.

    Fabrication is what fails loudly here — a currency figure, a statute
    section the claim does not carry, a date nobody sourced. Omission is
    not policed: a narrative that leaves a fact out is still honest, and
    the assertions remain the record either way.
    """
    if not drafted_text or not drafted_text.strip():
        logger.error("escalator.drafted_text_empty", extra={"claim_id": claim_id})
        raise ValueError("drafted complaint text is empty")

    if _contains_currency(drafted_text):
        logger.error(
            "escalator.drafted_text_rejected_currency",
            extra={"claim_id": claim_id},
        )
        raise ValueError(
            "drafted complaint text contains a currency figure; refusing to "
            "store or file it (CLAUDE.md Rule 3)"
        )

    if citation not in drafted_text:
        logger.error(
            "escalator.drafted_text_missing_citation",
            extra={"claim_id": claim_id},
        )
        raise ValueError("drafted complaint text is missing the statute citation")

    invented_sections = sorted(
        {section.rstrip(".") for section in _STATUTE_SECTION_RE.findall(drafted_text)}
        - _section_numbers(citation)
    )
    if invented_sections:
        logger.error(
            "escalator.drafted_text_unsourced_statute",
            extra={"claim_id": claim_id},
        )
        raise ValueError(
            "drafted complaint text cites statute section(s) not carried by "
            f"this claim: {invented_sections}"
        )

    invented_dates = sorted(set(_ISO_DATE_RE.findall(drafted_text)) - allowed_dates)
    if invented_dates:
        logger.error(
            "escalator.drafted_text_unsourced_date",
            extra={"claim_id": claim_id},
        )
        raise ValueError(
            "drafted complaint text contains date(s) absent from the sourced "
            f"assertions: {invented_dates}"
        )


def run_escalation(db, genai_client, claim_id: str) -> EscalationOutcome:
    """Draft a DFS complaint for a breached claim, exactly once.

    Idempotent under Pub/Sub's at-least-once delivery: if `escalations/
    {claim_id}:escalation` already exists, this returns immediately without
    calling the model a second time or re-touching the claim.
    """
    escalation_ref = db.collection(ESCALATIONS_COLLECTION).document(
        f"{claim_id}:escalation"
    )

    if escalation_ref.get().exists:
        logger.info("escalator.already_escalated", extra={"claim_id": claim_id})
        return EscalationOutcome(claim_id=claim_id, drafted=False)

    claim_snap = db.collection(CLAIMS_COLLECTION).document(claim_id).get()
    if not claim_snap.exists:
        logger.error("escalator.claim_not_found", extra={"claim_id": claim_id})
        raise ValueError(f"claim not found: {claim_id}")
    claim_data = claim_snap.to_dict()

    breach_snap = (
        db.collection(BREACHES_COLLECTION).document(f"{claim_id}:breach").get()
    )
    if not breach_snap.exists:
        logger.error("escalator.breach_not_found", extra={"claim_id": claim_id})
        raise ValueError(f"breach record not found: {claim_id}")
    breach_data = breach_snap.to_dict()

    rule_id = claim_data.get("rule_id")
    notice_at_raw = claim_data.get("notice_at")
    if not rule_id or notice_at_raw is None:
        logger.error("escalator.claim_missing_fields", extra={"claim_id": claim_id})
        raise ValueError(f"claim missing rule_id/notice_at: {claim_id}")
    notice_at = _to_date(notice_at_raw)
    tolled_days = int(claim_data.get("tolled_days", 0) or 0)
    rule = get_rule(rule_id)

    breach_rule_id = breach_data.get("rule_id")
    if breach_rule_id and breach_rule_id != rule_id:
        logger.error("escalator.rule_id_mismatch", extra={"claim_id": claim_id})
        raise ValueError(
            f"claim {claim_id} carries rule_id {rule_id!r} but the breach was "
            f"detected under {breach_rule_id!r}; refusing to draft under a "
            "statute the breach was not evaluated against"
        )

    deadline_at_raw = breach_data.get("deadline_at")
    escalated_at_raw = breach_data.get("escalated_at")
    if deadline_at_raw is None or escalated_at_raw is None:
        logger.error("escalator.breach_missing_fields", extra={"claim_id": claim_id})
        raise ValueError(
            f"breach record missing deadline/escalated_at: {claim_id}"
        )
    deadline_at = _to_date(deadline_at_raw)
    escalated_at = _to_date(escalated_at_raw)

    # The breach record's deadline must reproduce from the claim's own
    # notice date, rule, and tolling. If it does not, one of the two moved
    # after the breach was recorded — most likely tolling was applied late
    # — and asserting a breach that is actually tolled is the single most
    # damaging output this product can produce (CLAUDE.md §6).
    recomputed_deadline = compute_deadline(notice_at, rule_id, tolled_days)
    if recomputed_deadline != deadline_at:
        logger.error("escalator.deadline_mismatch", extra={"claim_id": claim_id})
        raise ValueError(
            f"breach record deadline {deadline_at.isoformat()} does not "
            f"reproduce from the claim: {rule_id} over {rule.days} days from "
            f"{notice_at.isoformat()} with {tolled_days} tolled day(s) gives "
            f"{recomputed_deadline.isoformat()}"
        )

    days_elapsed_past_deadline = (escalated_at - deadline_at).days
    if days_elapsed_past_deadline <= 0:
        logger.error("escalator.not_past_deadline", extra={"claim_id": claim_id})
        raise ValueError(
            f"claim {claim_id} is not past its deadline "
            f"({deadline_at.isoformat()}) as of {escalated_at.isoformat()}; "
            "refusing to draft a complaint asserting a breach"
        )

    findings = _load_findings(db, claim_id)
    assertions, finding_ids, artifact_ids = _build_assertions(
        db,
        claim_id=claim_id,
        claim_data=claim_data,
        rule=rule,
        notice_at=notice_at,
        tolled_days=tolled_days,
        deadline_at=deadline_at,
        escalated_at=escalated_at,
        days_elapsed_past_deadline=days_elapsed_past_deadline,
        findings=findings,
    )
    _assert_no_currency_in_assertions(assertions, claim_id)

    allowed_dates = set()
    for assertion in assertions:
        allowed_dates.update(_ISO_DATE_RE.findall(assertion["statement"]))

    prompt = _build_prompt(
        citation=rule.citation, duty=rule.duty, assertions=assertions
    )
    response = genai_client.models.generate_content(
        model=GEMINI_MODEL, contents=prompt
    )
    drafted_text = response.text
    _validate_drafted_text(
        drafted_text,
        claim_id=claim_id,
        citation=rule.citation,
        allowed_dates=allowed_dates,
    )

    payload = {
        "claim_id": claim_id,
        "rule_id": rule.rule_id,
        "citation": rule.citation,
        "duty": rule.duty,
        "statute_days": rule.days,
        "notice_at": _as_midnight_utc(notice_at),
        "tolled_days": tolled_days,
        "deadline_at": _as_midnight_utc(deadline_at),
        "escalated_at": _as_midnight_utc(escalated_at),
        "days_elapsed_past_deadline": days_elapsed_past_deadline,
        "assertions": assertions,
        "finding_ids": finding_ids,
        "artifact_ids": artifact_ids,
        "constructed": bool(claim_data.get("constructed", False)),
        "drafted_text": drafted_text,
        "model": GEMINI_MODEL,
        "approval_status": "pending_human_approval",
        "filing_note": FILING_NOTE,
        "drafted_at": datetime.now(timezone.utc),
    }
    try:
        escalation_ref.create(payload)
    except AlreadyExists:
        logger.info("escalator.already_escalated", extra={"claim_id": claim_id})
        return EscalationOutcome(claim_id=claim_id, drafted=False)

    db.collection(CLAIMS_COLLECTION).document(claim_id).update(
        {"status": "escalated"}
    )

    logger.info(
        "escalator.escalation_drafted",
        extra={
            "claim_id": claim_id,
            "assertion_count": len(assertions),
            "finding_count": len(finding_ids),
            "artifact_count": len(artifact_ids),
        },
    )
    return EscalationOutcome(
        claim_id=claim_id,
        drafted=True,
        citation=rule.citation,
        assertion_count=len(assertions),
        finding_ids=finding_ids,
    )
