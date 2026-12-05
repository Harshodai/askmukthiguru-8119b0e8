// `count` is PostgREST's exact total for the filter (only present when the
// query asked for { count: "exact" }); it comes from the same response as rows.
type ExportResult<T> = { data: T | null; error: unknown; count?: number | null };

// Reported once per section read so the handler can disclose exact-count vs
// rows-returned (mirrors the Python export's *_total_count / *_complete).
export type PageReport = (info: { returned: number; count: number | null }) => void;

export function exactCount(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;
}

export function requireExportResult<T>(result: ExportResult<T>): T | null {
  if (result.error) throw new Error("An export section could not be read");
  return result.data;
}

export async function readExportPages<T>(
  read: (start: number, end: number) => PromiseLike<ExportResult<T[]>>,
  report?: PageReport,
): Promise<T[]> {
  const pageSize = 500;
  const output: T[] = [];
  let count: number | null = null;
  for (let start = 0;;) {
    const result = await read(start, start + pageSize - 1);
    // Keep the first page's count: a missing count stays null (unknown)
    // rather than being invented from the rows we happened to receive.
    if (start === 0) count = exactCount(result.count);
    const page = requireExportResult(result);
    if (!Array.isArray(page)) {
      throw new Error("An export section returned invalid data");
    }
    if (page.length === 0) {
      report?.({ returned: output.length, count });
      return output;
    }
    for (const row of page) output.push(row);
    start += page.length;
  }
}
