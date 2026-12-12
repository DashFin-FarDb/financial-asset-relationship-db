"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";

type Workspace = "client" | "maintainer";

type NavItem = {
  label: string;
  href: string;
  description: string;
};

const CLIENT_NAV: readonly NavItem[] = [
  {
    label: "Overview",
    href: "/workspace",
    description: "Information at a glance",
  },
  {
    label: "Asset Explorer",
    href: "/workspace#assets",
    description: "Discover instruments",
  },
  {
    label: "Relationship Explorer",
    href: "/workspace#relationships",
    description: "Investigate connections",
  },
  {
    label: "Evidence & Provenance",
    href: "/workspace#evidence",
    description: "Understand the basis",
  },
  {
    label: "Service Reporting",
    href: "/workspace#service",
    description: "Review your service",
  },
  {
    label: "Onboarding",
    href: "/workspace#onboarding",
    description: "Establish readiness",
  },
];

const MAINTAINER_NAV: readonly NavItem[] = [
  {
    label: "Operations Overview",
    href: "/maintainer",
    description: "Observable system state",
  },
  {
    label: "Graph Diagnostics",
    href: "/maintainer#diagnostics",
    description: "Inspect graph structure",
  },
  {
    label: "Governance",
    href: "/maintainer#governance",
    description: "Inspect assertions",
  },
  {
    label: "Service Reporting",
    href: "/maintainer#service",
    description: "Coverage and availability",
  },
  {
    label: "AGC Readiness",
    href: "/maintainer#agc",
    description: "Certification boundary",
  },
  {
    label: "Ingestion Readiness",
    href: "/maintainer#ingestion",
    description: "Airlock status",
  },
];

function WorkspaceMark() {
  return (
    <Link href="/" className="workspace-mark" aria-label="FarDb home">
      <span className="workspace-mark__glyph" aria-hidden="true">
        F
      </span>
      <span>
        <span className="workspace-mark__name">FarDb</span>
        <span className="workspace-mark__sub">GRAC / AGC</span>
      </span>
    </Link>
  );
}

function WorkspaceSwitch({ active }: Readonly<{ active: Workspace }>) {
  return (
    <nav className="workspace-switch" aria-label="Workspace selector">
      <Link
        className={active === "client" ? "workspace-switch__active" : ""}
        aria-current={active === "client" ? "page" : undefined}
        href="/workspace"
      >
        Intelligence
      </Link>
      <Link
        className={active === "maintainer" ? "workspace-switch__active" : ""}
        aria-current={active === "maintainer" ? "page" : undefined}
        href="/maintainer"
      >
        Operations
      </Link>
    </nav>
  );
}

export default function WorkspaceShell({
  active,
  eyebrow,
  title,
  summary,
  children,
}: Readonly<{
  active: Workspace;
  eyebrow: string;
  title: string;
  summary: string;
  children: ReactNode;
}>) {
  const pathname = usePathname();
  const [hash, setHash] = useState("");
  const navItems = active === "client" ? CLIENT_NAV : MAINTAINER_NAV;

  useEffect(() => {
    const syncHash = () => setHash(window.location.hash);
    syncHash();
    window.addEventListener("hashchange", syncHash);
    return () => window.removeEventListener("hashchange", syncHash);
  }, []);

  return (
    <main className="workspace-app">
      <header className="workspace-topbar">
        <WorkspaceMark />
        <WorkspaceSwitch active={active} />
        <div className="workspace-topbar__meta">
          <span className="status-dot status-dot--teal" aria-hidden="true" />
          <span>Read-only inspection surface</span>
        </div>
      </header>

      <div className="workspace-layout">
        <aside className="workspace-sidebar">
          <div className="workspace-sidebar__context">
            <span className="workspace-kicker">Current workspace</span>
            <strong>
              {active === "client" ? "FarDb Intelligence" : "FarDb Operations"}
            </strong>
            <span className="workspace-sidebar__note">
              {active === "client"
                ? "Analytical workspace"
                : "Inspection workspace"}
            </span>
          </div>
          <nav
            aria-label={`${active} workspace navigation`}
            className="workspace-nav"
          >
            {navItems.map((item) => {
              const [itemPath, itemHash] = item.href.split("#");
              const isCurrent =
                pathname === itemPath &&
                (itemHash ? hash === `#${itemHash}` : !hash);
              const currentType = itemHash ? "location" : "page";
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onNavigate={() => {
                    if (pathname === itemPath) {
                      setHash(itemHash ? `#${itemHash}` : "");
                    }
                  }}
                  className={
                    isCurrent
                      ? "workspace-nav__item workspace-nav__item--active"
                      : "workspace-nav__item"
                  }
                  aria-current={isCurrent ? currentType : undefined}
                >
                  <span>{item.label}</span>
                  <small>{item.description}</small>
                </Link>
              );
            })}
          </nav>
          <Link href="/" className="workspace-sidebar__back">
            ← Open demonstrator surface
          </Link>
        </aside>

        <section className="workspace-main">
          <div className="workspace-publication-ribbon">
            <span>Publication context</span>
            <strong>Current graph view</strong>
            <span>
              Revision and temporal context are shown with governed
              relationships when available.
            </span>
          </div>
          <header className="workspace-hero">
            <div>
              <span className="workspace-kicker">{eyebrow}</span>
              <h1>{title}</h1>
              <p>{summary}</p>
            </div>
            <div className="workspace-hero__stamp">
              <span
                className="status-dot status-dot--teal"
                aria-hidden="true"
              />
              <span>Public read model</span>
              <small>No privileged controls exposed</small>
            </div>
          </header>
          <p className="workspace-section">
            <Link href={`/regulatory-audit#${active}`}>
              Regulatory audit walkthrough
            </Link>
          </p>
          {children}
        </section>
      </div>

      <footer className="workspace-footer">
        <span>FarDb · Governed relationship infrastructure</span>
        <span>Evidence first. No composite trust score.</span>
      </footer>
    </main>
  );
}
