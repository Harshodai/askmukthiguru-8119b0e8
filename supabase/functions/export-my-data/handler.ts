// Export-my-data — returns all rows the caller owns as a JSON download.
// GDPR/DPDP data subject access right.
import { createClient } from "https://esm.sh/@supabase/supabase-js@2.45.0";
import { resolveAllowOrigin } from "../_shared/cors.ts";
import { readExportPages, requireExportResult } from "./pagination.ts";

const NOT_EXPORTED_SECTIONS = [
  { section: "push_subscriptions", reason: "Contains push delivery endpoints and authentication keys." },
  { section: "push_devices", reason: "Contains device push tokens used as delivery credentials." },
  { section: "assistant_invite_codes", reason: "Invitation codes grant access and are treated as credentials." },
  { section: "chat_response_internal_scoring", reason: "Only caller-linked response text, citations, and timestamps are exported; internal evaluator scores, flags, confidence, and reasoning are excluded." },
  { section: "memory_outbox", reason: "Transient queue payloads and worker state are not durable account records." },
  { section: "pending_extractions", reason: "Transient extraction payloads are not durable account records." },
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
  ) => PromiseLike<{ data: T[] | null; error: { code?: string; message?: string } | null }>,
): Promise<T[] | null> {
  if (hasServiceRoleKey) {
    return readExportPages(read);
  }
  if (!AUTHENTICATED_OWNER_READ_EXPORT_SECTIONS.has(sectionName)) {
    omittedSections.push(sectionName);
    return null;
  }
  const pageSize = 500;
  const output: T[] = [];
  for (let start = 0;;) {
    const result = await read(start, start + pageSize - 1);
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
    if (result.data.length === 0) return output;
    for (const row of result.data) output.push(row);
    start += result.data.length;
  }
}

export interface ExportMyDataDeps {
  createClient?: typeof createClient;
  serviceRoleKey?: string;
  supabaseUrl?: string;
  supabaseAnonKey?: string;
  resolveAllowOrigin?: (req: Request) => string;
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
      "authorization, x-client-info, apikey, content-type",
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
    ] = await Promise.all([
      supabase.from("profiles").select("*").eq("id", userId).maybeSingle().then(
        requireExportResult,
      ),
      readExportPages((start, end) =>
        supabase.from("user_profiles").select("*").eq("user_id", userId).order(
          "user_id",
        ).range(start, end)
      ),
      readExportPages((start, end) =>
        supabase.from("conversations").select("*").eq("user_id", userId).order(
          "id",
        ).range(start, end)
      ),
      readExportPages((start, end) =>
        supabase.from("chat_messages").select("*, conversations!inner(user_id)")
          .eq("conversations.user_id", userId).order("id").range(start, end)
      ),
      readExportPages((start, end) =>
        supabase.from("meditation_sessions").select("*").eq("user_id", userId)
          .order("id").range(start, end)
      ),
      readExportPages((start, end) =>
        supabase.rpc("export_own_account_roles").order(
          "role",
        ).range(start, end)
      ),
      readExportPages((start, end) =>
        supabase.from("canonical_memories").select("*").eq("user_id", userId)
          .order("id").range(start, end)
      ),
      readExportPages((start, end) =>
        supabase.from("guru_memories").select("*").eq("user_id", userId).order(
          "id",
        ).range(start, end)
      ),
      readServiceScopedExportPages(
        "memory_consent_receipts",
        hasServiceRoleKey,
        omittedServiceRoleSections,
        (start, end) =>
          ownerScopedClient.from("memory_consent_receipts").select("*").eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readServiceScopedExportPages(
        "seeker_comprehension_signals",
        hasServiceRoleKey,
        omittedServiceRoleSections,
        (start, end) =>
          ownerScopedClient.from("seeker_comprehension_signals").select("*").eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readServiceScopedExportPages(
        "learning_path_progress",
        hasServiceRoleKey,
        omittedServiceRoleSections,
        (start, end) =>
          ownerScopedClient.from("learning_path_progress").select("*").eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readServiceScopedExportPages(
        "study_notebooks",
        hasServiceRoleKey,
        omittedServiceRoleSections,
        (start, end) =>
          ownerScopedClient.from("study_notebooks").select("*").eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readServiceScopedExportPages(
        "user_episodes",
        hasServiceRoleKey,
        omittedServiceRoleSections,
        (start, end) =>
          ownerScopedClient.from("user_episodes").select("*").eq(
            "user_id",
            userId,
          ).order("id").range(start, end),
      ),
      readServiceScopedExportPages("notes", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("notes").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("feedback_events", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("feedback_events").select("id,user_id,query_id,rating,comment,query_text,answer_text,feedback_text,created_at").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("guru_session_summaries", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("guru_session_summaries").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("chat_sessions", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("chat_sessions").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("user_healing_progress", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("user_healing_progress").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("user_course_progress", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("user_course_progress").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("user_streaks", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("user_streaks").select("*").eq("user_id", userId).order("user_id").range(start, end)),
      readServiceScopedExportPages("user_retention_cards", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("user_retention_cards").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("retention_events", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("retention_events").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("exit_surveys", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("exit_surveys").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("save_offers", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("save_offers").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("cancellations", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("cancellations").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("guru_core_memory", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("guru_core_memory").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("conversation_memories", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("conversation_memories").select("*").eq("user_id", userId).order("session_id").range(start, end)),
      readServiceScopedExportPages("user_personas", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("user_personas").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("user_scene_blocks", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("user_scene_blocks").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("user_skills", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("user_skills").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("canonical_memory_events", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("canonical_memory_events").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("memory_audit_events", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("memory_audit_events").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("canonical_memory_compaction_snapshots", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("canonical_memory_compaction_snapshots").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("memory_compaction_snapshots", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("memory_compaction_snapshots").select("*").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("memory_deletion_receipts", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("memory_deletion_receipts").select("id,user_id,deleted_at,status").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("whatsapp_account_links", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("whatsapp_account_links").select("id,user_id,tenant_id,phone_number_masked,status,sync_history_consent,memory_write_consent,linked_at,revoked_at,created_at,updated_at").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("chat_queries", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("chat_queries").select("id,user_id,query_text,created_at").eq("user_id", userId).order("id").range(start, end)),
      readServiceScopedExportPages("assistant_access", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("assistant_access").select("user_id,assistant_id,granted_via,created_at").eq("user_id", userId).order("assistant_id").range(start, end)),
      readServiceScopedExportPages("assistants", hasServiceRoleKey, omittedServiceRoleSections, (start, end) =>
        ownerScopedClient.from("assistants").select("id,created_by,name,description,avatar_url,system_prompt,starter_questions,knowledge_tags,visibility,created_at,updated_at").eq("created_by", userId).order("id").range(start, end)),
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
        const rows = await readServiceScopedExportPages(
          "chat_responses",
          hasServiceRoleKey,
          omittedServiceRoleSections,
          (start, end) => ownerScopedClient.from("chat_responses")
            .select("id,query_id,response_text,citations,created_at")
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
        const batchRows = await readServiceScopedExportPages(
          "study_notebook_items",
          hasServiceRoleKey,
          omittedServiceRoleSections,
          (start, end) =>
            ownerScopedClient
              .from("study_notebook_items")
              .select("*")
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

    const payload = {
      exported_at: new Date().toISOString(),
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
