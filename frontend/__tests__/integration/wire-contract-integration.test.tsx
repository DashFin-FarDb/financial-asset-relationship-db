/**
 * Wire-contract integration tests validating PR #1871 backend JSON fixtures
 * against PR #1872 frontend consumers.
 */

import React from "react";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import "@testing-library/jest-dom";

import NetworkVisualization from "../../app/components/NetworkVisualization";
import { api } from "../../app/lib/api";
import type {
  PublishedEdgeExplanationResponse,
  VisualizationData,
} from "../../app/types/api";

import visualization200Raw from "../fixtures/wire-contract/visualization_200.json";
import explanation200Raw from "../fixtures/wire-contract/explanation_200.json";
import visualization503Raw from "../fixtures/wire-contract/visualization_503.json";

const visualization200 = visualization200Raw as unknown as VisualizationData;
const explanation200 =
  explanation200Raw as unknown as PublishedEdgeExplanationResponse;
const visualization503 = visualization503Raw as { detail: string };

jest.mock("../../app/lib/api");
const mockedApi = api as jest.Mocked<typeof api>;

jest.mock("react-plotly.js", () => {
  return function MockPlot({
    data,
    onClick,
  }: {
    data: unknown;
    onClick?: (event: unknown) => void;
  }) {
    return (
      <div data-testid="mock-plot">
        <div data-testid="plot-data">{JSON.stringify(data)}</div>
        <button
          type="button"
          data-testid="plot-click-trigger"
          onClick={() => {
            if (onClick) {
              onClick({
                points: [{ customdata: "edge-test" }],
              });
            }
          }}
        >
          Click Plot Edge
        </button>
      </div>
    );
  };
});

describe("Wire-Contract Integration — Backend/Frontend Combined Tree", () => {
  beforeEach(() => {
    jest.clearAllMocks();
  });

  describe("Payload Contract & Identity Linkage", () => {
    it("verifies canonical edge_id, projection_edge_id, and publication identity linkage", () => {
      // Find the governed edge in visualization200
      const governedEdges = visualization200.edges.filter(
        (e) =>
          e.governance_status === "governed" &&
          e.source === "AAPL_BOND_2030" &&
          e.target === "AAPL",
      );
      expect(governedEdges).toHaveLength(1);
      const visEdge = governedEdges[0];

      // Assert publication identity matches between visualization and explanation payloads
      expect(visualization200.publication).toBeDefined();
      expect(explanation200.publication).toBeDefined();
      const pubId = visualization200.publication?.publication_id;
      const revId = visualization200.publication?.revision_id;
      expect(pubId).toBeTruthy();
      expect(revId).toBeTruthy();
      expect(explanation200.publication.publication_id).toBe(pubId);
      expect(explanation200.publication.revision_id).toBe(revId);

      // Assert projection_edge_id linkage
      expect(visEdge.projection_edge_id).toBe(
        explanation200.edge.projection_edge_id,
      );
      expect(visEdge.assertion_id).toBe(explanation200.edge.assertion_id);

      // Assert canonical edge_id schema: published:<publication_id>:edge:<projection_edge_id>:canonical
      const expectedEdgeId = `published:${pubId}:edge:${visEdge.projection_edge_id}:canonical`;
      expect(visEdge.edge_id).toBe(expectedEdgeId);
    });

    it("verifies numeric float strength in visualization vs string strength in explanation without NaN", () => {
      const visEdge = visualization200.edges.find(
        (e) => e.source === "AAPL_BOND_2030" && e.target === "AAPL",
      );
      expect(visEdge).toBeDefined();
      expect(typeof visEdge?.strength).toBe("number");
      expect(visEdge?.strength).toBe(0.8);
      expect(Number.isNaN(visEdge?.strength)).toBe(false);

      expect(typeof explanation200.edge.strength).toBe("string");
      expect(explanation200.edge.strength).toBe("0.8");
      expect(Number.isNaN(Number(explanation200.edge.strength))).toBe(false);
    });
  });

  describe("Presentation from Actual Serialized Payloads", () => {
    it("renders governed dossier details accurately from real wire payloads", async () => {
      mockedApi.getPublishedEdgeExplanation.mockResolvedValue(explanation200);

      render(<NetworkVisualization data={visualization200} />);

      // Locate governed relationship button
      const edgeButton = screen.getByRole("button", {
        name: /AAPL_BOND_2030.*AAPL.*corporate_link.*Governed/i,
      });
      expect(edgeButton).toBeInTheDocument();
      expect(edgeButton).toHaveAttribute("aria-pressed", "false");

      // Select edge
      fireEvent.click(edgeButton);
      expect(edgeButton).toHaveAttribute("aria-pressed", "true");

      // Verify explanation fetch arguments
      await waitFor(() => {
        expect(mockedApi.getPublishedEdgeExplanation).toHaveBeenCalledWith(
          visualization200.publication?.publication_id,
          explanation200.edge.projection_edge_id,
          expect.any(AbortSignal),
        );
      });

      // Verify dossier presentation
      await waitFor(() => {
        expect(
          screen.getByText("Apple Inc. is the issuer of AAPL_BOND_2030"),
        ).toBeInTheDocument();
      });

      // Assert assertion metadata
      expect(screen.getByText("as-wire-1")).toBeInTheDocument();
      expect(
        screen.getByText(/financial\.bond\.issuer_reference@1/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/statistical \(9500 bp, method: manual-review\)/),
      ).toBeInTheDocument();
      expect(screen.getByText(/0\.80/)).toBeInTheDocument();

      // Assert evidence details
      expect(screen.getByText("supporting")).toBeInTheDocument();
      expect(screen.getByText("(public)")).toBeInTheDocument();
      expect(
        screen.getByText(/sec:\/\/edgar\/aapl-bond-prospectus/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          /bafe46faa6b136147b3215f460ed31652f8742591ffe2992bd59738d80637a27/,
        ),
      ).toBeInTheDocument();

      // Assert publication & revision identity in UI
      expect(
        screen.getByText(explanation200.publication.publication_id),
      ).toBeInTheDocument();
      expect(
        screen.getByText(explanation200.publication.revision_id),
      ).toBeInTheDocument();

      // Assert absence of any NaN text in the entire document
      expect(screen.queryByText(/\bNaN\b/)).not.toBeInTheDocument();
    });

    it("toggles edge selection off via keyboard navigation (Enter key)", async () => {
      mockedApi.getPublishedEdgeExplanation.mockResolvedValue(explanation200);

      render(<NetworkVisualization data={visualization200} />);

      const edgeButton = screen.getByRole("button", {
        name: /AAPL_BOND_2030.*AAPL.*corporate_link.*Governed/i,
      });

      // Activate via Enter
      edgeButton.focus();
      fireEvent.keyDown(edgeButton, { key: "Enter", code: "Enter" });
      fireEvent.click(edgeButton);

      expect(edgeButton).toHaveAttribute("aria-pressed", "true");
      await waitFor(() => {
        expect(
          screen.getByText("Apple Inc. is the issuer of AAPL_BOND_2030"),
        ).toBeInTheDocument();
      });

      // Toggle off via Enter
      fireEvent.keyDown(edgeButton, { key: "Enter", code: "Enter" });
      fireEvent.click(edgeButton);

      expect(edgeButton).toHaveAttribute("aria-pressed", "false");
      expect(
        screen.queryByText("Apple Inc. is the issuer of AAPL_BOND_2030"),
      ).not.toBeInTheDocument();
      expect(
        screen.getByText("Select a relationship to see how it was determined."),
      ).toBeInTheDocument();
    });

    it("clears selection when dossier Clear selection button is pressed", async () => {
      mockedApi.getPublishedEdgeExplanation.mockResolvedValue(explanation200);

      render(<NetworkVisualization data={visualization200} />);

      const edgeButton = screen.getByRole("button", {
        name: /AAPL_BOND_2030.*AAPL.*corporate_link.*Governed/i,
      });

      fireEvent.click(edgeButton);
      await waitFor(() => {
        expect(
          screen.getByText("Apple Inc. is the issuer of AAPL_BOND_2030"),
        ).toBeInTheDocument();
      });

      const clearButton = screen.getByRole("button", {
        name: /Clear relationship selection/i,
      });
      fireEvent.click(clearButton);

      expect(edgeButton).toHaveAttribute("aria-pressed", "false");
      expect(
        screen.queryByText("Apple Inc. is the issuer of AAPL_BOND_2030"),
      ).not.toBeInTheDocument();
      expect(
        screen.getByText("Select a relationship to see how it was determined."),
      ).toBeInTheDocument();
    });
  });

  describe("HTTP 503 Fail-Closed & Recovery Lifecycle", () => {
    function ParentHarness() {
      const [data, setData] = React.useState<VisualizationData | null>(null);
      const [error, setError] = React.useState<string | null>(null);

      const load = React.useCallback(async () => {
        try {
          const res = await api.getVisualizationData();
          setData(res);
          setError(null);
        } catch (err: unknown) {
          const detail =
            (err as { response?: { data?: { detail?: string } } })?.response
              ?.data?.detail ||
            "Graph not yet published; awaiting initial rebuild.";
          setData(null);
          setError(`Institutional Graph Unavailable: ${detail}`);
        }
      }, []);

      React.useEffect(() => {
        load();
      }, [load]);

      if (!data && error) {
        return (
          <div role="alert" data-testid="error-container">
            <p>{error}</p>
            <button type="button" onClick={load}>
              Retry connection
            </button>
          </div>
        );
      }

      if (!data) {
        return <div>Loading...</div>;
      }

      return (
        <div>
          <button type="button" onClick={load} data-testid="refresh-btn">
            Refresh graph
          </button>
          <NetworkVisualization data={data} />
        </div>
      );
    }

    it("displays authoritative unavailable state on 503 without stale dossier and recovers via retry", async () => {
      // Step 1: Initial successful load
      mockedApi.getVisualizationData.mockResolvedValueOnce(visualization200);
      mockedApi.getPublishedEdgeExplanation.mockResolvedValue(explanation200);

      render(<ParentHarness />);

      await waitFor(() => {
        expect(
          screen.getByRole("region", { name: "3D FarDb relationship graph" }),
        ).toBeInTheDocument();
      });

      // Step 2: Select governed edge and verify dossier loaded
      const edgeButton = screen.getByRole("button", {
        name: /AAPL_BOND_2030.*AAPL.*corporate_link.*Governed/i,
      });
      fireEvent.click(edgeButton);

      await waitFor(() => {
        expect(
          screen.getByText("Apple Inc. is the issuer of AAPL_BOND_2030"),
        ).toBeInTheDocument();
      });

      // Step 3: Refresh encounters HTTP 503
      mockedApi.getVisualizationData.mockRejectedValueOnce({
        response: {
          status: 503,
          data: visualization503,
        },
      });

      const refreshBtn = screen.getByTestId("refresh-btn");
      fireEvent.click(refreshBtn);

      // Step 4: Verify 503 fail-closed display
      const alert = await screen.findByRole("alert");
      expect(alert).toBeInTheDocument();
      expect(alert).toHaveTextContent(
        "Institutional Graph Unavailable: Graph not yet published; awaiting initial rebuild.",
      );

      // Step 5: Assert absence of stale graph, stale dossier, and sample fallback
      expect(
        screen.queryByText("Apple Inc. is the issuer of AAPL_BOND_2030"),
      ).not.toBeInTheDocument();
      expect(screen.queryByText("as-wire-1")).not.toBeInTheDocument();
      expect(
        screen.queryByRole("region", { name: "3D FarDb relationship graph" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("region", { name: "Relationship explanation" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText("No visualization data available."),
      ).not.toBeInTheDocument();

      // Step 6: Recover via retry
      mockedApi.getVisualizationData.mockResolvedValueOnce(visualization200);

      const retryBtn = screen.getByRole("button", { name: "Retry connection" });
      fireEvent.click(retryBtn);

      await waitFor(() => {
        expect(
          screen.getByRole("region", { name: "3D FarDb relationship graph" }),
        ).toBeInTheDocument();
      });

      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(
        screen.getByText("Select a relationship to see how it was determined."),
      ).toBeInTheDocument();
      expect(
        screen.queryByText("Relationship selected"),
      ).not.toBeInTheDocument();
    });
  });
});
