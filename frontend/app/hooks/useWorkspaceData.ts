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

/** Load one resource, keeping its last successful value during retries. */
function useWorkspaceResource<T>(
  load: (signal: AbortSignal) => Promise<T>,
  errorMessage: string,
): [ResourceState<T>, () => void] {
  const [resource, setResource] = useState<ResourceState<T>>(initialState);
  const activeRequest = useRef<AbortController | null>(null);
  const retry = useCallback(() => {
    activeRequest.current?.abort();
    const controller = new AbortController();
    activeRequest.current = controller;
    setResource((current) => ({ ...current, loading: true, error: null }));
    void load(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) {
          setResource({ data, loading: false, error: null });
        }
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) {
          if (process.env.NODE_ENV !== "production") {
            console.error(errorMessage, error);
          }
          setResource((current) => ({
            ...current,
            loading: false,
            error: errorMessage,
          }));
        }
      });
  }, [load, errorMessage]);

  useEffect(() => {
    const timer = window.setTimeout(retry, 0);
    return () => {
      window.clearTimeout(timer);
      activeRequest.current?.abort();
    };
  }, [retry]);

  return [resource, retry];
}

/** Load workspace resources independently with separate retry controls. */
export function useWorkspaceData(): WorkspaceData {
  const [metrics, retryMetrics] = useWorkspaceResource(
    api.getMetrics,
    "Metrics are unavailable. Retry the request to refresh.",
  );
  const [visualization, retryVisualization] = useWorkspaceResource(
    api.getVisualizationData,
    "Relationship graph is unavailable. Retry the request to refresh.",
  );
  return { metrics, visualization, retryMetrics, retryVisualization };
}
