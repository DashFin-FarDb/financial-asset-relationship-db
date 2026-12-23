"use client";

import React, { useEffect, useState, useCallback, useRef } from "react";
import Link from "next/link";
import { api } from "./lib/api";
import NetworkVisualization from "./components/NetworkVisualization";
import axios from "axios";
import InstitutionalDemo from "./components/InstitutionalDemo";
import MetricsDashboard from "./components/MetricsDashboard";
import InstitutionalSLAPanel from "./components/InstitutionalSLAPanel";
import OnboardingHub from "./components/OnboardingHub";
import AssetList from "./components/AssetList";
import type { Metrics, VisualizationData } from "./types/api";

type HomeTab =
  "demonstrator" | "visualization" | "onboarding" | "metrics" | "assets";

type HomeContentProps = Readonly<{
  activeTab: HomeTab;
  vizData: VisualizationData | null;
  metrics: Metrics | null;
  metricsLoading: boolean;
  visualizationLoading: boolean;
  metricsError: string | null;
  visualizationError: string | null;
  onRetryMetrics: () => void;
  onRetryVisualization: () => void;
  onRetryAll: () => void;
}>;

type TabNavigationProps = Readonly<{
  activeTab: HomeTab;
  onTabChange: (tab: HomeTab) => void;
}>;

type TabDefinition = Readonly<{
  key: HomeTab;
  label: string;
}>;

const TAB_DEFINITIONS: readonly TabDefinition[] = [
  { key: "demonstrator", label: "GRAC Demonstrator" },
  { key: "visualization", label: "3D Visualization" },
  { key: "onboarding", label: "Onboarding" },
  { key: "metrics", label: "Metrics & Analytics" },
  { key: "assets", label: "Asset Explorer" },
];

const ACTIVE_TAB_CLASS = "border-blue-500 text-blue-600";
const INACTIVE_TAB_CLASS =
  "border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300";

function observeRequest<T>(
  request: Promise<T>,
  requestId: number,
  onSuccess: (requestId: number, result: T) => void,
  onError: (requestId: number, error: unknown) => void,
  onFinally: (requestId: number) => void,
) {
  void request
    .then((result) => onSuccess(requestId, result))
    .catch((error: unknown) => onError(requestId, error))
    .finally(() => onFinally(requestId));
}

/**
 * Builds the CSS class string for a tab according to its active state.
 *
 * @param isActive - If `true`, include the active tab class fragment; otherwise include the inactive fragment.
 * @returns The combined CSS class string to apply to a tab element.
 */
function getTabClassName(isActive: boolean): string {
  return `py-4 px-2 border-b-2 font-medium text-sm transition-colors ${
    isActive ? ACTIVE_TAB_CLASS : INACTIVE_TAB_CLASS
  }`;
}

/**
 * Render the home page's tabbed content area based on loading, error, and the active tab.
 *
 * The demonstrator renders immediately; data-dependent tabs show loading and error states as needed.
 * When `error` is set and no data is retained, shows an error panel with a retry action; otherwise renders the active tab
 * ("demonstrator", "visualization", "metrics", or "assets") preserving retained data on refresh failures.
 *
 * @returns The JSX element for the content area, or `null` if no content is applicable.
 */
function HomeContent(props: HomeContentProps) {
  const {
    activeTab,
    vizData,
    visualizationLoading,
    visualizationError,
    onRetryVisualization,
  } = props;
  const tabPanelProps = {
    role: "tabpanel" as const,
    id: `tabpanel-${activeTab}`,
    "aria-labelledby": `tab-${activeTab}`,
    tabIndex: 0,
  };
  if (activeTab === "demonstrator") {
    return (
      <div {...tabPanelProps}>
        <InstitutionalDemo
          data={vizData}
          isGraphLoading={
            visualizationLoading && vizData === null && !visualizationError
          }
          isGraphStale={Boolean(visualizationError) && vizData !== null}
          graphError={visualizationError}
          onRetry={onRetryVisualization}
        />
      </div>
    );
  }

  if (activeTab === "onboarding") {
    return (
      <div {...tabPanelProps}>
        <OnboardingHub />
      </div>
    );
  }

  if (activeTab === "assets") {
    return (
      <div {...tabPanelProps}>
        <AssetList />
      </div>
    );
  }

  return <GraphContent {...props} />;
}

/** Render graph resources independently from the enclosing service-report panel. */
function GraphContent({
  activeTab,
  vizData,
  metrics,
  metricsLoading,
  visualizationLoading,
  metricsError,
  visualizationError,
  onRetryMetrics,
  onRetryVisualization,
  onRetryAll,
}: HomeContentProps) {
  const tabPanelProps =
    activeTab === "metrics"
      ? {}
      : {
          role: "tabpanel" as const,
          id: `tabpanel-${activeTab}`,
          "aria-labelledby": `tab-${activeTab}`,
          tabIndex: 0,
        };

  const noGraphData = !vizData && !metrics;
  const requestsFinished = !visualizationLoading && !metricsLoading;
  const bothRequestsFailed = Boolean(visualizationError && metricsError);
  if (noGraphData && requestsFinished && bothRequestsFailed) {
    return (
      <div
        {...tabPanelProps}
        className="bg-red-50 border border-red-200 rounded-lg p-6 text-center"
      >
        <p className="text-red-800">
          Failed to load data. Please ensure the API server is running.
        </p>
        <button
          type="button"
          onClick={onRetryAll}
          className="mt-4 px-4 py-2 bg-red-600 text-white rounded-md hover:bg-red-700 transition-colors"
        >
          Retry
        </button>
      </div>
    );
  }

  if (
    activeTab === "visualization" &&
    visualizationLoading &&
    !vizData &&
    !visualizationError
  ) {
    return (
      <div {...tabPanelProps} className="text-center py-12">
        <div className="inline-block animate-spin rounded-full h-12 w-12 border-b-2 border-blue-600" />
        <p className="mt-4 text-gray-600">Loading data...</p>
      </div>
    );
  }

  if (activeTab === "metrics" && metricsLoading && !metrics && !metricsError) {
    return (
      <div {...tabPanelProps} className="text-center py-12">
        <div className="inline-block animate-spin rounded-full h-12 w-12 border-b-2 border-blue-600" />
        <p className="mt-4 text-gray-600">Loading data...</p>
      </div>
    );
  }

  if (activeTab === "visualization") {
    return (
      <GraphResourcePanel
        panelProps={tabPanelProps}
        content={vizData ? <NetworkVisualization data={vizData} /> : null}
        error={visualizationError}
        resource="graph"
        unavailable="Visualization data is unavailable."
        onRetry={onRetryVisualization}
      />
    );
  }
  return (
    <GraphResourcePanel
      panelProps={tabPanelProps}
      content={metrics ? <MetricsDashboard metrics={metrics} /> : null}
      error={metricsError}
      resource="metrics"
      unavailable="Metrics data is unavailable."
      onRetry={onRetryMetrics}
    />
  );
}

/** Share resource refresh/error presentation without coupling the two requests. */
function GraphResourcePanel({
  panelProps,
  content,
  error,
  resource,
  unavailable,
  onRetry,
}: Readonly<{
  panelProps: React.HTMLAttributes<HTMLDivElement>;
  content: React.ReactNode;
  error: string | null;
  resource: "graph" | "metrics";
  unavailable: string;
  onRetry: () => void;
}>) {
  return (
    <div {...panelProps} className="bg-white rounded-lg shadow-lg p-6">
      {content ? (
        <>
          {error && (
            <div className="mb-4 flex items-center justify-between gap-4 rounded-md border border-amber-200 bg-amber-50 p-4">
              <output className="block text-sm text-amber-700">
                The latest refresh failed — showing the last successfully loaded{" "}
                {resource}.
              </output>
              <button
                type="button"
                onClick={onRetry}
                className="px-3 py-1 text-xs font-medium bg-amber-600 text-white rounded hover:bg-amber-700 transition-colors"
              >
                Retry
              </button>
            </div>
          )}
          {content}
        </>
      ) : (
        <div className="text-center py-12 text-gray-600" role="alert">
          <p>{error ?? unavailable}</p>
          <div>
            <button
              type="button"
              onClick={onRetry}
              className="mt-4 px-4 py-2 bg-gray-800 text-white rounded-md hover:bg-gray-900 transition-colors"
            >
              Retry
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

/**
 * Renders the top tab navigation bar for switching between home tabs.
 *
 * @param activeTab - The currently active tab key.
 * @param onTabChange - Callback invoked with the selected tab key when a tab is clicked.
 * @returns A JSX element containing the tab buttons with appropriate active/inactive styling.
 */
function TabNavigation({ activeTab, onTabChange }: TabNavigationProps) {
  const tabRefs = useRef<Partial<Record<HomeTab, HTMLButtonElement>>>({});

  const handleTabKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>) => {
    const currentIndex = TAB_DEFINITIONS.findIndex(
      (tab) => tab.key === activeTab,
    );
    if (currentIndex < 0) return;

    let nextIndex: number | null = null;
    if (event.key === "ArrowRight") {
      nextIndex = (currentIndex + 1) % TAB_DEFINITIONS.length;
    } else if (event.key === "ArrowLeft") {
      nextIndex =
        (currentIndex - 1 + TAB_DEFINITIONS.length) % TAB_DEFINITIONS.length;
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = TAB_DEFINITIONS.length - 1;
    }

    if (nextIndex === null) return;

    event.preventDefault();
    const nextTab = TAB_DEFINITIONS[nextIndex].key;
    onTabChange(nextTab);
    tabRefs.current[nextTab]?.focus();
  };

  return (
    <nav
      className="bg-white border-b border-gray-200"
      role="tablist"
      aria-label="Dashboard sections"
    >
      <div className="container mx-auto px-4">
        <div className="overflow-x-auto">
          <div className="flex min-w-max gap-x-8">
            {TAB_DEFINITIONS.map((tab) => (
              <button
                key={tab.key}
                onClick={() => onTabChange(tab.key)}
                className={getTabClassName(activeTab === tab.key)}
                onKeyDown={handleTabKeyDown}
                role="tab"
                id={`tab-${tab.key}`}
                aria-controls={
                  activeTab === tab.key ? `tabpanel-${tab.key}` : undefined
                }
                aria-selected={activeTab === tab.key}
                tabIndex={activeTab === tab.key ? 0 : -1}
                ref={(node) => {
                  tabRefs.current[tab.key] = node ?? undefined;
                }}
                type="button"
              >
                {tab.label}
              </button>
            ))}
          </div>
        </div>
      </div>
    </nav>
  );
}

/**
 * Fetches metrics and visualization independently so one resource can render,
 * fail, or be retried without waiting for the other.
 */
function useDashboardData() {
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [vizData, setVizData] = useState<VisualizationData | null>(null);
  const [metricsLoading, setMetricsLoading] = useState(true);
  const [visualizationLoading, setVisualizationLoading] = useState(true);
  const [metricsError, setMetricsError] = useState<string | null>(null);
  const [visualizationError, setVisualizationError] = useState<string | null>(
    null,
  );

  const metricsRequestIdRef = useRef(0);
  const visualizationRequestIdRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const applyMetricsResult = useCallback(
    (requestId: number, result: Metrics) => {
      if (!mountedRef.current || requestId !== metricsRequestIdRef.current) {
        return;
      }
      setMetrics(result);
      setMetricsError(null);
    },
    [],
  );

  const applyMetricsError = useCallback((requestId: number, error: unknown) => {
    if (!mountedRef.current || requestId !== metricsRequestIdRef.current) {
      return;
    }
    if (process.env.NODE_ENV === "production") {
      console.error("Error loading metrics");
    } else {
      console.error("Error loading metrics:", error);
    }
    setMetricsError("Failed to load metrics data.");
  }, []);

  const finishMetricsRequest = useCallback((requestId: number) => {
    if (mountedRef.current && requestId === metricsRequestIdRef.current) {
      setMetricsLoading(false);
    }
  }, []);

  const applyVisualizationResult = useCallback(
    (requestId: number, result: VisualizationData) => {
      if (
        !mountedRef.current ||
        requestId !== visualizationRequestIdRef.current
      ) {
        return;
      }
      setVizData(result);
      setVisualizationError(null);
    },
    [],
  );

  const applyVisualizationError = useCallback(
    (requestId: number, error: unknown) => {
      if (
        !mountedRef.current ||
        requestId !== visualizationRequestIdRef.current
      ) {
        return;
      }
      if (process.env.NODE_ENV === "production") {
        console.error("Error loading visualization");
      } else {
        console.error("Error loading visualization:", error);
      }
      if (axios.isAxiosError(error) && error.response?.status === 503) {
        setVizData(null);
      }
      setVisualizationError(
        "Failed to load visualization data. Please ensure the API server is running.",
      );
    },
    [],
  );

  const finishVisualizationRequest = useCallback((requestId: number) => {
    if (mountedRef.current && requestId === visualizationRequestIdRef.current) {
      setVisualizationLoading(false);
    }
  }, []);

  const fetchMetrics = useCallback(async () => {
    const requestId = ++metricsRequestIdRef.current;
    try {
      applyMetricsResult(requestId, await api.getMetrics());
    } catch (error) {
      applyMetricsError(requestId, error);
    } finally {
      finishMetricsRequest(requestId);
    }
  }, [applyMetricsError, applyMetricsResult, finishMetricsRequest]);

  const fetchVisualization = useCallback(async () => {
    const requestId = ++visualizationRequestIdRef.current;
    try {
      applyVisualizationResult(requestId, await api.getVisualizationData());
    } catch (error) {
      applyVisualizationError(requestId, error);
    } finally {
      finishVisualizationRequest(requestId);
    }
  }, [
    applyVisualizationError,
    applyVisualizationResult,
    finishVisualizationRequest,
  ]);

  useEffect(() => {
    const metricsRequestId = ++metricsRequestIdRef.current;
    observeRequest(
      api.getMetrics(),
      metricsRequestId,
      applyMetricsResult,
      applyMetricsError,
      finishMetricsRequest,
    );

    const visualizationRequestId = ++visualizationRequestIdRef.current;
    observeRequest(
      api.getVisualizationData(),
      visualizationRequestId,
      applyVisualizationResult,
      applyVisualizationError,
      finishVisualizationRequest,
    );
  }, [
    applyMetricsError,
    applyMetricsResult,
    applyVisualizationError,
    applyVisualizationResult,
    finishMetricsRequest,
    finishVisualizationRequest,
  ]);

  const handleRetry = useCallback(async () => {
    setMetricsLoading(true);
    setVisualizationLoading(true);
    setMetricsError(null);
    setVisualizationError(null);
    await Promise.all([fetchMetrics(), fetchVisualization()]);
  }, [fetchMetrics, fetchVisualization]);

  return {
    metrics,
    vizData,
    metricsLoading,
    visualizationLoading,
    metricsError,
    visualizationError,
    onRetryMetrics: fetchMetrics,
    onRetryVisualization: fetchVisualization,
    onRetryAll: handleRetry,
  };
}

/**
 * Render the dashboard home page with a tabbed interface for the GRAC demonstrator, Visualization, Metrics, and Assets.
 *
 * Loads metrics and visualization data independently on mount, displays loading and bounded per-tab error states, and exposes a retry action.
 *
 * @returns The top-level JSX element for the home page
 */
export default function Home() {
  const [activeTab, setActiveTab] = useState<HomeTab>("demonstrator");
  const {
    metrics,
    vizData,
    metricsLoading,
    visualizationLoading,
    metricsError,
    visualizationError,
    onRetryMetrics,
    onRetryVisualization,
    onRetryAll,
  } = useDashboardData();
  const handleTabChange = useCallback((tab: HomeTab) => {
    setActiveTab(tab);
  }, []);

  return (
    <main className="min-h-screen bg-gradient-to-b from-gray-50 to-gray-100">
      {/* Header */}
      <header className="bg-white shadow-md">
        <div className="container mx-auto px-4 py-6">
          <div className="flex flex-wrap items-start justify-between gap-5">
            <div>
              <h1 className="text-3xl font-bold text-gray-800">
                FarDb — Financial Asset Relationship Database
              </h1>
              <p className="text-gray-600 mt-2">
                Governed relationship infrastructure with an institutional
                demonstration surface
              </p>
            </div>
            <nav aria-label="FarDb workspaces" className="flex flex-wrap gap-2">
              <Link
                href="/workspace"
                className="rounded-md border border-slate-300 px-3 py-2 text-sm font-medium text-slate-700 hover:border-teal-600 hover:text-teal-700"
              >
                Intelligence workspace
              </Link>
              <Link
                href="/maintainer"
                className="rounded-md bg-slate-900 px-3 py-2 text-sm font-medium text-white hover:bg-slate-700"
              >
                Operations workspace
              </Link>
            </nav>
          </div>
        </div>
      </header>

      {/* Navigation */}
      <TabNavigation activeTab={activeTab} onTabChange={handleTabChange} />

      {/* Content */}
      <div className="container mx-auto px-4 py-8">
        <div
          {...(activeTab === "metrics"
            ? {
                role: "tabpanel",
                id: "tabpanel-metrics",
                "aria-labelledby": "tab-metrics",
                tabIndex: 0,
              }
            : {})}
        >
          {activeTab === "metrics" && <InstitutionalSLAPanel />}
          <HomeContent
            activeTab={activeTab}
            vizData={vizData}
            metrics={metrics}
            metricsLoading={metricsLoading}
            visualizationLoading={visualizationLoading}
            metricsError={metricsError}
            visualizationError={visualizationError}
            onRetryMetrics={onRetryMetrics}
            onRetryVisualization={onRetryVisualization}
            onRetryAll={onRetryAll}
          />
        </div>
      </div>

      {/* Footer */}
      <footer className="bg-white border-t border-gray-200 mt-12">
        <div className="container mx-auto px-4 py-6 text-center text-gray-600 text-sm">
          <p>FarDb — Governed Relationship Assertion Contract demonstrator</p>
        </div>
      </footer>
    </main>
  );
}
