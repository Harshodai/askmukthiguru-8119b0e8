// Privacy-contract tests for the Edge export (scope, completeness, erasure race).
//
// FIXTURE-BACKED, NOT HOSTED PROOF: every test here uses an in-memory fake of
// the supabase-js query builder. It proves the handler issues the right
// filters, reads every page, reports counts honestly and fails closed. It does
// NOT prove PostgREST row caps, RLS policies, GRANTs or real Auth behaviour;
// those need a real local Supabase run (see report).
import type { createClient } from "https://esm.sh/@supabase/supabase-js@2.45.0";
import { exportMyData } from "./handler.ts";

type Row = Record<string, unknown>;

function assert(cond: unknown, msg: string): asserts cond {
  if (!cond) throw new Error(msg);
}
function assertEq<T>(actual: T, expected: T, msg: string): void {
  const a = JSON.stringify(actual), e = JSON.stringify(expected);
  if (a !== e) throw new Error(`${msg}: expected ${e}, got ${a}`);
}

interface Fixture {
  userId: string;
  tenant?: string; // app_metadata.tenant_id of the verified JWT user
  tables: Record<string, Row[]>;
  rowCap?: number; // simulates PostgREST max-rows: pages are silently shortened
  countOverride?: Record<string, number | null>; // null = no count returned
  onRange?: (table: string, tables: Record<string, Row[]>) => void;
  userGoneAfterCalls?: number; // getUser() stops resolving after N calls
  vaultResponse?: { status: number; body: unknown };
}

function makeFake(fx: Fixture) {
  const filters: Array<{ table: string; eq: Array<[string, unknown]> }> = [];
  let getUserCalls = 0;
  const client = {
    auth: {
      getUser() {
        getUserCalls++;
        if (fx.userGoneAfterCalls !== undefined && getUserCalls > fx.userGoneAfterCalls) {
          return Promise.resolve({ data: { user: null }, error: { message: "User not found" } });
        }
        return Promise.resolve({
          data: {
            user: {
              id: fx.userId,
              email: "seeker@example.test",
              app_metadata: fx.tenant ? { tenant_id: fx.tenant } : {},
            },
          },
          error: null,
        });
      },
    },
    rpc(_fn: string) {
      return {
        order() { return this; },
        range() { return Promise.resolve({ data: [], error: null }); },
      };
    },
    from(table: string) {
      const eq: Array<[string, unknown]> = [];
      filters.push({ table, eq });
      let wantCount = false;
      const matching = () =>
        (fx.tables[table] ?? []).filter((row) => eq.every(([c, v]) => row[c] === v));
      return {
        select(_cols: string, opts?: { count?: string }) {
          wantCount = opts?.count === "exact";
          return this;
        },
        eq(c: string, v: unknown) { eq.push([c, v]); return this; },
        in() { return this; },
        order() { return this; },
        maybeSingle() {
          if (table === "restore_serving_fence") {
            return Promise.resolve({ data: { state: "clear" }, error: null });
          }
          return Promise.resolve({ data: matching()[0] ?? null, error: null });
        },
        range(start: number, end: number) {
          fx.onRange?.(table, fx.tables);
          const all = matching();
          const size = Math.min(end - start + 1, fx.rowCap ?? Infinity);
          const override = fx.countOverride?.[table];
          const count = !wantCount || override === null ? undefined : (override ?? all.length);
          return Promise.resolve({ data: all.slice(start, start + size), error: null, count });
        },
      };
    },
  };
  return {
    createClient: (() => client) as unknown as typeof createClient,
    fetch: (() => Promise.resolve(new Response(JSON.stringify(fx.vaultResponse?.body ?? {}), {
      status: fx.vaultResponse?.status ?? 404,
      headers: { "Content-Type": "application/json" },
    }))) as unknown as typeof fetch,
    filters,
    getUserCalls: () => getUserCalls,
  };
}

function call(fake: ReturnType<typeof makeFake>, init: RequestInit = {}, vault = false) {
  return exportMyData(
    new Request("https://edge.test/export-my-data", {
      method: "POST",
      headers: { Authorization: "Bearer valid-jwt" },
      ...init,
    }),
    {
      createClient: fake.createClient,
      serviceRoleKey: "svc",
      supabaseUrl: "https://supabase.test",
      supabaseAnonKey: "anon",
      ...(vault ? { vaultExportUrl: "https://backend.test/api/brain/export", fetch: fake.fetch } : {}),
    },
  );
}

const base = (): Record<string, Row[]> => ({
  profiles: [{ id: "u1", full_name: "One" }],
});

Deno.test("vault export: owner-unlocked backend payload is included without key material", async () => {
  const fake = makeFake({
    userId: "u1",
    tables: base(),
    vaultResponse: {
      status: 200,
      body: { nodes: [{ id: "n1", text: "private teaching" }], edges: [], export_complete: true },
    },
  });
  const p = await (await call(fake, {}, true)).json();
  assertEq(p.vault_export_status, "included", "vault status");
  assertEq(p.vault_export_complete, true, "vault completeness");
  assertEq(p.second_brain_vault.nodes[0].text, "private teaching", "vault node included");
  assert(!JSON.stringify(p).includes("wrapped_dek"), "wrapped key material excluded");
});

Deno.test("vault export: locked backend is explicit and fails closed", async () => {
  const fake = makeFake({ userId: "u1", tables: base(), vaultResponse: { status: 403, body: { error: "vault_locked" } } });
  const p = await (await call(fake, {}, true)).json();
  assertEq(p.vault_export_status, "locked", "locked vault status");
  assertEq(p.second_brain_vault, null, "locked vault has no readable data");
  assertEq(p.vault_export_complete, false, "locked vault is incomplete");
});

Deno.test("vault export: forbidden key fields invalidate the response", async () => {
  const fake = makeFake({
    userId: "u1",
    tables: base(),
    vaultResponse: { status: 200, body: { nodes: [], wrapped_dek: "must-not-escape" } },
  });
  const p = await (await call(fake, {}, true)).json();
  assertEq(p.vault_export_status, "unavailable", "unsafe vault status");
  assertEq(p.second_brain_vault, null, "unsafe vault is withheld");
});

Deno.test("outbox export: only the owner's message and answer are projected", async () => {
  const tables = base();
  tables.memory_outbox = [
    { id: "one", user_id: "u1", tenant_id: "t1", payload: { user_message: "question", assistant_answer: "answer", whatsapp_session: "secret", prior_messages: ["unreviewed"] } },
    { id: "two", user_id: "u2", tenant_id: "t1", payload: { user_message: "foreign" } },
  ];
  const p = await (await call(makeFake({ userId: "u1", tables }))).json();
  assertEq(p.memory_outbox.length, 1, "only owner rows");
  assertEq(p.memory_outbox[0].user_message, "question", "message included");
  assertEq(p.memory_outbox[0].assistant_answer, "answer", "answer included");
  assert(!JSON.stringify(p.memory_outbox).includes("secret"), "channel identifier excluded");
  assert(!JSON.stringify(p.memory_outbox).includes("unreviewed"), "other payload fields excluded");
});

Deno.test("extraction export: owner scope and payload allowlist", async () => {
  const tables = base();
  tables.pending_extractions = [
    { id: "one", user_id: "u1", tenant_id: "t1", payload: { user_message: "question", assistant_message: "answer", conversation_id: "c1", secret: "private-token" } },
    { id: "two", user_id: "u2", tenant_id: "t1", payload: { user_message: "foreign" } },
  ];
  const p = await (await call(makeFake({ userId: "u1", tables }))).json();
  assertEq(p.pending_extractions.length, 1, "only owner rows");
  assertEq(p.pending_extractions[0].user_message, "question", "message included");
  assertEq(p.pending_extractions[0].assistant_message, "answer", "answer included");
  assertEq(p.pending_extractions[0].conversation_id, "c1", "conversation included");
  assert(!JSON.stringify(p.pending_extractions).includes("private-token"), "unreviewed fields excluded");
});

Deno.test("scope: identity and tenant come from the verified JWT, never the request body", async () => {
  const tables = base();
  const ids = ["canonical_memories", "canonical_memory_events", "memory_consent_receipts",
    "learning_path_progress", "seeker_comprehension_signals"];
  for (const t of ids) {
    tables[t] = [
      { id: `${t}-own`, user_id: "u1", tenant_id: "acme" },
      { id: `${t}-other-tenant`, user_id: "u1", tenant_id: "other" },
      { id: `${t}-other-user`, user_id: "u2", tenant_id: "acme" },
    ];
  }
  const fake = makeFake({ userId: "u1", tenant: "acme", tables });
  const res = await call(fake, {
    body: JSON.stringify({ user_id: "u2", tenant_id: "other" }), // hostile body
  });
  assertEq(res.status, 200, "status");
  const p = await res.json();
  assertEq(p.user.id, "u1", "user from JWT");
  assertEq(p.tenant_scope, "all_tenants", "account-wide DSAR export");
  assertEq(p.jwt_tenant, "acme", "tenant from JWT app_metadata");
  const sections: Record<string, string> = {
    canonical_memories: "canonical_memories", canonical_memory_events: "canonical_memory_events",
    memory_consent_receipts: "memory_consent_receipts", learning_path_progress: "learning_path_progress",
    seeker_comprehension_signals: "seeker_comprehension_signals",
  };
  for (const [key, t] of Object.entries(sections)) {
    assertEq(p[key].map((r: Row) => r.id).sort(), [`${t}-other-tenant`, `${t}-own`], `${key}: own rows from every tenant, never another user`);
    assert(
      fake.filters.some((f) => f.table === t &&
        f.eq.some(([c, v]) => c === "user_id" && v === "u1") &&
        !f.eq.some(([c]) => c === "tenant_id")),
      `${t} queried by user_id across all tenants`,
    );
  }
  // Account profile is keyed by user id only (same as the Python path).
  assert(fake.filters.some((f) => f.table === "profiles" && f.eq.some(([c, v]) => c === "id" && v === "u1")),
    "profile filtered by JWT user id");
});

Deno.test("scope: missing app_metadata tenant falls back to 'default'", async () => {
  const tables = base();
  tables.canonical_memories = [{ id: "m1", user_id: "u1", tenant_id: "default" }];
  const res = await call(makeFake({ userId: "u1", tables }));
  const p = await res.json();
  assertEq(p.jwt_tenant, "default", "default tenant");
  assertEq(p.canonical_memories.length, 1, "default-tenant row exported");
});

Deno.test("pagination: capped pages are fully drained and completeness is disclosed", async () => {
  const tables = base();
  tables.canonical_memories = Array.from({ length: 7 }, (_, i) => ({ id: `m${i}`, user_id: "u1", tenant_id: "default" }));
  const fake = makeFake({ userId: "u1", tables, rowCap: 3 }); // server shortens every page
  const p = await (await call(fake)).json();
  assertEq(p.canonical_memories.length, 7, "no silent truncation at the server row cap");
  assertEq(p.section_completeness.canonical_memories, { returned: 7, total_count: 7, complete: true }, "exact count matches");
  assertEq(p.snapshot_consistent, false, "no transactional snapshot is disclosed");
  assertEq(p.export_complete, false, "unreconciled stores must not be reported as a complete account export");
  assert(typeof p.completeness_limitation === "string", "coverage limitation is disclosed");
});

Deno.test("completeness: unknown count is null (not 'complete'); mismatch is false; export_complete requires proof", async () => {
  const tables = base();
  tables.canonical_memories = [{ id: "m1", user_id: "u1", tenant_id: "default" }];
  tables.guru_memories = [{ id: "g1", user_id: "u1" }];

  const unknown = await (await call(makeFake({ userId: "u1", tables, countOverride: { canonical_memories: null } }))).json();
  assertEq(unknown.section_completeness.canonical_memories, { returned: 1, total_count: null, complete: null }, "unknown count");
  assertEq(unknown.export_complete, false, "unknown count => export_complete false");
  assertEq(unknown.section_counts_match, false, "unknown count => section counts do not match");

  const mismatch = await (await call(makeFake({ userId: "u1", tables, countOverride: { guru_memories: 5 } }))).json();
  assertEq(mismatch.section_completeness.guru_memories, { returned: 1, total_count: 5, complete: false }, "count mismatch");
  assertEq(mismatch.export_complete, false, "mismatch => export_complete false");
  assertEq(mismatch.section_counts_match, false, "mismatch => section counts do not match");
});

Deno.test("erasure race: an existing account-erasure receipt withholds the export", async () => {
  const tables = base();
  tables.canonical_memories = [{ id: "m1", user_id: "u1", tenant_id: "default" }];
  tables.memory_deletion_receipts = [{ id: "r1", user_id: "u1", tenant_id: "*" }];
  const res = await call(makeFake({ userId: "u1", tables }));
  assertEq(res.status, 503, "withheld");
  assert(!(await res.text()).includes("m1"), "no personal data in the error body");
});

Deno.test("erasure race: a receipt that lands mid-export discards already-read data", async () => {
  const tables = base();
  tables.canonical_memories = [{ id: "m1", user_id: "u1", tenant_id: "default" }];
  tables.memory_deletion_receipts = [];
  const fake = makeFake({
    userId: "u1", tables,
    onRange: (t, tbl) => {
      if (t === "canonical_memories") tbl.memory_deletion_receipts.push({ id: "r1", user_id: "u1", tenant_id: "*" });
    },
  });
  const res = await call(fake);
  assertEq(res.status, 503, "withheld after mid-export erasure");
  assert(!(await res.text()).includes("m1"), "no partial data");
});

Deno.test("erasure race: another user's receipt does not affect this export", async () => {
  const tables = base();
  tables.canonical_memories = [{ id: "m1", user_id: "u1", tenant_id: "default" }];
  tables.memory_deletion_receipts = [{ id: "r9", user_id: "u2", tenant_id: "*" }];
  const res = await call(makeFake({ userId: "u1", tables }));
  assertEq(res.status, 200, "unaffected");
});

Deno.test("erasure race: account profile deleted mid-export withholds the export", async () => {
  const tables = base();
  const fake = makeFake({
    userId: "u1", tables,
    onRange: (t, tbl) => { if (t === "conversations") tbl.profiles = []; },
  });
  assertEq((await call(fake)).status, 503, "profile vanished");
});

Deno.test("erasure race: Auth user no longer resolving at delivery withholds the export", async () => {
  const fake = makeFake({ userId: "u1", tables: base(), userGoneAfterCalls: 1 });
  assertEq((await call(fake)).status, 503, "auth user gone");
  assert(fake.getUserCalls() >= 2, "identity re-verified at delivery");
});
