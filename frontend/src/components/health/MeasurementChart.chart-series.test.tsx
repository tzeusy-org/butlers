/**
 * MeasurementChart chart-series contract
 *
 * Recharts receives the theme's chart CSS variables directly as SVG stroke
 * values. Chromium resolves those presentation attributes at paint time, so a
 * computed-style-to-literal bridge would be a different contract.
 */

// @vitest-environment jsdom

import { createElement, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";

vi.mock("recharts", () => {
  const LineChart = ({ children }: { children?: ReactNode }) =>
    createElement("div", null, children);
  const Line = ({ dataKey, stroke }: { dataKey: string; stroke?: string }) =>
    createElement("output", {
      "data-stroke": stroke,
      "data-testid": `measurement-chart-line-${dataKey}`,
    });
  const ResponsiveContainer = ({ children }: { children?: ReactNode }) =>
    createElement("div", null, children);

  return {
    CartesianGrid: () => null,
    Line,
    LineChart,
    ReferenceArea: () => null,
    ResponsiveContainer,
    Tooltip: () => null,
    XAxis: () => null,
    YAxis: () => null,
  };
});

vi.mock("@/hooks/use-health", () => ({
  useMeasurementTypes: () => ({
    data: {
      types: [
        {
          type: "blood_pressure",
          label: "Blood pressure",
          sample_count: 1,
          latest_at: "2026-08-14T00:00:00Z",
          unit: "mmHg",
          value_shape: "compound" as const,
          chart_eligible: true,
          kpi_eligible: true,
        },
      ],
    },
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
  useMeasurements: () => ({
    data: {
      data: [
        {
          id: "bp-1",
          type: "blood_pressure",
          value: { systolic: 120, diastolic: 80 },
          measured_at: "2026-08-14T00:00:00Z",
          notes: null,
          created_at: "2026-08-14T00:00:00Z",
        },
      ],
    },
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
  useMeasurementTrend: () => ({
    data: { buckets: [] },
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
}));

import MeasurementChart from "./MeasurementChart";

afterEach(cleanup);

describe("MeasurementChart chart-series contract", () => {
  it("passes direct theme variables to Recharts SVG strokes", () => {
    render(
      <MemoryRouter initialEntries={["/health/measurements?type=blood_pressure"]}>
        <MeasurementChart />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("measurement-chart-line-systolic").getAttribute("data-stroke")).toBe(
      "var(--chart-1)",
    );
    expect(screen.getByTestId("measurement-chart-line-diastolic").getAttribute("data-stroke")).toBe(
      "var(--chart-2)",
    );
  });
});
