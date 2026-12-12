"use client";

import AssetList from "../AssetList";
import InstitutionalSLAPanel from "../InstitutionalSLAPanel";
import NetworkVisualization from "../NetworkVisualization";
import OnboardingHub from "../OnboardingHub";
import MetricsDashboard from "../MetricsDashboard";
import ResourceStatus from "../workspace/ResourceStatus";
import { useWorkspaceData } from "../../hooks/useWorkspaceData";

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

export default function ClientOverview() {
  const { metrics, visualization, retryMetrics, retryVisualization } =
    useWorkspaceData();
  const metricData = metrics.data;
  const graphData = visualization.data;

  return (
    <div className="workspace-stack">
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
            Explore financial assets and governed relationships without
            collapsing strength, confidence, lifecycle, or publication status
            into one invented trust score.
          </p>
        </div>
        <div
          className="workspace-signal-list"
          aria-label="Workspace principles"
        >
          <span>
            <b>01</b> Analytical conclusion first
          </span>
          <span>
            <b>02</b> Evidence close to the edge
          </span>
          <span>
            <b>03</b> Temporal context retained
          </span>
        </div>
      </section>

      <section
        className="workspace-metric-grid"
        aria-label="Available intelligence"
      >
        <ClientMetric
          label="Assets"
          value={metricData ? metricData.total_assets.toLocaleString() : "—"}
          note={metricData ? "Available in current graph" : "Awaiting data"}
        />
        <ClientMetric
          label="Relationships"
          value={
            metricData ? metricData.total_relationships.toLocaleString() : "—"
          }
          note={metricData ? "Inspectable connections" : "Awaiting data"}
        />
        <ClientMetric
          label="Publication"
          value={graphData?.publication?.revision_id ?? "—"}
          note={
            graphData?.publication
              ? "Revision in current view"
              : "Context not loaded"
          }
        />
      </section>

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
          loading={visualization.loading}
          error={visualization.error}
          hasData={Boolean(graphData)}
          onRetry={retryVisualization}
        />
        {graphData && (
          <div className="workspace-graph-frame">
            <NetworkVisualization data={graphData} />
          </div>
        )}
      </section>

      <section
        id="assets"
        className="workspace-section"
        aria-labelledby="asset-title"
      >
        <div className="workspace-section__heading">
          <div>
            <span className="workspace-kicker">Asset explorer</span>
            <h2 id="asset-title">
              Find the instrument behind the relationship
            </h2>
          </div>
          <span className="workspace-badge workspace-badge--teal">
            API-backed
          </span>
        </div>
        <AssetList />
      </section>

      <section
        id="evidence"
        className="workspace-section workspace-section--evidence"
        aria-labelledby="evidence-title"
      >
        <div>
          <span className="workspace-kicker">Evidence & provenance</span>
          <h2 id="evidence-title">
            Governed edges carry their basis with them
          </h2>
          <p>
            Select a governed relationship in the explorer to reveal assertion
            state, assessed or not-assessed confidence, effective time,
            knowledge time, lifecycle history, and publication provenance.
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
            onClick={retryMetrics}
          >
            Refresh metrics
          </button>
        </div>
        <ResourceStatus
          label="graph metrics"
          loading={metrics.loading}
          error={metrics.error}
          hasData={Boolean(metricData)}
          onRetry={retryMetrics}
        />
        {metricData && <MetricsDashboard metrics={metricData} />}
      </section>
    </div>
  );
}
