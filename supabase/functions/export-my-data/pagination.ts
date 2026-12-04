type ExportResult<T> = { data: T | null; error: unknown };

export function requireExportResult<T>(result: ExportResult<T>): T | null {
  if (result.error) throw new Error("An export section could not be read");
  return result.data;
}

export async function readExportPages<T>(
  read: (start: number, end: number) => PromiseLike<ExportResult<T[]>>,
): Promise<T[]> {
  const pageSize = 500;
  const output: T[] = [];
  for (let start = 0;;) {
    const page = requireExportResult(await read(start, start + pageSize - 1));
    if (!Array.isArray(page)) {
      throw new Error("An export section returned invalid data");
    }
    if (page.length === 0) return output;
    for (const row of page) output.push(row);
    start += page.length;
  }
}
