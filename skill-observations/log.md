# Skill Observation Log

Observations captured during task-oriented work.

**Status key:** OPEN = not yet actioned | ACTIONED (YYYY-MM-DD) = skill updated/created | DECLINED (YYYY-MM-DD) = user decided not to pursue — resolved statuses always carry their resolution date

---

## 2026-11-29

### Observation 1: Explicit design gate before production-money changes

**Status:** OPEN
**Date:** 2026-11-29
**Session context:** Auditing financial, checkout, notification, and inventory workstreams before implementation on a live marketplace.
**Skill:** New skill candidate: production-change-design-gate
**Type:** open-source
**Phase/Area:** pre-implementation

**Issue:** The user required a complete read-only current-state audit and explicit design approval before any code changes to live money flows.

**Suggested improvement:** Create a reusable workflow with enforced gates: read-only audit → consolidated current-state map with exact gaps and edge cases → explicit design approval → implementation plan → tests/docs/schema → separate deploy approval.

**Principle:** For high-risk production systems, treat understanding and approval as enforceable gates before implementation, not conversational niceties.
