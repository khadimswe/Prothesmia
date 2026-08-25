"""Tests for escalator.service.run_escalation against in-memory fakes.

Two things are under test here. The first is the sourced record: every
assertion in a drafted complaint must carry the source it came from — the
claim field, the statute rule, the pure computation, the dated imagery
artifact, or the Assessor finding with its `artifact_ids`. The second is
the guard between that record and the prose Gemini writes from it: a draft
that invents a date, cites a statute the claim does not carry, or names a
dollar figure is rejected rather than stored (CLAUDE.md Rules 1 and 3).

Deadlines are never hand-typed here. They are derived with
`statutes.rules.compute_deadline` from the claim's own notice date, rule,
and tolling, exactly as `scripts/seed.py` does.
"""

import re
from datetime import date, datetime, timezone

import pytest

from escalator.service import run_escalation
from statutes.rules import compute_deadline, get_rule
from tests.fakes import FakeFirestoreClient, FakeGenAIClient

RULE_7A = get_rule("FL-627.70131-7a")
RULE_1A = get_rule("FL-627.70131-1a")
RULE_7A_V2021 = get_rule("FL-627.70131-7a-v2021")

NOTICE_AT = date(2026, 6, 25)
DEADLINE_AT = compute_deadline(NOTICE_AT, RULE_7A.rule_id)
ESCALATED_AT = date(2026, 8, 28)

CAPTURE_PRE = date(2024, 10, 2)
CAPTURE_POST = date(2024, 10, 13)

_CURRENCY_KEY_WORDS = (
    "amount",
    "cost",
    "damage",
    "dollar",
    "estimate",
    "payout",
    "settlement",
    "usd",
    "valuation",
    "value",
)


def _utc(value: date) -> datetime:
    return datetime.combine(value, datetime.min.time(), tzinfo=timezone.utc)


def _seed_claim(
    db, claim_id, *, rule_id=RULE_7A.rule_id, notice_at=NOTICE_AT, **fields
):
    db.collections.setdefault("claims", {})[claim_id] = {
        "claim_id": claim_id,
        "status": "open",
        "rule_id": rule_id,
        "notice_at": _utc(notice_at),
        "tolled_days": 0,
        "constructed": True,
        **fields,
    }


def _seed_breach(
    db,
    claim_id,
    *,
    rule_id=RULE_7A.rule_id,
    notice_at=NOTICE_AT,
    tolled_days=0,
    escalated_at=ESCALATED_AT,
    deadline_at=None,
):
    """Write the breach record the Clock would have written for this claim."""
    deadline = deadline_at or compute_deadline(notice_at, rule_id, tolled_days)
    db.collections.setdefault("breaches", {})[f"{claim_id}:breach"] = {
        "claim_id": claim_id,
        "rule_id": rule_id,
        "citation": get_rule(rule_id).citation,
        "deadline_at": _utc(deadline),
        "escalated_at": _utc(escalated_at),
    }
    return deadline


def _seed_finding(db, claim_id, *, artifact_ids, observations, **fields):
    db.collections.setdefault("findings", {})[f"{claim_id}:finding"] = {
        "claim_id": claim_id,
        "parcel_id": "TODO(verify)",
        "artifact_ids": list(artifact_ids),
        "model": "gemini-3.5-flash",
        "observations": list(observations),
        "insufficient_evidence": False,
        "insufficient_evidence_reason": None,
        **fields,
    }


def _seed_artifacts(db, claim_id):
    artifacts = db.collections.setdefault("artifacts", {})
    for label, capture_date in (("pre", CAPTURE_PRE), ("post", CAPTURE_POST)):
        artifacts[f"{claim_id}:{label}"] = {
            "claim_id": claim_id,
            "label": label,
            "capture_date": _utc(capture_date),
            "source_url": "https://example.invalid/cog.tif",
            "gcs_uri": f"gs://bucket/assessor/{claim_id}/{label}.jpg",
            "sha256": "0" * 64,
        }
    return [f"{claim_id}:pre", f"{claim_id}:post"]


def _clean_draft(rule=RULE_7A, *, dates=(NOTICE_AT, DEADLINE_AT, ESCALATED_AT)):
    """A draft that respects every guard: sourced dates only, one statute,
    no currency."""
    notice, deadline, as_of = (d.isoformat() for d in dates)
    return (
        "This complaint concerns a constructed demonstration claim file. "
        f"The insurer received notice of the claim on {notice}. "
        f"{rule.citation} requires the insurer to {rule.duty} within the "
        f"statutory window, which closed on {deadline}. As of {as_of} the "
        "insurer had neither met that duty nor recorded any response. The "
        "Department is asked to investigate."
    )


def _escalation(db, claim_id):
    return db.collections["escalations"][f"{claim_id}:escalation"]


def _assertions_by_kind(escalation, kind):
    return [a for a in escalation["assertions"] if a["source"]["kind"] == kind]


# --------------------------------------------------------------------------
# The happy path and the sourced record
# --------------------------------------------------------------------------


def test_escalation_drafts_complaint_and_marks_claim_escalated():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    outcome = run_escalation(db, genai_client, "clm-001")

    assert outcome.drafted is True
    assert outcome.citation == RULE_7A.citation
    row = _escalation(db, "clm-001")
    assert row["rule_id"] == RULE_7A.rule_id
    assert row["citation"] == RULE_7A.citation
    assert row["duty"] == RULE_7A.duty
    assert row["deadline_at"] == _utc(DEADLINE_AT)
    assert row["days_elapsed_past_deadline"] == (ESCALATED_AT - DEADLINE_AT).days
    assert RULE_7A.citation in row["drafted_text"]
    assert row["approval_status"] == "pending_human_approval"
    assert "TODO(verify)" in row["filing_note"]
    assert db.collections["claims"]["clm-001"]["status"] == "escalated"
    assert len(genai_client.models.calls) == 1


def test_every_assertion_carries_a_source():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    artifact_ids = _seed_artifacts(db, "clm-001")
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")
    _seed_finding(
        db,
        "clm-001",
        artifact_ids=artifact_ids,
        observations=[
            {
                "feature": "roof covering",
                "description": "displaced over the southeast elevation",
                "confidence": 0.82,
            }
        ],
    )

    outcome = run_escalation(db, genai_client, "clm-001")
    assertions = _escalation(db, "clm-001")["assertions"]

    assert assertions
    assert outcome.assertion_count == len(assertions)
    known_kinds = {
        "claim_field",
        "statute",
        "computation",
        "artifact",
        "finding",
        "absence",
    }
    for assertion in assertions:
        assert assertion["statement"].strip()
        source = assertion["source"]
        assert isinstance(source, dict)
        assert source["kind"] in known_kinds
        # A source must actually point somewhere, not just name a category.
        assert len(source) > 1


# The locator every kind of source must produce, and produce non-empty. A
# source that names its kind and then points at `None` is worse than no
# source at all: it reads as provenance in the stored record and resolves
# to nothing when a regulator follows it (CLAUDE.md Rule 1).
_REQUIRED_LOCATORS = {
    "claim_field": ("document", "field"),
    "statute": ("module", "rule_id", "citation"),
    "computation": ("function", "derived_from"),
    "artifact": ("document", "artifact_id", "capture_date"),
    "finding": ("document", "finding_id"),
    "absence": ("collection", "query"),
}


def _check_sources_resolve(assertions):
    assert assertions
    for assertion in assertions:
        assert assertion["statement"].strip()
        source = assertion["source"]
        kind = source["kind"]
        assert kind in _REQUIRED_LOCATORS, f"unknown source kind {kind!r}"

        for key in _REQUIRED_LOCATORS[kind]:
            assert key in source, f"{kind} source is missing {key!r}"
            value = source[key]
            assert value is not None, f"{kind} source has {key}=None"
            if isinstance(value, str):
                assert value.strip(), f"{kind} source has an empty {key}"
            if isinstance(value, (list, tuple)):
                assert value, f"{kind} source has an empty {key}"
                assert all(
                    isinstance(item, str) and item.strip() for item in value
                ), f"{kind} source has a blank entry in {key}"

        # A document locator is a Firestore path, not a bare ID: it has to
        # be followable back to the collection it was read from.
        document = source.get("document")
        if document is not None:
            collection, _, doc_id = document.partition("/")
            assert collection and doc_id, f"unfollowable document {document!r}"

        # Imagery is the one kind whose statement asserts something a
        # reader will want to look at, so it must carry a retrievable
        # pointer, not only a document path.
        if kind == "artifact":
            assert (source.get("source_url") or "").strip() or (
                source.get("gcs_uri") or ""
            ).strip(), "artifact source carries neither source_url nor gcs_uri"


def test_stored_assertions_all_carry_a_non_empty_source():
    """Every assertion persisted on the escalation resolves to a source.

    Run twice over the same claim shape — once with imagery and a finding,
    once with neither — because the `absence` assertion only appears on the
    second, and it is a source like any other.
    """
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    artifact_ids = _seed_artifacts(db, "clm-001")
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")
    _seed_finding(
        db,
        "clm-001",
        artifact_ids=artifact_ids,
        observations=[
            {
                "feature": "roof covering",
                "description": "displaced over the southeast elevation",
                "confidence": 0.82,
            }
        ],
    )

    run_escalation(db, genai_client, "clm-001")
    sourced = _escalation(db, "clm-001")["assertions"]
    _check_sources_resolve(sourced)
    assert {a["source"]["kind"] for a in sourced} >= {
        "claim_field",
        "statute",
        "computation",
        "artifact",
        "finding",
    }

    bare_db = FakeFirestoreClient()
    _seed_claim(bare_db, "clm-002")
    _seed_breach(bare_db, "clm-002")

    run_escalation(bare_db, FakeGenAIClient(response_text=_clean_draft()), "clm-002")
    bare = _escalation(bare_db, "clm-002")["assertions"]
    _check_sources_resolve(bare)
    assert "absence" in {a["source"]["kind"] for a in bare}


def test_assertions_cite_the_statute_rule_id_trigger_date_and_days_past():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    run_escalation(db, genai_client, "clm-001")
    escalation = _escalation(db, "clm-001")

    (statute,) = _assertions_by_kind(escalation, "statute")
    assert statute["source"]["rule_id"] == RULE_7A.rule_id
    assert statute["source"]["citation"] == RULE_7A.citation
    assert statute["source"]["days"] == RULE_7A.days
    # The rule_id came off the claim, not from a default chosen here.
    assert statute["source"]["rule_id_from"] == {
        "document": "claims/clm-001",
        "field": "rule_id",
    }
    assert RULE_7A.citation in statute["statement"]

    trigger = [
        a
        for a in _assertions_by_kind(escalation, "claim_field")
        if a["source"]["field"] == "notice_at"
    ]
    assert len(trigger) == 1
    assert trigger[0]["source"]["value"] == NOTICE_AT.isoformat()
    assert RULE_7A.trigger in trigger[0]["statement"]

    computations = _assertions_by_kind(escalation, "computation")
    deadline_assertion = [
        a for a in computations if a["source"]["function"].endswith("compute_deadline")
    ]
    assert len(deadline_assertion) == 1
    assert deadline_assertion[0]["source"]["result"] == DEADLINE_AT.isoformat()
    assert deadline_assertion[0]["source"]["derived_from"] == ["claims/clm-001"]

    days_assertion = [a for a in computations if a["source"]["result"] == 4]
    assert len(days_assertion) == 1
    assert days_assertion[0]["source"]["derived_from"] == ["breaches/clm-001:breach"]


def test_tolling_is_stated_even_when_zero():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    run_escalation(db, genai_client, "clm-001")

    tolling = [
        a
        for a in _assertions_by_kind(_escalation(db, "clm-001"), "claim_field")
        if a["source"]["field"] == "tolled_days"
    ]
    assert len(tolling) == 1
    assert tolling[0]["source"]["value"] == 0
    assert "No tolled days" in tolling[0]["statement"]


def test_tolled_claim_states_its_tolled_days_and_uses_the_tolled_deadline():
    db = FakeFirestoreClient()
    tolled_deadline = compute_deadline(NOTICE_AT, RULE_7A.rule_id, 15)
    as_of = date(2026, 9, 20)
    genai_client = FakeGenAIClient(
        response_text=_clean_draft(dates=(NOTICE_AT, tolled_deadline, as_of))
    )
    _seed_claim(db, "clm-001", tolled_days=15)
    _seed_breach(db, "clm-001", tolled_days=15, escalated_at=as_of)

    run_escalation(db, genai_client, "clm-001")
    escalation = _escalation(db, "clm-001")

    assert escalation["tolled_days"] == 15
    assert escalation["deadline_at"] == _utc(tolled_deadline)
    assert escalation["days_elapsed_past_deadline"] == (as_of - tolled_deadline).days
    tolling = [
        a
        for a in _assertions_by_kind(escalation, "claim_field")
        if a["source"]["field"] == "tolled_days"
    ]
    assert tolling[0]["source"]["value"] == 15


def test_superseded_statute_version_is_flagged_in_its_assertion():
    db = FakeFirestoreClient()
    notice_at = date(2021, 6, 1)
    deadline = compute_deadline(notice_at, RULE_7A_V2021.rule_id)
    as_of = date(2021, 9, 30)
    genai_client = FakeGenAIClient(
        response_text=_clean_draft(
            rule=RULE_7A_V2021, dates=(notice_at, deadline, as_of)
        )
    )
    _seed_claim(db, "clm-old", rule_id=RULE_7A_V2021.rule_id, notice_at=notice_at)
    _seed_breach(
        db,
        "clm-old",
        rule_id=RULE_7A_V2021.rule_id,
        notice_at=notice_at,
        escalated_at=as_of,
    )

    run_escalation(db, genai_client, "clm-old")

    (statute,) = _assertions_by_kind(_escalation(db, "clm-old"), "statute")
    assert statute["source"]["superseded_by"] == "FL-627.70131-7a"
    assert "superseded" in statute["statement"]


# --------------------------------------------------------------------------
# Findings and artifact provenance
# --------------------------------------------------------------------------


def test_findings_are_cited_with_their_artifact_ids_and_capture_dates():
    db = FakeFirestoreClient()
    artifact_ids = _seed_artifacts(db, "clm-001")
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")
    _seed_finding(
        db,
        "clm-001",
        artifact_ids=artifact_ids,
        observations=[
            {
                "feature": "roof covering",
                "description": "displaced over the southeast elevation",
                "confidence": 0.82,
            },
            {
                "feature": "debris",
                "description": "scattered across the rear yard",
                "confidence": 0.44,
            },
        ],
    )

    outcome = run_escalation(db, genai_client, "clm-001")
    escalation = _escalation(db, "clm-001")

    assert escalation["finding_ids"] == ["clm-001:finding"]
    assert outcome.finding_ids == ["clm-001:finding"]
    assert escalation["artifact_ids"] == artifact_ids

    finding_assertions = _assertions_by_kind(escalation, "finding")
    assert len(finding_assertions) == 2
    for assertion in finding_assertions:
        assert assertion["source"]["finding_id"] == "clm-001:finding"
        assert assertion["source"]["artifact_ids"] == artifact_ids
        assert assertion["source"]["document"] == "findings/clm-001:finding"
    # Low confidence is carried through as low confidence, not dropped.
    assert {a["source"]["confidence"] for a in finding_assertions} == {0.82, 0.44}

    artifact_assertions = _assertions_by_kind(escalation, "artifact")
    assert [a["source"]["artifact_id"] for a in artifact_assertions] == artifact_ids
    assert {a["source"]["capture_date"] for a in artifact_assertions} == {
        CAPTURE_PRE.isoformat(),
        CAPTURE_POST.isoformat(),
    }
    for assertion in artifact_assertions:
        assert assertion["source"]["source_url"]
        assert assertion["source"]["sha256"]


def test_insufficient_evidence_finding_is_stated_not_hidden():
    db = FakeFirestoreClient()
    artifact_ids = _seed_artifacts(db, "clm-001")
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")
    _seed_finding(
        db,
        "clm-001",
        artifact_ids=artifact_ids,
        observations=[],
        insufficient_evidence=True,
        insufficient_evidence_reason="post-event capture is obscured by cloud cover",
    )

    run_escalation(db, genai_client, "clm-001")

    finding_assertions = _assertions_by_kind(_escalation(db, "clm-001"), "finding")
    assert len(finding_assertions) == 1
    assert finding_assertions[0]["source"]["insufficient_evidence"] is True
    assert "cloud cover" in finding_assertions[0]["statement"]


def test_claim_with_no_findings_records_an_absence_assertion():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    run_escalation(db, genai_client, "clm-001")
    escalation = _escalation(db, "clm-001")

    assert escalation["finding_ids"] == []
    assert escalation["artifact_ids"] == []
    (absence,) = _assertions_by_kind(escalation, "absence")
    assert absence["source"]["collection"] == "findings"
    assert absence["source"]["matches"] == 0


def test_finding_citing_a_missing_artifact_raises_and_drafts_nothing():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")
    _seed_finding(
        db,
        "clm-001",
        artifact_ids=["clm-001:pre"],  # never written to `artifacts`
        observations=[{"feature": "roof", "description": "damaged", "confidence": 0.5}],
    )

    with pytest.raises(ValueError, match="does not exist"):
        run_escalation(db, genai_client, "clm-001")

    assert not db.collections.get("escalations")
    assert len(genai_client.models.calls) == 0


# --------------------------------------------------------------------------
# Honesty: constructed disclosure and Rule 3
# --------------------------------------------------------------------------


def test_constructed_claim_is_disclosed_in_the_first_assertion():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    run_escalation(db, genai_client, "clm-001")
    escalation = _escalation(db, "clm-001")

    assert escalation["constructed"] is True
    first = escalation["assertions"][0]
    assert first["source"]["field"] == "constructed"
    assert "constructed demonstration fixture" in first["statement"]


def test_no_currency_typed_field_appears_anywhere_in_the_stored_escalation():
    db = FakeFirestoreClient()
    artifact_ids = _seed_artifacts(db, "clm-001")
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")
    _seed_finding(
        db,
        "clm-001",
        artifact_ids=artifact_ids,
        observations=[
            {"feature": "roof covering", "description": "displaced", "confidence": 0.82}
        ],
    )

    run_escalation(db, genai_client, "clm-001")
    escalation = _escalation(db, "clm-001")

    for key in escalation:
        assert not any(word in key.lower() for word in _CURRENCY_KEY_WORDS), key

    prose = [escalation["drafted_text"]] + [
        a["statement"] for a in escalation["assertions"]
    ]
    for text in prose:
        assert "$" not in text
        assert not re.search(r"\b(dollars?|usd|cents?)\b", text, re.IGNORECASE)
        assert not re.search(r"\b\d{1,3}(,\d{3})+(\.\d{2})?\b", text)


# --------------------------------------------------------------------------
# The guard between the sourced record and the prose
# --------------------------------------------------------------------------


def test_drafted_text_with_a_currency_figure_is_rejected():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(
        response_text=(
            f"Per {RULE_7A.citation}, the insurer owes an estimated $84,000 "
            "in damages and is well past the deadline."
        )
    )
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    with pytest.raises(ValueError, match="currency"):
        run_escalation(db, genai_client, "clm-001")

    assert not db.collections.get("escalations")
    assert db.collections["claims"]["clm-001"]["status"] == "open"


def test_drafted_text_missing_the_citation_is_rejected():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(
        response_text="The insurer missed the statutory deadline to pay or deny."
    )
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    with pytest.raises(ValueError, match="citation"):
        run_escalation(db, genai_client, "clm-001")

    assert not db.collections.get("escalations")


def test_drafted_text_citing_an_unsourced_statute_is_rejected():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(
        response_text=(
            _clean_draft()
            + " The insurer also violated Fla. Stat. §626.9541, "
            "the unfair claim settlement practices provision."
        )
    )
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    with pytest.raises(ValueError, match="statute section"):
        run_escalation(db, genai_client, "clm-001")

    assert not db.collections.get("escalations")


def test_drafted_text_with_an_unsourced_date_is_rejected():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(
        response_text=(
            _clean_draft()
            + " The insurer last contacted the policyholder on 2026-07-11."
        )
    )
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    with pytest.raises(ValueError, match="2026-07-11"):
        run_escalation(db, genai_client, "clm-001")

    assert not db.collections.get("escalations")


def test_an_imagery_capture_date_is_a_sourced_date_the_draft_may_use():
    db = FakeFirestoreClient()
    artifact_ids = _seed_artifacts(db, "clm-001")
    genai_client = FakeGenAIClient(
        response_text=(
            _clean_draft()
            + f" Aerial imagery captured {CAPTURE_POST.isoformat()} shows the "
            "condition of the parcel after the event."
        )
    )
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")
    _seed_finding(
        db,
        "clm-001",
        artifact_ids=artifact_ids,
        observations=[
            {"feature": "roof covering", "description": "displaced", "confidence": 0.82}
        ],
    )

    outcome = run_escalation(db, genai_client, "clm-001")

    assert outcome.drafted is True


# --------------------------------------------------------------------------
# Idempotency and integrity guards
# --------------------------------------------------------------------------


def test_redelivered_breach_drafts_and_calls_gemini_exactly_once():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")

    first = run_escalation(db, genai_client, "clm-001")
    second = run_escalation(db, genai_client, "clm-001")

    assert first.drafted is True
    assert second.drafted is False
    assert len(genai_client.models.calls) == 1
    assert len(db.collections["escalations"]) == 1


def test_missing_breach_record_raises_before_the_model_is_called():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")

    with pytest.raises(ValueError, match="breach record not found"):
        run_escalation(db, genai_client, "clm-001")

    assert len(genai_client.models.calls) == 0


def test_missing_claim_raises():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_breach(db, "clm-001")

    with pytest.raises(ValueError, match="claim not found"):
        run_escalation(db, genai_client, "clm-001")


def test_deadline_that_does_not_reproduce_from_the_claim_raises():
    """Tolling applied after the breach was recorded must abort the draft.

    CLAUDE.md §6: asserting a breach that is actually tolled is the most
    damaging output this product can produce.
    """
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    # The Clock recorded the breach against the untolled deadline; the claim
    # has since picked up 30 tolled days.
    _seed_claim(db, "clm-001", tolled_days=30)
    _seed_breach(db, "clm-001", tolled_days=0)

    with pytest.raises(ValueError, match="does not reproduce"):
        run_escalation(db, genai_client, "clm-001")

    assert not db.collections.get("escalations")
    assert len(genai_client.models.calls) == 0
    assert db.collections["claims"]["clm-001"]["status"] == "open"


def test_rule_id_mismatch_between_claim_and_breach_raises():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001", rule_id=RULE_7A.rule_id)
    _seed_breach(db, "clm-001", rule_id=RULE_1A.rule_id, notice_at=NOTICE_AT)

    with pytest.raises(ValueError, match="refusing to draft"):
        run_escalation(db, genai_client, "clm-001")

    assert len(genai_client.models.calls) == 0


def test_claim_not_actually_past_its_deadline_raises():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    # The deadline date itself is still inside the statutory window.
    _seed_breach(db, "clm-001", escalated_at=DEADLINE_AT)

    with pytest.raises(ValueError, match="not past its deadline"):
        run_escalation(db, genai_client, "clm-001")

    assert len(genai_client.models.calls) == 0


def test_claim_with_an_unknown_rule_id_raises():
    db = FakeFirestoreClient()
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001", rule_id="FL-MADE-UP-1")
    _seed_breach(db, "clm-001")

    with pytest.raises(KeyError, match="unknown statute rule_id"):
        run_escalation(db, genai_client, "clm-001")

    assert len(genai_client.models.calls) == 0


def test_the_prompt_carries_every_sourced_assertion_to_the_model():
    db = FakeFirestoreClient()
    artifact_ids = _seed_artifacts(db, "clm-001")
    genai_client = FakeGenAIClient(response_text=_clean_draft())
    _seed_claim(db, "clm-001")
    _seed_breach(db, "clm-001")
    _seed_finding(
        db,
        "clm-001",
        artifact_ids=artifact_ids,
        observations=[
            {"feature": "roof covering", "description": "displaced", "confidence": 0.82}
        ],
    )

    run_escalation(db, genai_client, "clm-001")

    prompt = genai_client.models.calls[0]["contents"]
    for assertion in _escalation(db, "clm-001")["assertions"]:
        assert assertion["statement"] in prompt
    assert "Do NOT state, imply, or estimate any dollar figure" in prompt
