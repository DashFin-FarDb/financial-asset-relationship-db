# FarDb client and maintainer workspaces

## Scope

Implemented on branch `design/client-maintainer-workspaces` in the isolated worktree `C:\Users\Mo\far-db-ui-worktree`.

- Exact base ref: `origin/main`
- Base SHA: `6b6622af81d1bf349009c33ea585e7da9a9fcf56`
- Current HEAD SHA: `6b6622af81d1bf349009c33ea585e7da9a9fcf56`
- Commit status: changes are uncommitted; no commit, merge, pull request, or deployment was performed.
- Authorized scope: `frontend/**` only.
- Backend, schema, API contract, authentication, deployment, and privileged-control changes: none.

## Implemented experience

The existing demonstrator remains available at `/`. Its header now links to the two distinct product workspaces:

- `/workspace` — FarDb Intelligence, for client analysis and governed relationship investigation.
- `/maintainer` — FarDb Operations, for read-only system inspection and evidence-oriented diagnosis.

Both routes share a shell, workspace switcher, publication-context ribbon, responsive navigation, typography, color tokens, and resource-state language.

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
- `frontend/app/maintainer/page.tsx` — maintainer route with required Suspense boundary.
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

Requested responsive browser inspection could not be executed. Both `npm run dev` and `npm start` failed with workstation error `ENOSPC: no space left on device`, and the browser could not reach `http://localhost:3000`.

Therefore no screenshots are claimed and no visual acceptance result is asserted from code inspection alone. The implementation includes responsive rules for small mobile, tablet, laptop, and desktop widths, but those viewports still require executable inspection after disk space is restored.

## Known limitations and deferred work

- `/maintainer` is a presentation and navigation separation only; it is not an authorization boundary.
- Historical infrastructure monitoring, cross-tenant administration, global asset text search, full ingestion pipeline management, and system-wide maintainer permissions remain unsupported by the existing API contract and are not rendered as controls.
- Relationship selection remains driven by the existing visualization and `RelationshipExplanationPanel` behavior; the new shell makes the evidence model explicit but does not alter that component’s API.
- No deployment or pull request was performed.
