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
      <MaintainerOverview />
    </WorkspaceShell>
  );
}
