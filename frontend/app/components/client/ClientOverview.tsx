"use client";

import AssetList from "../AssetList";
import InstitutionalSLAPanel from "../InstitutionalSLAPanel";
import NetworkVisualization from "../NetworkVisualization";
import OnboardingHub from "../OnboardingHub";
import MetricsDashboard from "../MetricsDashboard";
import ResourceStatus from "../workspace/ResourceStatus";
import { useWorkspaceData } from "../../hooks/useWorkspaceData";
import type { Metrics, VisualizationData } from "../../types/api";

type ResourceView<T> = Readonly<{
  data: T | null;
  loading: boolean;
  error: string | null;
}>;

function ClientIntro() {
  return (
    <section
      className="workspace-section workspace-section--intro"
      aria-labelledby="client-signal-title"
    >
      <div>
        <span className="workspace-kicker">Intelligence workspace</span>
        <h2 id="client-signal-title">
          Start with the signal. Follow it to the evidence.
        </h2>
        <p>
          Explore financial assets and governed relationships without collapsing
          strength, confidence, lifecycle, or publication status into one
          invented trust score.
        </p>
      </div>
      <ul className="workspace-signal-list" aria-label="Workspace principles">
        <li>
          <b>01</b> Analytical conclusion first
        </li>
        <li>
          <b>02</b> Evidence close to the edge
        </li>
        <li>
          <b>03</b> Temporal context retained
        </li>
      </ul>
    </section>
  );
}

function ClientMetric({
  label,
  value,
  note,
}: Readonly<{ label: string; value: string; note: string }>) {
  return (
    <div className="workspace-metric">
      <span>{label}</span>
      <strong>{value}</strong>
      <small>{note}</small>
    </div>
  );
}

function AvailabilityMetrics({
  metrics,
  graph,
}: Readonly<{ metrics: Metrics | null; graph: VisualizationData | null }>) {
  return (
    <section
      className="workspace-metric-grid"
      aria-label="Available intelligence"
    >
      <ClientMetric
        label="Assets"
        value={metrics ? metrics.total_assets.toLocaleString() : "—"}
        note={metrics ? "Available in current graph" : "Awaiting data"}
      />
      <ClientMetric
        label="Relationships"
        value={metrics ? metrics.total_relationships.toLocaleString() : "—"}
        note={metrics ? "Inspectable connections" : "Awaiting data"}
      />
      <ClientMetric
        label="Publication"
        value={graph?.publication?.revision_id ?? "—"}
        note={
          graph?.publication ? "Revision in current view" : "Context not loaded"
        }
      />
    </section>
  );
}

function RelationshipPanel({
  resource,
  onRetry,
}: Readonly<{
  resource: ResourceView<VisualizationData>;
  onRetry: () => void;
}>) {
  return (
    <section
      id="relationships"
      className="workspace-section workspace-section--graph"
      aria-labelledby="relationship-title"
    >
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">Relationship explorer</span>
          <h2 id="relationship-title">Inspect the network in context</h2>
        </div>
        <span className="workspace-badge workspace-badge--neutral">
          Interactive graph
        </span>
      </div>
      <ResourceStatus
        label="relationship graph"
        loading={resource.loading}
        error={resource.error}
        hasData={Boolean(resource.data)}
        onRetry={onRetry}
      />
      {resource.data && (
        <div className="workspace-graph-frame">
          <NetworkVisualization data={resource.data} />
        </div>
      )}
    </section>
  );
}

function AssetPanel() {
  return (
    <section
      id="assets"
      className="workspace-section"
      aria-labelledby="asset-title"
    >
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">Asset explorer</span>
          <h2 id="asset-title">Find the instrument behind the relationship</h2>
        </div>
        <span className="workspace-badge workspace-badge--teal">
          API-backed
        </span>
      </div>
      <AssetList />
    </section>
  );
}

function EvidencePanel() {
  return (
    <section
      id="evidence"
      className="workspace-section workspace-section--evidence"
      aria-labelledby="evidence-title"
    >
      <div>
        <span className="workspace-kicker">Evidence & provenance</span>
        <h2 id="evidence-title">Governed edges carry their basis with them</h2>
        <p>
          Select a governed relationship in the explorer to reveal assertion
          state, assessed or not-assessed confidence, effective time, knowledge
          time, lifecycle history, and publication provenance.
        </p>
      </div>
      <div className="evidence-ledger">
        <span>
          <b>Strength</b> Projection value
        </span>
        <span>
          <b>Confidence</b> Separate assessment
        </span>
        <span>
          <b>Governance</b> Governed or legacy
        </span>
        <span>
          <b>Time</b> Effective and known at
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
      aria-labelledby="service-title"
    >
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">Institutional service</span>
          <h2 id="service-title">Review the tenant service report</h2>
        </div>
        <span className="workspace-badge workspace-badge--amber">
          Sign-in required
        </span>
      </div>
      <InstitutionalSLAPanel />
    </section>
  );
}

function OnboardingPanel() {
  return (
    <section
      id="onboarding"
      className="workspace-section"
      aria-labelledby="onboarding-title"
    >
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">Institutional onboarding</span>
          <h2 id="onboarding-title">
            Establish readiness without mutating the graph
          </h2>
        </div>
        <span className="workspace-badge workspace-badge--neutral">
          Guided workflow
        </span>
      </div>
      <OnboardingHub />
    </section>
  );
}

function DetailedMetricsPanel({
  resource,
  onRetry,
}: Readonly<{ resource: ResourceView<Metrics>; onRetry: () => void }>) {
  return (
    <section
      className="workspace-section workspace-section--secondary"
      aria-label="Available graph metrics"
    >
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">Analytical detail</span>
          <h2>Graph profile</h2>
        </div>
        <button
          type="button"
          className="workspace-text-button"
          onClick={onRetry}
        >
          Refresh metrics
        </button>
      </div>
      <ResourceStatus
        label="graph metrics"
        loading={resource.loading}
        error={resource.error}
        hasData={Boolean(resource.data)}
        onRetry={onRetry}
      />
      {resource.data && <MetricsDashboard metrics={resource.data} />}
    </section>
  );
}

export default function ClientOverview() {
  const { metrics, visualization, retryMetrics, retryVisualization } =
    useWorkspaceData();

  return (
    <div className="workspace-stack">
      <ClientIntro />
      <AvailabilityMetrics metrics={metrics.data} graph={visualization.data} />
      <RelationshipPanel
        resource={visualization}
        onRetry={retryVisualization}
      />
      <AssetPanel />
      <EvidencePanel />
      <ServicePanel />
      <OnboardingPanel />
      <DetailedMetricsPanel resource={metrics} onRetry={retryMetrics} />
    </div>
  );
}
