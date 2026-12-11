import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import MaintainerWorkspacePage from "../../../app/maintainer/page";

let mockPathname = "/maintainer";

jest.mock("next/navigation", () => ({
  usePathname: () => mockPathname,
}));

jest.mock("../../../app/components/maintainer/MaintainerOverview", () => ({
  __esModule: true,
  default: function MockMaintainerOverview() {
    return <div data-testid="maintainer-overview">Maintainer overview</div>;
  },
}));

describe("/maintainer route", () => {
  beforeEach(() => {
    mockPathname = "/maintainer";
    window.history.replaceState({}, "", "/maintainer");
  });

  it("renders the maintainer workspace entry point and its overview", () => {
    render(<MaintainerWorkspacePage />);

    expect(
      screen.getByRole("heading", { name: "System operations workspace" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("maintainer-overview")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /^Operations Overview/ }),
    ).toHaveAttribute("aria-current", "page");
  });

  it("preserves maintainer section links at the route boundary", () => {
    render(<MaintainerWorkspacePage />);

    expect(screen.getByRole("link", { name: /Graph Diagnostics/ })).toHaveAttribute(
      "href",
      "/maintainer#diagnostics",
    );
    expect(screen.getByRole("link", { name: /Governance/ })).toHaveAttribute(
      "href",
      "/maintainer#governance",
    );
    expect(
      screen.getByRole("link", { name: /Ingestion Readiness/ }),
    ).toHaveAttribute("href", "/maintainer#ingestion");
  });

  it("activates a maintainer section on initial deep-link load", async () => {
    window.history.replaceState({}, "", "/maintainer#governance");
    render(<MaintainerWorkspacePage />);

    await waitFor(() => {
      expect(screen.getByRole("link", { name: /Governance/ })).toHaveAttribute(
        "aria-current",
        "location",
      );
    });
    expect(
      screen.getByRole("link", { name: /^Operations Overview/ }),
    ).not.toHaveAttribute("aria-current");

    window.history.replaceState({}, "", "/maintainer");
    fireEvent(window, new HashChangeEvent("hashchange"));

    await waitFor(() => {
      expect(
        screen.getByRole("link", { name: /^Operations Overview/ }),
      ).toHaveAttribute("aria-current", "page");
    });
  });
});
