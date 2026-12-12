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
      <Suspense
        fallback={
          <output className="workspace-section block">
            Loading intelligence workspace…
          </output>
        }
      >
        <ClientOverview />
      </Suspense>
    </WorkspaceShell>
  );
}
