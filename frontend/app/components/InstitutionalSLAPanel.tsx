"use client";

import React, { useEffect, useRef, useState } from "react";
import axios from "axios";
import { api } from "../lib/api";
import type { InstitutionalSLAReport } from "../types/api";

/** Show only the signed-in tenant's report; credentials remain in component memory. */
function useSLAReportState() {
  const [username, setUsername] = useState("");
  const [month, setMonth] = useState("");
  const [password, setPassword] = useState("");
  const [token, setToken] = useState<string | null>(null);
  const [report, setReport] = useState<InstitutionalSLAReport | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const controllerRef = useRef<AbortController | null>(null);
  const busy = useRef(false);
  useEffect(() => {
    const active = new AbortController();
    controllerRef.current = active;
    return () => active.abort();
  }, []);

  async function loadReport(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const controller = controllerRef.current;
    if (busy.current || !controller || controller.signal.aborted) return;
    busy.current = true;
    setLoading(true);
    setError("");
    setReport(null);
    try {
      await fetchTenantReport({
        token,
        username,
        password,
        month,
        signal: controller.signal,
        onToken: setToken,
        onReport: setReport,
      });
    } catch (error_) {
      if (!controller.signal.aborted) {
        if (authenticationFailed(error_)) setToken(null);
        setError(reportError(error_));
      }
    } finally {
      busy.current = false;
      if (!controller.signal.aborted) {
        setPassword("");
        setLoading(false);
      }
    }
  }

  function clearSession() {
    setToken(null);
    setReport(null);
    setUsername("");
  }

  return {
    username,
    setUsername,
    month,
    setMonth,
    password,
    setPassword,
    token,
    report,
    setReport,
    error,
    setError,
    loading,
    setLoading,
    controllerRef,
    loadReport,
    clearSession,
  };
}

/** Show only the signed-in tenant's report; credentials remain in component memory. */
export default function InstitutionalSLAPanel() {
  const {
    username,
    setUsername,
    month,
    setMonth,
    password,
    setPassword,
    token,
    report,
    setReport,
    error,
    setError,
    loading,
    setLoading,
    controllerRef,
    loadReport,
    clearSession,
  } = useSLAReportState();

  return (
    <section
      aria-labelledby="service-level-title"
      className="col-span-full rounded-lg bg-white p-6 shadow-md"
    >
      <h2
        id="service-level-title"
        className="text-lg font-semibold text-gray-700"
      >
        Service levels
      </h2>
      <p className="mt-2 text-sm text-gray-600">
        Reports describe a proposed service profile and indicative credits; they
        do not establish a commercial agreement.
      </p>
      <form
        onSubmit={loadReport}
        className="mt-4 flex flex-wrap items-end gap-3"
      >
        <label className="text-sm">
          <span>Reporting month (UTC)</span>
          <input
            aria-label="Service reporting month"
            type="month"
            value={month}
            onChange={(event) => {
              setMonth(event.target.value);
              setReport(null);
              setError("");
            }}
            required
            disabled={loading}
            className="block rounded border p-2"
          />
        </label>
        {!token && (
          <>
            <label className="text-sm">
              <span>Username</span>
              <input
                aria-label="Service report username"
                autoComplete="username"
                value={username}
                onChange={(event) => {
                  setUsername(event.target.value);
                  setError("");
                }}
                disabled={loading}
                required
                className="block rounded border p-2"
              />
            </label>
            <label className="text-sm">
              <span>Password</span>
              <input
                aria-label="Service report password"
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(event) => {
                  setPassword(event.target.value);
                  setError("");
                }}
                disabled={loading}
                required
                className="block rounded border p-2"
              />
            </label>
          </>
        )}
        <button
          type="submit"
          disabled={loading}
          className="rounded bg-blue-700 px-4 py-2 text-white disabled:opacity-50"
        >
          {submitLabel(loading, Boolean(token))}
        </button>
        {token && (
          <button
            type="button"
            disabled={loading}
            className="rounded border px-4 py-2"
            onClick={async () => {
              setLoading(true);
              setError("");
              try {
                await api.signOutForSLA(token, controllerRef.current?.signal);
                clearSession();
              } catch (error_) {
                if (authenticationFailed(error_)) clearSession();
                else setError("Sign-out could not be confirmed. Please retry.");
              } finally {
                setLoading(false);
              }
            }}
          >
            Sign out
          </button>
        )}
      </form>
      {error && (
        <p role="alert" className="mt-3 text-sm text-red-700">
          {error}
        </p>
      )}
      {report && <ReportDetails report={report} />}
    </section>
  );
}

/** Render the allowlisted report without handling credentials. */
function ReportDetails({
  report,
}: Readonly<{ report: InstitutionalSLAReport }>) {
  return (
    <div className="mt-4 space-y-2 text-sm">
      <p>
        Profile: {report.profile} · deployment: {report.deployment}
      </p>
      <p>
        {report.settlement_eligible
          ? "Eligible for proposed settlement review"
          : "Not eligible for settlement review"}
      </p>
      <p>
        Proposed targets: {report.availability_target_percent}% monthly
        availability, p95 below {report.latency_p95_target_seconds * 1000} ms
        and p99 below {report.latency_p99_target_seconds * 1000} ms.
      </p>
      <p>
        {report.month} · observed through {report.observed_through}
      </p>
      <p>
        {report.coverage_complete
          ? "Complete observed coverage"
          : "Incomplete coverage — no compliance conclusion"}
        {report.month_closed
          ? " · closed month"
          : " · provisional month-to-date"}
      </p>
      <dl className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <div>
          <dt>Availability</dt>
          <dd>
            {report.availability_percent === null
              ? "Unknown"
              : `${report.availability_percent.toFixed(3)}%`}
          </dd>
        </div>
        <div>
          <dt>Query p95 / p99</dt>
          <dd>
            {report.latency_p95_seconds === null ||
            report.latency_p99_seconds === null
              ? "Unknown"
              : `${(report.latency_p95_seconds * 1000).toFixed(1)} / ${(report.latency_p99_seconds * 1000).toFixed(1)} ms`}
          </dd>
        </div>
        <div>
          <dt>Indicative availability credit</dt>
          <dd>
            {report.proposed_credit_percent === null
              ? "Not determinable"
              : `${report.proposed_credit_percent}%`}
          </dd>
        </div>
      </dl>
    </div>
  );
}

/** Read only the HTTP status; never disclose server payloads. */
function responseStatus(failure: unknown) {
  return axios.isAxiosError(failure) ? failure.response?.status : undefined;
}

function authenticationFailed(failure: unknown) {
  const status = responseStatus(failure);
  return status === 401;
}

function reportError(failure: unknown) {
  if (authenticationFailed(failure))
    return "Sign-in was not accepted. Check your details and try again.";
  if (responseStatus(failure) === 403)
    return "This account is not authorized for the requested tenant report.";
  if (responseStatus(failure) === 404)
    return "No service report is available for this account and window.";
  return "Service reporting is temporarily unavailable.";
}

function submitLabel(loading: boolean, signedIn: boolean) {
  if (loading) return "Loading report…";
  return signedIn ? "Refresh report" : "Sign in for service report";
}

/** Authenticate and fetch while guarding state updates after cancellation. */
async function fetchTenantReport(
  request: Readonly<{
    token: string | null;
    username: string;
    password: string;
    month: string;
    signal: AbortSignal;
    onToken: (token: string) => void;
    onReport: (report: InstitutionalSLAReport) => void;
  }>,
) {
  const accessToken =
    request.token ??
    (await api.signInForSLA(request.username, request.password, request.signal))
      .access_token;
  if (request.signal.aborted) return;
  request.onToken(accessToken);
  const report = await api.getSLAReport(
    accessToken,
    request.signal,
    request.month,
  );
  if (!request.signal.aborted) request.onReport(report);
}
