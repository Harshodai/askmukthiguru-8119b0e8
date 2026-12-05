import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import OkfManagerPage from "./OkfManager";
import * as api from "@/admin/lib/api";
import type { OkfEntry, OkfReviewItem } from "@/admin/lib/api";
import { toast } from "sonner";

vi.mock("@/admin/lib/api", () => ({
  listOkfEntries: vi.fn(),
  compileOkfIndex: vi.fn(),
  extractOkfEntries: vi.fn(),
  triageOkfStaging: vi.fn(),
  listOkfReviewQueue: vi.fn(),
  approveOkfReview: vi.fn(),
  rejectOkfReview: vi.fn(),
  revokeOkfReview: vi.fn(),
  listGovernedOkfReviews: vi.fn(),
  upsertGovernedOkfReview: vi.fn(),
  decideGovernedOkfReview: vi.fn(),
  drainOkfOutbox: vi.fn(),
}));

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const listEntriesMock = vi.mocked(api.listOkfEntries);
const listReviewMock = vi.mocked(api.listOkfReviewQueue);
const revokeMock = vi.mocked(api.revokeOkfReview);

const liveEntry = (over: Partial<OkfEntry> = {}): OkfEntry => ({
  review_id: "live_teaching.md",
  title: "Live Teaching",
  type: "teaching",
  source: "https://www.youtube.com/watch?v=abc123def45",
  tags: ["peace", "awareness"],
  body_preview: "Peace arises when division inside consciousness ends.",
  verified: { by: "human:admin-1", at: "2026-12-05T00:00:00Z" },
  lifecycle_state: "published",
  ...over,
});

const reviewItem = (over: Partial<OkfReviewItem> = {}): OkfReviewItem => ({
  id: "live_teaching.md",
  status: "approved",
  lifecycle_state: "compiled",
  source_video_id: "abc123def45",
  source_video_title: "Awakening Talk",
  guru_slug: "preethaji",
  created_at: "2026-12-05T00:00:00Z",
  entry_json: {
    type: "teaching",
    title: "Live Teaching",
    source: "https://www.youtube.com/watch?v=abc123def45",
    body: "Peace arises when division inside consciousness ends.",
  },
  ...over,
});

function switchRadixTab(label: RegExp) {
  const trigger = screen.getByRole("tab", { name: label });
  fireEvent.mouseDown(trigger, { button: 0 });
  fireEvent.click(trigger);
}

describe("OkfManagerPage — lifecycle_state & revocation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listEntriesMock.mockResolvedValue({
      entries: [
        liveEntry(),
        liveEntry({
          review_id: "compiled_only.md",
          title: "Compiled Entry",
          verified: undefined,
          lifecycle_state: "compiled",
        }),
      ],
      total: 2,
    });
    listReviewMock.mockImplementation(async (status = "pending") => {
      if (status === "approved") return [reviewItem()];
      if (status === "revoked") {
        return [
          reviewItem({
            id: "old_revoked.md",
            status: "revoked",
            lifecycle_state: "revoked",
            reviewer_notes: "Withdrawn pending source verification",
            entry_json: {
              type: "teaching",
              title: "Withdrawn Entry",
              body: "Quarantined text.",
            },
          }),
        ];
      }
      return [];
    });
    revokeMock.mockResolvedValue({
      status: "revoked",
      lifecycle_state: "revoked",
      review_id: "live_teaching.md",
    });
  });

  it("renders lifecycle_state badges on Entries tab and revokes live entries with notes + refresh", async () => {
    render(<OkfManagerPage />);

    expect(await screen.findByText("Live Teaching")).toBeInTheDocument();
    const badges = screen.getAllByTestId("okf-lifecycle-badge");
    expect(badges.map((b) => b.textContent)).toEqual(["published", "compiled"]);

    const revokeButtons = screen.getAllByRole("button", { name: /^Revoke$/i });
    expect(revokeButtons).toHaveLength(2);
    fireEvent.click(revokeButtons[0]);

    const notesInput = screen.getByLabelText("Revocation notes");
    fireEvent.change(notesInput, { target: { value: "Pending source check" } });
    fireEvent.click(screen.getByRole("button", { name: /Confirm Revoke/i }));

    await waitFor(() => {
      expect(revokeMock).toHaveBeenCalledWith("live_teaching.md", "Pending source check");
    });
    await waitFor(() => {
      expect(listEntriesMock).toHaveBeenCalledTimes(2);
      expect(listReviewMock).toHaveBeenCalled();
    });
    expect(toast.success).toHaveBeenCalled();
  });

  it("supports approved and revoked filters in Review Queue, shows lifecycle_state badges, and revokes approved items", async () => {
    render(<OkfManagerPage />);
    await screen.findByText("Live Teaching");

    switchRadixTab(/review queue/i);

    expect(screen.getByRole("button", { name: /^approved$/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^revoked$/i })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^approved$/i }));
    await waitFor(() => {
      expect(listReviewMock).toHaveBeenCalledWith("approved");
    });

    const reviewPanel = screen.getByRole("tabpanel");
    expect(await within(reviewPanel).findByText("compiled")).toBeInTheDocument();
    fireEvent.click(within(reviewPanel).getByRole("button", { name: /^Revoke$/i }));
    fireEvent.change(within(reviewPanel).getByLabelText("Revocation notes"), {
      target: { value: "Revoked from queue" },
    });
    fireEvent.click(within(reviewPanel).getByRole("button", { name: /Confirm Revoke/i }));

    await waitFor(() => {
      expect(revokeMock).toHaveBeenCalledWith("live_teaching.md", "Revoked from queue");
    });
    await waitFor(() => {
      expect(listEntriesMock).toHaveBeenCalledTimes(2);
      expect(listReviewMock).toHaveBeenLastCalledWith("approved");
    });

    // Switch to revoked filter and check lifecycle_state badge
    fireEvent.click(screen.getByRole("button", { name: /^revoked$/i }));
    await waitFor(() => {
      expect(listReviewMock).toHaveBeenCalledWith("revoked");
    });
    expect(await within(reviewPanel).findByText("Withdrawn Entry")).toBeInTheDocument();
    expect(within(reviewPanel).getByTestId("okf-lifecycle-badge")).toHaveTextContent("revoked");
  });

  it("shows an error alert and never claims success when revoke fails", async () => {
    revokeMock.mockRejectedValueOnce(new Error("Admin access denied. Verify your role and MFA."));

    render(<OkfManagerPage />);
    await screen.findByText("Live Teaching");

    fireEvent.click(screen.getAllByRole("button", { name: /^Revoke$/i })[0]);
    fireEvent.click(screen.getByRole("button", { name: /Confirm Revoke/i }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Admin access denied");
    expect(toast.error).toHaveBeenCalledWith("Admin access denied. Verify your role and MFA.");
    expect(toast.success).not.toHaveBeenCalled();
    expect(screen.getByText("Live Teaching")).toBeInTheDocument();
  });
});
