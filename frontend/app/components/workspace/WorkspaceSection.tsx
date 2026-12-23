"use client";

import type { ReactNode } from "react";
import ResourceStatus from "./ResourceStatus";

type ResourceFeedback = Readonly<{
  label: string;
  loading: boolean;
  error: string | null;
  hasData: boolean;
  onRetry: () => void;
}>;

type WorkspaceSectionProps = Readonly<{
  id?: string;
  className?: string;
  headingId: string;
  eyebrow: string;
  title: string;
  aside?: ReactNode;
  resource?: ResourceFeedback;
  children: ReactNode;
}>;

export default function WorkspaceSection({
  id,
  className = "workspace-section",
  headingId,
  eyebrow,
  title,
  aside,
  resource,
  children,
}: WorkspaceSectionProps) {
  return (
    <section id={id} className={className} aria-labelledby={headingId}>
      <div className="workspace-section__heading">
        <div>
          <span className="workspace-kicker">{eyebrow}</span>
          <h2 id={headingId}>{title}</h2>
        </div>
        {aside}
      </div>
      {resource && <ResourceStatus {...resource} />}
      {children}
    </section>
  );
}
