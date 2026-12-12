import { Suspense } from "react";
import WorkspaceShell from "../components/workspace/WorkspaceShell";
import ClientOverview from "../components/client/ClientOverview";

export default function ClientWorkspacePage() {
  return (
    <WorkspaceShell
      active="client"
      eyebrow="FarDb / GRAC"
      title="Financial intelligence workspace"
      summary="Explore relationships. Inspect evidence. Understand provenance."
    >
      <p className="workspace-section">
        <a href="/regulatory-audit#client">Regulatory audit walkthrough</a>
      </p>
      <Suspense
        fallback={
          <div className="workspace-section" role="status">
            Loading intelligence workspace…
          </div>
        }
      >
        <ClientOverview />
      </Suspense>
    </WorkspaceShell>
  );
}
