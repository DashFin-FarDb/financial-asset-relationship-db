"use client";

import MetricsDashboard from "../MetricsDashboard";
import NetworkVisualization from "../NetworkVisualization";
import OnboardingHub from "../OnboardingHub";
import InstitutionalSLAPanel from "../InstitutionalSLAPanel";
import ResourceStatus from "../workspace/ResourceStatus";
import { useWorkspaceData } from "../../hooks/useWorkspaceData";
import type { Metrics, VisualizationData } from "../../types/api";

type ResourceView<T> = Readonly<{
  data: T | null;
  loading: boolean;
  error: string | null;
}>;

function resourceLabel({
  error,
  loading,
}: Readonly<{ error: string | null; loading: boolean }>) {
  if (error) return "Attention";
  return loading ? "Loading" : "Available";
}

function InspectionCard({
  label,
  value,
  detail,
  tone = "neutral",
}: Readonly<{
  label: string;
  value: string;
  detail: string;
  tone?: "neutral" | "teal" | "amber";
}>) {
  return (
    <div className={`inspection-card inspection-card--${tone}`}>
      <span>{label}</span>
      <strong>{value}</strong>
      <small>{detail}</small>
    </div>
  );
}

function OperationsIntro() {
  return (
    <section
      className="workspace-section workspace-section--intro workspace-section--ops"
      aria-labelledby="ops-signal-title"
    >
      <div>
        <span className="workspace-kicker">Operations centre</span>
        <h2 id="ops-signal-title">
          Know what is observable before you intervene.
        </h2>
        <p>
          This is an inspection workspace, not an administrative control plane.
          It reports only read models already exposed by the application and
          makes missing telemetry explicit.
        </p>
      </div>
      <div className="ops-boundary">
        <span className="status-dot status-dot--amber" aria-hidden="true" />
        <strong>Telemetry boundary</strong>
        <span>
          Historical infrastructure monitoring and system-wide maintainer
          permissions are not established by the current API.
        </span>
      </div>
    </section>
  );
}

function OperationsSummary({
  metrics,
  visualization,
}: Readonly<{
  metrics: ResourceView<Metrics>;
  visualization: ResourceView<VisualizationData>;
}>) {
  return (
    <section
      className="inspection-grid"
      aria-label="Operations resource status"
    >
      <InspectionCard
        label="Graph metrics"
        value={resourceLabel(metrics)}
        detail={metrics.error ?? "Independent graph resource"}
        tone={metrics.error ? "amber" : "teal"}
      />
      <InspectionCard
        label="Visualization"
        value={resourceLabel(visualization)}
        detail={visualization.error ?? "Independent graph resource"}
        tone={visualization.error ? "amber" : "teal"}
      />
      <InspectionCard
        label="Workspace design"
        value="Read-only view"
        detail="This workspace presents existing application data"
      />
      <InspectionCard
        label="Operations controls"
        value="Outside this workspace"
        detail="Use the applicable operator workflow for administrative actions"
      />
    </section>
  );
}

function DiagnosticsPanel({
  metrics,
  onRetry,
}: Readonly<{ metrics: ResourceView<Metrics>; onRetry: () => void }>) {
  return (
    <section
      id="diagnostics"
      className="workspace-section"
      aria-labelledby="diagnostics-title"
    >
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">Graph diagnostics</span>
          <h2 id="diagnostics-title">
            Inspect graph structure and resource health
          </h2>
        </div>
        <span className="workspace-badge workspace-badge--teal">
          Read model
        </span>
      </div>
      <ResourceStatus
        label="graph metrics"
        loading={metrics.loading}
        error={metrics.error}
        hasData={Boolean(metrics.data)}
        onRetry={onRetry}
      />
      {metrics.data && <MetricsDashboard metrics={metrics.data} />}
    </section>
  );
}

function PublicationGraphPanel({
  visualization,
  onRetry,
}: Readonly<{
  visualization: ResourceView<VisualizationData>;
  onRetry: () => void;
}>) {
  const revision = visualization.data?.publication?.revision_id;

  return (
    <section
      className="workspace-section workspace-section--graph"
      aria-labelledby="ops-graph-title"
    >
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">Network surface</span>
          <h2 id="ops-graph-title">Publication-shaped graph view</h2>
        </div>
        {revision && (
          <span
            className="workspace-badge workspace-badge--neutral workspace-badge--revision"
            title={`Revision ${revision}`}
          >
            Revision {revision}
          </span>
        )}
      </div>
      <ResourceStatus
        label="relationship graph"
        loading={visualization.loading}
        error={visualization.error}
        hasData={Boolean(visualization.data)}
        onRetry={onRetry}
      />
      {visualization.data && (
        <div className="workspace-graph-frame">
          <NetworkVisualization data={visualization.data} />
        </div>
      )}
    </section>
  );
}

function GovernancePanel() {
  return (
    <section
      id="governance"
      className="workspace-section workspace-section--evidence"
      aria-labelledby="governance-title"
    >
      <div>
        <span className="workspace-kicker">Governance inspection</span>
        <h2 id="governance-title">
          Evidence, lifecycle, and provenance remain distinct
        </h2>
        <p>
          Use the relationship inspector from the graph to examine governed
          assertions. The interface preserves actual lifecycle states and makes
          legacy edges visibly different from governed edges.
        </p>
      </div>
      <div className="evidence-ledger">
        <span>
          <b>Governance</b> Governed / legacy
        </span>
        <span>
          <b>Lifecycle</b> Recorded state
        </span>
        <span>
          <b>AGC</b> Envelope or plugin mode
        </span>
        <span>
          <b>Hashes</b> Publication provenance
        </span>
      </div>
    </section>
  );
}

function ServicePanel() {
  return (
    <section
      id="service"
      className="workspace-section"
      aria-labelledby="ops-service-title"
    >
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">Service reporting</span>
          <h2 id="ops-service-title">Coverage is not availability</h2>
        </div>
        <span className="workspace-badge workspace-badge--amber">
          Tenant-scoped
        </span>
      </div>
      <InstitutionalSLAPanel />
    </section>
  );
}

function ReadinessPanel() {
  return (
    <section id="agc" className="workspace-section" aria-labelledby="agc-title">
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">AGC and ingestion readiness</span>
          <h2 id="agc-title">
            Certification boundary and airlock are inspectable through
            onboarding
          </h2>
        </div>
        <span className="workspace-badge workspace-badge--neutral">
          Authenticated workflow
        </span>
      </div>
      <OnboardingHub />
    </section>
  );
}

function PipelineBoundary() {
  return (
    <section
      id="ingestion"
      className="workspace-section workspace-section--secondary"
      aria-labelledby="ingestion-title"
    >
      <span className="workspace-kicker">Known limitation</span>
      <h2 id="ingestion-title">
        Pipeline control is intentionally out of scope
      </h2>
      <p>
        The current frontend contract exposes airlock readiness fields through
        authenticated onboarding, but not full ingestion pipeline management or
        historical infrastructure telemetry. No unsupported controls are
        rendered here.
      </p>
    </section>
  );
}

export default function MaintainerOverview() {
  const { metrics, visualization, retryMetrics, retryVisualization } =
    useWorkspaceData();

  return (
    <div className="workspace-stack">
      <OperationsIntro />
      <OperationsSummary metrics={metrics} visualization={visualization} />
      <DiagnosticsPanel metrics={metrics} onRetry={retryMetrics} />
      <PublicationGraphPanel
        visualization={visualization}
        onRetry={retryVisualization}
      />
      <GovernancePanel />
      <ServicePanel />
      <ReadinessPanel />
      <PipelineBoundary />
    </div>
  );
}
