import { act, renderHook, waitFor } from "@testing-library/react";
import { useWorkspaceData } from "../../app/hooks/useWorkspaceData";
import { api } from "../../app/lib/api";
import type { Metrics, VisualizationData } from "../../app/types/api";

jest.mock("../../app/lib/api", () => ({
  api: { getMetrics: jest.fn(), getVisualizationData: jest.fn() },
}));

test("failed retries retain data and superseded requests cannot replace it", async () => {
  const base = { total_assets: 2 } as Metrics;
  const load = jest.mocked(api.getMetrics);
  load.mockResolvedValueOnce(base);
  jest
    .mocked(api.getVisualizationData)
    .mockResolvedValue({} as VisualizationData);
  const { result, unmount } = renderHook(useWorkspaceData);
  await waitFor(() => expect(result.current.metrics.data).toBe(base));

  let finishStale!: (value: Metrics) => void;
  load.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finishStale = resolve;
      }),
  );
  act(() => result.current.retryMetrics());
  const staleSignal = load.mock.calls.at(-1)?.[0];
  load.mockRejectedValueOnce(new Error("offline"));
  act(() => result.current.retryMetrics());
  await waitFor(() =>
    expect(result.current.metrics.error).toMatch(/unavailable/),
  );
  expect(staleSignal?.aborted).toBe(true);
  await act(async () => finishStale({ total_assets: 99 } as Metrics));
  expect(result.current.metrics.data).toBe(base);
  const lastSignal = load.mock.calls.at(-1)?.[0];
  unmount();
  expect(lastSignal?.aborted).toBe(true);
});
