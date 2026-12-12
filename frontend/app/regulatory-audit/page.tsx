"use client";

import Link from "next/link";
import { useState } from "react";

type Outcome = "True" | "False" | "Undetermined" | "Not Applicable";

type Assertion = {
  obligation: string;
  outcome: Outcome;
  reason: string;
  evidence: string[];
  gap: string;
};

const assertions = [
  {
    id: "R1-OPERATOR",
    label: "Oversight assignments",
    cases: [
      {
        outcome: "True",
        reason: "required_assignments_supported",
        evidence: ["roster-current", "training-record-1"],
        gap: "Human determination of competence, training, authority and support remains subject to review.",
      },
      {
        outcome: "False",
        reason: "required_function_unassigned",
        evidence: ["roster-current"],
        gap: "The complete roster identifies an unassigned required function.",
      },
      {
        outcome: "Undetermined",
        reason: "roster_missing",
        evidence: [],
        gap: "No oversight assignment roster was supplied.",
      },
      {
        outcome: "Undetermined",
        reason: "assignment_evidence_incomplete",
        evidence: ["assignment-screening"],
        gap: "The second required assignment has no record.",
      },
      {
        outcome: "Not Applicable",
        reason: "high_risk_exception",
        evidence: ["reviewed-exception"],
        gap: "The reviewed exception determination excludes this high-risk duty.",
      },
    ],
  },
  {
    id: "R1-CONTROL",
    label: "Human override observation",
    cases: [
      {
        outcome: "Undetermined",
        reason: "conflicting_override_observations",
        evidence: ["override-observation-a", "override-observation-b"],
        gap: "An independent reviewer must determine which record is authoritative.",
      },
      {
        outcome: "Undetermined",
        reason: "override_evidence_version_mismatch",
        evidence: ["override-version-1"],
        gap: "The observation is bound to version 1 while the assessed system is version 2.",
      },
      {
        outcome: "True",
        reason: "override_observed",
        evidence: ["override-version-2"],
        gap: "This confirms the selected observation only. It does not establish broader operational performance.",
      },
      {
        outcome: "False",
        reason: "override_failed",
        evidence: ["override-version-2"],
        gap: "The selected bound observation records an unsuccessful override.",
      },
    ],
  },
  {
    id: "R1-NOTICE",
    label: "Applicant and worker notices",
    cases: [
      {
        outcome: "True",
        reason: "notice_supported",
        evidence: ["cohort-reviewed", "notice-records"],
        gap: "The assertion checks reviewed recipients and recorded timing. It does not judge notice adequacy.",
      },
      {
        outcome: "False",
        reason: "notice_failed",
        evidence: ["recipient-miss"],
        gap: "A reviewed record confirms a missed or late required notice.",
      },
      {
        outcome: "Undetermined",
        reason: "notice_evidence_unsettled",
        evidence: ["partial-cohort"],
        gap: "The recipient set or notification evidence is incomplete or conflicting.",
      },
      {
        outcome: "Not Applicable",
        reason: "article_26_duty_excluded",
        evidence: ["applicability-review"],
        gap: "A settled applicability decision excludes the duty.",
      },
    ],
  },
  {
    id: "R1-LOG",
    label: "Provider and deployer logs",
    cases: [
      {
        outcome: "True",
        reason: "retention_supported",
        evidence: ["log-inventory", "retention-observation"],
        gap: "The assertion checks reviewed inventory and observed retention through reviewed deadlines.",
      },
      {
        outcome: "False",
        reason: "retention_failed",
        evidence: ["early-deletion"],
        gap: "A record confirms deletion before the applicable deadline.",
      },
      {
        outcome: "Undetermined",
        reason: "retention_evidence_unsettled",
        evidence: ["partial-retention"],
        gap: "Custody, inventory, deadline or continuity evidence remains unresolved.",
      },
      {
        outcome: "Not Applicable",
        reason: "article_19_duty_excluded",
        evidence: ["applicability-review"],
        gap: "A settled applicability decision excludes the duty.",
      },
    ],
  },
] as const;

const outcomeOrder: Outcome[] = [
  "True",
  "False",
  "Undetermined",
  "Not Applicable",
];

function selectAssertion(sectionIndex: number, caseIndex: number): Assertion {
  const section = assertions[sectionIndex];
  const selected = section.cases[caseIndex];
  return {
    obligation: section.id,
    outcome: selected.outcome,
    reason: selected.reason,
    evidence: [...selected.evidence],
    gap: selected.gap,
  };
}

function outcomeClass(outcome: Outcome): string {
  return `audit-outcome audit-outcome-${outcome.toLowerCase().replaceAll(" ", "-")}`;
}

export default function RegulatoryAuditPage() {
  const [sectionIndex, setSectionIndex] = useState(0);
  const [caseIndex, setCaseIndex] = useState(0);
  const [showCertificate, setShowCertificate] = useState(true);
  const section = assertions[sectionIndex];
  const selected = selectAssertion(sectionIndex, caseIndex);

  function changeSection(value: string) {
    setSectionIndex(Number(value));
    setCaseIndex(0);
  }

  return (
    <main className="workspace-section audit-walkthrough">
      <nav aria-label="Audit workspace links">
        <Link href="/workspace">Client workspace</Link>
        {" · "}
        <Link href="/maintainer">Maintainer workspace</Link>
      </nav>

      <header className="audit-header">
        <p className="audit-eyebrow">
          FarDb / GRAC · Synthetic product assessment
        </p>
        <h1>Regulatory audit walkthrough</h1>
        <p>
          Sample assertion outcomes for a fictional EU recruitment system. These
          fixtures are provisional and under independent review.
        </p>
      </header>

      <div className="audit-controls">
        <label htmlFor="audit-obligation">Obligation</label>
        <select
          id="audit-obligation"
          value={sectionIndex}
          onChange={(event) => changeSection(event.target.value)}
        >
          {assertions.map((item, index) => (
            <option value={index} key={item.id}>
              {item.id} · {item.label}
            </option>
          ))}
        </select>
        <label htmlFor="audit-outcome">Expected state</label>
        <select
          id="audit-outcome"
          value={caseIndex}
          onChange={(event) => setCaseIndex(Number(event.target.value))}
        >
          {outcomeOrder.map((outcome) => {
            const index = section.cases.findIndex(
              (item) => item.outcome === outcome,
            );
            return index >= 0 ? (
              <option value={index} key={outcome}>
                {outcome}
              </option>
            ) : null;
          })}
        </select>
      </div>

      <nav aria-label="Walkthrough views" className="audit-tabs">
        <a href="#client">Client</a>
        <a href="#maintainer">Maintainer</a>
        <button
          type="button"
          aria-pressed={showCertificate}
          onClick={() => setShowCertificate((shown) => !shown)}
        >
          AGC certificate {showCertificate ? "shown" : "hidden"}
        </button>
      </nav>

      <div aria-live="polite" className="audit-view-grid">
        <section
          id="client"
          tabIndex={-1}
          aria-labelledby="client-heading"
          className="workspace-section audit-card"
        >
          <p className="audit-eyebrow">Client view</p>
          <h2 id="client-heading">{section.label}</h2>
          <p>{selected.obligation} · EU recruitment assessment</p>
          <p className={outcomeClass(selected.outcome)}>{selected.outcome}</p>
          <dl>
            <dt>Reason</dt>
            <dd>
              <code>{selected.reason}</code>
            </dd>
            <dt>Reviewer decision</dt>
            <dd>Independent review pending</dd>
          </dl>
        </section>

        <section
          id="maintainer"
          tabIndex={-1}
          aria-labelledby="maintainer-heading"
          className="workspace-section audit-card"
        >
          <p className="audit-eyebrow">Maintainer view</p>
          <h2 id="maintainer-heading">Evidence and coverage</h2>
          <dl>
            <dt>Assertion</dt>
            <dd>{selected.obligation}</dd>
            <dt>State and reason</dt>
            <dd>
              <span className={outcomeClass(selected.outcome)}>
                {selected.outcome}
              </span>{" "}
              · <code>{selected.reason}</code>
            </dd>
            <dt>Evidence references</dt>
            <dd>
              {selected.evidence.length ? (
                <ul>
                  {selected.evidence.map((ref) => (
                    <li key={ref}>
                      <code>{ref}</code>
                    </li>
                  ))}
                </ul>
              ) : (
                "No evidence references supplied"
              )}
            </dd>
            <dt>Open gap</dt>
            <dd>{selected.gap}</dd>
          </dl>
        </section>

        {showCertificate && (
          <section
            id="certificate"
            tabIndex={-1}
            aria-labelledby="certificate-heading"
            className="workspace-section audit-card audit-certificate"
          >
            <p className="audit-eyebrow">AGC certificate view · Gate 1</p>
            <h2 id="certificate-heading">Bundle integrity</h2>
            <p>
              Cryptographic verification is tracked separately from regulatory
              obligation coverage.
            </p>
            <dl>
              <dt>Pinned AGC source</dt>
              <dd>
                <code>d19774a5e86e928b671c76a92c7cc15983d9ff0e</code>
              </dd>
              <dt>Bundle check status</dt>
              <dd>Evaluator access confirmation pending</dd>
              <dt>R1 assertion result</dt>
              <dd>
                <span className={outcomeClass(selected.outcome)}>
                  {selected.outcome}
                </span>{" "}
                · <code>{selected.reason}</code>
              </dd>
              <dt>Verification status</dt>
              <dd>
                Gate 1 replay pending. Blob identity alone does not record
                evaluator confirmation.
              </dd>
            </dl>
          </section>
        )}
      </div>
    </main>
  );
}
