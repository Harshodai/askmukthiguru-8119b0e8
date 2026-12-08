import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import EditorialWorkbenchPage from "@/admin/pages/EditorialWorkbenchPage";

const fetchMock = vi.fn();
const auth = vi.hoisted(() => ({ change: null as null | ((event: string, session: { user: { id: string } } | null) => void) }));
vi.mock("@/integrations/supabase/client", () => ({
  supabase: { auth: {
    getSession: async () => ({ data: { session: { user: { id: "user-a" } } } }),
    onAuthStateChange: (callback: typeof auth.change) => { auth.change = callback; return { data: { subscription: { unsubscribe: vi.fn() } } }; },
  } },
}));

vi.mock("@/admin/lib/api", () => ({
  fetchWithAuth: (...args: unknown[]) => fetchMock(...args),
  fetchWithAuthResponse: vi.fn(),
}));
const orgA = { id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", name: "Team A", permissions: ["editorial.read"] };
const orgB = { id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", name: "Team B", permissions: ["editorial.read"] };
const project = { project_id: "p1", title: "Private project", topic: "Attention", status: "idea", script_evidence_status: "no_script", has_dossier: false };

describe("editorial organization selector", () => {
  beforeEach(() => { fetchMock.mockReset(); });
  it("uses returned membership IDs for read-only list and detail, and clears on switch", async () => {
    fetchMock.mockImplementation(async (path: string) => {
      if (path === "/api/organizations") return { organizations: [orgA, orgB] };
      if (path === "/api/editorial/projects") return { projects: [project] };
      if (path.endsWith("/p1")) return project;
      throw new Error("unexpected");
    });
    render(<EditorialWorkbenchPage />);
    await screen.findByRole("button", { name: /find organizations/i });
    fireEvent.click(screen.getByRole("button", { name: /find organizations/i }));
    await screen.findByRole("option", { name: "Team A" });
    fireEvent.change(screen.getByLabelText("Workspace"), { target: { value: orgA.id } });
    expect(screen.getByText(/editing, research, exports and media are unavailable/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /prepare draft session/i })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /load projects/i }));
    await screen.findByRole("option", { name: /private project/i });
    fireEvent.change(screen.getByLabelText(/choose an editorial project/i), { target: { value: "p1" } });
    await screen.findByText("Attention · idea");
    expect(fetchMock).toHaveBeenCalledWith("/api/editorial/projects", expect.objectContaining({ headers: { "X-Organization-ID": orgA.id }, signal: expect.any(AbortSignal) }));
    expect(fetchMock).toHaveBeenCalledWith("/api/editorial/projects/p1", expect.objectContaining({ headers: { "X-Organization-ID": orgA.id }, signal: expect.any(AbortSignal) }));
    fireEvent.change(screen.getByLabelText("Workspace"), { target: { value: orgB.id } });
    expect(screen.queryByText("Private project")).not.toBeInTheDocument();
  });

  it("discards a late response after scope change", async () => {
    let resolveList!: (value: unknown) => void;
    fetchMock.mockImplementation((path: string) => path === "/api/organizations" ? Promise.resolve({ organizations: [orgA, orgB] }) : new Promise((resolve) => { resolveList = resolve; }));
    render(<EditorialWorkbenchPage />);
    await screen.findByRole("button", { name: /find organizations/i });
    fireEvent.click(screen.getByRole("button", { name: /find organizations/i }));
    await screen.findByRole("option", { name: "Team A" });
    fireEvent.change(screen.getByLabelText("Workspace"), { target: { value: orgA.id } });
    fireEvent.click(screen.getByRole("button", { name: /load projects/i }));
    fireEvent.change(screen.getByLabelText("Workspace"), { target: { value: orgB.id } });
    resolveList({ projects: [project] });
    await waitFor(() => expect(screen.queryByText("Private project")).not.toBeInTheDocument());
  });
  it("clears organization and project content when the signed-in account changes", async () => {
    fetchMock.mockImplementation(async (path: string) => path === "/api/organizations" ? { organizations: [orgA] } : { projects: [project] });
    render(<EditorialWorkbenchPage />);
    fireEvent.click(await screen.findByRole("button", { name: /find organizations/i }));
    await screen.findByRole("option", { name: "Team A" });
    fireEvent.change(screen.getByLabelText("Workspace"), { target: { value: orgA.id } });
    fireEvent.click(screen.getByRole("button", { name: /load projects/i }));
    await screen.findByRole("option", { name: /private project/i });
    act(() => auth.change?.("SIGNED_IN", { user: { id: "user-b" } }));
    expect(screen.queryByText("Private project")).not.toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Team A" })).not.toBeInTheDocument();
  });

  it("does not show saved script text if evidence is unavailable", async () => {
    const stale = { ...project, script_evidence_status: "unavailable" };
    fetchMock.mockImplementation(async (path: string) => path === "/api/organizations" ? { organizations: [orgA] } : path === "/api/editorial/projects" ? { projects: [project] } : stale);
    render(<EditorialWorkbenchPage />);
    fireEvent.click(await screen.findByRole("button", { name: /find organizations/i }));
    await screen.findByRole("option", { name: "Team A" });
    fireEvent.change(screen.getByLabelText("Workspace"), { target: { value: orgA.id } });
    fireEvent.click(screen.getByRole("button", { name: /load projects/i }));
    await screen.findByRole("option", { name: /private project/i });
    fireEvent.change(screen.getByLabelText(/choose an editorial project/i), { target: { value: "p1" } });
    await screen.findByText(/script text is unavailable/i);
    expect(screen.queryByText("Stale private quotation")).not.toBeInTheDocument();
  });

  it("does not show saved dossier evidence excerpts in organization preview", async () => {
    const saved = { ...project, has_dossier: true };
    fetchMock.mockImplementation(async (path: string) => path === "/api/organizations" ? { organizations: [orgA] } : path === "/api/editorial/projects" ? { projects: [project] } : saved);
    render(<EditorialWorkbenchPage />);
    fireEvent.click(await screen.findByRole("button", { name: /find organizations/i }));
    await screen.findByRole("option", { name: "Team A" });
    fireEvent.change(screen.getByLabelText("Workspace"), { target: { value: orgA.id } });
    fireEvent.click(screen.getByRole("button", { name: /load projects/i }));
    await screen.findByRole("option", { name: /private project/i });
    fireEvent.change(screen.getByLabelText(/choose an editorial project/i), { target: { value: "p1" } });
    await screen.findByText("Saved research");
    expect(screen.queryByText("Withdrawn evidence excerpt")).not.toBeInTheDocument();
    expect(screen.queryByText(/Withdrawn title/)).not.toBeInTheDocument();
  });

});
