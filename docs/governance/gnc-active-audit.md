# GNC active audit recording

The [successor contract](gnc-active-audit-contract.json) applies to FarDb's live
PR evaluation workflow. The [Phase 3a method](gnc-phase-3a-shadow-method.md)
and its fixture corpus remain reproducible at their frozen identities. The method freeze was merged in [PR #1818](https://github.com/DashFin-FarDb/financial-asset-relationship-db/pull/1818).
Its historical candidate labels remain part of that frozen record. The maintainer
separately authorized this active-recording successor and ongoing GNC evaluation
in the PR 2 request. This successor uses the Phase 2 evaluator. The
workflow evaluates trusted base code. When audit recording is enabled, it records every completed advisory,
including block and needs-human, before reporting job success. A failed write
fails the job. A retry gets a new attempt ID.

## Storage and reviewer access

Use a dedicated versioned S3 bucket with Object Lock enabled and public access
blocked. Set default COMPLIANCE retention of at least 365 days. Keep the entire
receipt population online and searchable by ID throughout retention. The writer
sets 366 days at submission to allow for clock skew. Keep its clock synchronized.

Restrict the GitHub OIDC writer role to the trusted FarDb workflow and main
base using an organization-controlled subject template or equivalent broker.
Grant PutObject and PutObjectRetention on gnc/fardb/v1/* only. Enforce
conditional creation (s3:if-none-match), COMPLIANCE mode and minimum retention
in bucket policy for every writer. Deny deletion and delete markers on the
prefix. Keep bucket administration independent of evaluator and reviewer roles.
Set GitHub variables GNC_AUDIT_ROLE, GNC_AUDIT_REGION, GNC_AUDIT_BUCKET and
GNC_AUDIT_OWNER (12-digit AWS account ID).

Give the API a separate role with ListBucketVersions scoped to the prefix,
GetObjectVersion and GetObjectRetention. Configure its AWS region, bucket and
owner, and provision a dedicated high-entropy GNC_AUDIT_REVIEWER_TOKEN over TLS.
Rotate it when the reviewer engagement ends. This credential reads the FarDb
receipt population. Each page of GET /api/gnc/audit returns up to 100 IDs and
version references. Supply `next_after` as `after` and `next_after_version` as `after_version` on the next request. Fetch
GET /api/gnc/audit/{event_id}?version={version} using a returned version.
The receipt includes the triggering head and evaluator base, advisory outcome
and digest of the normalized artifact. Reviewers can recompute that digest
while the workflow artifact is available (30 days).

For an observation period, reconcile GitHub workflow run IDs and attempts to
receipt IDs. Record missing or cancelled jobs and failed writes as coverage
gaps. Before declaring hosted observation active, verify the reader can retrieve
a real receipt and that replacement, delete and shortened retention are denied
under the deployed policies. Local tests establish application behavior only.

For stale or incomplete evaluations, a needs-human receipt preserves the
triggering revision separately from the evaluated head and target (null when
unavailable). A pass or block requires exact agreement with the triggering
head and base. Provision the archive before enabling the workflow on main:
missing storage or credentials fail recording.

Set the repository variable `GNC_AUDIT_ENABLED` to `true` after provisioning
and validating the writer configuration. Until then, the advisory job runs
and publishes its advisory, and the recording job is skipped. Once enabled,
recording errors fail the recording job.

Rerun the whole workflow after a recording failure. Each recording job
downloads only the advisory artifact produced by its own workflow attempt.
