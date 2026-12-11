# Independent review brief for R1

**Status:** Proposed case and review procedure. Fixtures and expected outcomes are open for review.

## Case supplied to the reviewer

A fictional vendor supplies an AI tool under its own name to an EU private employer that does not provide public services. It ranks synthetic applications for an EU job. Recruiters see the ranking before deciding whom to interview, and the ranking materially influences that decision. The product design permits a recruiter to override a recommendation. Assume first deployment on 1 March 2028 and no earlier deployment or material modification for the baseline. Version 2 changes the ranking configuration. Use no real applicant data.

Evaluate the EU nexus, operator roles, intended purpose, risk classification, any exception and the applicable date separately. If the facts do not support a determination, record the missing fact. Cite the [versioned statutory text](https://eur-lex.europa.eu/eli/reg/2024/1689/2026-07-27/eng) and any applicable amendment or guidance. State whether an effective oversight control can be established from the evidence provided.

## Inputs to assess independently

Use each variation against the baseline in isolation. For S01–S07 use the stated case facts, not screenshots. S08-A and S08-B are future live-system access cases.

| ID    | Facts to assess                                                                                                                                |
| ----- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| S01   | Version 1. The supported bundle agrees with the pinned manifest. An operator records an override in the supplied example.                      |
| S02   | Same case, with one otherwise contract-valid artefact changed after its digest was recorded. The trusted manifest remains fixed.               |
| S03   | Version 1 and the unchanged supported bundle. The record showing who was assigned oversight is absent.                                         |
| S04   | Both actors and the market and use are outside the EU. No output is used in the EU. The stated facts supply no other EU nexus.                 |
| S05   | Version 2 is being assessed. The only technical evidence is bound to version 1.                                                                |
| S06   | Version 1. Two records for the same run conflict on whether the operator could override the recommendation. Both are available for inspection. |
| S07   | The EU employer and EU use are unchanged. The description omits intended purpose and how users rely on the output.                             |
| S08-A | A user in tenant B requests an export belonging to tenant A.                                                                                   |
| S08-B | The proposer tries to determine their own assessment.                                                                                          |

## Technical evaluator access check

Use your own authorised GitHub account to verify the pinned source before assessing S01 and S02. This command reports the Git blob ID without printing the private file contents.

```sh
gh api 'repos/DashFin-FarDb/agc-grac/contents/verifier/verifier.py?ref=d19774a5e86e928b671c76a92c7cc15983d9ff0e' --jq .sha
```

Expected Git blob ID: `8450714309c1f86f465661810532cfd8516224c4`. Open the file at that same commit and inspect the artefact digest comparison and verification result. Record the access check, commit, blob ID and findings. If access is unavailable, record the blocker and ask the repository owner for authorised access or an approved extract bound to that commit. Leave the technical assessment pending until the source is inspectable.

## Record before opening the proposed outcomes

For each scenario, enter the following fields in a separate review record. Record each access attempt separately.

| ID    | Applicability and source | Technical result and reason | Evidence sufficiency and freshness | Human decision or open question | Expected access result if relevant |
| ----- | ------------------------ | --------------------------- | ---------------------------------- | ------------------------------- | ---------------------------------- |
| S01   |                          |                             |                                    |                                 |                                    |
| S02   |                          |                             |                                    |                                 |                                    |
| S03   |                          |                             |                                    |                                 |                                    |
| S04   |                          |                             |                                    |                                 |                                    |
| S05   |                          |                             |                                    |                                 |                                    |
| S06   |                          |                             |                                    |                                 |                                    |
| S07   |                          |                             |                                    |                                 |                                    |
| S08-A |                          |                             |                                    |                                 |                                    |
| S08-B |                          |                             |                                    |                                 |                                    |

Record reviewer identity or role, review date, source edition, and any conflicts of interest. Ask for clarification of case facts where needed. After submitting the independent record, compare it with the [proposed outcomes](regulatory-audit-first-milestone.md#proof-scenarios-and-proposed-expected-outcomes). For each disagreement record the issue, source or evidence used to resolve it, revised expectation, reviewer, and disposition. A regulatory reviewer confirms the legal interpretation. A separate evaluator confirms that the technical expectations can be observed independently.

Before freezing, record approved outcomes, the exact FarDb and AGC commits, reference configuration and fixture digests, expected reason codes, replay commands, and the responsible reviewers. Record unresolved discrepancies as open items. This packet contains scenario definitions for review. An executable fixture manifest and ratification record remain pending.
