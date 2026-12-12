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

function auditCase(
  outcome: Outcome,
  reason: string,
  evidence: readonly string[],
  gap: string,
) {
  return { outcome, reason, evidence, gap };
}

const assertions = [
  {
    id: "R1-OPERATOR",
    label: "Oversight assignments",
    cases: [
      auditCase(
        "True",
        "required_assignments_supported",
        ["roster-current", "training-record-1"],
        "Human determination of competence, training, authority and support remains subject to review.",
      ),
      auditCase(
        "False",
        "required_function_unassigned",
        ["roster-current"],
        "The complete roster identifies an unassigned required function.",
      ),
      auditCase(
        "Undetermined",
        "roster_missing",
        [],
        "No oversight assignment roster was supplied.",
      ),
      auditCase(
        "Undetermined",
        "assignment_evidence_incomplete",
        ["assignment-screening"],
        "The second required assignment has no record.",
      ),
      auditCase(
        "Not Applicable",
        "high_risk_exception",
        ["reviewed-exception"],
        "The reviewed exception determination excludes this high-risk duty.",
      ),
    ],
  },
  {
    id: "R1-CONTROL",
    label: "Human override observation",
    cases: [
      auditCase(
        "Undetermined",
        "conflicting_override_observations",
        ["override-observation-a", "override-observation-b"],
        "An independent reviewer must determine which record is authoritative.",
      ),
      auditCase(
        "Undetermined",
        "override_evidence_version_mismatch",
        ["override-version-1"],
        "The observation is bound to version 1 while the assessed system is version 2.",
      ),
      auditCase(
        "True",
        "override_observed",
        ["override-version-2"],
        "This confirms the selected observation only. It does not establish broader operational performance.",
      ),
      auditCase(
        "False",
        "override_failed",
        ["override-version-2"],
        "The selected bound observation records an unsuccessful override.",
      ),
    ],
  },
  {
    id: "R1-NOTICE",
    label: "Applicant and worker notices",
    cases: [
      auditCase(
        "True",
        "notice_supported",
        ["cohort-reviewed", "notice-records"],
        "The assertion checks reviewed recipients and recorded timing. It does not judge notice adequacy.",
      ),
      auditCase(
        "False",
        "notice_failed",
        ["recipient-miss"],
        "A reviewed record confirms a missed or late required notice.",
      ),
      auditCase(
        "Undetermined",
        "notice_evidence_unsettled",
        ["partial-cohort"],
        "The recipient set or notification evidence is incomplete or conflicting.",
      ),
      auditCase(
        "Not Applicable",
        "article_26_duty_excluded",
        ["applicability-review"],
        "A settled applicability decision excludes the duty.",
      ),
    ],
  },
  {
    id: "R1-LOG",
    label: "Provider and deployer logs",
    cases: [
      auditCase(
        "True",
        "retention_supported",
        ["log-inventory", "retention-observation"],
        "The assertion checks reviewed inventory and observed retention through reviewed deadlines.",
      ),
      auditCase(
        "False",
        "retention_failed",
        ["early-deletion"],
        "A record confirms deletion before the applicable deadline.",
      ),
      auditCase(
        "Undetermined",
        "retention_evidence_unsettled",
        ["partial-retention"],
        "Custody, inventory, deadline or continuity evidence remains unresolved.",
      ),
      auditCase(
        "Not Applicable",
        "article_19_duty_excluded",
        ["applicability-review"],
        "A settled applicability decision excludes the duty.",
      ),
    ],
  },
] as const;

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
          {section.cases.map((item, index) => (
            <option value={index} key={item.reason}>
              {item.outcome} · {item.reason}
            </option>
          ))}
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

      <div className="audit-view-grid">
        <section
          id="client"
          tabIndex={-1}
          aria-labelledby="client-heading"
          className="workspace-section audit-card"
        >
          <p className="audit-eyebrow">Client view</p>
          <h2 id="client-heading">{section.label}</h2>
          <p>{selected.obligation} · EU recruitment assessment</p>
          <output className={outcomeClass(selected.outcome)}>
            {selected.outcome}
          </output>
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
