"use client";

import Link from "next/link";
import { useState } from "react";

import assertions from "./audit-cases.json";

type Section = (typeof assertions)[number];
type Case = Section["cases"][number];
type Assertion = {
  obligation: string;
  outcome: string;
  reason: string;
  evidence: string[];
  gap: string;
};

function selectAssertion(section: Section, selected: Case): Assertion {
  return {
    obligation: section.id,
    outcome: selected.outcome,
    reason: selected.reason,
    evidence: [...selected.evidence],
    gap: selected.gap,
  };
}

function outcomeClass(outcome: string): string {
  return `audit-outcome audit-outcome-${outcome.toLowerCase().replaceAll(" ", "-")}`;
}

function AuditControls({
  section,
  sectionIndex,
  caseIndex,
  onSectionChange,
  onCaseChange,
}: Readonly<{
  section: Section;
  sectionIndex: number;
  caseIndex: number;
  onSectionChange: (value: string) => void;
  onCaseChange: (value: string) => void;
}>) {
  return (
    <div className="audit-controls">
      <label htmlFor="audit-obligation">Obligation</label>
      <select
        id="audit-obligation"
        value={sectionIndex}
        onChange={(event) => onSectionChange(event.target.value)}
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
        onChange={(event) => onCaseChange(event.target.value)}
      >
        {section.cases.map((item, index) => (
          <option value={index} key={item.reason}>
            {item.outcome} · {item.reason}
          </option>
        ))}
      </select>
    </div>
  );
}

function AuditViewNavigation({
  showCertificate,
  onToggleCertificate,
}: Readonly<{ showCertificate: boolean; onToggleCertificate: () => void }>) {
  return (
    <nav aria-label="Walkthrough views" className="audit-tabs">
      <a href="#client">Client</a>
      <a href="#maintainer">Maintainer</a>
      <button
        type="button"
        aria-pressed={showCertificate}
        onClick={onToggleCertificate}
      >
        AGC certificate {showCertificate ? "shown" : "hidden"}
      </button>
    </nav>
  );
}

function ClientAssertionCard({
  section,
  selected,
}: Readonly<{
  section: Section;
  selected: Assertion;
}>) {
  return (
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
  );
}

function EvidenceReferences({ evidence }: Readonly<{ evidence: string[] }>) {
  if (!evidence.length) return <>No evidence references supplied</>;

  return (
    <ul>
      {evidence.map((ref) => (
        <li key={ref}>
          <code>{ref}</code>
        </li>
      ))}
    </ul>
  );
}

function MaintainerEvidenceCard({
  selected,
}: Readonly<{ selected: Assertion }>) {
  return (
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
          <EvidenceReferences evidence={selected.evidence} />
        </dd>
        <dt>Open gap</dt>
        <dd>{selected.gap}</dd>
      </dl>
    </section>
  );
}

function CertificateCard({ selected }: Readonly<{ selected: Assertion }>) {
  return (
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
          Gate 1 replay pending. Blob identity alone does not record evaluator
          confirmation.
        </dd>
      </dl>
    </section>
  );
}

export default function RegulatoryAuditPage() {
  const [sectionIndex, setSectionIndex] = useState(0);
  const [caseIndex, setCaseIndex] = useState(0);
  const [showCertificate, setShowCertificate] = useState(true);
  const section = assertions[sectionIndex];
  const selected = selectAssertion(section, section.cases[caseIndex]);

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
      <AuditControls
        section={section}
        sectionIndex={sectionIndex}
        caseIndex={caseIndex}
        onSectionChange={changeSection}
        onCaseChange={(value) => setCaseIndex(Number(value))}
      />
      <AuditViewNavigation
        showCertificate={showCertificate}
        onToggleCertificate={() => setShowCertificate((shown) => !shown)}
      />
      <div className="audit-view-grid">
        <ClientAssertionCard section={section} selected={selected} />
        <MaintainerEvidenceCard selected={selected} />
        {showCertificate && <CertificateCard selected={selected} />}
      </div>
    </main>
  );
}
