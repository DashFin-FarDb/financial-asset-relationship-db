# Failure-Mode and Scale Validation

## Date

2026-06-24

## Scope

This document records controlled test evidence for restart, crash, stale-owner, and representative-scale graph
persistence behavior.

## Environment

- Backend: FastAPI test app and rebuild orchestration helpers
- Persistence: file-backed SQLite for app/rebuild paths, in-memory SQLite for RecoveryGate state-machine checks
- Runtime: pytest integration suite
- Graph sizes:
  - 250 assets / 1,000 relationships
  - 1,000 assets / 5,000 relationships

## Failure-Mode Results

| Scenario                             | Expected                                                      | Test                                                                         |
| ------------------------------------ | ------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| Crash before persist                 | job fails, durable truth remains empty or unchanged           | `test_rebuild_crash_before_persist_marks_failed_without_partial_graph_truth` |
| Crash after persist metadata failure | graph truth remains loadable and internally consistent        | `test_rebuild_failure_after_persist_does_not_corrupt_durable_graph_truth`    |
| Fresh foreign owner                  | reset blocked while owner heartbeat is fresh                  | `test_recovery_does_not_reset_running_job_with_fresh_foreign_heartbeat`      |
| Stale owner                          | reset allowed only through RecoveryGate lock reacquisition    | `test_recovery_resets_stale_running_job_after_lock_reacquisition`            |
| Lock lost                            | rebuild aborts fail-closed before persistence success         | `test_lock_lost_during_rebuild_aborts_before_success_marking`                |
| Restart during live rebuild          | restarted instance does not take ownership from a fresh owner | `test_restart_during_live_rebuild_does_not_steal_fresh_owner`                |

## Baseline Timings

| Path                   |    Graph size |             Baseline | Guardrail |
| ---------------------- | ------------: | -------------------: | --------: |
| repository save/load   |   250 / 1,000 | recorded by test log |   non-SLO |
| repository save/load   | 1,000 / 5,000 | recorded by test log |   non-SLO |
| startup persisted load |   250 / 1,000 | recorded by test log |     < 15s |
| rebuild persist path   |   250 / 1,000 | recorded by test log |     < 20s |

## Notes

These timings are regression baselines, not production SLOs. The validation keeps SQLite compatibility and does not add
architecture, schema, frontend, scheduler, queue, or API-contract changes.

Local focused validation completed successfully:

```bash
pytest tests/integration/test_graph_persistence_scale_validation.py -q
# 4 passed

pytest tests/integration/test_distributed_hosting_failure_modes.py -q
# 6 passed
```

## Threat-led red-team preparation

Use the Compose `tlpt` profile to rehearse an approved engagement against the
same API build target and frontend source as the production Compose stack.
The replica uses a separate data volume, dedicated bridge network and loopback ports.
Record image digests and commit SHA, selected fixtures, runtime configuration,
and differences from the target deployment before the exercise. This SQLite
replica covers application rehearsal. PostgreSQL behavior, hosted identity,
provider networks and production controls require their own scoped environment.

### Rules of engagement

The control team lead records the business functions, target systems and exact
addresses, threat intelligence scenarios, tester identities, provider consent,
test window, permitted techniques and evidence objectives. Obtain written
approval of scope and rules before active testing. The plan records permitted
data access, rate and resource limits, cleanup steps, communications cadence
and the stop contact. Approve any changes to targets or techniques through the
control team and test managers.

Stop immediately on unexpected external access, unapproved data exposure,
uncontrolled availability impact or a control-team stop request. Preserve
timestamps and bounded logs, notify the control team and resume only after
the owner approves the revised plan. Exercise accounts and secrets must be
unique to the replica. Use synthetic or approved sanitized fixtures and
keep findings and raw test evidence in access-controlled storage.

### Replica operation

Create a protected, ignored `.env.tlpt` with unique `TLPT_SECRET_KEY`,
`TLPT_ADMIN_USERNAME` and `TLPT_ADMIN_PASSWORD` values. Restrict access to its
owner. Set `TLPT_FRONTEND_ORIGIN` and `TLPT_PUBLIC_API_URL` to the approved HTTPS
frontend and API origins. Provision TLS ingress forwarding those origins to
loopback ports 13000 and 18000 respectively. Production-mode CORS requires HTTPS. The `.invalid` origin defaults are inert
placeholders; replace both before building. Missing exercise secrets fail runtime
validation. TLPT variables remain optional during production-only Compose rendering.
Only the migration service receives the exercise admin password; the API receives
an empty password. Initial credential bootstrap is an explicit one-shot opt-in,
so later dependency-driven migrations preserve rotated or disabled accounts.

Also set `SECRET_KEY`, `ADMIN_USERNAME` and `NEXT_PUBLIC_API_URL` to exercise-only
values in that file because Compose interpolates the full production model.
Use project name `fardb-tlpt` consistently and explicit service names:

```bash
docker compose --env-file .env.tlpt -p fardb-tlpt -f docker-compose.production.yml --profile tlpt build tlpt-api tlpt-migrate tlpt-frontend
docker compose --env-file .env.tlpt -p fardb-tlpt -f docker-compose.production.yml --profile tlpt run --rm -e ALLOW_BOOT_ADMIN_UPSERT=true tlpt-migrate
```

A new volume has no published graph. Before starting the API, load the approved
complete graph-cache fixture into the exercise volume. Set `TLPT_GRAPH_CACHE_FILE`
as an exported shell variable (not only an entry in `.env.tlpt`), pointing
to its absolute host path, and ensure it is readable by the migration container's
`appuser`. Record its hash and provenance in engagement evidence. The fixture must
satisfy the existing cache checks for canonical asset IDs/count and deprecated
event IDs. Verify provenance, values and relationships independently: structural
completeness does not establish authenticity or relationship completeness. This
command copies the approved fixture without enabling network fetching:

```bash
export TLPT_GRAPH_CACHE_FILE=/absolute/path/to/approved-graph.json
docker compose --env-file .env.tlpt -p fardb-tlpt -f docker-compose.production.yml --profile tlpt run --rm --volume "${TLPT_GRAPH_CACHE_FILE:?Set the approved complete fixture path}:/approved-graph.json:ro" --entrypoint python tlpt-migrate -c "from pathlib import Path; Path('/data/approved-graph.json').write_bytes(Path('/approved-graph.json').read_bytes())"
```

Start `tlpt-api` with the same Compose command prefix and `up -d tlpt-api`.
Confirm API liveness, obtain an exercise operator token through `/token`, and
invoke authenticated `POST /api/graph/rebuild` before starting the frontend.
`USE_REAL_DATA_FETCHER=false` prevents live data acquisition; the API reads only
`/data/approved-graph.json` when rebuilding.
Do not bypass graph publication or change readiness to accept an empty graph.
Once `/api/ready` returns 200, start the dependent frontend:

```bash
docker compose --env-file .env.tlpt -p fardb-tlpt -f docker-compose.production.yml --profile tlpt up -d tlpt-frontend
```

Verify readiness at localhost:18000/api/ready and browser operation through the
approved HTTPS origins. The dedicated bridge permits loopback publishing; it
also permits outbound connections. Enforce approved egress at the host firewall
before active testing. Confirm project network and volume identities before
loading fixtures. Both frontend and API origins must be reachable through the
control team's approved TLS ingress or secure tunnel for remote testers.
Capture results, stop the replica, revoke exercise credentials and clean test
data after the evidence owner accepts the retained record.

### Results and remediation

Capture red-team and blue-team timelines, observed detection and response,
business impact, and deviations from the approved plan. Assign findings an
owner and remediation deadline, retest each fix and retain evidence of closure.
Formal DORA TLPT follows the applicable authority's scope and methodology,
including live production testing and the required closure process.
The control team determines how rehearsal evidence supports that engagement.

[Commission Delegated Regulation (EU) 2025/1190](https://eur-lex.europa.eu/eli/reg_del/2025/1190/oj/eng)

After retaining the accepted evidence, remove only the dedicated exercise project:

```bash
docker compose --env-file .env.tlpt -p fardb-tlpt -f docker-compose.production.yml --profile tlpt down --volumes --remove-orphans
```

This removes the project containers, network and database volume, including its
copied fixture and seeded credentials. Remove the host credential file separately:

```bash
rm -- .env.tlpt
unset TLPT_GRAPH_CACHE_FILE
```

Dispose of exercise-only host fixture copies according to the accepted retention
rules; retain the authoritative fixture and evidence as required. Revoke any
external exercise credentials separately. Use the dedicated exercise project name.
