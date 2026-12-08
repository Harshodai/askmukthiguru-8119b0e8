import { readExportPages, requireExportResult } from "./pagination.ts";

Deno.test("exports every page even when the store caps the requested size", async () => {
  const rows = Array.from({ length: 503 }, (_, id) => ({ id }));
  const starts: number[] = [];
  const result = await readExportPages((start, end) => {
    starts.push(start);
    return Promise.resolve({
      data: rows.slice(start, Math.min(end + 1, start + 200)),
      error: null,
    });
  });
  if (JSON.stringify(result) !== JSON.stringify(rows)) {
    throw new Error("Missing rows");
  }
  if (starts.join(",") !== "0,200,400,503") {
    throw new Error("Incorrect page offsets");
  }
});

Deno.test("rejects an export if a later page fails", async () => {
  try {
    await readExportPages((start) =>
      Promise.resolve(
        start === 0
          ? { data: [{ id: 0 }], error: null }
          : { data: null, error: { details: "private query detail" } },
      )
    );
  } catch (error) {
    if (
      error instanceof Error &&
      error.message === "An export section could not be read"
    ) return;
    throw error;
  }
  throw new Error("An incomplete export was accepted");
});

Deno.test("a missing optional profile is distinct from a failed profile query", () => {
  if (requireExportResult({ data: null, error: null }) !== null) {
    throw new Error("Unexpected profile");
  }
  try {
    requireExportResult({ data: null, error: { code: "fixture-db-error" } });
  } catch (error) {
    if (
      error instanceof Error &&
      error.message === "An export section could not be read"
    ) return;
    throw error;
  }
  throw new Error("The failed profile query was accepted");
});
