# DAS-118 review record of P01–P09

## Independent review (GN-TJ)

- Independent reviewer: `GN-TJ` (did not author the proposed mappings or expectations)
- Date as recorded: 17 December 2026
- Exact revision reviewed: `4e49029fe08e761c5c3f26e88f7bf0efc3942d4d` (live PR #2097 head on 17 December 2026; preserved before splitting executable code into Draft PR #2131)
- Statutory source edition: [Regulation (EU) 2024/1689, EUR-Lex consolidated text `02024R1689-20260727`](https://eur-lex.europa.eu/eli/reg/2024/1689/2026-07-27/eng) (incorporating M1 Regulation (EU) 2026/1744 of 8 July 2026, OJ L 1744, 24.7.2026; Official Journal text and any post-27 July 2026 amendments not checked)
- Conflicts declaration: No conflicts of interest
- Confirmation: [Independent review comment on PR #2097](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2097#issuecomment-7809417748)
- Repository access boundary: `GN-TJ` holds organisation-wide admin access, including the private `DashFin-FarDb/agc-grac` repository; automated-reviewer 404s on private-repo links do not invalidate his access. Access is not conflated with proof of an actual Gate 1 AGC replay. Do not request a repeat of this review.

### Independent review findings summary

- **P01–P09 state comparison:** All 9 proposed states matched with zero state disagreements.
- **Eight-obligation denominator:** Confirmed **0 fully deterministic, 3 deterministic given a recorded human determination, 4 partially expressible, 1 requires judgement, 0 open** (out of 8).
- **Repeatability:** Verified on Windows (Python 3.14.6, pytest 9.2.0) across two identical runs from `4e49029fe08e761c5c3f26e88f7bf0efc3942d4d` (`131 passed, 0 failed, 0 skipped`; `test_r1_product_assertions.py` 31, `test_r1_article_26_evidence.py` 43, `test_r1_provider_logging.py` 57). Test source code was not inspected.
- **Open items recorded without extending scope:** (1) P09 Art. 6(3) wording and counterfactual note; (2) Art. 111(2) placing-on-market date and significant-change question (outside the eight-obligation denominator); (3) Art. 26(7) identification of "affected workers" for a recruitment tool; (4) explicit naming of uncovered Art. 14(4)(d) limbs ("not to use", disregard, reverse) and Art. 26(11) timing boundary; (5) technical verification that coverage notes match executable code in Draft PR #2131.
- **Recommendation:** Proceed with bounded checks; keep R1 fixtures unfrozen until open legal/case-definition items (1–3) are settled.

## Earlier preliminary self-review (preserved)

- Reviewer as recorded: Mohamed Mohamed
- Date and time as recorded: 11 December 2026, 20:01
- Statutory source edition: [Regulation (EU) 2024/1689, EUR-Lex consolidated text of 27 July 2026](https://eur-lex.europa.eu/eli/reg/2024/1689/2026-07-27/eng)
- Conflicts declaration: No conflicts to declare
- Confirmation: [Reviewer reply on PR #2097](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2097#issuecomment-7637444464)

The recorded reviewer above also authored the proposed P01–P09 materials. The table below preserves that earlier preliminary self-review; independent review is recorded in the section above.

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

The recorded decision is to proceed with bounded R1 product work under the
[DAS-118 decision](regulatory-audit-first-milestone.md#das-118-decision),
with R1 fixtures remaining unfrozen until the open statutory interpretation
questions recorded above are resolved.
