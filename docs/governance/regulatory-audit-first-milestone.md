# Regulatory audit first milestone

## Scope and authority

[DAS-118](https://linear.app/dashfin/issue/DAS-118) and [GitHub #2098](https://github.com/DashFin-FarDb/financial-asset-relationship-db/issues/2098) track the internal assertion expressibility assessment. The review base is FarDb main at `6b6622af81d1bf349009c33ea585e7da9a9fcf56`. Start with the [independent review brief](regulatory-audit-independent-review.md). The R1 cases remain unfrozen pending review and resolution of disagreements.

## DAS-118 decision

**Proceed with the next R1 product stage.** The decision is based on the [completed P01–P09 review](regulatory-audit-independent-review.md#copyable-case-record). The next stage will plan which uncovered clauses to map and test. The findings support continuing the bounded assertion work and leave the wider obligation coverage open. Keep the draft PR and R1 fixtures unfrozen while planning.

## Reference case R1

Model a fictional EU employer using a vendor's AI screening tool to rank synthetic applications for recruiter review. The vendor supplies the ranking system under its name and the employer uses it in the EU. Recruiters see scores, can override rankings before deciding whom to interview, and retain a review record. Ranking materially influences screening. Assume a new deployment on 1 March 2028 with no pre-existing deployment or subsequent modification in the baseline. Version 2 changes the ranking configuration. The dossier distinguishes a human oversight design claim from a claim about actual use. The case is provisional pending regulatory and independent review.

## Statutory catalogue draft 0.1

Source version [EUR-Lex consolidation of 27 July 2026](https://eur-lex.europa.eu/eli/reg/2024/1689/2026-07-27/eng). Verify against the Official Journal and subsequent amendments before freezing the catalogue. Use [Commission guidance](https://digital-strategy.ec.europa.eu/en/policies/regulatory-framework-ai) for interpretation context. R1 covers only these candidate rules.

| ID                  | Pinpoint                          | R1 applicability or assertion                                                                                                                                       | Evidence and decision                                                                                               |
| ------------------- | --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| R1-SCOPE            | Arts. 2(1), 3(1), 3(3), 3(4)      | Establish AI system, EU nexus, and provider and deployer roles separately                                                                                           | Intended purpose, technical description, deployment and actor records. Unknown facts require review.                |
| R1-RISK             | Art. 6(2)–(4), Annex III 4(a)     | Proposed high-risk classification for materially influential recruitment screening                                                                                  | Review workflow and actual use. Document any Art. 6(3) exception rationale and profiling facts before adjudication. |
| R1-DATE             | Arts. 111 and 113(c)(i)           | R1 is modelled after 2 December 2027 for the Annex III requirements in Chapter III Sections 1–3, subject to the provision's exceptions                              | Keep date applicability separate from classification and verify transitional facts.                                 |
| R1-LOG              | Arts. 12(1), 19(1), 26(6)         | Review automated recording and applicable retention duties by actor                                                                                                 | Inspect configuration, synthetic operational records, custody, and retention evidence.                              |
| R1-CONTROL          | Art. 14(1), (4), particularly (d) | Design allows an assigned human to disregard, override, or reverse a recommendation as appropriate                                                                  | Demonstrate override and record counterexamples. Review training, procedure, and limitations separately.            |
| R1-OPERATOR         | Art. 26(2)                        | Deployer assigns oversight to people with the necessary competence, training, authority and support                                                                 | Documentary evidence and reviewer judgement.                                                                        |
| R1-FRIA             | Art. 27(1)                        | For the assumed ordinary private employer and Annex III 4(a) use, no trigger identified in the modelled facts                                                       | Confirm employer does not provide public services and no other covered use or actor applies.                        |
| R1-WORKER-NOTICE    | Art. 26(7)                        | Before workplace use, assess the employer’s duty to inform affected workers and their representatives. Identify who is affected and which notification rules apply. | Record recipients, applicable procedures, notice content, and dates relative to first use.                          |
| R1-APPLICANT-NOTICE | Art. 26(11)                       | If R1 is confirmed high-risk under Annex III, assess notice to applicants subject to AI-assisted decisions.                                                         | Review the applicant notice and evidence it was delivered to affected applicants.                                   |

These two entries require independent regulatory review. The current proof scenarios exclude notice delivery, so the proof cannot establish whether either duty was satisfied. See [Article 26 in the Commission’s AI Act Service Desk](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-26).

## Obligation expressibility matrix 0.1

The denominator is eight selected obligation units from the catalogue. Count each unit once, including conditional or inapplicable duties in this scope. Scope, classification and date are prerequisite decisions and do not add to the count. The Article 14 unit covers the bounded override capability in paragraph 4(d). Other oversight duties and articles outside this inventory are outside the denominator. This is a proposed design assessment. Executable checks cover the bounded predicates listed below.

| Obligation and actor                              | Trigger or exception to settle                                                                                                                               | Candidate assertion and evidence                                                                                                                                               | Expressibility and remaining gap                                                                                                 |
| ------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------- |
| R1-LOG-RECORD · Art. 12(1) · Provider             | Applicable high-risk system                                                                                                                                  | Event recording enabled for the assessed version. Use configuration and observed event records.                                                                                | Partially expressible. Selected traces leave lifetime event coverage open.                                                       |
| R1-LOG-PROVIDER · Art. 19(1) · Provider           | Logs under provider control. Establish applicable retention window and legal exceptions.                                                                     | Retention covers the settled window. Use custody determination, inventory and timestamps.                                                                                      | Deterministic given a recorded human determination of custody, applicable period and inventory completeness.                     |
| R1-LOG-DEPLOYER · Art. 26(6) · Deployer           | Logs under deployer control. Establish applicable retention window and legal exceptions.                                                                     | Retention covers the settled window. Use the deployer’s custody determination, inventory and timestamps.                                                                       | Deterministic given a recorded human determination of custody, applicable period and inventory completeness.                     |
| R1-CONTROL · Art. 14(4)(d) · Provider design      | Applicable high-risk system. Establish appropriate and proportionate oversight for the use.                                                                  | Authorised operator can override the tested recommendation. Use versioned control observations.                                                                                | Partially expressible. One working path leaves wider availability and effectiveness open.                                        |
| R1-OPERATOR · Art. 26(2) · Deployer               | Applicable high-risk system. Establish the required oversight functions.                                                                                     | Each required function has an assigned person with a current accepted determination of competence, training, authority and support. Use assignment records and determinations. | Deterministic given a recorded human determination. Recording the determination leaves its substantive adequacy to the reviewer. |
| R1-WORKER-NOTICE · Art. 26(7) · Employer deployer | Use in the workplace. Identify affected workers, representatives and applicable notice procedures.                                                           | Confirmed recipients appear in delivery records dated before first use. Use recipient determinations, notices and delivery records.                                            | Partially expressible. Content adequacy and local procedures require review.                                                     |
| R1-APPLICANT-NOTICE · Art. 26(11) · Deployer      | Annex III high-risk system assisting decisions about natural persons. Review any separate Art. 50 duties.                                                    | Confirmed affected applicants received the notice. Use decision cohort, notice version and delivery records.                                                                   | Partially expressible. Completeness of the affected population and adequacy of notice remain open.                               |
| R1-FRIA · Art. 27(1) · Covered deployer           | Establish covered actor and use, including statutory exclusions. Ordinary private employer status in R1 does not independently establish every trigger fact. | Record the applicability determination and assessment evidence if triggered.                                                                                                   | Requires judgement for substantive assessment. Recording its existence gives no coverage credit for adequacy.                    |

Proposed counts: **0 fully deterministic, 3 deterministic given a recorded human determination, 4 partially expressible, 1 requires judgement**. These are obligation-level counts for the selected scope. The next-stage cases exercise bounded notice and retention evidence. The obligation-level counts remain unchanged.

## Four-state assertion semantics

Evaluate the applicability gate first. A supported negative gate yields **Not Applicable**. An unresolved gate yields **Undetermined**. For an applicable assertion, authoritative, sufficiently complete and current facts yield **True** when the predicate holds or **False** when they establish it fails. Missing, partial, conflicting or stale evidence yields **Undetermined** when it leaves the predicate unsettled. A bounded assertion can be True while the wider obligation remains open. Keep the assertion result, input evidence and clause coverage together.

## Proposed product case outcomes

Assess each case independently using the [input brief](regulatory-audit-independent-review.md). Identical facts, recorded determinations, rule version and assessment date must yield the same state and reason on replay. The nine provisional cases run via `python -m pytest --noconftest -o addopts='' tests/unit/test_r1_product_assertions.py -q`. The evaluator consumes settled applicability and roster or override facts for the assessment date. It leaves legal classification, evidence authority and evidence collection to upstream review.

| ID  | Assertion under test                                                              | Expected state | Expected reason or boundary                                                                                |
| --- | --------------------------------------------------------------------------------- | -------------- | ---------------------------------------------------------------------------------------------------------- |
| P01 | Required oversight functions have current accepted assignments and determinations | True           | Evidence covers every function in the settled scope.                                                       |
| P02 | Same assignment predicate                                                         | False          | A complete authoritative roster establishes one required function is unassigned.                           |
| P03 | Same assignment predicate                                                         | Undetermined   | No assignment roster is supplied.                                                                          |
| P04 | Same assignment predicate                                                         | Undetermined   | The roster establishes only partial coverage. The other function’s status is unknown.                      |
| P05 | Bounded override capability for the assessed version                              | Undetermined   | Equally applicable records conflict and neither is established as authoritative. Preserve both references. |
| P06 | Bounded override capability for the assessed version                              | Undetermined   | The only evidence covers a prior version. Preserve its historical result.                                  |
| P07 | R1 deployer oversight assignment                                                  | Not Applicable | The territorial gate is established as false for this case.                                                |
| P08 | R1 deployer oversight assignment                                                  | Undetermined   | EU nexus remains established. AI-system and high-risk classification remain unsettled.                     |
| P09 | R1 deployer oversight assignment                                                  | Not Applicable | A recorded determination establishes a valid high-risk exception for this specific duty.                   |

## Next-stage Article 26 evidence checks

Source: [Article 26, paragraphs 11, 7 and 6](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-26). The checks consume reviewed applicability and evidence facts. Each scope identifies the assessed system version, deployment and applicable procedure or retention determination. Change the scope when any of those bindings changes. Dates and timestamps include a timezone, and the assessment instant is explicit.

| Clause                    | Reviewed inputs                                                                                                                                                                              | Product assertion and coverage limit                                                                                                                                                                                                 |
| ------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 26(11), applicant notice  | Annex III applicability determination, complete affected cohort, reviewed notice version and procedure, and recipient outcome records.                                                       | Every required recipient was informed in the assessed scope. The test checks notification evidence. Cohort selection, notice adequacy and any Article 50 duties remain separate.                                                     |
| 26(7), worker notice      | Workplace applicability, complete list of affected workers and applicable representatives, reviewed procedure, notification records and first-use timestamp.                                 | Every required recipient was informed strictly before first workplace use. The test checks recipients and timing. National procedures and notice adequacy require review.                                                            |
| 26(6), deployer retention | Reviewed custody scope and complete in-scope log inventory, per-log deadline reflecting the applicable period and any exception, and evidence of continuous retention or confirmed deletion. | Every in-scope log was retained through its deadline. The test checks observed retention. A configured policy alone supplies no such evidence. The reviewer establishes custody, calculates the deadline and confirms the inventory. |

A settled negative applicability decision gives **Not Applicable**. Evidence covering the whole reviewed cohort or inventory gives **True**. A confirmed missed recipient, late worker notice or early deletion gives **False**. Missing scope, missing or conflicting evidence, and evidence bound to a different scope leave the affected predicate **Undetermined**. A confirmed failure for one established member can establish failure of the whole predicate even if another member's evidence is incomplete. An incomplete observation alone gives no result and does not override conclusive evidence. Conflicting conclusive accounts for the same recipient or log remain unresolved. A malformed recipient or log identity in the assessed scope leaves the check unresolved. For each notice recipient, supply reviewed accounts of the first qualifying notification outcome. Exclude later reminders during evidence preparation. The predicate compares accounts of that same outcome. The product does not read or classify arbitrary raw logs or notice records.

Run the existing cases and the three new assertion groups:

```sh
python -m pytest --noconftest -o addopts='' -m unit tests/unit/test_r1_product_assertions.py tests/unit/test_r1_article_26_evidence.py -q
```

The new cases compare state, reason and evidence references on replay with identical inputs and with reversed evidence order. The synthetic cases remain unfrozen pending review. These checks add clause-level evidence without adding obligation units to the eight-unit denominator.

## Provider logging evidence checks

| Clause | Reviewed inputs | Product assertion and coverage limit |
| --- | --- | --- |
| [Article 12(1)](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-12), automatic recording | Review the high-risk applicability decision and the selected event exercise list for an identified system version and configuration. Supply a trace or an equivalent observation showing whether each exercised event was recorded automatically, with its evidence reference and observation time. | Verify automatic recording for the selected exercises. A passing trace set leaves lifetime coverage and the wider event catalogue open. A configuration setting or a manual log entry alone does not establish the outcome. |
| [Article 19(1)](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-19), provider retention | Review the inventory of automatically generated logs under provider control. Supply a per-log deadline from the applicable period, taking account of the statutory minimum and any applicable Union or national rule. Bind the inventory and continuous retention or deletion evidence to the provider custody scope. | Verify observed retention through each deadline. The evaluator uses the reviewed deadlines and custody decision. A configured policy or a record ending short of the deadline leaves retention unproven. |

The scope identifies the version and exercise or custody determination. Use separate provider and deployer scope IDs. Each check uses an explicit, timezone-aware assessment instant and compares only observations in its scope. Confirmed recording failures or premature deletions yield **False**. Complete consistent observations yield **True**. Incomplete or conflicting evidence remains **Undetermined** where it leaves the predicate unsettled. A settled negative applicability decision yields **Not Applicable**.

The synthetic tests cover these outcomes, including stale scope, conflicting observations, exact retention cutoff and deletion just before it. They compare state, reason and evidence references with evidence order reversed. The eight obligation units remain the denominator. These cases remain provisional and unfrozen.

```sh
python -m pytest --noconftest -o addopts='' -m unit tests/unit/test_r1_provider_logging.py -q
```

## Separate machinery evidence

AGC verification at `d19774a5e86e928b671c76a92c7cc15983d9ff0e` and the synthetic Gate 1 replay address bundle integrity. They contribute no regulatory obligation coverage in DAS-118. Tenant isolation, self-approval rejection and raw evidence consistency checks belong in separate machinery acceptance. The AGC access thread is for any unresolved access or source identity issue.

Authorised real-evidence calibration is a later step. Capture reviewers’ fact and judgement records independently before comparing them. Differences in settled facts or interpretations are findings. Different results on identical settled inputs, rule version and assessment date indicate a determinism defect.

### AGC access check for Gate 1

An authorised evaluator can check the pinned verifier without printing private source contents:

```sh
gh api 'repos/DashFin-FarDb/agc-grac/contents/verifier/verifier.py?ref=d19774a5e86e928b671c76a92c7cc15983d9ff0e' --jq .sha
```

Compare the command output with the expected Git blob ID `8450714309c1f86f465661810532cfd8516224c4`.

A match completes the access and file identity check. The matching blob ID is already in the [completed review record](regulatory-audit-independent-review.md#copyable-case-record). Use that entry as evidence without rerunning the command or posting a duplicate confirmation.

If the ID differs or the command fails, use the [AGC access thread](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/2097#discussion_r4889293616) to resolve the mismatch or access blocker before assessing Gate 1.

A Gate 1 replay is a separate step. If a replay is needed, run `python3 -m verifier` from the pinned AGC checkout using the existing synthetic Gate 1 bundle, then compare the baseline and altered-bundle results with the existing replay evidence. Keep that assessment separate from DAS-118.
