"""The Escalator — drafts the DFS complaint on a clock.breach event.

Reads the claim, its breach record, and every Assessor finding for that
claim (with the imagery artifacts those findings cite) out of Firestore,
assembles them into an ordered list of assertions in which each statement
carries the source it came from, drafts prose from that list via Gemini 3.5
Flash (the only LLM call anywhere in this agent), validates the prose
against the sourced facts, and writes an `escalations` document exactly
once per claim.

Never auto-files — CLAUDE.md Rule 3: the agent assembles and escalates, it
never asserts a valuation, and filing stays one click from a human, not
automatic.
"""
