# Regulatory audit first milestone

## Scope and authority

P-DAS-12 and [GitHub #2095](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/2095) govern the proof. This review covers the reference case, statutory catalogue, AGC capability crosswalk and proposed outcomes for DAS-110 through DAS-112, with inputs for DAS-113 and DAS-116. The review base is FarDb main at `6b6622af81d1bf349009c33ea585e7da9a9fcf56`.

Start with the [independent review brief](regulatory-audit-independent-review.md) and record findings before comparing outcomes below. Keep fixtures unfrozen until reviewers have recorded their findings and resolved disagreements. The UI walkthrough is separate.

## Reference case R1

Model a fictional EU employer using a vendor's AI screening tool to rank synthetic applications for recruiter review. The vendor supplies the ranking system under its name and the employer uses it in the EU. Recruiters see scores, can override rankings before deciding whom to interview, and retain a review record. Ranking materially influences screening. Assume a new deployment on 1 March 2028 with no pre-existing deployment or subsequent modification in the baseline. Version 2 changes the ranking configuration. The dossier distinguishes a human oversight design claim from a claim about actual use. The case is provisional pending regulatory and independent review.

## Statutory catalogue draft 0.1

Source version [EUR-Lex consolidation of 27 July 2026](https://eur-lex.europa.eu/eli/reg/2024/1689/2026-07-27/eng). Verify against the Official Journal and subsequent amendments before freezing the catalogue. Use [Commission guidance](https://digital-strategy.ec.europa.eu/en/policies/regulatory-framework-ai) for interpretation context. R1 covers only these candidate rules.

| ID          | Pinpoint                          | R1 applicability or assertion                                                                                                          | Evidence and decision                                                                                               |
| ----------- | --------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| R1-SCOPE    | Arts. 2(1), 3(1), 3(3), 3(4)      | Establish AI system, EU nexus, and provider and deployer roles separately                                                              | Intended purpose, technical description, deployment and actor records. Unknown facts require review.                |
| R1-RISK     | Art. 6(2)–(4), Annex III 4(a)     | Proposed high-risk classification for materially influential recruitment screening                                                     | Review workflow and actual use. Document any Art. 6(3) exception rationale and profiling facts before adjudication. |
| R1-DATE     | Arts. 111 and 113(c)(i)           | R1 is modelled after 2 December 2027 for the Annex III requirements in Chapter III Sections 1–3, subject to the provision's exceptions | Keep date applicability separate from classification and verify transitional facts.                                 |
| R1-LOG      | Arts. 12(1), 19(1), 26(6)         | Review automated recording and applicable retention duties by actor                                                                    | Inspect configuration, synthetic operational records, custody, and retention evidence.                              |
| R1-CONTROL  | Art. 14(1), (4), particularly (d) | Design allows an assigned human to disregard, override, or reverse a recommendation as appropriate                                     | Demonstrate override and record counterexamples. Review training, procedure, and limitations separately.            |
| R1-OPERATOR | Art. 26(2)                        | Deployer assigns oversight to people with the necessary competence, training, authority and support                                    | Documentary evidence and reviewer judgement.                                                                        |
| R1-FRIA     | Art. 27(1)                        | For the assumed ordinary private employer and Annex III 4(a) use, no trigger identified in the modelled facts                          | Confirm employer does not provide public services and no other covered use or actor applies.                        |

| R1-WORKER-NOTICE | Art. 26(7) | Before workplace use, assess the employer’s duty to inform affected workers and their representatives. Identify who is affected and which notification rules apply. | Record recipients, applicable procedures, notice content, and dates relative to first use. |
| R1-APPLICANT-NOTICE | Art. 26(11) | If R1 is confirmed high-risk under Annex III, assess notice to applicants subject to AI-assisted decisions. | Review the applicant notice and evidence it was delivered to affected applicants. |

These two entries require independent regulatory review. The current proof scenarios exclude notice delivery, so the proof cannot establish whether either duty was satisfied. See [Article 26 in the Commission’s AI Act Service Desk](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-26).

## AGC capability crosswalk

AGC main inspected at `d19774a5e86e928b671c76a92c7cc15983d9ff0e`. [Verifier source](https://github.com/DashFin-FarDb/agc-grac/blob/d19774a5e86e928b671c76a92c7cc15983d9ff0e/verifier/verifier.py) shows `verify_repository` returning PASS or FAIL with reason codes. Its artefact loader recomputes a domain-bound canonical SHA-256 and compares it with the declared hash. The match is an evidence-integrity check for a supported bundle. Regulatory bundle compatibility and replay remain unverified. The pinned source requires authorised access to the private AGC repository. Before ratifying S01 or S02, the evaluator must inspect the pinned file through authorised access or review an approved source extract tied to that commit. Record unavailable evidence if neither route is available.

| Candidate                           | Path                                                                                                                                                                | Boundary                                                                                                                                                            |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Supported AGC bundle integrity      | Existing check in source. Replay an unmodified supported bundle and a changed artefact in a scratch copy. Record manifest, inputs, tool SHA, exit and reason codes. | Establish expected PASS and FAIL before execution. Confirm the changed input reaches digest comparison. Keep the expected digest anchored outside the changed copy. |
| R1-LOG                              | Extension or separate check for required event coverage and retention.                                                                                              | Checking artefact digests leaves event completeness, lawful retention and provenance of operational records open.                                                   |
| R1-CONTROL                          | Extension or separate behavioural harness with allowed and denied override cases.                                                                                   | No current AGC recruitment-control verifier established.                                                                                                            |
| R1-OPERATOR                         | Documentary and human review.                                                                                                                                       | Technical proofs have no authority to decide staffing or training adequacy.                                                                                         |
| R1-SCOPE, R1-RISK, R1-DATE, R1-FRIA | Versioned rules and human review.                                                                                                                                   | No AGC legal classification capability established.                                                                                                                 |

## Proof scenarios and proposed expected outcomes

These are proposed expectations, awaiting independent ratification and a frozen fixture manifest before execution. The future live proof must exercise evidence upload, independent review, export, permissions and replay.

| ID    | Input change                                                                                  | Expected result                                                                                           |
| ----- | --------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| S01   | In-scope R1, matching supported bundle; positive override fixture                             | Bundle check passes. Review the separately supplied oversight records. Reviewer decision remains pending. |
| S02   | Alter one contract-valid artefact while holding its manifest and declared digest fixed        | Verification fails with an artefact hash mismatch. Preserve the failed input and result.                  |
| S03   | Omit oversight assignment record while the bundle remains valid                               | Technical integrity may pass. Oversight remains insufficiently evidenced.                                 |
| S04   | Switch to a non-EU provider and deployer, with no EU use of output or other modelled EU nexus | Outside the modelled territorial scope. Capture the reason.                                               |
| S05   | Assess version 2 against evidence bound to version 1                                          | Show stale evidence without discarding the historical result.                                             |
| S06   | Keep valid artefacts but include a contradictory override record                              | Show the contradiction and both evidence references. Require reviewer disposition.                        |
| S07   | Remove intended purpose and decision influence facts                                          | Applicability undetermined and technical decision unassessed.                                             |
| S08-A | A user in tenant B requests tenant A’s dossier export.                                        | Deny the request without disclosing dossier data. Live acceptance only.                                   |
| S08-B | A proposer attempts to submit a determination on their own assessment.                        | Deny the request without writing a determination or changing assessment state. Live acceptance only.      |

Before proof execution, pin the source edition, case and fixture digests, exact tool refs, expected outcomes and responsible reviewers. The proceed decision requires independent replay, coverage denominators, zero false positive findings in the agreed suite and successful user tasks. If the integrity check is the only supported verification path, evaluate the narrower evidence-assurance proposition explicitly.
