import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { focusManager, useQueryClient } from "@tanstack/react-query";
import { useContext } from "react";
import { createPortal } from "react-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "../../App";
import { RefreshRoleContext } from "@/context/refreshRole";
import { getActiveSourceLabels, setActiveSourceLabels } from "@/hooks/useBillingData";

// Probe the boundary before any dashboard hooks run.
vi.mock("@/context/PricingContext", () => ({
  PricingProvider: function ReportProbe() {
    const client = useQueryClient();
    const refresh = useContext(RefreshRoleContext);
    return (
      <>
        {createPortal(<input aria-label="Draft" />, document.body)}
        <button onClick={() => {
          client.setQueryData(["report"], "private");
          refresh();
        }}>
          {client.getQueryData<string>(["report"]) ?? "Fresh report"}
        </button>
      </>
    );
  },
}));

afterEach(() => {
  cleanup();
  focusManager.setFocused(undefined);
  vi.unstubAllGlobals();
  localStorage.clear();
  sessionStorage.clear();
});

function mockAccess(role: string, allowed: boolean, status = "ready", claimStatus = 200) {
  const user = { email: "reader@example.com", role, capabilities: { can_view_dashboards: allowed } };
  const fetchMock = vi.fn(async (url: string) => {
    if (url === "/api/user/me") return Response.json(user);
    if (url === "/api/setup/status") return Response.json({ status });
    if (url === "/api/setup/bootstrap-admin") return Response.json({}, { status: claimStatus });
    if (url === "/api/settings/config") return Response.json({
      storage_location: { catalog: "demo", schema: "billing", catalog_source: "env_var" },
    });
    if (url === "/api/settings/cloud-provider") return Response.json({ provider: "aws" });
    if (url === "/api/setup/ensure-catalog") return Response.json({
      ok: false, status: "manual_required", message: "Permission needed.\nGRANT USE CATALOG ON CATALOG `demo` TO `app`;",
    });
    throw new Error(`Unexpected ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return { user, fetchMock };
}

describe("report access", () => {
  it.each([
    ["restricted", false], ["restricted", true], ["unknown", true], ["consumer", false], ["admin", false],
  ] as const)("blocks %s with permission %s before pricing or dashboard requests", async (role, allowed) => {
    const { fetchMock } = mockAccess(role, allowed);
    render(<App />);
    await screen.findByText(/don’t have report access/i);
    expect(screen.queryByText("Fresh report")).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith("/api/user/me", { cache: "no-store" });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/api/user/me", "/api/setup/status"]);
  });

  it("discards reports when the role or caller changes and on failed verification", async () => {
    const { user, fetchMock } = mockAccess("admin", true);
    render(<App />);
    const first = await screen.findByText("Fresh report");
    setActiveSourceLabels(["Admin source"]);
    user.role = "consumer";
    fireEvent.click(first);
    await waitFor(() => expect(first).not.toBeInTheDocument());
    expect(getActiveSourceLabels()).toEqual([]);
    const second = screen.getByText("Fresh report");
    user.email = "different@example.com";
    fireEvent.click(second);
    await waitFor(() => expect(second).not.toBeInTheDocument());
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 403 }));
    fireEvent.click(await screen.findByText("Fresh report"));
    await screen.findByText(/couldn’t verify your access/i);
    expect(screen.queryByText("private")).not.toBeInTheDocument();
    user.role = "restricted";
    fireEvent.click(screen.getByText("Check again"));
    await screen.findByText(/don’t have report access/i);
  });

  it.each(["network", "503"])("hides reports and preserves drafts through a %s retry", async (failure) => {
    const { fetchMock } = mockAccess("admin", true);
    render(<App />);
    const report = await screen.findByText("Fresh report");
    const draft = screen.getByLabelText("Draft");
    fireEvent.change(draft, { target: { value: "unsaved" } });
    if (failure === "network") fetchMock.mockRejectedValueOnce(new TypeError("offline"));
    else fetchMock.mockResolvedValueOnce(new Response(null, { status: 503 }));
    focusManager.setFocused(false);
    focusManager.setFocused(true);
    expect(await screen.findByText(/Rechecking report access/)).toBeVisible();
    expect(report).not.toBeVisible();
    expect(draft).not.toBeVisible();
    await waitFor(() => expect(report).toBeVisible(), { timeout: 2500 });
    expect(screen.getByLabelText("Draft")).toHaveValue("unsaved");
  });

  it("removes a revoked report on focus and allows a later recheck", async () => {
    const { user } = mockAccess("consumer", true);
    render(<App />);
    await screen.findByText("Fresh report");
    user.role = "restricted";
    focusManager.setFocused(false);
    focusManager.setFocused(true);
    await screen.findByText(/don’t have report access/i);
    expect(screen.queryByText("Fresh report")).not.toBeInTheDocument();
    user.role = "admin";
    fireEvent.click(screen.getByText("Check again"));
    await screen.findByText("Fresh report");
  });

  it("keeps the wizard and reports closed when a different installer already claimed setup", async () => {
    const { fetchMock } = mockAccess("restricted", false, "setup_required", 409);
    render(<App />);
    await screen.findByText(/don’t have report access/i);
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/user/me", "/api/setup/status", "/api/setup/bootstrap-admin",
    ]);
    expect(screen.queryByText("Fresh report")).not.toBeInTheDocument();
  });

  it("lets a verified first installer use manual SQL without mounting reports", async () => {
    localStorage.setItem("coc-setup-complete", "true");
    const { fetchMock } = mockAccess("restricted", false, "setup_required");
    render(<App />);
    await screen.findByText("Amazon Web Services");
    expect(localStorage.getItem("coc-setup-complete")).toBeNull();
    expect(fetchMock).toHaveBeenCalledWith("/api/setup/bootstrap-admin", expect.objectContaining({ method: "POST" }));
    fireEvent.click(screen.getByText("Next"));
    fireEvent.click(await screen.findByText("Save & Continue"));
    await screen.findByText(/GRANT USE CATALOG ON CATALOG/);
    expect(screen.getByText("Copy")).toBeVisible();
    expect(screen.getByText("Retry")).toBeEnabled();
    expect(screen.queryByText(/try to grant access/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Close setup" }));
    await screen.findByText(/don’t have report access/i);
    expect(screen.queryByText("Fresh report")).not.toBeInTheDocument();
  });
});
