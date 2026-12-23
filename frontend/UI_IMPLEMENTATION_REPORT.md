# FarDb client and maintainer workspaces

## Scope

The workspace surfaces and R1 walkthrough are tracked in draft PR #2099 against `main`.

- Authorized scope: `frontend/**` only.
- Backend, schema, API contract, authentication, deployment, and privileged-control changes: none.

## Implemented experience

The existing demonstrator remains available at `/`. Its header now links to the two distinct product workspaces:

- `/workspace` — FarDb Intelligence, for client analysis and governed relationship investigation.
- `/maintainer` — FarDb Operations, for read-only system inspection and evidence-oriented diagnosis.

The `/regulatory-audit` walkthrough shows assertion outcomes in Client, evidence references and coverage gaps in Maintainer, and Gate 1 verification status in the AGC certificate view.

Both workspace routes share a shell, workspace switcher, publication-context ribbon, responsive navigation, typography, color tokens, and resource-state language.

The client workspace composes existing production components for metrics, graph visualization, assets, institutional service reporting, and onboarding. The maintainer workspace composes the same supported read models while making unsupported infrastructure telemetry and administrative controls explicit instead of fabricating them.

Relationship concepts remain separate: relationship strength, assertion confidence, governance status, lifecycle state, publication context, effective time, knowledge time, AGC verification mode, and service coverage are not collapsed into a composite trust or readiness score.

## Changed files

- `frontend/app/globals.css` — institutional navy/slate token system, responsive workspace layout, status states, and reduced-motion rules.
- `frontend/app/page.tsx` — entry links to the new workspaces; existing tab behavior and independent resource handling preserved.
- `frontend/app/components/workspace/WorkspaceShell.tsx` — shared shell, navigation, workspace switcher, publication ribbon, and boundary language.
- `frontend/app/components/workspace/ResourceStatus.tsx` — loading, stale, error, and retry presentation.
- `frontend/app/components/client/ClientOverview.tsx` — client intelligence workspace composition.
- `frontend/app/components/maintainer/MaintainerOverview.tsx` — maintainer operations workspace composition.
- `frontend/app/hooks/useWorkspaceData.ts` — shared independent metrics/visualization loader with retry and retained-data behavior.
- `frontend/app/workspace/page.tsx` — client route with required Suspense boundary for the existing asset query consumer.
- `frontend/app/maintainer/page.tsx` — maintainer route.
- `frontend/app/regulatory-audit/page.tsx` — R1 walkthrough.
- `frontend/e2e/r1-ui-walkthrough.spec.ts` — desktop and mobile browser checks.
- `frontend/UI_IMPLEMENTATION_REPORT.md` — this report.

## Validation

Passed:

- `npm run lint`
- `npm run type-check`
- `npm test -- --runInBand` — 20 suites, 600 tests passed.
- `npm run build` — Next.js production build passed; `/`, `/maintainer`, and `/workspace` prerendered successfully.
- `git diff --check` — no whitespace errors.
- Final scope inspection — only `frontend/**` changed.

## Browser acceptance

The R1 walkthrough passed in local Chromium at 1440 × 900 and 390 × 844 against the production static export. It saves screenshots in the Playwright test output directory.

## Known limitations and deferred work

- `/maintainer` is a presentation and navigation separation only; it is not an authorization boundary.
- Historical infrastructure monitoring, cross-tenant administration, global asset text search, full ingestion pipeline management, and system-wide maintainer permissions remain unsupported by the existing API contract and are not rendered as controls.
- Relationship selection remains driven by the existing visualization and `RelationshipExplanationPanel` behavior; the new shell makes the evidence model explicit but does not alter that component’s API.
