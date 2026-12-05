// Export-my-data — returns all rows the caller owns as a JSON download.
// GDPR/DPDP data subject access right.
import { createClient } from "https://esm.sh/@supabase/supabase-js@2.45.0";
import { resolveAllowOrigin } from "../_shared/cors.ts";
import { readExportPages, requireExportResult } from "./pagination.ts";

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
    ]);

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
