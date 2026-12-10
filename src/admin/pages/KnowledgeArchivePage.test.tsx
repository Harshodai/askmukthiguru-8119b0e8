import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import KnowledgeArchivePage from "./KnowledgeArchivePage";

const mockFetchWithAuth = vi.fn();

vi.mock("@/admin/lib/api", () => ({
  fetchWithAuth: (...args: unknown[]) => mockFetchWithAuth(...args),
}));

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}));

describe("KnowledgeArchivePage (Section 13.3)", () => {
  beforeEach(() => {
    mockFetchWithAuth.mockReset();
    mockFetchWithAuth.mockImplementation(async (path: string) => {
      if (path === "/api/admin/governance/inventory") {
        return {
          items: [
            {
              release_id: "rel-1",
              corpus_id: "default",
              source_identity: "yt:being-doing",
              source_url: "https://youtu.be/x-mTRlE0TC4",
              release_version: 2,
              version_count: 2,
              status: "active",
              rights_status: "licensed",
              rights_basis_ref: "CONTENT-RIGHTS#1",
              content_checksum: "abcdef1234567890",
              allowed_uses: { serve: true, quote: true, render: true, export: true, publish: true },
              expires_at: null,
              review_due_at: null,
              expiring_soon: false,
              withdrawn_at: null,
              withdrawal_reason: null,
              span_count: 4,
              speaker_verified_count: 4,
              speaker_review_count: 4,
              avg_transcription_confidence: 0.95,
              correction_count: 1,
              pending_outbox: 0,
              dead_letter_outbox: 0,
            },
          ],
          summary: {
            total_sources: 1,
            safe_to_serve: 1,
            safe_to_quote: 1,
            safe_to_render: 1,
            safe_to_export: 1,
            safe_to_publish: 1,
            quarantined_or_revoked: 0,
            expiring_soon: 0,
          },
        };
      }
      if (path === "/api/admin/governance/consistency") {
        return {
          outbox_by_store: { qdrant: { completed: 4 }, memgraph: { pending: 1 } },
          releases_by_status: { active: 1 },
          recent_rejections: [{ id: 1, source_identity: "yt:bad", reason: "no_speech_detected", tier: "pre_asr" }],
        };
      }
      if (path.includes("/history")) {
        return {
          source_identity: "yt:being-doing",
          versions: [{ id: "rel-1", release_version: 2, status: "active", rights_status: "licensed", content_checksum: "abcdef" }],
          evidence: [{ evidence_id: "ev-1" }],
          corrections: [],
          speaker_reviews: [],
        };
      }
      return { ok: true };
    });
  });

  it("renders inventory, allowed-uses badges, and submits a withdrawal", async () => {
    render(<KnowledgeArchivePage />);
    expect(await screen.findByText("yt:being-doing")).toBeInTheDocument();
    expect(screen.getByText("publish: ok")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Manage" }));
    expect(await screen.findByText(/Manage Source: yt:being-doing/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Withdrawal reason"), { target: { value: "License ended" } });
    fireEvent.click(screen.getByRole("button", { name: "Withdraw Release" }));

    await waitFor(() =>
      expect(mockFetchWithAuth).toHaveBeenCalledWith(
        "/api/admin/governance/releases/rel-1/withdraw",
        expect.objectContaining({ method: "POST" })
      )
    );
  });
});
