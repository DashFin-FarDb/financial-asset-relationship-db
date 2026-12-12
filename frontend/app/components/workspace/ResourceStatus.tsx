"use client";

type ResourceStatusProps = Readonly<{
  label: string;
  loading: boolean;
  error: string | null;
  hasData: boolean;
  onRetry: () => void;
}>;

export default function ResourceStatus({
  label,
  loading,
  error,
  hasData,
  onRetry,
}: ResourceStatusProps) {
  if (loading && !hasData) {
    return (
      <div
        className="resource-status resource-status--loading"
        role="status"
        aria-live="polite"
      >
        <span className="resource-status__pulse" aria-hidden="true" />
        <span>Loading {label.toLowerCase()}…</span>
      </div>
    );
  }

  if (error && hasData) {
    return (
      <div className="resource-status resource-status--stale" role="status">
        <span>
          <strong>Showing retained {label.toLowerCase()}.</strong> Latest
          refresh did not complete.
        </span>
        <button type="button" onClick={onRetry}>
          Retry
        </button>
      </div>
    );
  }

  if (error) {
    return (
      <div className="resource-status resource-status--error" role="alert">
        <span>{error}</span>
        <button type="button" onClick={onRetry}>
          Retry
        </button>
      </div>
    );
  }

  return null;
}
