# Independent internal review brief for R1

**Status:** Proposed inputs and outcomes for DAS-118. The R1 fixtures remain unfrozen.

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
4. Recommend **proceed, narrow or hold** for the next product step. Keep the PR in draft and the R1 fixtures unfrozen until the review is recorded and disagreements are resolved.

### Copyable case record

Complete one row per product case before opening the proposed outcomes.

```markdown
| Case | Applicability and source   | Expected state and reason                                                                                                                              | Evidence gap or judgement point                                        |
| ---- | -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------- |
| P01  | Art. 26(2) oversight duty  | True. A complete roster exists and the human determination of competence/training is fully recorded.                                                   | None. Human determination is already settled and recorded.             |
| P02  | Art. 26(2) oversight duty  | False. The roster is complete and authoritatively proves a required function is unassigned.                                                            | None. The evidence definitively establishes a failure.                 |
| P03  | Art. 26(2) oversight duty  | Undetermined. No evidence exists to evaluate.                                                                                                          | Missing the oversight assignment roster entirely.                      | 
| P04  | Art. 26(2) oversight duty  | Undetermined. Partial evidence cannot definitively satisfy or fail the complete requirement.                                                           | Missing assignment record for the second required function.            |
| P05  | Art. 14 / Art. 26(2)       | Undetermined. The graph engine cannot resolve a contradiction between equally weighted records.                                                        | Human judgement is required to designate which record is authoritative.|
| P06  | Art. 14 / Art. 26(2)       | Undetermined. Evidence is stale; version 1 records do not prove version 2 state.                                                                       | Missing override observation bound to version 2.                       |
| P07  | Art. 2(1) territorial scope| Not Applicable. The territorial exclusion is affirmatively established.                                                                                | None.                                                                  |
| P08  | Art. 6 / Annex III 4(a)    | Undetermined. Risk classification cannot be established.                                                                                               | Missing facts regarding intended purpose and user reliance.            |
| P09  | Art. 26(2) via Art. 6(3)   | Not Applicable. The established Art. 6(3) exception removes the system from high-risk classification, meaning high-risk deployer duties do not trigger.| None. The human judgement granting the exception was already recorded. |

| Reviewer: Mohamed Mohamed         | Date.Time: 11.12.2026 20:01                                                                                                                            | Blob check: 8450714309c1f86f465661810532cfd8516224c4                   |
```

The earlier S-series review table is superseded by this product record. The separate cross-tenant export and self-approval checks are machinery acceptance cases.

Gate 1 replay and AGC source access are tracked separately in the [AGC access thread](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2097#discussion_r4889293616).
