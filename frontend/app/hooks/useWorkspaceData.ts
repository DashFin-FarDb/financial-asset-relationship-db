"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import type { Metrics, VisualizationData } from "../types/api";

type ResourceState<T> = {
  data: T | null;
  loading: boolean;
  error: string | null;
};

export type WorkspaceData = {
  metrics: ResourceState<Metrics>;
  visualization: ResourceState<VisualizationData>;
  retryMetrics: () => void;
  retryVisualization: () => void;
};

function initialState<T>(): ResourceState<T> {
  return { data: null, loading: true, error: null };
}

/** Shared read-only dashboard loader. Each resource can succeed, fail, or retry independently. */
export function useWorkspaceData(): WorkspaceData {
  const [metrics, setMetrics] = useState<ResourceState<Metrics>>(initialState);
  const [visualization, setVisualization] =
    useState<ResourceState<VisualizationData>>(initialState);
  const metricsRequest = useRef(0);
  const visualizationRequest = useRef(0);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const retryMetrics = useCallback(() => {
    const requestId = ++metricsRequest.current;
    setMetrics((current) => ({ ...current, loading: true, error: null }));
    void api
      .getMetrics()
      .then((data) => {
        if (mounted.current && requestId === metricsRequest.current) {
          setMetrics({ data, loading: false, error: null });
        }
      })
      .catch((error: unknown) => {
        if (mounted.current && requestId === metricsRequest.current) {
          console.error("Error loading workspace metrics:", error);
          setMetrics((current) => ({
            ...current,
            loading: false,
            error: "Metrics are unavailable. Retry the request to refresh.",
          }));
        }
      });
  }, []);

  const retryVisualization = useCallback(() => {
    const requestId = ++visualizationRequest.current;
    setVisualization((current) => ({ ...current, loading: true, error: null }));
    void api
      .getVisualizationData()
      .then((data) => {
        if (mounted.current && requestId === visualizationRequest.current) {
          setVisualization({ data, loading: false, error: null });
        }
      })
      .catch((error: unknown) => {
        if (mounted.current && requestId === visualizationRequest.current) {
          console.error("Error loading workspace visualization:", error);
          setVisualization((current) => ({
            ...current,
            loading: false,
            error:
              "Relationship graph is unavailable. Retry the request to refresh.",
          }));
        }
      });
  }, []);

  useEffect(() => {
    const requestTimer = window.setTimeout(() => {
      retryMetrics();
      retryVisualization();
    }, 0);
    return () => window.clearTimeout(requestTimer);
  }, [retryMetrics, retryVisualization]);

  return { metrics, visualization, retryMetrics, retryVisualization };
}
