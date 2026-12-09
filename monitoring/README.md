# Observability & Monitoring Integration

This directory contains the infrastructure-as-code definitions for the project's monitoring stack, including Grafana dashboards, Prometheus alerting rules, and Loki log aggregations.

## Directory Structure

```text
monitoring/
├── alertmanager/
│   └── alertmanager.yml      # Severity-based alert routing (critical/warning + inhibit rules)
├── alerts/                   # Prometheus & Loki rules
│   ├── api-alerts.yml        # Latency, Error Rate, and In-flight alerts
│   ├── rebuild-alerts.yml    # Rebuild duration and failure alerts
│   ├── slo-alerts.yml        # Multi-window burn rate and compliance alerts
│   ├── fardb_starter_production_alerts.yml
│   └── loki-recording.yml    # Log-to-Metric aggregations (pre-computed log counts)
├── dashboards/               # Grafana JSON exports (auto-provisioned into FarDB folder)
│   ├── api-overview.json     # Global API health and performance
│   ├── control-plane-lifecycle.json # Phase 1.4 admission, transitions, locks, startup & RBAC/security metrics
│   ├── graph-postgres-bridge.json # Graph projection staleness, DB persistence latency & Postgres health
│   ├── rebuild-operations.json # Graph rebuild lifecycle tracking
│   └── slo-compliance.json   # SLO burn rates and compliance status
├── prometheus/
│   └── prometheus.yml        # Scrape config (/api/metrics), alert rules, Alertmanager target
└── provisioning/             # Grafana auto-configuration
    ├── datasources.yml       # Data source definitions for Prometheus/Loki
    ├── dashboards.yml        # Grafana file-based dashboard provider
    └── fardb_starter_recording_rules.yml
```

## Quick Start (Docker Compose)

Before starting, prepare the [protected legal/compliance webhook file](#legalcompliance-notification-prerequisite).
Then start Prometheus (`:9090`), Alertmanager (`:9093`), and Grafana (`:3001`):

```bash
export GF_SECURITY_ADMIN_PASSWORD="replace-with-a-strong-password"
export LEGAL_COMPLIANCE_WEBHOOK_URL_FILE=/absolute/path/to/protected-webhook-url
docker compose -f docker-compose.observability.yml up -d
```

Grafana opens directly to `api-overview.json`, with `rebuild-operations.json` and `slo-compliance.json` provisioned under the **FarDB** folder. To route alerts to Slack or PagerDuty in hosted environments, mount secret files into `monitoring/alertmanager/alertmanager.yml` (`api_url_file` / `routing_key_file`).

### Prometheus image and volume ownership

Both Prometheus services (`prometheus` and the optional `sla-prometheus`) and the CI promtool check pin the same
image: `prom/prometheus:v3.13.6-distroless`, by digest. 3.13 is the Prometheus LTS release, supported until
2027-07-31 (see the [release cycle](https://prometheus.io/docs/introduction/release-cycle/)). Upgrade all three pins
together.

The distroless image runs as UID/GID 65532. Earlier releases (`v3.2.1`) ran as 65534 (`nobody`), so a
`prometheus_data` or `sla-prometheus-data` volume they created is not writable by the new image and Prometheus fails
with `open /prometheus/queries.active: permission denied`. The TSDB format is compatible; only file ownership changes.
Fresh volumes need no action. For each existing volume, stop its service and run this once as an operator:

```bash
# Find the Compose-prefixed name, for example <project>_prometheus_data or <project>_sla-prometheus-data.
docker volume ls --filter name=prometheus
docker run --rm --user 0:0 --network none --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE \
  --security-opt no-new-privileges --entrypoint chown --volume <volume>:/prometheus \
  prom/prometheus:v3.2.1@sha256:6927e0919a144aa7616fd0137d4816816d42f6b816de3af269ab065250859a62 \
  -R 65532:65532 /prometheus
```

The helper is the previous, digest-pinned Prometheus image, used only for its `chown`. Do not add it to Compose
start-up.

## Setup Instructions

### 1. Prometheus Configuration

Add the following to your `prometheus.yml` under the `rule_files` section:

```yaml
rule_files:
  - "/etc/prometheus/alerts/*.yml"
```

Ensure the contents of `monitoring/alerts/` are mapped to that directory.

### 2. Grafana Provisioning

To automatically load the data sources and dashboards:

1.  Copy `provisioning/datasources.yml` to your Grafana `/etc/grafana/provisioning/datasources/` directory.
2.  Create a dashboard provider in `/etc/grafana/provisioning/dashboards/` pointing to the `monitoring/dashboards/` folder.

Example `dashboards-provider.yml`:

```yaml
apiVersion: 1
providers:
  - name: "Standard Dashboards"
    orgId: 1
    folder: ""
    type: file
    disableDeletion: false
    updateIntervalSeconds: 10
    options:
      path: /etc/grafana/dashboards
```

### 3. SLO Burn Rate Alerts

The `slo-alerts.yml` file implements the Google SRE standard for **Multi-Window Multi-Burn-Rate Alerting**.

- **Fast Burn:** Alerts if the error budget is being consumed at a rate that will exhaust the monthly budget in **24 hours**. (Severity: Critical)
- **Slow Burn:** Alerts if the budget will be exhausted in **3 days**. (Severity: Warning)

These alerts use both a short window (to detect spikes) and a long window (to ensure persistence) to minimize alert noise while preserving sensitivity.

### 4. In-Process SLO Evaluator

`api/slo_evaluator.py` periodically evaluates SLOs from the process-local Prometheus registry and logs an ERROR on each compliance breach transition.

- `SLO_API_LATENCY_AVG_SECONDS` (default `0.1`): average request latency threshold.
- `SLO_API_LATENCY_MIN_REQUESTS` (default `20`): the latency SLO is reported compliant until this many requests have been observed, so cold-start-dominated samples on new serverless instances do not raise breaches. During that warm-up `/api/slo/status` may show a negative margin while compliant. Set to `0` to disable the gate.

The separate `slo_data_available{slo_name}` gauge reports whether the process had sufficient samples at its
last background evaluation. The on-demand `/api/slo/status` endpoint does not update the gauge. It starts
at `0` before the first background evaluation. Latency requires at least one observation and must meet the
configured minimum; rebuild duration and error rate each require a nonzero observation count. This does not
change the compliance verdict or indicate scrape health or recent traffic.

## Canonical Schema Usage

All dashboards and alerts rely on the **Phase 3 Observability Layer**:

- **Metrics (`GET /api/metrics`):** Standardized Prometheus metrics defined in `api/metrics.py`, including HTTP/SLO series, rebuild/coordination series, Graph↔DB boundary series (`fardb_graph_persistence_configured`, `graph_projection_last_published_timestamp_seconds`, `graph_db_persistence_duration_seconds`), and security/resilience series (`auth_login_total`, `auth_token_revocations_total`, `auth_access_denied_total`, `rate_limit_store_backend_info`, `http_rate_limit_exceeded_total`, `rebuild_idempotency_total`, `ingestion_resilience_events_total`).
- **Readiness (`GET /api/ready`):** Strict readiness probe returning `200` only when both the published graph and database are healthy (`503` otherwise), distinct from `GET /api/health` liveness.
- **Logs (Loki `{job="fardb_fastapi"}`):** Structured JSON logs emitted via `src/observability/events.py` and `src/observability/logging.py`. Set `LOG_FILE_PATH` to tee JSON logs to a file for Grafana Alloy `loki.source.file` tailing.
- **Traces (Tempo OTLP):** Optional OpenTelemetry HTTP trace export in `src/observability/tracing.py` (no-op unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set; service name via `OTEL_SERVICE_NAME`, default `fardb-api`), emitting HTTP request spans and `db.graph.stage_snapshot` child spans.

### Legal/compliance notification prerequisite

Before starting the observability Compose stack, create a protected file readable by Alertmanager (container UID/GID 65534)
containing the approved authenticated HTTPS webhook URL. Set
`LEGAL_COMPLIANCE_WEBHOOK_URL_FILE` to its absolute path; Compose mounts it as
`/run/secrets/legal_compliance_webhook_url` in Alertmanager. Keep credentials out
of tracked files. Verify recipient delivery in an operational drill before use.

For file-based Compose secrets, host ownership and permissions are preserved.
Grant read access to Alertmanager's container UID/GID `65534:65534` (for example,
an administrator can assign that ownership and mode `0400`), while restricting
host access. An operator-owned `0600` file will not be readable by the container.

## Institutional SLA report export

FastAPI `/api/sla/summary` returns the authenticated tenant's allowlisted report.
`/api/sla/metrics` exports all enrolled windows only to the dedicated
`SLA_METRICS_TOKEN` (at least 32 characters); user JWTs cannot scrape it.
These series use a separate registry and do not appear in `/api/metrics`.

Set API `SLA_INVENTORY_PATH`, `SLA_REPORTS_DIRECTORY` and preferably
`SLA_METRICS_TOKEN_FILE` (a protected readable secret file). An explicitly configured
file takes precedence and fails closed if unreadable/invalid. Direct
`SLA_METRICS_TOKEN` remains available for process-based deployments.
User access additionally requires an explicit current `TENANT_USER_BINDINGS` entry
(`username:tenant`, comma-separated). Missing, duplicate or stale bindings deny
report access; the legacy default tenant fallback is insufficient.
The operator-owned inventory contains `schema_version: 1`, a `deployment`
identifier and `windows`, each with `tenant`, UTC `month`, full report `sha256`
and optional proposed `rps_target` (default 50). An explicit empty list means
zero enrolled windows. Missing or invalid inventory is unavailable, not zero.

Reports live at `<directory>/<tenant>/<month>-<sha256>.json`. Publish each complete
content-addressed file before atomically replacing the inventory. Keep files
outside the source tree, accessible only to authorized operators and the API.
Full-file digest, tenant, month and deployment must match enrollment. Each report
is limited to 8 KiB and enrollment to 256 windows, bounding report input reads to
2 MiB per scrape; inventory input is separately limited to 1 MiB. Archive older
windows outside active enrollment.

Generate the exact required schemas before producing new reports:

```bash
python3 -c 'import json; from api.sla_models import SLAInventory, MonthlySLAReport; print(json.dumps({"inventory": SLAInventory.model_json_schema(), "report": MonthlySLAReport.model_json_schema()}, indent=2))'
```

The report records an aligned UTC `observed_through` cutoff, independent read/write
minute-probe model, eligible/downtime/excluded/unknown minute counts, eligible
standard-query sample count and p95/p99 seconds. Counts must cover exactly the
elapsed month; downtime cannot exceed eligible minutes. Missing either probe
makes a minute unknown, including when the other probe failed. Only when both
probes are present does failure of either make the minute eligible downtime.
Exclusions require retained approval evidence: maintenance notice at least 48
hours in advance, or approved force majeure. Owners retain those receipts and
underlying filtered query observations privately. The exporter validates declared
arithmetic, identity and scope; it does not collect probes, recompute percentiles
from raw samples, verify approval receipts or attest that observations occurred.

Until approval-receipt verification is implemented, any nonzero excluded-minute
count makes coverage incomplete and suppresses availability, credit and settlement
eligibility. An operator assertion alone cannot approve an exclusion.

Zero samples have null percentiles. Latency excludes 4xx and over-quota requests
and covers standard graph traversal and relationship-index queries. Current-month
cutoffs more than five minutes old are incomplete. Closed-month coverage must
reach month end. Unknown coverage suppresses numeric compliance/credit readings;
zero eligible minutes never mean 100% availability. Month-to-date credits remain
indicative. RPS targets do not enable enforcement; a shared tenant limiter is
required before offering an active quota. Retained scale measurements keep their
original scope and validity.

The optional Compose file enables the independent authenticated scrape without
adding a secret prerequisite to the ordinary observability stack:

```bash
export SLA_METRICS_TOKEN_FILE=/absolute/path/to/protected-sla-token
# Match the API token; grant the Prometheus container UID 65532 read access.
docker compose -f docker-compose.observability.yml -f docker-compose.sla-monitoring.yml --profile sla up -d sla-prometheus
```

Prepare the existing Grafana/webhook prerequisites above for the base Compose
model. The optional file is itself an SLA-only override: including it requires
the token file even if a profile is disabled. It starts its Alertmanager dependency
and restarts unless explicitly stopped. SLA Prometheus binds loopback port 9091 and targets the API's private
export. Verify scrape health and recipient delivery during deployment; repository
configuration alone is not hosted execution evidence.

For production Compose, the API sees its named `/data` volume, not host paths.
Publish reports/inventory into that volume, or add explicit read-only bind mounts
using a local operator override. For example, mount an operator-owned host report
directory at `/run/sla-reports:ro` and the token file at `/run/secrets/sla-token:ro`;
set `SLA_REPORTS_DIRECTORY=/run/sla-reports`, `SLA_INVENTORY_PATH` to the mounted
inventory path and `SLA_API_METRICS_TOKEN_FILE=/run/secrets/sla-token`. The latter
sets the API container's `SLA_METRICS_TOKEN_FILE`; the scraper's host-side
`SLA_METRICS_TOKEN_FILE` points to the same protected token bytes. Grant only the
required container identities read access. Do not put a token value in Compose
`environment`. The report API responses use `Cache-Control: no-store`.

## Institutional tenant request quotas

The FastAPI quota gate is opt-in; public graph reads keep their default IP limits.
For an enrolled tenant, configure all API workers with the same Redis authority,
namespace and explicit policy:

```text
TENANT_QUOTA_ENABLED=true
TENANT_QUOTA_NAMESPACE=fardb
TENANT_QUOTA_LIMITS={"institution":50}
TENANT_USER_BINDINGS=alice:institution,bob:institution
```

Supply `TENANT_QUOTA_REDIS_URL` through the runtime secret environment. Use
`rediss://` with certificate and hostname verification outside literal loopback;
URI query overrides are rejected. No Redis connection is opened when disabled.
The Redis Python client is pinned to 7.4.1 for Python 3.10 compatibility;
SlowAPI is pinned to 0.1.10 because its limit-check helpers are used by the
FastAPI included-router adapter.

Enrollment requires a signed, unexpired JWT, its current explicit actor-to-tenant
binding and an active account. A caller-supplied tenant header grants no quota.
The tenant's quota is shared across accounts, workers and matched asset,
relationship, metric, visualization and assertion operations. Redis server time
and an atomic rolling 1,000-ms window enforce the configured requests per second.
This is a throughput quota, not an in-flight concurrency guarantee or a proven
production capacity envelope. The existing per-endpoint login/report limits
remain independent; institutional admission replaces only the default IP cap.

An initial capacity check returns `429` with `Retry-After` for an already
exhausted budget before account lookup or body consumption. Capacity is checked
again and atomically charged after active-account validation; a concurrent fill
can therefore reject after that lookup, always before graph work. Disabled or
deleted accounts do not consume quota. Their rejected status is cached in Redis
for one second across workers, bounding repeated SQL lookups independently of
successful-admission budgets; reactivation may take up to one second to be seen.
Negative-cache keys hash the tenant and actor, and do not affect other accounts. Invalid/stale credentials retain ordinary
public access under the IP gate; protected routers retain their auth dependencies.
Other early admission failures also consume the default IP budget. Authority failure or inconsistent live policy
returns `503`, with no local-memory fallback. Redis checks and account lookups use separate bounded worker pools (16 each);
full admission/account slots return `503` without queuing or borrowing the
default worker pool. Existing token revocation remains worker-local;
this feature does not provide distributed revocation.

Redis must retain quota state without eviction for this guarantee. Closing an
API client's pool does not delete the shared budget. Pause enrolled traffic for
at least one full second before changing a live policy across workers. Redis
flushes, state loss, failover and hosted deployment validation remain operational
readiness requirements; the local tests do not certify those properties.

CircleCI's Python executor supplies a disposable, digest-pinned Redis 7.2 service
and runs `tests/integration/test_tenant_quota_redis.py` through its normal test
suite. To run that integration file locally, set
`TEST_TENANT_QUOTA_REDIS_URL` to an explicitly disposable loopback Redis, then run
`python -m pytest tests/integration/test_tenant_quota_redis.py`. Without that
variable the integration tests skip; they never connect to a hosted Redis.
