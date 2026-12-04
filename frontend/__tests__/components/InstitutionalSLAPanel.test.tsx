/** Verify tenant report authentication, lifecycle and unavailable evidence. */
import React, { StrictMode } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom";
import axios from "axios";
import InstitutionalSLAPanel from "../../app/components/InstitutionalSLAPanel";
import { api } from "../../app/lib/api";
import type { InstitutionalSLAReport } from "../../app/types/api";

jest.mock("../../app/lib/api", () => ({
  api: { signInForSLA: jest.fn(), getSLAReport: jest.fn() },
}));
const signIn = jest.mocked(api.signInForSLA);
const getReport = jest.mocked(api.getSLAReport);
const report = {
  month: "2026-11",
  observed_through: "2026-12-01T00:00:00+00:00",
  coverage_complete: true,
  month_closed: true,
  availability_percent: 99.8,
  latency_p95_seconds: 0.24,
  latency_p99_seconds: 0.49,
  proposed_credit_percent: 10,
} as InstitutionalSLAReport;

function submitCredentials() {
  fireEvent.change(screen.getByLabelText("Service report username"), {
    target: { value: "reader" },
  });
  fireEvent.change(screen.getByLabelText("Service report password"), {
    target: { value: "test-password" },
  });
  fireEvent.click(
    screen.getByRole("button", { name: "Sign in for service report" }),
  );
}

beforeEach(() => {
  jest.clearAllMocks();
  signIn.mockResolvedValue({ access_token: "tenant-session" });
  getReport.mockResolvedValue(report);
});

test("StrictMode uses a live request signal and keeps credentials out of browser storage", async () => {
  const store = jest.spyOn(Storage.prototype, "setItem");
  const authorization = axios.defaults.headers.common.Authorization;
  render(
    <StrictMode>
      <InstitutionalSLAPanel />
    </StrictMode>,
  );
  fireEvent.change(screen.getByLabelText("Service reporting month"), {
    target: { value: "2026-11" },
  });
  submitCredentials();
  expect(await screen.findByText("99.800%")).toBeInTheDocument();
  expect(signIn).toHaveBeenCalledWith(
    "reader",
    "test-password",
    expect.any(AbortSignal),
  );
  expect(signIn.mock.calls[0][2]?.aborted).toBe(false);
  expect(getReport).toHaveBeenCalledWith(
    "tenant-session",
    expect.any(AbortSignal),
    "2026-11",
  );
  expect(store).not.toHaveBeenCalled();
  expect(axios.defaults.headers.common.Authorization).toBe(authorization);
  fireEvent.click(screen.getByRole("button", { name: "Refresh report" }));
  await waitFor(() => expect(getReport).toHaveBeenCalledTimes(2));
  expect(signIn).toHaveBeenCalledTimes(1);
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Sign out" })).toBeEnabled(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
  expect(screen.queryByText("99.800%")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Service report password")).toHaveValue("");
  store.mockRestore();
});

test.each([401, 404, 503])(
  "handles HTTP %s without exposing server content",
  async (status) => {
    getReport.mockRejectedValue({
      isAxiosError: true,
      response: { status, data: "/private/evidence" },
    });
    render(<InstitutionalSLAPanel />);
    submitCredentials();
    expect(await screen.findByRole("alert")).not.toHaveTextContent(
      "/private/evidence",
    );
    if (status === 401) {
      expect(screen.getByLabelText("Service report password")).toHaveValue("");
    } else {
      expect(
        screen.getByRole("button", { name: "Refresh report" }),
      ).toBeEnabled();
    }
  },
);

test("aborts pending work on unmount", async () => {
  signIn.mockImplementation(() => new Promise(() => {}));
  const view = render(<InstitutionalSLAPanel />);
  submitCredentials();
  await waitFor(() => expect(signIn).toHaveBeenCalledTimes(1));
  const signal = signIn.mock.calls[0][2];
  view.unmount();
  expect(signal?.aborted).toBe(true);
  expect(getReport).not.toHaveBeenCalled();
});
