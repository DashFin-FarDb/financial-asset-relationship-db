// Type definitions for the Financial Asset Relationship API

export interface Asset {
  id: string;
  symbol: string;
  name: string;
  asset_class: string;
  sector: string;
  price: number;
  market_cap?: number;
  currency: string;
  additional_fields: Record<string, unknown>;
}

/**
 * Governed-edge metadata shared by `Relationship` and `VisualizationEdge`.
 * Kept as a single interface so the two response shapes cannot drift from
 * each other as the underlying API evolves.
 *
 * Note: despite the name, `scope_refs` currently contains only the governed
 * `predicate_id` for the edge (see `api/services/relationship_index.py`,
 * `"scope_refs": [predicate_id]`) -- it does NOT include the governed
 * `purpose`, which is not exposed at the edge/visualization level today.
 */
export interface GovernedEdgeMetadata {
  /** Present only when this edge is backed by a governed assertion. */
  assertion_id?: string | null;
  /** `"governed"` when backed by a published assertion; absent/`null` means legacy. */
  governance_status?: "governed" | null;
  /** Publication revision this governance metadata was resolved from. */
  revision_id?: string | null;
  /** Governed predicate-id scope reference(s) for this edge (see note above: no purpose is included). */
  scope_refs?: string[] | null;
}

export interface Relationship extends GovernedEdgeMetadata {
  source_id: string;
  target_id: string;
  relationship_type: string;
  strength: number;
}

export interface Metrics {
  total_assets: number;
  total_relationships: number;
  asset_classes: Record<string, number>;
  avg_degree: number;
  max_degree: number;
  network_density: number;
}

/**
 * A node in the 3-D visualisation graph.
 * Coordinates are Fibonacci-sphere positions; `size` is degree-scaled 5–20.
 */
export interface VisualizationNode {
  id: string;
  name: string;
  symbol: string;
  asset_class: string;
  /** Fibonacci-sphere x-coordinate. */
  x: number;
  /** Fibonacci-sphere y-coordinate. */
  y: number;
  /** Fibonacci-sphere z-coordinate. */
  z: number;
  color: string;
  /** Node size scaled by degree, clamped to 5–20. */
  size: number;
}

/** An edge in the 3-D visualisation graph. `strength` is normalised 0.0–1.0. */
export interface VisualizationEdge extends GovernedEdgeMetadata {
  source: string;
  target: string;
  edge_id: string;
  relationship_type: string;
  /** Relationship strength, normalised to the range 0.0–1.0. */
  strength: number;
  projection_edge_id?: string | null;
}

export interface VisualizationData {
  nodes: VisualizationNode[];
  edges: VisualizationEdge[];
  network_density: number;
  publication?: PublishedProjectionContextResponse | null;
}

/**
 * Paginated asset response.
 *
 * Contract:
 * - `page` is 1-indexed.
 * - `per_page` defaults to 50; maximum is 1,000.
 * - `total` is the exact count matching current filters (not an estimate).
 * - An out-of-range `page` returns an empty `items` array, not an error.
 * - Results are deterministically ordered by `asset.id ASC`.
 */
export interface AssetPageResponse {
  items: Asset[];
  total: number;
  page: number;
  per_page: number;
  hasMore: boolean;
}

// --- Governed assertion explanation (GRAC v1) ---
//
// These mirror the public, identity-redacted read models exposed by
// `GET /api/assertions/{assertion_id}` and `GET /api/assertions/{assertion_id}/history`
// (see `api/assertion_models.py`). Actor identity is never exposed on these public
// reads; only the authenticated command APIs (out of scope for this UI) carry actor_id.
//
// KNOWN LIMITATION (tracked for a follow-up backend change, out of scope here):
// both endpoints default `known_at`/`effective_at` to "now" server-side when the
// caller omits them. Neither response currently carries the graph publication's
// own `known_at`/`effective_at`/`published_at`, so a panel driven purely by
// `assertion_id` cannot guarantee its explanation matches the lifecycle state
// that was true when the displayed graph edge was published. Until the
// visualization/relationship API exposes that publication envelope, callers
// should treat this explanation as "as of now", not "as of the displayed graph".

export type LifecycleState =
  | "Proposed"
  | "Accepted"
  | "Rejected"
  | "Withdrawn"
  | "Disputed"
  | "Retracted"
  | "Superseded";

export type AuthorityRole = "proposer" | "acceptor" | "disputer" | "retractor";

export type EvidencePolarity = "supporting" | "opposing" | "contextual";

export type ConfidenceStatus = "assessed" | "not_assessed";

export type EvidenceVisibility =
  "public" | "internal" | "restricted" | "confidential";

/** Redacted evidence metadata: bodies and restricted references are never included. */
export interface AssertionEvidence {
  evidence_id: string;
  polarity: EvidencePolarity;
  visibility: EvidenceVisibility;
  redacted: boolean;
  source_ref?: string | null;
  media_type?: string | null;
  content_sha256?: string | null;
  observed_at?: string | null;
  issued_at?: string | null;
  licensing?: string | null;
  reuse_policy?: string | null;
  recorded_at?: string | null;
}

/**
 * Bitemporal lifecycle fields shared by the explanation and history read
 * models. Kept as a single interface so the two public response contracts
 * cannot diverge as the underlying API evolves.
 */
export interface AssertionLifecycleMetadata {
  assertion_id: string;
  effective_from: string;
  effective_to: string | null;
  recorded_at: string;
  state: LifecycleState;
  known_at: string | null;
  effective_at: string | null;
}

/** Public redacted explanation of one assertion as-of the requested bitemporal bounds. */
export interface AssertionExplanation extends AssertionLifecycleMetadata {
  predicate_id: string;
  subject_id: string;
  object_id: string;
  method_id: string;
  proposition: string;
  confidence_status: ConfidenceStatus;
  confidence_bp: number | null;
  confidence_type: string | null;
  confidence_method: string | null;
  sequence: number;
  evidence: AssertionEvidence[];
}

/** Identity-redacted lifecycle event: only the authority role, never actor_id. */
export interface AssertionPublicEvent {
  event_id: string;
  assertion_id: string;
  sequence: number;
  from_state: LifecycleState | null;
  to_state: LifecycleState;
  authority: AuthorityRole;
  recorded_at: string;
  successor_assertion_id?: string | null;
}

/** Public immutable assertion lifecycle history. */
export interface AssertionHistory extends AssertionLifecycleMetadata {
  events: AssertionPublicEvent[];
}

/** Optional bitemporal bounds accepted by the assertion read endpoints. */
export interface AssertionAsOfParams {
  known_at?: string;
  effective_at?: string;
}

export interface GovernedScopeResponse {
  purpose: string;
  predicate_id: string;
}

export interface PublishedProjectionContextResponse {
  publication_id: string;
  revision_id: string;
  rebuild_job_id: string;
  execution_id: string;
  published_at: string;
  purpose: string;
  effective_at: string;
  known_at: string;
  contract_version: string;
  projector_version: string;
  edge_set_hash: string;
  projection_hash: string;
  governed_scopes: GovernedScopeResponse[];
}

export interface PublishedProjectionEdgeResponse {
  projection_edge_id: string;
  source: string;
  target: string;
  relationship_type: string;
  strength: string;
  direction: string;
  assertion_id: string;
}

export interface PublishedAssertionBundleResponse {
  explanation: AssertionExplanation;
  history: AssertionHistory;
}

export interface PublishedEdgeExplanationResponse {
  publication: PublishedProjectionContextResponse;
  edge: PublishedProjectionEdgeResponse;
  assertion: PublishedAssertionBundleResponse;
}

/** Approved client disclosure fields for the proposed institutional SLA profile. */
export interface InstitutionalSLAReport {
  profile: "proposed-institutional-v1";
  month: string;
  deployment: string;
  observed_through: string;
  coverage_complete: boolean;
  month_closed: boolean;
  settlement_eligible: boolean;
  eligible_minutes: number;
  unknown_minutes: number;
  excluded_minutes: number;
  availability_percent: number | null;
  latency_p95_seconds: number | null;
  latency_p99_seconds: number | null;
  proposed_credit_percent: number | null;
  rps_target: number;
  availability_target_percent: number;
  latency_p95_target_seconds: number;
  latency_p99_target_seconds: number;
}

// --- FarDb-GRAC-AGC Onboarding ---

export type OnboardingPillar = "FarDb" | "GRAC" | "AGC" | "Governance";

export interface OnboardingStageDescriptor {
  stage_id: string;
  pillar: OnboardingPillar;
  title: string;
  summary: string;
  required_role: string;
}

export interface RoleSeparationGuide {
  role: string;
  grac_authority: string;
  responsibilities: string;
}

export interface OnboardingBlueprintResponse {
  contract_version: string;
  attestation_version: string;
  disclosure_policy_ref: string;
  registered_domains: string[];
  governed_predicates: string[];
  stages: OnboardingStageDescriptor[];
  role_matrix: RoleSeparationGuide[];
}

export interface AGCCertificationSummary {
  verifier_id: string;
  mode: "jcs_provenance_envelope" | "external_agc_plugin";
  attestation_version: string;
  contract_version: string;
  deterministic_canonicalization_ready: boolean;
  certificate_status: "envelope_verified" | "plugin_verified" | "failed";
  proprietary_details_redacted: true;
  disclosure_policy_ref: string;
  diagnostics: string[];
}

export interface IngestionAirlockReadiness {
  chain_valid: boolean;
  total_sequence: number;
  payloads_and_digests_redacted: true;
}

export interface TenantOnboardingStatus {
  tenant_id: string;
  actor_id: string;
  actor_roles: string[];
  tenant_isolation_enforced: boolean;
  separation_of_duties_configured: boolean;
  can_propose_assertions: boolean;
  can_operate_rebuilds: boolean;
  registered_domains: string[];
  agc_readiness: AGCCertificationSummary;
  ingestion_airlock_readiness: IngestionAirlockReadiness;
}

export interface PredicateOnboardingStatus {
  predicate_id: string;
  governed_in_grac_v1: boolean;
  method_ids: string[];
  projection_purpose: string | null;
  claim_class: "CURRENT" | "NEXT" | "RESEARCH";
}

export interface DomainOnboardingReceipt {
  domain_id: string;
  passed: boolean;
  conformance_checks_run: number;
  entity_types: string[];
  predicate_ids: string[];
  grac_governed_predicates: string[];
  unregistered_predicates: string[];
  predicate_statuses: PredicateOnboardingStatus[];
  agc_precheck_status: "digest_verified" | "failed";
  claim_class: "CURRENT" | "NEXT" | "RESEARCH";
  failures: string[];
}

export interface OnboardingProposalPreflightRequest {
  assertion_id: string;
  predicate_id: string;
  subject_id: string;
  object_id: string;
  method_id: string;
  proposition: string;
  effective_from: string;
  effective_to?: string | null;
  confidence_status: "assessed" | "not_assessed";
  confidence_bp?: number | null;
  confidence_type?: string | null;
  confidence_method?: string | null;
  intended_acceptor_id?: string | null;
}

export interface OnboardingProposalPreflightResponse {
  valid: boolean;
  contract_version: string;
  predicate_registered: boolean;
  method_allowed: boolean;
  separation_of_duties_ready: boolean;
  projection_edge_type: string | null;
  projection_purpose: string | null;
  errors: string[];
  warnings: string[];
}
