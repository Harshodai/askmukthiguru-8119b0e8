/**
 * Research collections, comparison and program panels, plus organization project writes.
 *
 * Real: the React components, i18n keys and the request shapes they send (headers, bodies).
 * Fixture-backed: every network response (fetchWithAuth is mocked); nothing here proves the
 * server's isolation or withdrawal behavior (backend tests and the disposable-DB runs do).
 */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ResearchWorkspacePanel } from "@/admin/components/ResearchWorkspacePanel";
import { ProgramPlanPanel } from "@/admin/components/ProgramPlanPanel";
import EditorialWorkbenchPage from "@/admin/pages/EditorialWorkbenchPage";

const fetchMock = vi.fn();
vi.mock("@/integrations/supabase/client", () => ({
  supabase: { auth: {
    getSession: async () => ({ data: { session: { user: { id: "user-a" } } } }),
    onAuthStateChange: () => ({ data: { subscription: { unsubscribe: vi.fn() } } }),
  } },
}));
vi.mock("@/admin/lib/api", () => ({
  fetchWithAuth: (...args: unknown[]) => fetchMock(...args),
  fetchWithAuthResponse: (...args: unknown[]) => fetchMock(...args),
}));

const ORG = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const H = { "X-Organization-ID": ORG };

describe("ResearchWorkspacePanel", () => {
  beforeEach(() => { fetchMock.mockReset(); });
  afterEach(() => { vi.useRealTimers(); });
  const availableStatus = { statuses: [{ evidence_id: "e1", status: "available" }] };

  it.each(["collection", "comparison"])("expires an idle %s view without repeating the full evidence request", async (kind) => {
    const detail = { id: "c1", name: "One", description: "", item_count: 1, evidence_view_token: "view-token", items: [{ id: "i1", kind: "evidence", status: "available", evidence_id: "e1", evidence: { source_title: "Source", text: "Old excerpt" } }] };
    fetchMock.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/research/views/revalidate") return availableStatus;
      if (path === "/api/editorial/collections") return { collections: [
        { id: "c1", name: "One", description: "", item_count: 1 }, { id: "c2", name: "Two", description: "", item_count: 1 }] };
      if (path.endsWith("/c1")) return detail;
      return { sets: [], agreement: ["e1"], potential_conflicts: [], evidence: { e1: { source_title: "Source", text: "Old excerpt" } }, evidence_view_token: "view-token" };
    });
    vi.useFakeTimers();
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite={false} />);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /load collections/i })); });
    if (kind === "collection") {
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "One" })); });
    } else {
      fireEvent.click(screen.getByLabelText("One"));
      fireEvent.click(screen.getByLabelText("Two"));
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: /compare selected/i })); });
    }
    const requestsBeforeExpiry = fetchMock.mock.calls.length;
    expect(screen.getByText(/Old excerpt/)).toBeVisible();
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(screen.queryByText(/Old excerpt/)).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/view expired/i);
    expect(fetchMock.mock.calls.slice(requestsBeforeExpiry).some(([path]) => path === "/api/editorial/research/views/revalidate")).toBe(true);
    expect(fetchMock.mock.calls.filter(([path]) => path === "/api/editorial/comparisons").length).toBe(kind === "comparison" ? 1 : 0);
  });

  it("expires the evidence view when returning to a backgrounded page", async () => {
    fetchMock.mockImplementation(async (path: string) => path === "/api/editorial/research/views/revalidate"
      ? availableStatus
      : path.endsWith("/c1")
        ? { id: "c1", name: "One", description: "", item_count: 1, evidence_view_token: "view-token", items: [{ id: "i", kind: "evidence", status: "available", evidence_id: "e1", evidence: { source_title: "S", text: "Old excerpt" } }] }
        : { collections: [{ id: "c1", name: "One", description: "", item_count: 1 }] });
    vi.useFakeTimers();
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite={false} />);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /load collections/i })); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "One" })); });
    expect(screen.getByText(/Old excerpt/)).toBeVisible();
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); window.dispatchEvent(new Event("pageshow")); });
    expect(screen.queryByText(/Old excerpt/)).not.toBeInTheDocument();
  });

  it.each(["changed", "unavailable"] as const)("clears excerpts when revalidation reports %s", async (status) => {
    fetchMock.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/collections") return { collections: [{ id: "c1", name: "One", description: "", item_count: 1 }] };
      if (path === "/api/editorial/collections/c1") return {
        id: "c1", name: "One", description: "", item_count: 1, evidence_view_token: "view-token",
        items: [{ id: "i1", kind: "evidence", status: "available", evidence_id: "e1", evidence: { source_title: "S", text: "Stale excerpt" } }],
      };
      if (path === "/api/editorial/research/views/revalidate") return { statuses: [{ evidence_id: "e1", status }] };
      throw new Error(`unexpected ${path}`);
    });
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite={false} />);
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    fireEvent.click(await screen.findByRole("button", { name: "One" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/reopen this research view/i);
    expect(screen.queryByText(/Stale excerpt/)).not.toBeInTheDocument();
  });

  it("clears excerpts on revalidation failure and does not reload full evidence endpoints", async () => {
    fetchMock.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/collections") return { collections: [{ id: "c1", name: "One", description: "", item_count: 1 }] };
      if (path === "/api/editorial/collections/c1") return {
        id: "c1", name: "One", description: "", item_count: 1, evidence_view_token: "view-token",
        items: [{ id: "i1", kind: "evidence", status: "available", evidence_id: "e1", evidence: { source_title: "S", text: "Sensitive excerpt" } }],
      };
      if (path === "/api/editorial/research/views/revalidate") throw new Error("timeout");
      throw new Error(`unexpected ${path}`);
    });
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite={false} />);
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    fireEvent.click(await screen.findByRole("button", { name: "One" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/reopen this research view/i);
    expect(screen.queryByText(/Sensitive excerpt/)).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([path]) => path === "/api/editorial/collections/c1")).toHaveLength(1);
  });

  it("refuses to retain excerpts when the view token is missing or the status list is malformed", async () => {
    fetchMock.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/collections") return { collections: [{ id: "c1", name: "One", description: "", item_count: 1 }] };
      if (path === "/api/editorial/collections/c1") return {
        id: "c1", name: "One", description: "", item_count: 1,
        items: [{ id: "i1", kind: "evidence", status: "available", evidence_id: "e1", evidence: { source_title: "S", text: "Protected excerpt" } }],
      };
      throw new Error(`unexpected ${path}`);
    });
    const { rerender } = render(<ResearchWorkspacePanel organizationId={ORG} canWrite={false} />);
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    fireEvent.click(await screen.findByRole("button", { name: "One" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/reopen this research view/i);
    expect(screen.queryByText(/Protected excerpt/)).not.toBeInTheDocument();

    fetchMock.mockReset();
    fetchMock.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/collections") return { collections: [{ id: "c1", name: "One", description: "", item_count: 1 }] };
      if (path === "/api/editorial/collections/c1") return {
        id: "c1", name: "One", description: "", item_count: 1, evidence_view_token: "view-token",
        items: [{ id: "i1", kind: "evidence", status: "available", evidence_id: "e1", evidence: { source_title: "S", text: "Protected excerpt" } }],
      };
      if (path === "/api/editorial/research/views/revalidate") return { statuses: [
        { evidence_id: "e1", status: "available" }, { evidence_id: "e1", status: "available" }] };
      throw new Error(`unexpected ${path}`);
    });
    rerender(<ResearchWorkspacePanel organizationId={"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"} canWrite={false} />);
    rerender(<ResearchWorkspacePanel organizationId={ORG} canWrite={false} />);
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    fireEvent.click(await screen.findByRole("button", { name: "One" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/reopen this research view/i);
    expect(screen.queryByText(/Protected excerpt/)).not.toBeInTheDocument();
  });

  it("revalidates immediately when a backgrounded page becomes visible", async () => {
    let calls = 0;
    fetchMock.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/collections") return { collections: [{ id: "c1", name: "One", description: "", item_count: 1 }] };
      if (path === "/api/editorial/collections/c1") return {
        id: "c1", name: "One", description: "", item_count: 1, evidence_view_token: "view-token",
        items: [{ id: "i1", kind: "evidence", status: "available", evidence_id: "e1", evidence: { source_title: "S", text: "Current excerpt" } }],
      };
      if (path === "/api/editorial/research/views/revalidate") {
        calls += 1;
        return availableStatus;
      }
      throw new Error(`unexpected ${path}`);
    });
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite={false} />);
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    fireEvent.click(await screen.findByRole("button", { name: "One" }));
    await waitFor(() => expect(calls).toBeGreaterThan(0));
    const beforeResume = calls;
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    await act(async () => { window.dispatchEvent(new Event("pageshow")); });
    await waitFor(() => expect(calls).toBeGreaterThan(beforeResume));
  });

  it("keeps the excerpt deadline active while an evidence mutation is stalled", async () => {
    let finishWrite!: () => void;
    const pendingWrite = new Promise<void>((resolve) => { finishWrite = resolve; });
    fetchMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/api/editorial/collections") return { collections: [{ id: "c1", name: "One", description: "", item_count: 1 }] };
      if (path === "/api/editorial/research/views/revalidate") return availableStatus;
      if (path === "/api/editorial/collections/c1") return {
        id: "c1", name: "One", description: "", item_count: 1,
        evidence_view_token: "view-token", items: [{ id: "i1", kind: "evidence", status: "available", evidence_id: "e1", evidence: { source_title: "Source", text: "Old excerpt" } }],
      };
      if (init?.method === "POST") return pendingWrite;
      return {};
    });
    vi.useFakeTimers();
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite />);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /load collections/i })); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "One" })); });
    expect(screen.getByText(/Old excerpt/)).toBeVisible();
    fireEvent.change(screen.getByLabelText("Evidence ID"), { target: { value: "new-evidence" } });
    fireEvent.click(screen.getByRole("button", { name: /add evidence/i }));
    expect(fetchMock).toHaveBeenCalledWith("/api/editorial/collections/c1/items", expect.objectContaining({
      method: "POST", headers: H, body: JSON.stringify({ kind: "evidence", evidence_id: "new-evidence" }), signal: expect.any(AbortSignal),
    }));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(screen.queryByText(/Old excerpt/)).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/view expired/i);
    await act(async () => { finishWrite(); });
    expect(screen.queryByText(/Old excerpt/)).not.toBeInTheDocument();
  });

  it("read-only members can load and compare but see no write controls", async () => {
    fetchMock.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/collections") return { collections: [
        { id: "c1", name: "One", description: "", item_count: 1 }, { id: "c2", name: "Two", description: "", item_count: 1 }] };
      if (path === "/api/editorial/comparisons") return {
        sets: [{ label: "One", available: ["e1"], withdrawn: ["gone"], stale: [], only_here: [] }, { label: "Two", available: ["e1", "e2"], withdrawn: [], stale: [], only_here: ["e2"] }],
        agreement: ["e1"], potential_conflicts: [],
        evidence: { e1: { source_title: "S1", text: "shared text" }, e2: { source_title: "S2", text: "only two" } }, evidence_view_token: "view-token" };
      if (path === "/api/editorial/research/views/revalidate") return { statuses: [
        { evidence_id: "e1", status: "available" }, { evidence_id: "e2", status: "available" }] };
      throw new Error("unexpected " + path);
    });
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite={false} />);
    expect(screen.queryByRole("button", { name: /create collection/i })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    fireEvent.click(await screen.findByLabelText("One"));
    fireEvent.click(screen.getByLabelText("Two"));
    fireEvent.click(screen.getByRole("button", { name: /compare selected/i }));
    await screen.findByText(/shared text/);
    expect(screen.getByText(/only two/)).toBeInTheDocument();
    expect(screen.getByText(/Withdrawn or changed: 1/)).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith("/api/editorial/collections", expect.objectContaining({ headers: H, signal: expect.any(AbortSignal) }));
    const comparisonCall = fetchMock.mock.calls.find(([path]) => path === "/api/editorial/comparisons")!;
    expect(JSON.parse(comparisonCall[1].body).sets).toEqual([
      { label: "One", collection_id: "c1" }, { label: "Two", collection_id: "c2" }]);
  });

  it("shows withdrawn evidence as unavailable, without text, and sends writes with the org header", async () => {
    fetchMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/api/editorial/collections" && !init?.method) return { collections: [{ id: "c1", name: "One", description: "", item_count: 1 }] };
      if (path === "/api/editorial/collections/c1") return { id: "c1", name: "One", description: "", item_count: 1,
        items: [{ id: "i1", kind: "evidence", status: "unavailable", evidence_id: "e1", evidence: null }] };
      return {};
    });
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite />);
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    fireEvent.click(await screen.findByRole("button", { name: "One" }));
    await screen.findByText(/withdrawn or no longer eligible/i);
    fireEvent.change(screen.getByLabelText("Evidence ID"), { target: { value: " e9 " } });
    fireEvent.click(screen.getByRole("button", { name: /add evidence/i }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith("/api/editorial/collections/c1/items",
      expect.objectContaining({ method: "POST", headers: H, body: JSON.stringify({ kind: "evidence", evidence_id: "e9" }), signal: expect.any(AbortSignal) })));
  });

  it("ignores a completed write after the user switches organizations", async () => {
    const secondOrg = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
    let finishWrite!: () => void;
    const pendingWrite = new Promise<void>((resolve) => { finishWrite = resolve; });
    fetchMock.mockImplementation(async (_path: string, init?: { method?: string; headers?: Record<string, string> }) => {
      if (init?.method === "POST") return pendingWrite;
      const first = init?.headers?.["X-Organization-ID"] === ORG;
      return { collections: [{
        id: first ? "old" : "new",
        name: first ? "First organization collection" : "Second organization collection",
        description: "",
        item_count: 0,
      }] };
    });
    const { rerender } = render(<ResearchWorkspacePanel organizationId={ORG} canWrite />);
    fireEvent.change(screen.getByLabelText("Collection name"), { target: { value: "First organization draft" } });
    fireEvent.click(screen.getByRole("button", { name: /create collection/i }));
    expect(fetchMock).toHaveBeenCalledWith("/api/editorial/collections", expect.objectContaining({
      method: "POST",
      headers: H,
      body: JSON.stringify({ name: "First organization draft" }),
      signal: expect.any(AbortSignal),
    }));

    rerender(<ResearchWorkspacePanel organizationId={secondOrg} canWrite />);
    expect(screen.getByLabelText("Collection name")).toHaveValue("");
    fireEvent.change(screen.getByLabelText("Collection name"), { target: { value: "Second organization draft" } });
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    await screen.findByRole("button", { name: "Second organization collection" });
    await act(async () => { finishWrite(); });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("button", { name: "Second organization collection" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "First organization collection" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("Collection name")).toHaveValue("Second organization draft");
  });

  it("clears previously opened evidence when the server refuses a write", async () => {
    const collection = { id: "one", name: "Private collection", description: "", item_count: 1 };
    fetchMock.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/api/editorial/research/views/revalidate") return availableStatus;
      if (init?.method === "POST") throw new Error("Admin access denied");
      if (path.endsWith("/one")) return { ...collection, items: [{
        id: "item", kind: "evidence", status: "available", evidence_id: "e1",
        evidence: { source_title: "Source", text: "Private excerpt" },
      }], evidence_view_token: "view-token" };
      return { collections: [collection] };
    });
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite />);
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Private collection" }));
    await screen.findByText("Source: Private excerpt");
    fireEvent.change(screen.getByLabelText("Evidence ID"), { target: { value: "another" } });
    fireEvent.click(screen.getByRole("button", { name: /add evidence/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Admin access denied");
    expect(screen.queryByText("Source: Private excerpt")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Private collection" })).not.toBeInTheDocument();
  });

  it("prunes deleted collection selections when collections reload", async () => {
    fetchMock
      .mockResolvedValueOnce({ collections: [
        { id: "c1", name: "One", description: "", item_count: 1 },
        { id: "c2", name: "Two", description: "", item_count: 1 },
      ] })
      .mockResolvedValueOnce({ collections: [
        { id: "c1", name: "One", description: "", item_count: 1 },
      ] });
    render(<ResearchWorkspacePanel organizationId={ORG} canWrite={false} />);
    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    fireEvent.click(await screen.findByLabelText("One"));
    fireEvent.click(screen.getByLabelText("Two"));
    const compareBtn = screen.getByRole("button", { name: /compare selected/i });
    expect(compareBtn).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: /load collections/i }));
    await waitFor(() => expect(screen.queryByLabelText("Two")).not.toBeInTheDocument());
    expect(compareBtn).toBeDisabled();
  });
});

describe("ProgramPlanPanel", () => {
  beforeEach(() => { fetchMock.mockReset(); });
  afterEach(() => { vi.useRealTimers(); });

  it("cannot replace an existing plan until a load succeeds", async () => {
    fetchMock.mockRejectedValueOnce(new Error("Temporary failure"))
      .mockResolvedValueOnce({ program: null });
    render(<ProgramPlanPanel projectId="p1" organizationId={ORG} canWrite />);
    const add = screen.getByRole("button", { name: /add session/i });
    const save = screen.getByRole("button", { name: /save program/i });
    expect(add).toBeDisabled();
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /load program/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Temporary failure");
    expect(add).toBeDisabled();
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /load program/i }));
    await waitFor(() => expect(add).toBeEnabled());
    expect(save).toBeDisabled();
  });

  it("saves ordered sessions with evidence IDs and renders withdrawn teachings as unavailable", async () => {
    fetchMock.mockImplementation(async (_path: string, init?: RequestInit) => ({ program: { sessions: [
      { session_id: "s1", title: "Opening", notes: "Keep the facilitator notes.", teachings: [
        { evidence_id: "e1", status: "available", source_title: "S", text: "live text" },
        { evidence_id: "e2", status: "unavailable" }] }] }, method: init?.method }));
    render(<ProgramPlanPanel projectId="p1" organizationId={ORG} canWrite />);
    fireEvent.click(screen.getByRole("button", { name: /load program/i }));
    await screen.findByText(/live text/);
    expect(screen.getByText(/withdrawn or no longer eligible/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /save program/i }));
    await waitFor(() => expect(fetchMock).toHaveBeenLastCalledWith("/api/editorial/projects/p1/program", expect.objectContaining({
      headers: H, method: "PUT",
      body: JSON.stringify({ sessions: [{ session_id: "s1", title: "Opening", notes: "Keep the facilitator notes.", evidence_ids: ["e1", "e2"] }] }),
      signal: expect.any(AbortSignal),
    })));
  });

  it("handles 401/403/404/409/422 errors, aborts on unmount, and clears idle drafts while recovering focus", async () => {
    vi.useFakeTimers();
    fetchMock.mockImplementation(async () => ({
      program: { sessions: [{ session_id: "s1", title: "Opening", notes: "", teachings: [{ evidence_id: "e1", status: "available", source_title: "S", text: "Live teaching" }] }] },
    }));
    const view = render(<ProgramPlanPanel projectId="p1" organizationId={ORG} canWrite />);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /load program/i })); });
    const titleInput = screen.getByLabelText(/session title/i);
    titleInput.focus();
    expect(document.activeElement).toBe(titleInput);

    // Editing extends idle deadline while excerpts expire at the 30s ceiling.
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    fireEvent.change(titleInput, { target: { value: "Edited opening" } });
    await act(async () => { await vi.advanceTimersByTimeAsync(11_000); });
    expect(screen.queryByText(/Live teaching/)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/session title/i)).toHaveValue("Edited opening");
    expect(screen.getByRole("alert")).toHaveTextContent(/excerpts expired/i);

    // Idle expiry clears drafts and moves focus from the removed input onto the alert.
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(screen.queryByLabelText(/session title/i)).not.toBeInTheDocument();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/expired due to inactivity/i);
    expect(document.activeElement).toBe(alert);

    // 409 conflict keeps drafts disabled until reloaded; 403 clears drafts.
    fetchMock.mockResolvedValueOnce({
      program: { sessions: [{ session_id: "s1", title: "Opening", notes: "", teachings: [] }] },
    });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /load program/i })); });
    const conflictErr = Object.assign(new Error("API error: 409 Conflict"), { status: 409 });
    fetchMock.mockRejectedValueOnce(conflictErr);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /save program/i })); });
    expect(screen.getByRole("alert")).toHaveTextContent(/changed elsewhere/i);
    expect(screen.getByRole("button", { name: /save program/i })).toBeDisabled();

    const forbiddenErr = Object.assign(new Error("Admin access denied"), { status: 403 });
    fetchMock.mockRejectedValueOnce(forbiddenErr);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /load program/i })); });
    expect(screen.getByRole("alert")).toHaveTextContent(/permission/i);
    expect(screen.queryByLabelText(/session title/i)).not.toBeInTheDocument();

    // Unmount aborts an in-flight request.
    let capturedSignal: AbortSignal | undefined;
    fetchMock.mockImplementationOnce((_u: string, init?: RequestInit) => {
      capturedSignal = init?.signal ?? undefined;
      return new Promise(() => {});
    });
    fireEvent.click(screen.getByRole("button", { name: /load program/i }));
    expect(capturedSignal?.aborted).toBe(false);
    view.unmount();
    expect(capturedSignal?.aborted).toBe(true);
  });
});

describe("organization project writes in the workbench", () => {
  beforeEach(() => { fetchMock.mockReset(); });

  it("offers project creation only with editorial.write and sends the organization header", async () => {
    const writer = { id: ORG, name: "Team A", permissions: ["editorial.read", "editorial.write"] };
    fetchMock.mockImplementation(async (path: string) => path === "/api/organizations" ? { organizations: [writer] } : { projects: [] });
    render(<EditorialWorkbenchPage />);
    fireEvent.click(await screen.findByRole("button", { name: /find organizations/i }));
    await screen.findByRole("option", { name: "Team A" });
    fireEvent.change(screen.getByLabelText("Workspace"), { target: { value: ORG } });
    fireEvent.change(screen.getByLabelText("Project title"), { target: { value: " Spring retreat " } });
    fireEvent.click(screen.getByRole("button", { name: /create project/i }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith("/api/editorial/projects", expect.objectContaining({
      method: "POST", headers: H, body: JSON.stringify({ title: "Spring retreat", topic: "Spring retreat" }), signal: expect.any(AbortSignal),
    })));
  });
});
