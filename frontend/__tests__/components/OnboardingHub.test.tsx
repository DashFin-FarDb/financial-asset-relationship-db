/**
 * Unit tests for the unified FarDb-GRAC-AGC OnboardingHub component.
 */

import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom";
import OnboardingHub from "../../app/components/OnboardingHub";
import { api } from "../../app/lib/api";

jest.mock("../../app/lib/api");

const mockedApi = api as jest.Mocked<typeof api>;

const MOCK_BLUEPRINT = {
  contract_version: "grac.v1",
  attestation_version: "v2",
  disclosure_policy_ref:
    "docs/strategy/claims-and-truth-policy.md#client-sla-telemetry-boundary",
  registered_domains: ["financial", "human_resources"],
  governed_predicates: ["financial.bond.issuer_reference@1"],
  stages: [
    {
      stage_id: "workspace_identity",
      pillar: "FarDb" as const,
      title: "1. Tenant Workspace & Separation of Duties",
      summary: "Bind an authenticated session to an isolated TenantContext.",
      required_role: "viewer",
    },
    {
      stage_id: "domain_conformance",
      pillar: "FarDb" as const,
      title: "2. Domain Adapter & Predicate Conformance",
      summary: "Run DomainConformanceSuite over a registered DomainAdapter.",
      required_role: "analyst",
    },
    {
      stage_id: "grac_proposal_preflight",
      pillar: "GRAC" as const,
      title: "3. Governed Assertion Proposal Preflight",
      summary: "Dry-run validate a candidate GRAC v1 assertion proposal.",
      required_role: "analyst",
    },
    {
      stage_id: "agc_readiness_gate",
      pillar: "AGC" as const,
      title: "4. Algebraic Graph Certification Readiness Gate",
      summary: "Verify RFC 8785 JCS v2 deterministic snapshot readiness.",
      required_role: "viewer",
    },
  ],
  role_matrix: [],
};

const MOCK_STATUS = {
  tenant_id: "tenant_alpha",
  actor_id: "alice_proposer",
  actor_roles: ["analyst", "viewer"],
  tenant_isolation_enforced: true,
  separation_of_duties_configured: true,
  can_propose_assertions: true,
  can_operate_rebuilds: false,
  registered_domains: ["financial", "human_resources"],
  agc_readiness: {
    verifier_id: "fardb.jcs_provenance_envelope.v2",
    mode: "jcs_provenance_envelope" as const,
    attestation_version: "v2",
    contract_version: "grac-v1",
    deterministic_canonicalization_ready: true,
    certificate_status: "envelope_verified" as const,
    proprietary_details_redacted: true as const,
    disclosure_policy_ref:
      "docs/strategy/claims-and-truth-policy.md#client-sla-telemetry-boundary",
    diagnostics: ["RFC 8785 JCS v2 snapshot envelope verified."],
  },
  ingestion_airlock_readiness: {
    chain_valid: true,
    total_sequence: 3,
    payloads_and_digests_redacted: true as const,
  },
};

const GRAPH_UNAVAILABLE = [
  "Authoritative graph is unavailable; AGC readiness cannot be verified.",
  "Internal detail",
];

describe("OnboardingHub", () => {
  beforeEach(() => {
    jest.clearAllMocks();
    window.localStorage.clear();
    window.sessionStorage.clear();
    mockedApi.getOnboardingBlueprint.mockResolvedValue(MOCK_BLUEPRINT);
  });

  it("renders all four FarDb-GRAC-AGC onboarding stages on mount", async () => {
    render(<OnboardingHub />);

    expect(
      screen.getByText("FarDb-GRAC-AGC Interactive Onboarding Hub"),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(mockedApi.getOnboardingBlueprint).toHaveBeenCalled();
    });
    expect(
      screen.getByText("1. Tenant Workspace & Separation of Duties"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("4. Algebraic Graph Certification Readiness Gate"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/verification status unavailable until sign-in/i),
    ).toBeInTheDocument();
  });

  it("establishes an in-memory session, clears password, verifies domain & proposal, and revokes on sign-out", async () => {
    mockedApi.signInForSLA.mockResolvedValue({
      access_token: "ephemeral-jwt-token",
    });
    mockedApi.getOnboardingStatus.mockResolvedValue(MOCK_STATUS);
    mockedApi.verifyDomainOnboarding.mockResolvedValue({
      domain_id: "financial",
      passed: true,
      conformance_checks_run: 14,
      entity_types: ["equity", "bond"],
      predicate_ids: ["corporate_link", "same_sector"],
      grac_governed_predicates: ["financial.bond.issuer_reference@1"],
      unregistered_predicates: ["corporate_link", "same_sector"],
      predicate_statuses: [],
      agc_precheck_status: "digest_verified",
      claim_class: "NEXT",
      failures: [],
    });
    mockedApi.preflightAssertionProposal.mockResolvedValue({
      valid: true,
      contract_version: "grac.v1",
      predicate_registered: true,
      method_allowed: true,
      separation_of_duties_ready: true,
      projection_edge_type: "corporate_link",
      projection_purpose: "financial_graph_current_view",
      errors: [],
      warnings: [],
    });
    mockedApi.signOutForSLA.mockResolvedValue(undefined);

    render(<OnboardingHub />);

    const userInput = screen.getByLabelText("Username");
    const pwInput = screen.getByLabelText(
      "Password (in-memory only)",
    ) as HTMLInputElement;

    fireEvent.change(userInput, { target: { value: "alice_proposer" } });
    fireEvent.change(pwInput, { target: { value: "ephemeral-secret-123" } });
    fireEvent.click(screen.getByText("Inspect Tenant Readiness"));

    await waitFor(() => {
      expect(
        screen.getByText(/Active Principal: alice_proposer/i),
      ).toBeInTheDocument();
    });

    // Security check: no credentials or tokens persisted in browser storage
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
    expect(
      screen.getByText("Provenance envelope verified"),
    ).toBeInTheDocument();
    expect(screen.getByText("Enforced (True)")).toBeInTheDocument();
    expect(
      screen.getByText(
        /Ingestion Airlock: Shared ledger chain valid \| Payloads & Digests Redacted/i,
      ),
    ).toBeInTheDocument();

    expect(screen.queryByText(/sequence:/i)).not.toBeInTheDocument();

    // Stage 2: Run Domain Conformance
    fireEvent.click(screen.getByText("Run Conformance Check"));
    await waitFor(() => {
      expect(mockedApi.verifyDomainOnboarding).toHaveBeenCalledWith(
        "ephemeral-jwt-token",
        "financial",
      );
      expect(
        screen.getByText(/Domain: financial \(PASSED\)/i),
      ).toBeInTheDocument();
    });

    // Stage 3: Run GRAC Proposal Preflight
    fireEvent.click(screen.getByText("Validate GRAC Proposal Preflight"));
    await waitFor(() => {
      expect(mockedApi.preflightAssertionProposal).toHaveBeenCalled();
      expect(
        screen.getByText(/VALID FOR PROPOSAL \(grac\.v1\)/i),
      ).toBeInTheDocument();
    });

    // Revoke session
    fireEvent.click(screen.getByText("Revoke Session"));
    await waitFor(() => {
      expect(mockedApi.signOutForSLA).toHaveBeenCalledWith(
        "ephemeral-jwt-token",
      );
    });
  });

  it.each([
    ["plugin_verified", true, "Verification status unavailable"],
    ["envelope_verified", false, "Verification status unavailable"],
    ["failed", true, "Verification not established"],
  ] as const)(
    "does not show affirmative envelope verification for %s with readiness %s",
    async (certificate_status, deterministic_canonicalization_ready, label) => {
      mockedApi.signInForSLA.mockResolvedValue({
        access_token: "ephemeral-jwt-token",
      });
      mockedApi.getOnboardingStatus.mockResolvedValue({
        ...MOCK_STATUS,
        agc_readiness: {
          ...MOCK_STATUS.agc_readiness,
          certificate_status,
          deterministic_canonicalization_ready,
        },
      });
      render(<OnboardingHub />);

      fireEvent.change(screen.getByLabelText("Username"), {
        target: { value: "alice_proposer" },
      });
      fireEvent.change(screen.getByLabelText("Password (in-memory only)"), {
        target: { value: "test-secret" },
      });
      fireEvent.click(
        screen.getByRole("button", { name: "Inspect Tenant Readiness" }),
      );

      expect(await screen.findByText(label)).toBeInTheDocument();
      expect(
        screen.queryByText("Provenance envelope verified"),
      ).not.toBeInTheDocument();
      expect(screen.queryByText("Verified (v2)")).not.toBeInTheDocument();
    },
  );

  it.each([
    [
      "external_agc_plugin",
      "plugin_verified",
      "External AGC verifier reported verified",
      [],
    ],
    [
      "jcs_provenance_envelope",
      "plugin_verified",
      "Verification status unavailable",
      [],
    ],
    ["external_agc_plugin", "failed", "Verification not established", []],
    [
      "jcs_provenance_envelope",
      "failed",
      "Authoritative graph unavailable",
      GRAPH_UNAVAILABLE,
    ],
    [
      "external_agc_plugin",
      "failed",
      "Authoritative graph unavailable",
      GRAPH_UNAVAILABLE,
    ],
  ] as const)(
    "labels %s / %s as %s",
    async (mode, certificate_status, label, diagnostics) => {
      mockedApi.signInForSLA.mockResolvedValue({
        access_token: "ephemeral-jwt-token",
      });
      mockedApi.getOnboardingStatus.mockResolvedValue({
        ...MOCK_STATUS,
        agc_readiness: {
          ...MOCK_STATUS.agc_readiness,
          mode,
          diagnostics: [...diagnostics],
          certificate_status,
          deterministic_canonicalization_ready: certificate_status !== "failed",
        },
      });
      render(<OnboardingHub />);

      fireEvent.change(screen.getByLabelText("Username"), {
        target: { value: "alice_proposer" },
      });
      fireEvent.change(screen.getByLabelText("Password (in-memory only)"), {
        target: { value: "test-secret" },
      });
      fireEvent.click(
        screen.getByRole("button", { name: "Inspect Tenant Readiness" }),
      );

      expect(await screen.findByText(label)).toBeInTheDocument();
      expect(screen.queryByText(/Internal detail/)).not.toBeInTheDocument();
    },
  );

  it("revokes the token and shows no verification on status timeout", async () => {
    mockedApi.signInForSLA.mockResolvedValue({ access_token: "timed-out" });
    mockedApi.getOnboardingStatus.mockRejectedValue({
      isAxiosError: true,
      code: "ECONNABORTED",
    });
    mockedApi.signOutForSLA.mockResolvedValue(undefined);
    render(<OnboardingHub />);
    fireEvent.change(screen.getByLabelText("Username"), {
      target: { value: "alice_proposer" },
    });
    fireEvent.change(screen.getByLabelText("Password (in-memory only)"), {
      target: { value: "test-secret" },
    });
    fireEvent.click(screen.getByText("Inspect Tenant Readiness"));

    expect(
      await screen.findByText("Unable to establish tenant onboarding session."),
    ).toBeInTheDocument();
    expect(mockedApi.signOutForSLA).toHaveBeenCalledWith("timed-out");
    expect(screen.queryByText("Verification Result")).not.toBeInTheDocument();
  });

  it("revokes freshly issued token and caps oversized error detail when status fetch fails", async () => {
    mockedApi.getOnboardingBlueprint.mockResolvedValue(MOCK_BLUEPRINT);
    mockedApi.signInForSLA.mockResolvedValue({
      access_token: "orphaned-token-123",
      token_type: "bearer",
    });
    mockedApi.signOutForSLA.mockResolvedValue(undefined);
    const oversizedDetail = "X".repeat(300);
    mockedApi.getOnboardingStatus.mockRejectedValue({
      isAxiosError: true,
      response: {
        status: 403,
        data: { detail: oversizedDetail },
      },
    });

    render(<OnboardingHub />);

    fireEvent.change(screen.getByLabelText("Username"), {
      target: { value: "alice_proposer" },
    });
    fireEvent.change(screen.getByLabelText("Password (in-memory only)"), {
      target: { value: "StrongPassword!123" },
    });
    fireEvent.click(screen.getByText("Inspect Tenant Readiness"));

    await waitFor(() => {
      expect(mockedApi.signOutForSLA).toHaveBeenCalledWith(
        "orphaned-token-123",
      );
      expect(
        screen.getByText(
          "Access denied for the active role or tenant boundary.",
        ),
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(oversizedDetail)).not.toBeInTheDocument();
  });
});
