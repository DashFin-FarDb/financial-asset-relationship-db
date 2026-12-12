import { Suspense } from "react";
import WorkspaceShell from "../components/workspace/WorkspaceShell";
import MaintainerOverview from "../components/maintainer/MaintainerOverview";

export default function MaintainerWorkspacePage() {
  return (
    <WorkspaceShell
      active="maintainer"
      eyebrow="FarDb / Operations"
      title="System operations workspace"
      summary="Inspect graph health, governance coverage, and readiness boundaries."
    >
      <p className="workspace-section">
        <a href="/regulatory-audit#maintainer">Regulatory audit walkthrough</a>
      </p>
      <Suspense
        fallback={
          <div className="workspace-section" role="status">
            Loading operations workspace…
          </div>
        }
      >
        <MaintainerOverview />
      </Suspense>
    </WorkspaceShell>
  );
}
