import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import ClientWorkspacePage from "../../../app/workspace/page";

let mockPathname = "/workspace";

jest.mock("next/navigation", () => ({
  usePathname: () => mockPathname,
}));

jest.mock("../../../app/components/client/ClientOverview", () => ({
  __esModule: true,
  default: function MockClientOverview() {
    return <div data-testid="client-overview">Client overview</div>;
  },
}));

describe("/workspace route", () => {
  beforeEach(() => {
    mockPathname = "/workspace";
    window.history.replaceState({}, "", "/workspace");
  });

  it("renders the client workspace entry point and its overview", () => {
    render(<ClientWorkspacePage />);

    expect(
      screen.getByRole("heading", { name: "Financial intelligence workspace" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("client-overview")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /^Overview/ })).toHaveAttribute(
      "aria-current",
      "page",
    );
  });

  it("preserves client section links at the route boundary", () => {
    render(<ClientWorkspacePage />);

    expect(
      screen.getByRole("link", { name: /Asset Explorer/ }),
    ).toHaveAttribute("href", "/workspace#assets");
    expect(
      screen.getByRole("link", { name: /Relationship Explorer/ }),
    ).toHaveAttribute("href", "/workspace#relationships");
    expect(screen.getByRole("link", { name: /Onboarding/ })).toHaveAttribute(
      "href",
      "/workspace#onboarding",
    );
  });

  it("leaves focus alone when a missing section appears after the hydration window", async () => {
    jest.useFakeTimers();
    try {
      window.history.replaceState({}, "", "/workspace#assets");
      const { container } = render(<ClientWorkspacePage />);
      const link = screen.getByRole("link", { name: /Asset Explorer/ });
      link.focus();
      jest.advanceTimersByTime(10_000);
      const section = document.createElement("section");
      section.id = "assets";
      section.scrollIntoView = jest.fn();
      container.append(section);
      await Promise.resolve();
      expect(link).toHaveFocus();
      expect(section.scrollIntoView).not.toHaveBeenCalled();
    } finally {
      jest.useRealTimers();
    }
  });

  it("activates a client section link when its hash is selected", async () => {
    render(<ClientWorkspacePage />);

    window.history.pushState({}, "", "/workspace#assets");
    fireEvent(window, new HashChangeEvent("hashchange"));

    await waitFor(() => {
      expect(
        screen.getByRole("link", { name: /Asset Explorer/ }),
      ).toHaveAttribute("aria-current", "location");
    });
    expect(screen.getByRole("link", { name: /^Overview/ })).not.toHaveAttribute(
      "aria-current",
    );
  });

  it("activates a client section on initial deep-link load and returns to overview when cleared", async () => {
    window.history.replaceState({}, "", "/workspace#evidence");
    render(<ClientWorkspacePage />);

    await waitFor(() => {
      expect(
        screen.getByRole("link", { name: /Evidence & Provenance/ }),
      ).toHaveAttribute("aria-current", "location");
    });

    window.history.replaceState({}, "", "/workspace");
    fireEvent(window, new HashChangeEvent("hashchange"));

    await waitFor(() => {
      expect(screen.getByRole("link", { name: /^Overview/ })).toHaveAttribute(
        "aria-current",
        "page",
      );
    });
  });
});
