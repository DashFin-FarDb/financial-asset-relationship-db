"use client";

import React, { useEffect, useRef, useState } from "react";
import axios from "axios";
import { api } from "../lib/api";
import type {
  AGCCertificationSummary,
  DomainOnboardingReceipt,
  OnboardingBlueprintResponse,
  OnboardingProposalPreflightResponse,
  TenantOnboardingStatus,
} from "../types/api";

const FALLBACK_BLUEPRINT: OnboardingBlueprintResponse = {
  contract_version: "grac.v1",
  attestation_version: "v2",
  disclosure_policy_ref:
    "docs/strategy/claims-and-truth-policy.md#client-sla-telemetry-boundary",
  registered_domains: ["financial", "human_resources"],
  governed_predicates: ["financial.bond.issuer_reference@1"],
  stages: [
    {
      stage_id: "workspace_identity",
      pillar: "FarDb",
      title: "1. Tenant Workspace & Separation of Duties",
      summary:
        "Bind an authenticated session to an isolated TenantContext and verify distinct proposer (analyst) and acceptor/operator principals.",
      required_role: "viewer",
    },
    {
      stage_id: "domain_conformance",
      pillar: "FarDb",
      title: "2. Domain Adapter & Predicate Conformance",
      summary:
        "Run DomainConformanceSuite over a registered DomainAdapter and inspect predicate alignment with the frozen GRAC v1 contract.",
      required_role: "analyst",
    },
    {
      stage_id: "grac_proposal_preflight",
      pillar: "GRAC",
      title: "3. Governed Assertion Proposal Preflight",
      summary:
        "Dry-run validate a candidate GRAC v1 assertion proposal (explicit confidence rules, bitemporal bounds, and separation of duties) without mutating the append-only store.",
      required_role: "analyst",
    },
    {
      stage_id: "agc_readiness_gate",
      pillar: "AGC",
      title: "4. Algebraic Graph Certification Readiness Gate",
      summary:
        "Verify RFC 8785 JCS v2 deterministic snapshot canonicalization readiness under the claims-and-truth-policy protected-disclosure boundary.",
      required_role: "viewer",
    },
  ],
  role_matrix: [
    {
      role: "viewer",
      grac_authority: "read_only",
      responsibilities:
        "Inspect tenant onboarding status, public assertion explanations, and redacted AGC summaries.",
    },
    {
      role: "analyst",
      grac_authority: "proposer",
      responsibilities:
        "Verify domain conformance, run proposal preflights, and submit Proposed assertions.",
    },
    {
      role: "operator",
      grac_authority: "acceptor / rebuild_operator",
      responsibilities:
        "Review and determine assertions proposed by a distinct principal, and trigger fenced graph rebuilds.",
    },
  ],
};

function formatApiError(error: unknown, fallback: string): string {
  if (axios.isAxiosError(error)) {
    const status = error.response?.status;
    const detail = (error.response?.data as { detail?: unknown } | undefined)
      ?.detail;
    if (typeof detail === "string") {
      const trimmed = detail.trim();
      if (trimmed && trimmed.length <= 256) {
        return trimmed;
      }
    }
    if (status === 401) return "Authentication failed or session expired.";
    if (status === 403)
      return "Access denied for the active role or tenant boundary.";
    if (status === 429) return "Rate limit reached; please wait and retry.";
  }
  return fallback;
}

function PillarBadge({ pillar }: Readonly<{ pillar: string }>) {
  const styles: Record<string, string> = {
    FarDb: "bg-blue-100 text-blue-800 border-blue-200",
    GRAC: "bg-emerald-100 text-emerald-800 border-emerald-200",
    AGC: "bg-indigo-100 text-indigo-800 border-indigo-200",
    Governance: "bg-amber-100 text-amber-800 border-amber-200",
  };
  const cls = styles[pillar] ?? "bg-slate-100 text-slate-800 border-slate-200";
  return (
    <span
      className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-semibold ${cls}`}
    >
      {pillar}
    </span>
  );
}

function isVerifiedEnvelope(summary: AGCCertificationSummary): boolean {
  return (
    summary.mode === "jcs_provenance_envelope" &&
    summary.certificate_status === "envelope_verified" &&
    summary.deterministic_canonicalization_ready === true
  );
}

function getAGCVerificationLabel(summary: AGCCertificationSummary): string {
  if (summary.certificate_status === "failed") {
    if (
      summary.diagnostics?.includes(
        "Authoritative graph is unavailable; AGC readiness cannot be verified.",
      )
    ) {
      return "Authoritative graph unavailable";
    }
    return "Verification not established";
  }
  if (isVerifiedEnvelope(summary)) {
    return "Provenance envelope verified";
  }
  if (
    summary.mode === "external_agc_plugin" &&
    summary.certificate_status === "plugin_verified"
  ) {
    return "External AGC verifier reported verified";
  }
  return "Verification status unavailable";
}

function AGCReadinessCard({
  summary,
  policyRef,
}: Readonly<{
  summary: AGCCertificationSummary | null;
  policyRef: string;
}>) {
  return (
    <section
      aria-labelledby="agc-gate-heading"
      className="rounded-xl border border-indigo-200 bg-indigo-50/50 p-6 shadow-sm"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="text-xs font-semibold uppercase tracking-wider text-indigo-700">
            Stage 4 — Algebraic Graph Certification (AGC) Boundary
          </p>
          <h3
            id="agc-gate-heading"
            className="mt-1 text-lg font-bold text-slate-900"
          >
            RFC 8785 JCS Attestation & Protected-Disclosure Gate
          </h3>
        </div>
        <PillarBadge pillar="AGC" />
      </div>

      <p className="mt-2 text-sm text-slate-700">
        Per{" "}
        <code className="rounded bg-white px-1.5 py-0.5 text-xs">
          {policyRef}
        </code>
        , proprietary AGC implementation internals and raw graph hashes are
        excluded from client telemetry. The default check tests deterministic
        RFC 8785 JCS canonicalization. It is not independent AGC certification
        or proof that all source records were ingested.
      </p>

      {summary ? (
        <dl className="mt-4 grid gap-3 sm:grid-cols-3 text-sm">
          <div className="rounded-lg bg-white p-3 border border-indigo-100">
            <dt className="text-xs text-slate-500">Verification Result</dt>
            <dd className="mt-1 font-semibold text-slate-900">
              {getAGCVerificationLabel(summary)}
            </dd>
          </div>
          {summary.mode === "jcs_provenance_envelope" && (
            <div className="rounded-lg bg-white p-3 border border-indigo-100">
              <dt className="text-xs text-slate-500">JCS Determinism</dt>
              <dd className="mt-1 font-semibold text-slate-900">
                {isVerifiedEnvelope(summary) ? "Verified (v2)" : "Not Ready"}
              </dd>
            </div>
          )}
          <div className="rounded-lg bg-white p-3 border border-indigo-100">
            <dt className="text-xs text-slate-500">Proprietary Redaction</dt>
            <dd className="mt-1 font-semibold text-emerald-700">
              Enforced (True)
            </dd>
          </div>
        </dl>
      ) : (
        <p className="mt-4 text-xs text-slate-600">
          Verification status unavailable until sign-in.
        </p>
      )}
    </section>
  );
}

function DomainConformanceSection({
  domains,
  token,
  canPropose,
}: Readonly<{
  domains: string[];
  token: string | null;
  canPropose: boolean;
}>) {
  const [selectedDomain, setSelectedDomain] = useState(
    domains[0] ?? "financial",
  );
  const [receipt, setReceipt] = useState<DomainOnboardingReceipt | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function handleVerify() {
    if (!token || !canPropose) return;
    setLoading(true);
    setError("");
    try {
      const res = await api.verifyDomainOnboarding(token, selectedDomain);
      setReceipt(res);
    } catch (err) {
      setError(formatApiError(err, "Domain conformance verification failed."));
      setReceipt(null);
    } finally {
      setLoading(false);
    }
  }

  return (
    <section
      aria-labelledby="domain-onboarding-heading"
      className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="text-xs font-semibold uppercase tracking-wider text-slate-500">
            Stage 2 — Domain & Predicate Onboarding
          </p>
          <h3
            id="domain-onboarding-heading"
            className="mt-1 text-lg font-bold text-slate-900"
          >
            DomainAdapter Conformance & GRAC Predicate Alignment
          </h3>
        </div>
        <PillarBadge pillar="FarDb" />
      </div>

      <div className="mt-4 flex flex-wrap items-end gap-3">
        <div>
          <label
            htmlFor="onboarding-domain-select"
            className="block text-xs font-medium text-slate-700"
          >
            Registered Domain Pack
          </label>
          <select
            id="onboarding-domain-select"
            value={selectedDomain}
            onChange={(e) => {
              setSelectedDomain(e.target.value);
              setReceipt(null);
            }}
            className="mt-1 rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900"
          >
            {domains.map((domainId) => (
              <option key={domainId} value={domainId}>
                {domainId}
              </option>
            ))}
          </select>
        </div>

        <button
          type="button"
          disabled={!token || !canPropose || loading}
          onClick={() => void handleVerify()}
          className="rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-slate-300"
        >
          {loading ? "Running Conformance..." : "Run Conformance Check"}
        </button>
      </div>

      {(!token || !canPropose) && (
        <p className="mt-3 text-xs text-slate-500">
          Requires an authenticated analyst, operator, or admin session.
        </p>
      )}

      {error && (
        <p role="alert" className="mt-3 text-sm text-red-700">
          {error}
        </p>
      )}

      {receipt && (
        <div className="mt-4 rounded-lg border border-slate-200 bg-slate-50 p-4 text-sm">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold text-slate-900">
              Domain: {receipt.domain_id} (
              {receipt.passed ? "PASSED" : "FAILED"})
            </span>
            <span className="text-xs font-medium text-slate-600">
              Checks: {receipt.conformance_checks_run} | AGC:{" "}
              {receipt.agc_precheck_status} | Claim: {receipt.claim_class}
            </span>
          </div>
          <p className="mt-2 text-xs text-slate-700">
            Entities: {receipt.entity_types.join(", ")}
          </p>
          <p className="mt-1 text-xs text-slate-700">
            GRAC v1 Governed Predicates:{" "}
            {receipt.grac_governed_predicates.length > 0
              ? receipt.grac_governed_predicates.join(", ")
              : "None (projection-only / RESEARCH)"}
          </p>
        </div>
      )}
    </section>
  );
}

function ProposalPreflightSection({
  token,
  canPropose,
}: Readonly<{ token: string | null; canPropose: boolean }>) {
  const [assertionId, setAssertionId] = useState(
    "grac-v1-onboard-aapl-bond-01",
  );
  const [predicateId, setPredicateId] = useState(
    "financial.bond.issuer_reference@1",
  );
  const [subjectId, setSubjectId] = useState("AAPL_BOND_2030");
  const [objectId, setObjectId] = useState("AAPL");
  const [methodId, setMethodId] = useState("bond.issuer_id.resolution@1");
  const [intendedAcceptor, setIntendedAcceptor] = useState("grac_reviewer");
  const [result, setResult] =
    useState<OnboardingProposalPreflightResponse | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function handlePreflight(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !canPropose) return;
    setLoading(true);
    setError("");
    try {
      const response = await api.preflightAssertionProposal(token, {
        assertion_id: assertionId,
        predicate_id: predicateId,
        subject_id: subjectId,
        object_id: objectId,
        method_id: methodId,
        proposition: `${subjectId} references ${objectId} under ${predicateId}`,
        effective_from: "2026-08-01T00:00:00Z",
        confidence_status: "not_assessed",
        intended_acceptor_id: intendedAcceptor || null,
      });
      setResult(response);
    } catch (err) {
      setError(formatApiError(err, "Proposal preflight validation failed."));
      setResult(null);
    } finally {
      setLoading(false);
    }
  }

  return (
    <section
      aria-labelledby="grac-preflight-heading"
      className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="text-xs font-semibold uppercase tracking-wider text-slate-500">
            Stage 3 — GRAC v1 Governed Assertion Walkthrough
          </p>
          <h3
            id="grac-preflight-heading"
            className="mt-1 text-lg font-bold text-slate-900"
          >
            Side-Effect-Free Proposal & Separation-of-Duties Preflight
          </h3>
        </div>
        <PillarBadge pillar="GRAC" />
      </div>

      <form
        onSubmit={(e) => void handlePreflight(e)}
        className="mt-4 grid gap-3 sm:grid-cols-3"
      >
        <div>
          <label
            htmlFor="preflight-assertion-id"
            className="block text-xs font-medium text-slate-700"
          >
            Assertion ID
          </label>
          <input
            id="preflight-assertion-id"
            type="text"
            value={assertionId}
            onChange={(e) => {
              setAssertionId(e.target.value);
              setResult(null);
            }}
            className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
          />
        </div>
        <div>
          <label
            htmlFor="preflight-predicate-id"
            className="block text-xs font-medium text-slate-700"
          >
            GRAC Predicate ID
          </label>
          <input
            id="preflight-predicate-id"
            type="text"
            value={predicateId}
            onChange={(e) => {
              setPredicateId(e.target.value);
              setResult(null);
            }}
            className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
          />
        </div>
        <div>
          <label
            htmlFor="preflight-method-id"
            className="block text-xs font-medium text-slate-700"
          >
            Method ID
          </label>
          <input
            id="preflight-method-id"
            type="text"
            value={methodId}
            onChange={(e) => {
              setMethodId(e.target.value);
              setResult(null);
            }}
            className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
          />
        </div>
        <div>
          <label
            htmlFor="preflight-subject-id"
            className="block text-xs font-medium text-slate-700"
          >
            Subject Entity ID
          </label>
          <input
            id="preflight-subject-id"
            type="text"
            value={subjectId}
            onChange={(e) => {
              setSubjectId(e.target.value);
              setResult(null);
            }}
            className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
          />
        </div>
        <div>
          <label
            htmlFor="preflight-object-id"
            className="block text-xs font-medium text-slate-700"
          >
            Object Entity ID
          </label>
          <input
            id="preflight-object-id"
            type="text"
            value={objectId}
            onChange={(e) => {
              setObjectId(e.target.value);
              setResult(null);
            }}
            className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
          />
        </div>
        <div>
          <label
            htmlFor="preflight-acceptor-id"
            className="block text-xs font-medium text-slate-700"
          >
            Intended Reviewer (Acceptor)
          </label>
          <input
            id="preflight-acceptor-id"
            type="text"
            value={intendedAcceptor}
            onChange={(e) => {
              setIntendedAcceptor(e.target.value);
              setResult(null);
            }}
            className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
          />
        </div>

        <div className="sm:col-span-3">
          <button
            type="submit"
            disabled={!token || !canPropose || loading}
            className="rounded-md bg-emerald-600 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-700 disabled:cursor-not-allowed disabled:bg-slate-300"
          >
            {loading ? "Validating..." : "Validate GRAC Proposal Preflight"}
          </button>
        </div>
      </form>

      {error && (
        <p role="alert" className="mt-3 text-sm text-red-700">
          {error}
        </p>
      )}

      {result && (
        <div
          className={`mt-4 rounded-lg border p-4 text-sm ${
            result.valid
              ? "border-emerald-200 bg-emerald-50 text-emerald-900"
              : "border-red-200 bg-red-50 text-red-900"
          }`}
        >
          <p className="font-semibold">
            Preflight Verdict:{" "}
            {result.valid ? "VALID FOR PROPOSAL" : "REJECTED"} (
            {result.contract_version})
          </p>
          {result.projection_purpose && (
            <p className="mt-1 text-xs">
              Target Governed Scope: {result.projection_purpose} (edge:{" "}
              {result.projection_edge_type})
            </p>
          )}
          {result.errors.length > 0 && (
            <ul className="mt-2 list-disc pl-5 text-xs">
              {result.errors.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          )}
          {result.warnings.length > 0 && (
            <ul className="mt-2 list-disc pl-5 text-xs text-amber-800">
              {result.warnings.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

/**
 * Interactive FarDb-GRAC-AGC onboarding hub covering tenant session binding,
 * domain conformance, GRAC v1 proposal preflight, and AGC readiness.
 *
 * Credentials and bearer tokens remain strictly in component memory and are
 * never written to browser storage or logs.
 */
export default function OnboardingHub() {
  const [blueprint, setBlueprint] =
    useState<OnboardingBlueprintResponse>(FALLBACK_BLUEPRINT);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [tenantHeader, setTenantHeader] = useState("");
  const [token, setToken] = useState<string | null>(null);
  const [status, setStatus] = useState<TenantOnboardingStatus | null>(null);
  const [authError, setAuthError] = useState("");
  const [authLoading, setAuthLoading] = useState(false);
  const controllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    controllerRef.current = controller;
    void api
      .getOnboardingBlueprint(controller.signal)
      .then((res) => {
        if (!controller.signal.aborted && res) {
          setBlueprint(res);
        }
      })
      .catch(() => {
        // Fallback blueprint remains rendered when backend is unreachable.
      });
    return () => controller.abort();
  }, []);

  async function handleSignIn(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!username.trim() || !password) return;
    setAuthLoading(true);
    setAuthError("");
    let issuedToken: string | null = null;
    try {
      const tokenRes = await api.signInForSLA(username.trim(), password);
      issuedToken = tokenRes.access_token;
      const liveStatus = await api.getOnboardingStatus(
        issuedToken,
        tenantHeader.trim() || undefined,
      );
      setToken(issuedToken);
      setStatus(liveStatus);
    } catch (err) {
      if (issuedToken) {
        void api.signOutForSLA(issuedToken).catch(() => undefined);
      }
      setToken(null);
      setStatus(null);
      setAuthError(
        formatApiError(err, "Unable to establish tenant onboarding session."),
      );
    } finally {
      setPassword("");
      setAuthLoading(false);
    }
  }

  async function handleSignOut() {
    const activeToken = token;
    setToken(null);
    setStatus(null);
    setPassword("");
    if (activeToken) {
      try {
        await api.signOutForSLA(activeToken);
      } catch {
        // Session cleared locally even if network revocation fails.
      }
    }
  }

  return (
    <div className="space-y-6" data-testid="onboarding-hub">
      {/* Overview Banner */}
      <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-sm">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <p className="text-xs font-semibold uppercase tracking-widest text-blue-600">
              Unified Platform Onboarding — FarDb · GRAC · AGC
            </p>
            <h2 className="mt-1 text-2xl font-bold text-slate-900">
              FarDb-GRAC-AGC Interactive Onboarding Hub
            </h2>
            <p className="mt-2 max-w-3xl text-sm text-slate-600">
              Verify tenant isolation, separation-of-duties roles,{" "}
              <code>DomainAdapter</code> conformance, governed{" "}
              <code>{blueprint.contract_version}</code> assertion proposals, and
              disclosure-safe Algebraic Graph Certification readiness.
            </p>
          </div>
          <div className="rounded-lg border border-slate-200 bg-slate-50 px-4 py-2 text-xs text-slate-700">
            <div>
              Contract: <strong>{blueprint.contract_version}</strong>
            </div>
            <div>
              Attestation: <strong>{blueprint.attestation_version}</strong>
            </div>
          </div>
        </div>

        {/* 4-Stage Blueprint Cards */}
        <div className="mt-6 grid gap-4 md:grid-cols-2 lg:grid-cols-4">
          {blueprint.stages.map((stage) => (
            <div
              key={stage.stage_id}
              className="rounded-xl border border-slate-200 bg-slate-50 p-4"
            >
              <div className="flex items-center justify-between gap-2">
                <PillarBadge pillar={stage.pillar} />
                <span className="text-xs text-slate-500">
                  Role: {stage.required_role}+
                </span>
              </div>
              <h3 className="mt-2 text-sm font-bold text-slate-900">
                {stage.title}
              </h3>
              <p className="mt-1 text-xs text-slate-600">{stage.summary}</p>
            </div>
          ))}
        </div>
      </section>

      {/* Stage 1: Tenant Workspace & Separation of Duties */}
      <section
        aria-labelledby="tenant-session-heading"
        className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm"
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wider text-slate-500">
              Stage 1 — Tenant Context & Dual-Role Identity
            </p>
            <h3
              id="tenant-session-heading"
              className="mt-1 text-lg font-bold text-slate-900"
            >
              In-Memory Tenant Session & Separation-of-Duties Check
            </h3>
          </div>
          <PillarBadge pillar="FarDb" />
        </div>

        {!status ? (
          <form
            onSubmit={(e) => void handleSignIn(e)}
            className="mt-4 grid gap-3 sm:grid-cols-4 items-end"
          >
            <div>
              <label
                htmlFor="onboard-username"
                className="block text-xs font-medium text-slate-700"
              >
                Username
              </label>
              <input
                id="onboard-username"
                type="text"
                autoComplete="username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
              />
            </div>
            <div>
              <label
                htmlFor="onboard-password"
                className="block text-xs font-medium text-slate-700"
              >
                Password (in-memory only)
              </label>
              <input
                id="onboard-password"
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
              />
            </div>
            <div>
              <label
                htmlFor="onboard-tenant-id"
                className="block text-xs font-medium text-slate-700"
              >
                X-Tenant-ID (optional)
              </label>
              <input
                id="onboard-tenant-id"
                type="text"
                placeholder="default"
                value={tenantHeader}
                onChange={(e) => setTenantHeader(e.target.value)}
                className="mt-1 w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm"
              />
            </div>
            <div>
              <button
                type="submit"
                disabled={authLoading || !username.trim() || !password}
                className="w-full rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:bg-slate-300"
              >
                {authLoading ? "Verifying..." : "Inspect Tenant Readiness"}
              </button>
            </div>
          </form>
        ) : (
          <div className="mt-4 rounded-lg border border-emerald-200 bg-emerald-50 p-4 text-sm">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <p className="font-semibold text-emerald-950">
                  Active Principal: {status.actor_id} | Tenant:{" "}
                  <code>{status.tenant_id}</code>
                </p>
                <p className="mt-1 text-xs text-emerald-900">
                  Roles: {status.actor_roles.join(", ")} | Separation of Duties:{" "}
                  {status.separation_of_duties_configured
                    ? "Configured"
                    : "Single-Principal Warning"}{" "}
                  | Tenant Isolation:{" "}
                  {status.tenant_isolation_enforced ? "Enforced" : "Permissive"}
                </p>
                <p className="mt-1 text-xs text-emerald-900">
                  Ingestion Airlock:{" "}
                  {status.ingestion_airlock_readiness.chain_valid
                    ? "Shared ledger chain valid"
                    : "Shared ledger chain degraded"}{" "}
                  | Payloads &amp; Digests Redacted
                </p>
              </div>
              <button
                type="button"
                onClick={() => void handleSignOut()}
                className="rounded-md border border-emerald-700 bg-white px-3 py-1.5 text-xs font-medium text-emerald-800 hover:bg-emerald-100"
              >
                Revoke Session
              </button>
            </div>
          </div>
        )}

        {authError && (
          <p role="alert" className="mt-3 text-sm text-red-700">
            {authError}
          </p>
        )}

        <div className="mt-4 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs text-slate-600">
          <strong>Operator & Agent CLI Bootstrap:</strong> Run{" "}
          <code>
            python3 scripts/fardb_onboard.py bootstrap --seed-principals
          </code>{" "}
          to provision distinct proposer and reviewer accounts, or{" "}
          <code>python3 scripts/fardb_onboard.py agent-check</code> for branch
          and GNC contract preflight.
        </div>
      </section>

      {/* Stage 2: Domain Conformance */}
      <DomainConformanceSection
        key={`domain-${token ?? "signed-out"}`}
        domains={blueprint.registered_domains}
        token={token}
        canPropose={Boolean(status?.can_propose_assertions)}
      />

      {/* Stage 3: GRAC Proposal Preflight */}
      <ProposalPreflightSection
        key={`preflight-${token ?? "signed-out"}`}
        token={token}
        canPropose={Boolean(status?.can_propose_assertions)}
      />

      {/* Stage 4: AGC Gate */}
      <AGCReadinessCard
        summary={status?.agc_readiness ?? null}
        policyRef={blueprint.disclosure_policy_ref}
      />
    </div>
  );
}
