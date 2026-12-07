import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import EditorialWorkbenchPage, {
  RENDER_POLL_INITIAL_INTERVAL_MS,
  RENDER_POLL_MAX_ATTEMPTS,
  RENDER_POLL_MAX_INTERVAL_MS,
  WORKBENCH_EVIDENCE_IDLE_TTL_MS,
} from "@/admin/pages/EditorialWorkbenchPage";

const mockFetchWithAuth = vi.fn();
const mockFetchWithAuthResponse = vi.fn();

vi.mock("@/integrations/supabase/client", () => ({
  supabase: { auth: {
    getSession: async () => ({ data: { session: { user: { id: "user-a" } } } }),
    onAuthStateChange: () => ({ data: { subscription: { unsubscribe: vi.fn() } } }),
  } },
}));

vi.mock("@/admin/lib/api", () => ({
  fetchWithAuth: (...args: unknown[]) => mockFetchWithAuth(...args),
  fetchWithAuthResponse: (...args: unknown[]) => mockFetchWithAuthResponse(...args),
}));

describe("EditorialWorkbenchPage research selection, revision visibility, and export controls", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("distinguishes empty opportunities from a failed refresh and permits retry", async () => {
    let attempts = 0;
    mockFetchWithAuth.mockImplementation(async (path: string) => {
      if (path !== "/api/editorial/opportunities") throw new Error(`Unexpected ${path}`);
      attempts += 1;
      if (attempts === 1) throw new Error("Demand service unavailable");
      return { opportunities: [] };
    });
    render(<EditorialWorkbenchPage />);
    const tab = await screen.findByRole("tab", { name: /content opportunities/i });
    fireEvent.mouseDown(tab, { button: 0 });
    fireEvent.click(tab);
    expect(await screen.findByRole("alert")).toHaveTextContent("Demand service unavailable");
    expect(screen.queryByText("No content opportunities found.")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /retry opportunities/i }));
    expect(await screen.findByText("No content opportunities found.")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("discards a late opportunities response after a newer request", async () => {
    let resolveFirst!: (value: unknown) => void;
    let calls = 0;
    mockFetchWithAuth.mockImplementation((path: string) => {
      if (path !== "/api/editorial/opportunities") return Promise.reject(new Error(`Unexpected ${path}`));
      calls += 1;
      if (calls === 1) return new Promise((resolve) => { resolveFirst = resolve; });
      return Promise.resolve({ opportunities: [] });
    });
    render(<EditorialWorkbenchPage />);
    const tab = await screen.findByRole("tab", { name: /content opportunities/i });
    fireEvent.mouseDown(tab, { button: 0 });
    fireEvent.click(tab);
    expect(await screen.findByRole("status")).toHaveTextContent(/loading content opportunities/i);
    const research = screen.getByRole("tab", { name: /research/i });
    fireEvent.mouseDown(research, { button: 0 });
    fireEvent.click(research);
    fireEvent.mouseDown(tab, { button: 0 });
    fireEvent.click(tab);
    expect(await screen.findByText("No content opportunities found.")).toBeVisible();
    await act(async () => resolveFirst({ opportunities: [{ topic: "Outdated topic" }] }));
    expect(screen.queryByText("Outdated topic")).not.toBeInTheDocument();
  });

  it("withdraws idle workbench evidence and recovers focus onto the alert", async () => {
    vi.useFakeTimers();
    mockFetchWithAuth.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/research") {
        return {
          dossier_id: "dos-idle",
          topic: "Stillness",
          existing_coverage_count: 1,
          teacher_coverage: { preethaji: 1 },
          source_type_coverage: { video: 1 },
          underexplored_angles: [],
          evidence_items: [{
            evidence_id: "ev-idle-1",
            source_title: "Idle Talk",
            source_url: "https://example.invalid/idle",
            source_type: "video",
            teacher_id: "preethaji",
            text: "Sensitive idle excerpt.",
          }],
        };
      }
      throw new Error(`Unexpected ${path}`);
    });
    render(<EditorialWorkbenchPage />);
    await act(async () => { await Promise.resolve(); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /build research dossier/i })); });
    const useBtn = screen.getByRole("button", { name: /use in script/i });
    useBtn.focus();
    expect(document.activeElement).toBe(useBtn);

    await act(async () => { await vi.advanceTimersByTimeAsync(WORKBENCH_EVIDENCE_IDLE_TTL_MS); });
    expect(screen.queryByText(/Sensitive idle excerpt/)).not.toBeInTheDocument();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/cleared after inactivity/i);
    expect(document.activeElement).toBe(alert);
  });

  it("bounds render status polling and allows manual retry after timeout", async () => {
    vi.useFakeTimers();
    let renderGets = 0;
    mockFetchWithAuth.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/projects") {
        return {
          projects: [{
            project_id: "proj-poll",
            title: "Poll Project",
            topic: "Stillness",
            status: "approved",
            script_evidence_status: "eligible",
            approved_script_id: "scr-1",
            script: {
              script_id: "scr-1",
              blocks: [{ block_id: "b1", block_type: "exact_quote", text: "Quote", teacher_attributed: "preethaji", evidence_ids: ["ev-1"] }],
              verification: { passed: true, unsupported_count: 0, misattributed_count: 0, quote_mismatch_count: 0, summary: "Verified" },
            },
          }],
        };
      }
      if (path === "/api/editorial/projects/proj-poll/renders") {
        renderGets += 1;
        return {
          renders: [{
            id: "job-poll",
            script_id: "scr-1",
            evidence_id: "ev-1",
            job_kind: "single",
            state: renderGets > RENDER_POLL_MAX_ATTEMPTS + 1 ? "completed" : "rendering",
          }],
        };
      }
      throw new Error(`Unexpected ${path}`);
    });

    render(<EditorialWorkbenchPage />);
    await act(async () => { await Promise.resolve(); });
    const scriptTab = screen.getByRole("tab", { name: /script & fact-check/i });
    await act(async () => {
      fireEvent.mouseDown(scriptTab, { button: 0 });
      fireEvent.click(scriptTab);
    });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /load projects/i })); });
    await act(async () => {
      fireEvent.change(screen.getByLabelText(/choose an editorial project/i), { target: { value: "proj-poll" } });
    });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /refresh renders/i })); });
    expect(renderGets).toBe(1);

    // Advance well beyond max attempts/deadline and verify polling stops bounded.
    for (let i = 0; i < 20; i += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(RENDER_POLL_MAX_INTERVAL_MS + RENDER_POLL_INITIAL_INTERVAL_MS); });
    }
    expect(renderGets).toBeLessThanOrEqual(RENDER_POLL_MAX_ATTEMPTS + 1);
    const timeoutBanner = screen.getByTestId("render-poll-timeout");
    expect(timeoutBanner).toBeVisible();

    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /retry status check/i })); });
    expect(screen.queryByTestId("render-poll-timeout")).not.toBeInTheDocument();
  });

  it("prepares a retreat draft using the existing governed project workflow", async () => {
    const project = { project_id: "retreat-1", title: "Presence", topic: "Presence", status: "idea", script_evidence_status: "no_script" };
    mockFetchWithAuth.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/projects") return project;
      if (path.endsWith("/dossier")) return { ...project, dossier: { dossier_id: "d", topic: "Presence", evidence_items: [], existing_coverage_count: 0, teacher_coverage: {}, source_type_coverage: {}, underexplored_angles: [] } };
      if (path.endsWith("/brief")) return project;
      if (path.endsWith("/outline")) return { ...project, outline: { outline_id: "o", sections: [{ order: 1, heading: "Opening", epistemic_role: "editorial_narration", notes: "Draft" }] } };
      throw new Error(`Unexpected ${path}`);
    });
    render(<EditorialWorkbenchPage />);
    await screen.findByRole("button", { name: /find organizations/i });
    fireEvent.change(screen.getByLabelText(/session theme/i), { target: { value: "Presence" } });
    fireEvent.change(screen.getByLabelText(/audience/i), { target: { value: "New participants" } });
    fireEvent.change(screen.getByLabelText(/session goal/i), { target: { value: "Explore attention" } });
    fireEvent.change(screen.getByLabelText(/duration in minutes/i), { target: { value: "45" } });
    fireEvent.click(screen.getByRole("button", { name: /prepare draft session/i }));
    await screen.findByText(/\[editorial_narration\] opening/i);
    const calls = mockFetchWithAuth.mock.calls;
    const payload = JSON.parse(calls[0][1].body);
    expect(payload).toMatchObject({ title: "Presence", topic: "Presence", target_format: "retreat_session" });
    expect(payload.objective).toContain("Audience: New participants");
    expect(payload.objective).toContain("Session goal: Explore attention");
    expect(payload.objective).toContain("Duration: 45 minutes");
    expect(calls.map(([url]) => url)).toEqual(["/api/editorial/projects", "/api/editorial/projects/retreat-1/dossier", "/api/editorial/projects/retreat-1/brief", "/api/editorial/projects/retreat-1/outline"]);
    expect(calls.some(([url]) => /approve|publish/.test(url))).toBe(false);
  });

  it("requires complete session details before creating a project", async () => {
    render(<EditorialWorkbenchPage />);
    await screen.findByRole("button", { name: /find organizations/i });
    fireEvent.click(screen.getByRole("button", { name: /prepare draft session/i }));
    expect(screen.getByRole("alert")).toHaveTextContent(/enter a theme/i);
    expect(mockFetchWithAuth).not.toHaveBeenCalled();
  });

  it("reuses the created project after a later preparation step fails", async () => {
    const project = { project_id: "retry-1", title: "Presence", topic: "Presence", status: "idea", script_evidence_status: "no_script" };
    let briefAttempts = 0;
    mockFetchWithAuth.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/projects") return project;
      if (path.endsWith("/dossier")) return project;
      if (path.endsWith("/brief") && briefAttempts++ === 0) throw new Error("temporary failure");
      return project;
    });
    render(<EditorialWorkbenchPage />);
    await screen.findByRole("button", { name: /find organizations/i });
    for (const [name, value] of [[/session theme/i, "Presence"], [/audience/i, "Group"], [/session goal/i, "Reflection"], [/duration in minutes/i, "45"]] as const) {
      fireEvent.change(screen.getByLabelText(name), { target: { value } });
    }
    fireEvent.click(screen.getByRole("button", { name: /prepare draft session/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("temporary failure");
    fireEvent.click(screen.getByRole("button", { name: /prepare draft session/i }));
    await waitFor(() => expect(mockFetchWithAuth.mock.calls.some(([url]) => url.endsWith("/outline"))).toBe(true));
    expect(mockFetchWithAuth.mock.calls.filter(([url]) => url === "/api/editorial/projects")).toHaveLength(1);
  });

  it("does not repeat a project create when its outcome is unknown", async () => {
    mockFetchWithAuth.mockRejectedValue(new Error("connection lost"));
    render(<EditorialWorkbenchPage />);
    await screen.findByRole("button", { name: /find organizations/i });
    for (const [name, value] of [[/session theme/i, "Presence"], [/audience/i, "Group"], [/session goal/i, "Reflection"], [/duration in minutes/i, "45"]] as const) {
      fireEvent.change(screen.getByLabelText(name), { target: { value } });
    }
    fireEvent.click(screen.getByRole("button", { name: /prepare draft session/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent("connection lost");
    fireEvent.click(screen.getByRole("button", { name: /prepare draft session/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/could not be confirmed/i);
    expect(mockFetchWithAuth).toHaveBeenCalledTimes(1);
  });

  it("populates script fields from research dossier selection and displays project/render revisions", async () => {
    let evidenceStatus = "eligible";
    mockFetchWithAuth.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/research") {
        return {
          dossier_id: "dos-1",
          topic: "Stillness",
          existing_coverage_count: 1,
          teacher_coverage: { preethaji: 1, krishnaji: 1 },
          source_type_coverage: { video: 2 },
          underexplored_angles: ["Daily awareness"],
          evidence_items: [
            {
              evidence_id: "ev-a",
              source_title: "Talk A",
              source_url: "https://example.invalid/a",
              source_type: "video",
              teacher_id: "preethaji",
              start_time: 10,
              text: "Observe without division.",
            },
            {
              evidence_id: "ev-b",
              source_title: "Talk B",
              source_url: "https://example.invalid/b",
              source_type: "video",
              teacher_id: "krishnaji",
              start_time: 20,
              text: "Rest as the witness.",
            },
          ],
        };
      }
      if (path === "/api/editorial/projects") {
        return {
          projects: [
            {
              project_id: "proj-1",
              title: "Stillness Sequence",
              topic: "Stillness",
              status: "approved",
              script_evidence_status: evidenceStatus,
              approved_by: "rev-1",
              approved_script_id: "scr-rev-9",
              script: {
                script_id: "scr-rev-9",
                blocks: [
                  {
                    block_id: "b1",
                    block_type: "exact_quote",
                    text: "Observe without division.",
                    teacher_attributed: "preethaji",
                    evidence_ids: ["ev-a"],
                  },
                ],
                verification: {
                  passed: true,
                  unsupported_count: 0,
                  misattributed_count: 0,
                  quote_mismatch_count: 0,
                  summary: "All claims verified.",
                },
              },
            },
          ],
        };
      }
      if (path === "/api/editorial/projects/proj-1/renders") {
        return {
          renders: [
            {
              id: "job-1",
              script_id: "scr-rev-9",
              evidence_id: "ev-a",
              job_kind: "single",
              state: "completed",
              caption_status: "complete",
              caption_cue_count: 1,
            },
          ],
        };
      }
      throw new Error(`Unexpected path: ${path}`);
    });

    render(<EditorialWorkbenchPage />);
    await screen.findByRole("button", { name: /find organizations/i });
    fireEvent.click(screen.getByRole("button", { name: /build research dossier/i }));

    await screen.findByText("Talk B");
    expect(screen.getAllByRole("link", { name: /open original source/i })[1]).toHaveAttribute("href", "https://example.invalid/b");
    const useButtons = screen.getAllByRole("button", { name: /use in script/i });
    expect(useButtons).toHaveLength(2);
    fireEvent.click(useButtons[1]);

    await waitFor(() => {
      expect(screen.getByPlaceholderText("Evidence ID")).toHaveValue("ev-b");
      expect(screen.getByPlaceholderText(/attributed teacher id/i)).toHaveValue("krishnaji");
      expect(screen.getByPlaceholderText(/paste script segment/i)).toHaveValue("Rest as the witness.");
    });

    fireEvent.click(screen.getByRole("button", { name: /load projects/i }));
    const select = await screen.findByLabelText(/choose an editorial project/i);
    fireEvent.change(select, { target: { value: "proj-1" } });

    expect(screen.getByTestId("active-script-revision")).toHaveTextContent("scr-rev-9");
    expect(screen.getByTestId("approved-script-revision")).toHaveTextContent("scr-rev-9");

    fireEvent.click(screen.getByRole("button", { name: /refresh renders/i }));
    expect(await screen.findByTestId("render-revision-job-1")).toHaveTextContent("rev scr-rev-9");
    expect(screen.getByRole("button", { name: /download mp4/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /download vtt/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /download srt/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /download json/i })).toBeInTheDocument();
    expect(screen.getByText("Script evidence is currently eligible.")).toBeInTheDocument();

    evidenceStatus = "ineligible";
    fireEvent.click(screen.getByRole("button", { name: /load projects/i }));
    expect(await screen.findByText(/script evidence is ineligible/i)).toBeInTheDocument();
    expect(screen.getByText(/saved verification: all claims verified/i)).toBeInTheDocument();
    expect(screen.getByTestId("approved-script-revision")).toHaveTextContent("scr-rev-9");
    expect(screen.queryByRole("button", { name: /mark project published/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /download mp4/i })).toBeNull();

    evidenceStatus = "unavailable";
    fireEvent.click(screen.getByRole("button", { name: /load projects/i }));
    expect(await screen.findByText(/eligibility could not be confirmed/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /render clip/i })).toBeNull();
  });

  it.each(["mp4", "vtt", "srt", "json"].flatMap((format) => ["unmount", "project change"].map((exit) => ({ format, exit }))))("discards a pending $format download after $exit", async ({ format, exit }) => {
    let resolveBlob!: (blob: Blob) => void;
    const blob = new Promise<Blob>((resolve) => { resolveBlob = resolve; });
    mockFetchWithAuthResponse.mockResolvedValue({ blob: () => blob });
    mockFetchWithAuth.mockImplementation(async (path: string) => {
      if (path === "/api/editorial/research") return { dossier_id: "d", topic: "Test", evidence_items: [{ evidence_id: "e", source_title: "Test source", source_type: "video", text: "Test" }], teacher_coverage: {}, source_type_coverage: {}, underexplored_angles: [] };
      if (path === "/api/editorial/projects") return { projects: [{ project_id: "p", title: "Project", status: "approved", script_evidence_status: "eligible", approved_script_id: "s", script: { script_id: "s", blocks: [], verification: { passed: true } } }, { project_id: "other", title: "Other project", status: "idea", script_evidence_status: "no_script" }] };
      if (path === "/api/editorial/projects/p/renders") return { renders: [{ id: "r", script_id: "s", evidence_id: "e", job_kind: "single", state: "completed", caption_status: "complete", caption_cue_count: 1 }] };
      return {};
    });
    const create = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:test");
    const view = render(<EditorialWorkbenchPage />);
    await screen.findByRole("button", { name: /find organizations/i });
    fireEvent.click(screen.getByRole("button", { name: /build research dossier/i }));
    fireEvent.click(await screen.findByRole("button", { name: /use in script/i }));
    fireEvent.click(screen.getByRole("button", { name: /load projects/i }));
    fireEvent.change(await screen.findByLabelText(/choose an editorial project/i), { target: { value: "p" } });
    fireEvent.click(screen.getByRole("button", { name: /refresh renders/i }));
    fireEvent.click(await screen.findByRole("button", { name: new RegExp(`download ${format}`, "i") }));
    if (exit === "unmount") {
      view.unmount();
    } else {
      fireEvent.change(screen.getByLabelText(/choose an editorial project/i), { target: { value: "other" } });
      expect(screen.getByRole("button", { name: /load projects/i })).toBeEnabled();
    }
    await act(async () => { resolveBlob(new Blob(["data"])); await blob; });
    expect(create).not.toHaveBeenCalled();
    create.mockRestore();
  });
});
