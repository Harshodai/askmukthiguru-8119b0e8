// Export-my-data — returns all rows the caller owns as a JSON download.
// GDPR/DPDP data subject access right.
import { createClient } from "https://esm.sh/@supabase/supabase-js@2.45.0";
import { resolveAllowOrigin } from "../_shared/cors.ts";
import { exactCount, type PageReport, readExportPages, requireExportResult } from "./pagination.ts";

const NOT_EXPORTED_SECTIONS = [
  { section: "push_subscriptions", reason: "Contains push delivery endpoints and authentication keys." },
  { section: "push_devices", reason: "Contains device push tokens used as delivery credentials." },
  { section: "assistant_invite_codes", reason: "Invitation codes grant access and are treated as credentials." },
  { section: "chat_response_internal_scoring", reason: "Only caller-linked response text, citations, and timestamps are exported; internal evaluator scores, flags, confidence, and reasoning are excluded." },
  { section: "memory_outbox_other_payload_fields", reason: "Only message and answer text are included; other queue payload fields and worker state are excluded." },
  { section: "pending_extractions_other_payload_fields", reason: "Only message and answer text and their conversation reference are included; other extraction payload fields and worker state are excluded." },
  { section: "whatsapp_link_challenges", reason: "Contains short-lived account-link tokens and raw contact details." },
];

// Only keep user-token reads for relations whose authenticated SELECT grant
// and owner RLS policy are established by repository migrations. Other
// service-scoped sections are explicitly unavailable without the service key:
// an RLS-filtered empty result cannot prove that the relation was empty.
const AUTHENTICATED_OWNER_READ_EXPORT_SECTIONS = new Set([
  "feedback_events",
  "memory_deletion_receipts",
  "notes",
]);

function readOptionalEnv(name: string): string {
  try {
    if (typeof Deno !== "undefined" && Deno.permissions?.querySync) {
      const status = Deno.permissions.querySync({ name: "env", variable: name });
      if (status.state !== "granted") return "";
    }
    return Deno.env.get(name) ?? "";
  } catch {
    return "";
  }
}

async function readServiceScopedExportPages<T>(
  sectionName: string,
  hasServiceRoleKey: boolean,
  omittedSections: string[],
  read: (
    start: number,
    end: number,
  ) => PromiseLike<{ data: T[] | null; error: { code?: string; message?: string } | null; count?: number | null }>,
  report?: PageReport,
): Promise<T[] | null> {
  if (hasServiceRoleKey) {
    return readExportPages(read, report);
  }
  if (!AUTHENTICATED_OWNER_READ_EXPORT_SECTIONS.has(sectionName)) {
    omittedSections.push(sectionName);
    return null;
  }
  const pageSize = 500;
  const output: T[] = [];
  let count: number | null = null;
  for (let start = 0;;) {
    const result = await read(start, start + pageSize - 1);
    if (start === 0) count = exactCount(result.count);
    if (result.error) {
      const code = String(result.error.code ?? "");
      if (code === "42501" || code === "42P01" || code === "PGRST205") {
        omittedSections.push(sectionName);
        return null;
      }
      throw new Error("An export section could not be read");
    }
    if (!Array.isArray(result.data)) {
      throw new Error("An export section returned invalid data");
    }
    if (result.data.length === 0) {
      report?.({ returned: output.length, count });
      return output;
    }
    for (const row of result.data) output.push(row);
    start += result.data.length;
  }
}

export interface ExportMyDataDeps {
  createClient?: typeof createClient;
  fetch?: typeof fetch;
  serviceRoleKey?: string;
  supabaseUrl?: string;
  supabaseAnonKey?: string;
  vaultExportUrl?: string;
  resolveAllowOrigin?: (req: Request) => string;
}

type VaultExportResult =
  | { status: "included"; data: Record<string, unknown> }
  | { status: "locked" | "unavailable" | "not_configured"; data: null };

function safeVaultExportUrl(value: string): string | null {
  try {
    const url = new URL(value);
    if (url.protocol === "https:") return url.toString();
    if (url.protocol === "http:" && (url.hostname === "127.0.0.1" || url.hostname === "localhost")) {
      return url.toString();
    }
  } catch {
    // Invalid configuration is handled as unavailable, never as a direct fetch.
  }
  return null;
}

async function readOwnerVaultExport(
  req: Request,
  deps: ExportMyDataDeps | undefined,
): Promise<VaultExportResult> {
  const configured = typeof deps?.vaultExportUrl === "string"
    ? deps.vaultExportUrl
    : readOptionalEnv("SECOND_BRAIN_EXPORT_URL");
  if (!configured) return { status: "not_configured", data: null };
  const endpoint = safeVaultExportUrl(configured);
  const authorization = req.headers.get("Authorization");
  if (!endpoint || !authorization) return { status: "unavailable", data: null };
  const fetchImpl = typeof deps?.fetch === "function" ? deps.fetch : fetch;
  try {
    const response = await fetchImpl(endpoint, {
      method: "GET",
      redirect: "error",
      signal: AbortSignal.timeout(10_000),
      headers: {
        Authorization: authorization,
        ...(req.headers.get("X-Brain-Unlock")
          ? { "X-Brain-Unlock": req.headers.get("X-Brain-Unlock") as string }
          : {}),
      },
    });
    if (response.status === 403) return { status: "locked", data: null };
    if (!response.ok) return { status: "unavailable", data: null };
    const data: unknown = await response.json();
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      return { status: "unavailable", data: null };
    }
    const serialized = JSON.stringify(data);
    if (serialized.includes("wrapped_dek") || serialized.includes("dek_wrapped") || serialized.includes('"kek"')) {
      console.error("[export-my-data] Vault export contained forbidden key material");
      return { status: "unavailable", data: null };
    }
    return { status: "included", data: data as Record<string, unknown> };
  } catch {
    return { status: "unavailable", data: null };
  }
}

function resolveCorsOrigin(
  req: Request,
  customResolver?: (req: Request) => string,
): string {
  if (customResolver) return customResolver(req);
  try {
    if (typeof Deno !== "undefined" && Deno.permissions?.querySync) {
      const status = Deno.permissions.querySync({
        name: "env",
        variable: "ALLOWED_ORIGINS",
      });
      if (status.state !== "granted") return "*";
    }
    return resolveAllowOrigin(req);
  } catch {
    return "*";
  }
}

export function exportMyData(req: Request): Promise<Response>;
export function exportMyData(
  req: Request,
  deps: ExportMyDataDeps,
): Promise<Response>;
export async function exportMyData(
  req: Request,
  deps?: ExportMyDataDeps,
): Promise<Response> {
  const safeDeps =
    deps && typeof deps === "object" && !("remoteAddr" in deps)
      ? deps
      : undefined;
  const makeClient =
    typeof safeDeps?.createClient === "function"
      ? safeDeps.createClient
      : createClient;
  const corsHeaders = {
    "Access-Control-Allow-Origin": resolveCorsOrigin(
      req,
      typeof safeDeps?.resolveAllowOrigin === "function"
        ? safeDeps.resolveAllowOrigin
        : undefined,
    ),
    "Access-Control-Allow-Headers":
      "authorization, x-client-info, apikey, content-type, x-brain-unlock",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Cache-Control": "private, no-store",
  };
  if (req.method === "OPTIONS") {
    return new Response("ok", { headers: corsHeaders });
  }

  if (req.method !== "GET" && req.method !== "POST") {
    return new Response(null, {
      status: 405,
      headers: { ...corsHeaders, Allow: "GET, POST, OPTIONS" },
    });
  }

  try {
    const authHeader = req.headers.get("Authorization");
    if (!authHeader) {
      return new Response(
        JSON.stringify({ error: "Missing Authorization header" }),
        {
          status: 401,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        },
      );
    }

    const supabaseUrl =
      typeof safeDeps?.supabaseUrl === "string"
        ? safeDeps.supabaseUrl
        : readOptionalEnv("SUPABASE_URL");
    const supabaseAnonKey =
      typeof safeDeps?.supabaseAnonKey === "string"
        ? safeDeps.supabaseAnonKey
        : readOptionalEnv("SUPABASE_ANON_KEY");
    const supabase = makeClient(
      supabaseUrl,
      supabaseAnonKey,
      { global: { headers: { Authorization: authHeader } } },
    );

    const { data: userRes, error: userErr } = await supabase.auth.getUser();
    if (userErr || !userRes.user) {
      return new Response(JSON.stringify({ error: "Invalid session" }), {
        status: 401,
        headers: { ...corsHeaders, "Content-Type": "application/json" },
      });
    }
    const userId = userRes.user.id;
    // Tenant comes from the Auth-verified user (server-set app_metadata), the
    // same source order as the Python path's get_tenant_id_from_user; the
    // request body/query/headers are never read for identity or scope.
    const rawTenant = (userRes.user as { app_metadata?: { tenant_id?: unknown } }).app_metadata?.tenant_id;
    const tenantId = typeof rawTenant === "string" && rawTenant.trim() ? rawTenant.trim() : "default";
    const serviceRoleKey =
      typeof safeDeps?.serviceRoleKey === "string"
        ? safeDeps.serviceRoleKey
        : readOptionalEnv("SUPABASE_SERVICE_ROLE_KEY");
    const hasServiceRoleKey = Boolean(serviceRoleKey);
    const unavailable = () => new Response(
      JSON.stringify({ error: "Personal data export is temporarily unavailable." }),
      { status: 503, headers: { ...corsHeaders, "Content-Type": "application/json" } },
    );
    const ownerScopedClient = serviceRoleKey
      ? makeClient(supabaseUrl, serviceRoleKey, { auth: { persistSession: false } })
      : supabase;
    const fenceClear = async (): Promise<boolean> => {
      try {
        if (!hasServiceRoleKey) {
          const { data, error } = await supabase.rpc("personal_data_serving_allowed");
          return !error && data === true;
        }
        const { data, error } = await ownerScopedClient
          .from("restore_serving_fence").select("state").eq("singleton", true).maybeSingle();
        return !error && data?.state === "clear";
      } catch {
        return false;
      }
    };
    if (!await fenceClear()) return unavailable();
    const omittedServiceRoleSections: string[] = [];

    // Whole-account erasure writes a memory_deletion_receipts row with
    // tenant_id='*' last (same contract as backend /memory/export). Filtering
    // on user_id keeps another user's receipt from affecting this export. A
    // read error propagates to the generic 500: we never guess "no receipt".
    const accountErasureReceiptExists = async (): Promise<boolean> => {
      const result = await ownerScopedClient.from("memory_deletion_receipts")
        .select("id").eq("user_id", userId).eq("tenant_id", "*").order("id").range(0, 0);
      if (result.error) throw new Error("Erasure state could not be read");
      return Array.isArray(result.data) && result.data.length > 0;
    };
    if (await accountErasureReceiptExists()) return unavailable();

    // Per-section completeness, accumulated across batches (chat_responses and
    // study_notebook_items read in several .in() batches). total_count stays
    // null if any batch lacked a trustworthy exact count.
    const tally = new Map<string, { returned: number; total: number | null }>();
    const track = (name: string): PageReport => ({ returned, count }) => {
      const prev = tally.get(name);
      tally.set(name, {
        returned: (prev?.returned ?? 0) + returned,
        total: count === null || (prev && prev.total === null) ? null : (prev?.total ?? 0) + count,
      });
    };
    const readSection = <T>(
      name: string,
      read: Parameters<typeof readServiceScopedExportPages<T>>[3],
    ) => readServiceScopedExportPages<T>(name, hasServiceRoleKey, omittedServiceRoleSections, read, track(name));

    const [
      profile,
      userProfiles,
      conversations,
      messages,
      sessions,
      roles,
      canonicalMemories,
      guruMemories,
      memoryConsentReceipts,
      seekerComprehensionSignals,
      learningPathProgress,
      studyNotebooks,
      userEpisodes,
      notes,
      feedbackEvents,
      guruSessionSummaries,
      chatSessions,
      userHealingProgress,
      userCourseProgress,
      userStreaks,
      userRetentionCards,
      retentionEvents,
      exitSurveys,
      saveOffers,
      cancellations,
      guruCoreMemory,
      conversationMemories,
      userPersonas,
      userSceneBlocks,
      userSkills,
      canonicalMemoryEvents,
      memoryAuditEvents,
      canonicalMemorySnapshots,
      memoryCompactionSnapshots,
      memoryDeletionReceipts,
      whatsappAccountLinks,
      chatQueries,
      assistantAccess,
      assistants,
      memoryOutbox,
      pendingExtractions,
    ] = await Promise.all([
      supabase.from("profiles").select("*").eq("id", userId).maybeSingle().then(
        requireExportResult,
      ),
      readExportPages((start, end) =>
        supabase.from("user_profiles").select("*", { count: "exact" }).eq("user_id", userId).order(
          "user_id",
        ).range(start, end), track("user_profiles")
      ),
      readExportPages((start, end) =>
        supabase.from("conversations").select("*", { count: "exact" }).eq("user_id", userId).order(
          "id",
        ).range(start, end), track("conversations")
      ),
      readExportPages((start, end) =>
        supabase.from("chat_messages").select("*, conversations!inner(user_id)", { count: "exact" })
          .eq("conversations.user_id", userId).order("id").range(start, end), track("chat_messages")
      ),
      readExportPages((start, end) =>
        supabase.from("meditation_sessions").select("*", { count: "exact" }).eq("user_id", userId)
          .order("id").range(start, end), track("meditation_sessions")
      ),
      readExportPages((start, end) =>
        // Why exact count: without it `roles` always reports total_count=null, so
        // section_completeness can never be complete=true and export_complete is
        // permanently false for every account (found by the real Settings journey).
        supabase.rpc("export_own_account_roles", undefined, { count: "exact" }).order(
          "role",
        ).range(start, end), track("roles")
      ),
      readExportPages((start, end) =>
        supabase.from("canonical_memories").select("*", { count: "exact" }).eq("user_id", userId)
          .order("id").range(start, end), track("canonical_memories")
      ),
      readExportPages((start, end) =>
        supabase.from("guru_memories").select("*", { count: "exact" }).eq("user_id", userId).order(
          "id",
        ).range(start, end), track("guru_memories")
      ),
      readSection("memory_consent_receipts", (start, end) =>
          ownerScopedClient.from("memory_consent_receipts").select("*", { count: "exact" }).eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readSection("seeker_comprehension_signals", (start, end) =>
          ownerScopedClient.from("seeker_comprehension_signals").select("*", { count: "exact" }).eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readSection("learning_path_progress", (start, end) =>
          ownerScopedClient.from("learning_path_progress").select("*", { count: "exact" }).eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readSection("study_notebooks", (start, end) =>
          ownerScopedClient.from("study_notebooks").select("*", { count: "exact" }).eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readSection("user_episodes", (start, end) =>
          ownerScopedClient.from("user_episodes").select("*", { count: "exact" }).eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readSection("notes", (start, end) =>
        ownerScopedClient.from("notes").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("feedback_events", (start, end) =>
        ownerScopedClient.from("feedback_events").select("id,user_id,query_id,rating,comment,query_text,answer_text,feedback_text,created_at", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("guru_session_summaries", (start, end) =>
        ownerScopedClient.from("guru_session_summaries").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("chat_sessions", (start, end) =>
        ownerScopedClient.from("chat_sessions").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("user_healing_progress", (start, end) =>
        ownerScopedClient.from("user_healing_progress").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("user_course_progress", (start, end) =>
        ownerScopedClient.from("user_course_progress").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("user_streaks", (start, end) =>
        ownerScopedClient.from("user_streaks").select("*", { count: "exact" }).eq("user_id", userId).order("user_id").range(start, end)),
      readSection("user_retention_cards", (start, end) =>
        ownerScopedClient.from("user_retention_cards").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("retention_events", (start, end) =>
        ownerScopedClient.from("retention_events").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("exit_surveys", (start, end) =>
        ownerScopedClient.from("exit_surveys").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("save_offers", (start, end) =>
        ownerScopedClient.from("save_offers").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("cancellations", (start, end) =>
        ownerScopedClient.from("cancellations").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("guru_core_memory", (start, end) =>
        ownerScopedClient.from("guru_core_memory").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("conversation_memories", (start, end) =>
        ownerScopedClient.from("conversation_memories").select("*", { count: "exact" }).eq("user_id", userId).order("session_id").range(start, end)),
      readSection("user_personas", (start, end) =>
        ownerScopedClient.from("user_personas").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("user_scene_blocks", (start, end) =>
        ownerScopedClient.from("user_scene_blocks").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("user_skills", (start, end) =>
        ownerScopedClient.from("user_skills").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("canonical_memory_events", (start, end) =>
        ownerScopedClient.from("canonical_memory_events").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("memory_audit_events", (start, end) =>
        ownerScopedClient.from("memory_audit_events").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("canonical_memory_compaction_snapshots", (start, end) =>
        ownerScopedClient.from("canonical_memory_compaction_snapshots").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("memory_compaction_snapshots", (start, end) =>
        ownerScopedClient.from("memory_compaction_snapshots").select("*", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("memory_deletion_receipts", (start, end) =>
        ownerScopedClient.from("memory_deletion_receipts").select("id,user_id,deleted_at,status", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("whatsapp_account_links", (start, end) =>
        ownerScopedClient.from("whatsapp_account_links").select("id,user_id,tenant_id,phone_number_masked,status,sync_history_consent,memory_write_consent,linked_at,revoked_at,created_at,updated_at", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("chat_queries", (start, end) =>
        ownerScopedClient.from("chat_queries").select("id,user_id,query_text,created_at", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("assistant_access", (start, end) =>
        ownerScopedClient.from("assistant_access").select("user_id,assistant_id,granted_via,created_at", { count: "exact" }).eq("user_id", userId).order("assistant_id").range(start, end)),
      readSection("assistants", (start, end) =>
        ownerScopedClient.from("assistants").select("id,created_by,name,description,avatar_url,system_prompt,starter_questions,knowledge_tags,visibility,created_at,updated_at", { count: "exact" }).eq("created_by", userId).order("id").range(start, end)),
      readSection("memory_outbox", (start, end) =>
        ownerScopedClient.from("memory_outbox").select("id,user_id,tenant_id,session_id,payload,created_at", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
      readSection("pending_extractions", (start, end) =>
        ownerScopedClient.from("pending_extractions").select("id,user_id,tenant_id,payload,created_at", { count: "exact" }).eq("user_id", userId).order("id").range(start, end)),
    ]);

    // chat_responses has no user_id column. Its owner scope is the set of
    // query IDs just read from chat_queries for this authenticated user. Read
    // only that set and project the user-facing response fields; never expose
    // evaluator scores, confidence, flags, or judge reasoning.
    let chatResponses: Array<Record<string, unknown>> | null = [];
    if (!hasServiceRoleKey || chatQueries === null) {
      omittedServiceRoleSections.push("chat_responses");
      chatResponses = null;
    } else {
      const queryIds = Array.from(new Set(chatQueries
        .map((row) => (row as { id?: unknown } | null)?.id)
        .filter((id): id is string => typeof id === "string" && id.length > 0)));
      for (let i = 0; i < queryIds.length; i += 200) {
        const batch = queryIds.slice(i, i + 200);
        const rows = await readSection("chat_responses", (start, end) => ownerScopedClient.from("chat_responses")
            .select("id,query_id,response_text,citations,created_at", { count: "exact" })
            .in("query_id", batch)
            .order("query_id")
            .order("created_at")
            .order("id")
            .range(start, end),
        );
        if (rows === null) {
          chatResponses = null;
          break;
        }
        chatResponses.push(...rows);
      }
    }

    let studyNotebookItems: unknown[] | null = [];
    if (studyNotebooks === null) {
      if (!hasServiceRoleKey) {
        omittedServiceRoleSections.push("study_notebook_items");
        studyNotebookItems = null;
      }
    } else if (studyNotebooks.length > 0) {
      const notebookIds = studyNotebooks
        .map((row) => String((row as { id?: unknown })?.id ?? ""))
        .filter(Boolean);
      const collectedItems: unknown[] = [];
      for (let i = 0; i < notebookIds.length; i += 200) {
        const batch = notebookIds.slice(i, i + 200);
        const batchRows = await readSection("study_notebook_items", (start, end) =>
            ownerScopedClient
              .from("study_notebook_items")
              .select("*", { count: "exact" })
              .in("notebook_id", batch)
              .order("id")
              .range(start, end),
        );
        if (batchRows === null) {
          studyNotebookItems = null;
          break;
        }
        collectedItems.push(...batchRows);
      }
      if (studyNotebookItems !== null) {
        studyNotebookItems = collectedItems;
      }
    }

    const uniqueOmitted = Array.from(new Set(omittedServiceRoleSections)).sort();
    const vaultExport = await readOwnerVaultExport(req, safeDeps);

    // Per-section completeness. complete=null means the database gave no
    // trustworthy exact count (not "complete"); complete=false means the
    // count differs from what we returned (rows changed mid-export).
    const sectionCompleteness: Record<string, { returned: number; total_count: number | null; complete: boolean | null }> = {};
    for (const [name, { returned, total }] of [...tally.entries()].sort(([a], [b]) => a.localeCompare(b))) {
      sectionCompleteness[name] = { returned, total_count: total, complete: total === null ? null : total === returned };
    }
    const sectionCountsMatch = uniqueOmitted.length === 0 &&
      Object.values(sectionCompleteness).every((c) => c.complete === true);

    const payload = {
      exported_at: new Date().toISOString(),
      // Sections are separate PostgREST reads, not one DB snapshot (same
      // disclosure as the Python export). Do not flip without a real
      // REPEATABLE READ snapshot (e.g. an RPC).
      snapshot_consistent: false,
      // Count agreement only describes queried sections, and concurrent changes
      // can still evade it. Other personal-data planes have not been reconciled.
      section_counts_match: sectionCountsMatch,
      export_complete: false,
      completeness_limitation: "Queried section counts are not a snapshot; other personal-data stores are not included or fully reconciled.",
      vault_export_status: vaultExport.status,
      vault_export_complete: vaultExport.status === "included" && vaultExport.data.export_complete === true,
      second_brain_vault: vaultExport.data,
      // Settings export is the account-wide data-access request: it returns the
      // user's rows from every tenant (owner-side decision 2026-12-05, Claude lead:
      // narrowing to the JWT tenant would silently omit data the user holds
      // elsewhere). The Python /memory/export stays tenant-scoped by design.
      tenant_scope: "all_tenants",
      jwt_tenant: tenantId,
      section_completeness: sectionCompleteness,
      memory_outbox: memoryOutbox?.map((row) => {
        const entry = row as Record<string, unknown>;
        const payload = entry.payload && typeof entry.payload === "object" && !Array.isArray(entry.payload)
          ? entry.payload as Record<string, unknown> : {};
        return { id: entry.id, user_id: entry.user_id, tenant_id: entry.tenant_id,
          session_id: entry.session_id, created_at: entry.created_at,
          user_message: typeof payload.user_message === "string" ? payload.user_message : null,
          assistant_answer: typeof payload.assistant_answer === "string" ? payload.assistant_answer : null };
      }) ?? null,
      pending_extractions: pendingExtractions?.map((row) => {
        const entry = row as Record<string, unknown>;
        const payload = entry.payload && typeof entry.payload === "object" && !Array.isArray(entry.payload)
          ? entry.payload as Record<string, unknown> : {};
        return { id: entry.id, user_id: entry.user_id, tenant_id: entry.tenant_id,
          created_at: entry.created_at,
          user_message: typeof payload.user_message === "string" ? payload.user_message : null,
          assistant_message: typeof payload.assistant_message === "string" ? payload.assistant_message : null,
          conversation_id: typeof payload.conversation_id === "string" ? payload.conversation_id : null };
      }) ?? null,
      user: { id: userId, email: userRes.user.email },
      profile,
      user_profiles: userProfiles,
      roles,
      conversations,
      chat_messages: messages,
      canonical_memories: canonicalMemories,
      guru_memories: guruMemories,
      meditation_sessions: sessions,
      memory_consent_receipts: memoryConsentReceipts,
      seeker_comprehension_signals: seekerComprehensionSignals,
      learning_path_progress: learningPathProgress,
      study_notebooks: studyNotebooks,
      study_notebook_items: studyNotebookItems,
      user_episodes: userEpisodes,
      notes,
      feedback_events: feedbackEvents,
      guru_session_summaries: guruSessionSummaries,
      chat_sessions: chatSessions,
      user_healing_progress: userHealingProgress,
      user_course_progress: userCourseProgress,
      user_streaks: userStreaks,
      user_retention_cards: userRetentionCards,
      retention_events: retentionEvents,
      exit_surveys: exitSurveys,
      save_offers: saveOffers,
      cancellations,
      guru_core_memory: guruCoreMemory,
      conversation_memories: conversationMemories,
      user_personas: userPersonas,
      user_scene_blocks: userSceneBlocks,
      user_skills: userSkills,
      canonical_memory_events: canonicalMemoryEvents,
      memory_audit_events: memoryAuditEvents,
      canonical_memory_compaction_snapshots: canonicalMemorySnapshots,
      memory_compaction_snapshots: memoryCompactionSnapshots,
      memory_deletion_receipts: memoryDeletionReceipts,
      whatsapp_account_links: whatsappAccountLinks,
      chat_queries: chatQueries,
      chat_responses: chatResponses,
      assistant_access: assistantAccess,
      assistants,
      not_exported_sections: NOT_EXPORTED_SECTIONS,
      ...(uniqueOmitted.length > 0
        ? { omitted_service_role_sections: uniqueOmitted }
        : {}),
    };

    if (!await fenceClear()) return unavailable();
    // Erasure race: sections are read non-transactionally, so an erasure that
    // finished while we were reading must withhold everything already read.
    // Three independent signals: (1) a persisted account erasure receipt for
    // THIS user, (2) the Auth user no longer resolves, (3) the account profile
    // existed at start but is gone now. Any failure here is an error, never a
    // partial export.
    if (await accountErasureReceiptExists()) return unavailable();
    const { data: stillThere, error: stillThereErr } = await supabase.auth.getUser();
    if (stillThereErr || stillThere?.user?.id !== userId) return unavailable();
    if (profile) {
      const again = await supabase.from("profiles").select("id").eq("id", userId).maybeSingle();
      if (again.error || !again.data) return unavailable();
    }
    return new Response(JSON.stringify(payload, null, 2), {
      headers: {
        ...corsHeaders,
        "Content-Type": "application/json",
        "Content-Disposition":
          `attachment; filename="askmukthiguru-export-${userId}.json"`,
      },
    });
  } catch {
    console.error("[export-my-data] Could not assemble the complete export");
    return new Response(
      JSON.stringify({
        error: "An internal error occurred. Please try again.",
      }),
      {
        status: 500,
        headers: { ...corsHeaders, "Content-Type": "application/json" },
      },
    );
  }
}
