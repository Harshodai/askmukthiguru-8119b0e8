import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import EditorialWorkbenchPage from "@/admin/pages/EditorialWorkbenchPage";

const mockFetchWithAuth = vi.fn();
const mockFetchWithAuthResponse = vi.fn();

vi.mock("@/admin/lib/api", () => ({
  fetchWithAuth: (...args: unknown[]) => mockFetchWithAuth(...args),
  fetchWithAuthResponse: (...args: unknown[]) => mockFetchWithAuthResponse(...args),
}));

describe("EditorialWorkbenchPage research selection, revision visibility, and export controls", () => {
  beforeEach(() => {
    vi.clearAllMocks();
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
});
