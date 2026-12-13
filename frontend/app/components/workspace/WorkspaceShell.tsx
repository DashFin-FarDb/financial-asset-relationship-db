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

function focusWorkspaceSection(hash: string) {
  const section = document.getElementById(hash.slice(1));
  if (!section) return false;
  section.tabIndex = -1;
  section.focus({ preventScroll: true });
  section.scrollIntoView();
  return true;
}

function useWorkspaceHash(active: Workspace) {
  const [hash, setHash] = useState("");

  useEffect(function subscribeToHashChange() {
    function syncHash() {
      setHash(window.location.hash);
    }

    syncHash();
    window.addEventListener("hashchange", syncHash);
    return function removeHashChangeListener() {
      window.removeEventListener("hashchange", syncHash);
    };
  }, []);

  useEffect(() => {
    const items = active === "client" ? CLIENT_NAV : MAINTAINER_NAV;
    if (!hash || !items.some((item) => item.href.endsWith(hash))) return;
    if (focusWorkspaceSection(hash)) return;

    // A direct link can arrive before Suspense renders the client sections.
    const observer = new MutationObserver(() => {
      if (focusWorkspaceSection(hash)) stopWatching();
    });
    observer.observe(document.body, { childList: true, subtree: true });
    // A failed boundary may never mount the target. Avoid stealing focus later.
    const timeout = window.setTimeout(stopWatching, 10_000);
    function stopWatching() {
      window.clearTimeout(timeout);
      observer.disconnect();
    }
    return stopWatching;
  }, [active, hash]);

  return [hash, setHash] as const;
}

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

function WorkspaceSwitch({
  active,
  resetHash,
}: Readonly<{ active: Workspace; resetHash: () => void }>) {
  return (
    <nav className="workspace-switch" aria-label="Workspace selector">
      <Link
        className={active === "client" ? "workspace-switch__active" : ""}
        aria-current={active === "client" ? "page" : undefined}
        href="/workspace"
        onNavigate={resetHash}
      >
        Intelligence
      </Link>
      <Link
        className={active === "maintainer" ? "workspace-switch__active" : ""}
        aria-current={active === "maintainer" ? "page" : undefined}
        href="/maintainer"
        onNavigate={resetHash}
      >
        Operations
      </Link>
    </nav>
  );
}

function WorkspaceTopbar({
  active,
  resetHash,
}: Readonly<{
  active: Workspace;
  resetHash: () => void;
}>) {
  return (
    <header className="workspace-topbar">
      <WorkspaceMark />
      <WorkspaceSwitch active={active} resetHash={resetHash} />
      <div className="workspace-topbar__meta">
        <span className="status-dot status-dot--teal" aria-hidden="true" />
        <span>Read-only inspection surface</span>
      </div>
    </header>
  );
}

function WorkspaceNavigation({
  active,
  pathname,
  hash,
  setHash,
}: Readonly<{
  active: Workspace;
  pathname: string;
  hash: string;
  setHash: (value: string) => void;
}>) {
  const navItems = active === "client" ? CLIENT_NAV : MAINTAINER_NAV;

  return (
    <nav
      aria-label={`${active} workspace navigation`}
      className="workspace-nav"
    >
      {navItems.map((item) => (
        <WorkspaceNavigationLink
          key={item.href}
          item={item}
          pathname={pathname}
          hash={hash}
          setHash={setHash}
        />
      ))}
    </nav>
  );
}

function WorkspaceNavigationLink({
  item,
  pathname,
  hash,
  setHash,
}: Readonly<{
  item: NavItem;
  pathname: string;
  hash: string;
  setHash: (value: string) => void;
}>) {
  const [itemPath, itemHash] = item.href.split("#");
  const nextHash = itemHash ? `#${itemHash}` : "";
  const isCurrent = pathname === itemPath && hash === nextHash;
  const currentType = itemHash ? "location" : "page";
  const ariaCurrent = isCurrent ? currentType : undefined;

  function handleNavigate() {
    if (pathname === itemPath) {
      if (isCurrent && hash) focusWorkspaceSection(hash);
      setHash(nextHash);
    }
  }

  return (
    <Link
      href={item.href}
      onNavigate={handleNavigate}
      className={
        isCurrent
          ? "workspace-nav__item workspace-nav__item--active"
          : "workspace-nav__item"
      }
      aria-current={ariaCurrent}
    >
      <span>{item.label}</span>
      <small>{item.description}</small>
    </Link>
  );
}

function WorkspaceSidebar({
  active,
  pathname,
  hash,
  setHash,
}: Readonly<{
  active: Workspace;
  pathname: string;
  hash: string;
  setHash: (value: string) => void;
}>) {
  const clientActive = active === "client";

  return (
    <aside className="workspace-sidebar">
      <div className="workspace-sidebar__context">
        <span className="workspace-kicker">Current workspace</span>
        <strong>
          {clientActive ? "FarDb Intelligence" : "FarDb Operations"}
        </strong>
        <span className="workspace-sidebar__note">
          {clientActive ? "Analytical workspace" : "Inspection workspace"}
        </span>
      </div>
      <WorkspaceNavigation
        active={active}
        pathname={pathname}
        hash={hash}
        setHash={setHash}
      />
      <Link href="/" className="workspace-sidebar__back">
        ← Open demonstrator surface
      </Link>
    </aside>
  );
}

function WorkspaceHero({
  eyebrow,
  title,
  summary,
}: Readonly<{
  eyebrow: string;
  title: string;
  summary: string;
}>) {
  return (
    <header className="workspace-hero">
      <div>
        <span className="workspace-kicker">{eyebrow}</span>
        <h1>{title}</h1>
        <p>{summary}</p>
      </div>
      <div className="workspace-hero__stamp">
        <span className="status-dot status-dot--teal" aria-hidden="true" />
        <span>Public read model</span>
        <small>No privileged controls exposed</small>
      </div>
    </header>
  );
}

function WorkspaceMain({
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
  return (
    <section className="workspace-main">
      <div className="workspace-publication-ribbon">
        <span>Publication context</span>
        <strong>Current graph view</strong>
        <span>
          Revision and temporal context are shown with governed relationships
          when available.
        </span>
      </div>
      <WorkspaceHero eyebrow={eyebrow} title={title} summary={summary} />
      <p className="workspace-section">
        <Link href={`/regulatory-audit#${active}`}>
          Regulatory audit walkthrough
        </Link>
      </p>
      {children}
    </section>
  );
}

function WorkspaceFooter() {
  return (
    <footer className="workspace-footer">
      <span>FarDb · Governed relationship infrastructure</span>
      <span>Evidence first. No composite trust score.</span>
    </footer>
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
  const [hash, setHash] = useWorkspaceHash(active);

  function resetHash() {
    setHash("");
  }

  return (
    <main className="workspace-app">
      <WorkspaceTopbar active={active} resetHash={resetHash} />
      <div className="workspace-layout">
        <WorkspaceSidebar
          active={active}
          pathname={pathname}
          hash={hash}
          setHash={setHash}
        />
        <WorkspaceMain
          active={active}
          eyebrow={eyebrow}
          title={title}
          summary={summary}
        >
          {children}
        </WorkspaceMain>
      </div>
      <WorkspaceFooter />
    </main>
  );
}
