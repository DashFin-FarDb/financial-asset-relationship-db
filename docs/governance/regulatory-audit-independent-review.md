# Independent internal review brief for R1

## Case supplied to the reviewer

A vendor supplies an AI tool under its own name to an ordinary private EU employer that does not provide public services. It ranks synthetic applications for an EU job. The ranking materially influences whom recruiters interview. Recruiters can override a recommendation. Assume first deployment on 1 March 2028 and no earlier deployment or material modification in the baseline. Use synthetic data only.

## Inputs to assess independently

Derive the expected states before opening the proposed results. Each variation is independent. Unless a row changes a gate, take applicability as settled in favour of the scoped duty. Where a broad duty remains open, assess the stated bounded predicate.

| ID  | Facts to assess                                                                                                                                                                                                      |
| --- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| P01 | A complete current roster covers all required oversight functions. Every assignment has an accepted current determination of competence, training, authority and support.                                            |
| P02 | A complete authoritative roster confirms one required oversight function has no assignee.                                                                                                                            |
| P03 | No oversight assignment roster is supplied.                                                                                                                                                                          |
| P04 | One of two required oversight functions has an evidenced assignment. The record gives no information about the other.                                                                                                |
| P05 | Two equally applicable records of the same override attempt for version 1 disagree on whether it succeeded. Neither is established as authoritative.                                                                 |
| P06 | The assessed system is version 2. The only override observation is bound to version 1.                                                                                                                               |
| P07 | Both actors and the market and use are outside the EU. No output is used in the EU and the territorial exclusion is established.                                                                                     |
| P08 | The EU employer and EU use are unchanged. The description omits intended purpose and how users rely on output.                                                                                                       |
| P09 | The reviewer’s recorded assessment establishes that the high-risk exception applies for this case, including its required conditions and profiling check. Evaluate only the high-risk deployer oversight assignment. |

## Record on draft PR #2097

One internal reviewer who did not write the proposed mappings or expectations can complete this bounded assessment. Record legal interpretation and technical observations separately. Split those responsibilities across teammates if either falls outside the reviewer's expertise. This replaces the earlier two-reviewer procedure for DAS-118 only.

1. Record reviewer and date, source edition, conflicts, and each case’s expected state and reason before comparison. Keep supported facts, human determinations and missing evidence distinct.
2. Cite the [versioned statutory text](https://eur-lex.europa.eu/eli/reg/2024/1689/2026-07-27/eng) and any applicable amendments or guidance. Review the obligation matrix for legal fidelity, trigger and exception coverage, evidence needed, expressibility category and uncovered clauses. Record counts by category against the number of scoped obligations. A narrow executable assertion earns coverage only for the clause it actually checks.
3. Compare with the [proposed outcomes](regulatory-audit-first-milestone.md#proposed-product-case-outcomes). Record disagreements with the source or evidence, resolution owner, and disposition. Mark cases without executable logic as untested.
4. Record an independent recommendation and its rationale. Record each disagreement and its owner. Resolve every disagreement before freezing the R1 fixtures. Keep the PR in draft and the fixtures unfrozen during review.

### Copyable case record

Complete one row per product case before opening the proposed outcomes.

```markdown
Reviewer:
Date:
Statutory source edition:
Conflicts declaration:

| Case | Applicability and source | Expected state and reason | Evidence gap or judgement point |
| ---- | ------------------------ | ------------------------- | ------------------------------- |
| P01  |                          |                           |                                 |
| P02  |                          |                           |                                 |
| P03  |                          |                           |                                 |
| P04  |                          |                           |                                 |
| P05  |                          |                           |                                 |
| P06  |                          |                           |                                 |
| P07  |                          |                           |                                 |
| P08  |                          |                           |                                 |
| P09  |                          |                           |                                 |
```

After recording your findings, see the [P01–P09 review record](regulatory-audit-r1-review-record.md)
for the independent review (`GN-TJ`, 17 December 2026) and earlier preliminary self-review.

Gate 1 replay and AGC source access are tracked separately in the [AGC access thread](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2097#discussion_r4889293616).
