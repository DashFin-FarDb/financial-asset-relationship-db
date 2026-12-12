# DAS-118 self-review of P01–P09

- Reviewer as recorded: Mohamed Mohamed
- Date and time as recorded: 11 December 2026, 20:01
- Statutory source edition: [Regulation (EU) 2024/1689, EUR-Lex consolidated text of 27 July 2026](https://eur-lex.europa.eu/eli/reg/2024/1689/2026-07-27/eng)
- Conflicts declaration: No conflicts to declare
- Confirmation: [Reviewer reply on PR #2097](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2097#issuecomment-7637444464)

The recorded reviewer also authored proposed P01–P09 materials. The table preserves that self-review. Independent review is pending from someone who did not write the proposed mappings or expectations.

| Case | Applicability and source    | Expected state and reason                                                                                                                               | Evidence gap or judgement point                                         |
| ---- | --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| P01  | Art. 26(2) oversight duty   | True. A complete roster exists and the human determination of competence/training is fully recorded.                                                    | None. Human determination is already settled and recorded.              |
| P02  | Art. 26(2) oversight duty   | False. The roster is complete and authoritatively proves a required function is unassigned.                                                             | None. The evidence definitively establishes a failure.                  |
| P03  | Art. 26(2) oversight duty   | Undetermined. No evidence exists to evaluate.                                                                                                           | Missing the oversight assignment roster entirely.                       |
| P04  | Art. 26(2) oversight duty   | Undetermined. Partial evidence cannot definitively satisfy or fail the complete requirement.                                                            | Missing assignment record for the second required function.             |
| P05  | Art. 14 / Art. 26(2)        | Undetermined. The graph engine cannot resolve a contradiction between equally weighted records.                                                         | Human judgement is required to designate which record is authoritative. |
| P06  | Art. 14 / Art. 26(2)        | Undetermined. Evidence is stale; version 1 records do not prove version 2 state.                                                                        | Missing override observation bound to version 2.                        |
| P07  | Art. 2(1) territorial scope | Not Applicable. The territorial exclusion is affirmatively established.                                                                                 | None.                                                                   |
| P08  | Art. 6 / Annex III 4(a)     | Undetermined. Risk classification cannot be established.                                                                                                | Missing facts regarding intended purpose and user reliance.             |
| P09  | Art. 26(2) via Art. 6(3)    | Not Applicable. The established Art. 6(3) exception removes the system from high-risk classification, meaning high-risk deployer duties do not trigger. | None. The human judgement granting the exception was already recorded.  |

## Clarifications for the product mapping

- P01 assumes an accepted current determination covering competence, training,
  authority and support for every required oversight assignment. The roster check
  uses those recorded determinations.
- P05 and P06 exercise the bounded override observation mapped to Article 14(4)(d).
  The R1 product evaluator returns Undetermined for contradictory observations
  or observations on the wrong version. Article 26(2) assignment evidence is
  assessed separately in P01–P04.

The recorded decision was to proceed with bounded R1 product work. The PR remains
in draft and the fixtures remain unfrozen. This record covers P01–P09 only.

Independent P01–P09 product review is deferred. Assertion extraction and testing may proceed
under the [DAS-118 decision](regulatory-audit-first-milestone.md#das-118-decision).
The P01–P09 observations remain preliminary.
