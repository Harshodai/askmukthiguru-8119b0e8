import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { BookOpen, CheckCircle2, FileSearch, FileText, Lightbulb, ShieldAlert, Sparkles } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { fetchWithAuth, fetchWithAuthResponse } from "@/admin/lib/api";
import { EditorialRenderPlayer } from "@/admin/components/EditorialRenderPlayer";
import { ResearchWorkspacePanel } from "@/admin/components/ResearchWorkspacePanel";
import { ProgramPlanPanel } from "@/admin/components/ProgramPlanPanel";
import { supabase } from "@/integrations/supabase/client";

interface EvidenceItem {
  evidence_id: string;
  source_title: string;
  source_url: string;
  source_type: string;
  teacher_id?: string | null;
  start_time?: number | null;
  page_number?: number | null;
  text: string;
  corroborating_sources?: string[];
}

interface DossierResponse {
  dossier_id: string;
  topic: string;
  existing_coverage_count: number;
  teacher_coverage: Record<string, number>;
  source_type_coverage: Record<string, number>;
  underexplored_angles: string[];
  evidence_items: EvidenceItem[];
  lane_errors?: string[];
  potential_conflicts?: Array<{ evidence_a: string; evidence_b: string }>;
}

interface OpportunityItem {
  topic: string;
  opportunity_type: string;
  seeker_query_count: number;
  abstain_rate: number;
  indexed_evidence_count: number;
  ingestion_completeness_note: string;
  rationale: string;
  proposed_angle: string;
}

interface ScriptBlock {
  block_id: string;
  block_type: "exact_quote" | "faithful_paraphrase" | "editorial_narration" | "ai_explanation" | "proposed_connection";
  text: string;
  teacher_attributed?: string | null;
  evidence_ids: string[];
}

interface FactCheckResponse {
  passed: boolean;
  unsupported_count: number;
  misattributed_count: number;
  quote_mismatch_count: number;
  summary: string;
}

interface BriefSummary {
  brief_id: string;
  core_thesis: string;
  differentiating_angle: string;
  primary_evidence_ids: string[];
}

interface OutlineSectionSummary {
  order: number;
  heading: string;
  epistemic_role: string;
  notes: string;
}

interface EditorialRenderSegment {
  position: number;
  evidence_id: string;
  start_time_ms: number;
  end_time_ms: number;
  output_start_ms?: number;
  output_end_ms?: number;
}

interface EditorialRender {
  id: string;
  script_id: string;
  evidence_id: string | null;
  job_kind?: "single" | "sequence";
  sequence_digest?: string | null;
  segment_count?: number;
  segments?: EditorialRenderSegment[];
  state: "queued" | "rendering" | "completed" | "failed" | "invalidated";
  caption_status?: "complete" | "partial" | "missing" | null;
  caption_cue_count?: number | null;
}

interface SequenceDraftItem {
  block_id: string;
  evidence_id: string;
  start_time_ms: string;
  end_time_ms: string;
}

interface EditorialProject {
  project_id: string;
  title: string;
  topic: string;
  status: string;
  target_format?: string;
  approved_by?: string | null;
  approved_script_id?: string | null;
  script_evidence_status: "no_script" | "eligible" | "ineligible" | "unavailable";
  dossier?: DossierResponse | null;
  dossier_evidence_status?: "saved_snapshot" | null;
  script?: { script_id: string; blocks: ScriptBlock[]; verification: FactCheckResponse } | null;
  brief?: BriefSummary | null;
  outline?: { outline_id: string; sections: OutlineSectionSummary[] } | null;
}

export const WORKBENCH_EVIDENCE_IDLE_TTL_MS = 120_000;
export const RENDER_POLL_INITIAL_INTERVAL_MS = 1_000;
export const RENDER_POLL_MAX_INTERVAL_MS = 8_000;
export const RENDER_POLL_MAX_ATTEMPTS = 12;
export const RENDER_POLL_DEADLINE_MS = 60_000;
const RENDER_POLL_REQUEST_TIMEOUT_MS = 10_000;

function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

function safeResearchSource(url: string): string | null {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && !parsed.username && !parsed.password ? parsed.href : null;
  } catch { return null; }
}

function withUnavailableScriptEvidence(project: EditorialProject): EditorialProject {
  return project.script ? { ...project, script_evidence_status: "unavailable" } : project;
}

function LegacyEditorialWorkbench({ onBusyChange }: { onBusyChange: (busy: boolean) => void }) {
  const { t } = useTranslation();
  const [activeTab, setActiveTab] = useState("research");
  const [topic, setTopic] = useState("Dissolving suffering and emotional hurt");
  const [objective, setObjective] = useState("Create a deeply sourced 10-minute teaching exploration");
  const [teacherScope, setTeacherScope] = useState("");
  const [retreatTheme, setRetreatTheme] = useState("");
  const [retreatAudience, setRetreatAudience] = useState("");
  const [retreatGoal, setRetreatGoal] = useState("");
  const [retreatMinutes, setRetreatMinutes] = useState("");
  const retreatAttempt = useRef<{ key: string; project?: EditorialProject; uncertain: boolean } | null>(null);
  const [dossier, setDossier] = useState<DossierResponse | null>(null);
  const [savedDossier, setSavedDossier] = useState(false);
  const [opportunities, setOpportunities] = useState<OpportunityItem[]>([]);
  const [opportunityStatus, setOpportunityStatus] = useState<"idle" | "loading" | "ready" | "error">("idle");
  const [opportunityError, setOpportunityError] = useState("");
  const opportunityController = useRef<AbortController | null>(null);
  const [scriptText, setScriptText] = useState("");
  const [blockType, setBlockType] = useState<ScriptBlock["block_type"]>("exact_quote");
  const [attributedTeacher, setAttributedTeacher] = useState("");
  const [selectedEvidenceId, setSelectedEvidenceId] = useState("");
  // Bumped on every user selection and on each run start. An async research result only
  // auto-selects its first evidence item if no newer action happened, so a slow response
  // cannot overwrite the evidence the editor chose by hand (stale-write guard).
  const evidenceSelectionGeneration = useRef(0);
  const [factCheck, setFactCheck] = useState<FactCheckResponse | null>(null);
  const [activeProject, setActiveProject] = useState<EditorialProject | null>(null);
  const dossierDownloadGeneration = useRef(0);
  const renderDownloadGeneration = useRef(0);
  const renderDownloadPending = useRef(false);
  const activeControllers = useRef<Set<AbortController>>(new Set());
  const dossierDownloadController = useRef<AbortController | null>(null);
  const renderDownloadController = useRef<AbortController | null>(null);
  const errorRef = useRef<HTMLDivElement | null>(null);
  const evidenceAreaRef = useRef<HTMLDivElement | null>(null);
  const pendingFocusToError = useRef(false);
  const [idleExpiresAt, setIdleExpiresAt] = useState<number | null>(null);
  const [renderPollTimedOut, setRenderPollTimedOut] = useState(false);
  const [renderPollNonce, setRenderPollNonce] = useState(0);

  const registerController = useCallback((controller: AbortController) => {
    activeControllers.current.add(controller);
    return () => {
      activeControllers.current.delete(controller);
    };
  }, []);

  const abortAllRequests = useCallback(() => {
    dossierDownloadController.current?.abort();
    dossierDownloadController.current = null;
    renderDownloadController.current?.abort();
    renderDownloadController.current = null;
    for (const controller of activeControllers.current) {
      controller.abort();
    }
    activeControllers.current.clear();
  }, []);

  useEffect(() => {
    renderDownloadGeneration.current += 1;
    renderDownloadController.current?.abort();
    renderDownloadController.current = null;
    setRenderPollTimedOut(false);
    if (renderDownloadPending.current) {
      renderDownloadPending.current = false;
      setLoading(false);
    }
  }, [activeProject?.project_id]);
  useEffect(() => () => { renderDownloadGeneration.current += 1; abortAllRequests(); }, [abortAllRequests]);
  useEffect(() => {
    dossierDownloadGeneration.current += 1;
    dossierDownloadController.current?.abort();
    dossierDownloadController.current = null;
  }, [activeProject?.project_id]);
  useEffect(() => () => { dossierDownloadGeneration.current += 1; }, []);
  const [approvalNotes, setApprovalNotes] = useState("");
  const [projects, setProjects] = useState<EditorialProject[]>([]);
  const [renders, setRenders] = useState<EditorialRender[]>([]);
  const [previewRenderId, setPreviewRenderId] = useState<string | null>(null);
  const [sequenceDraft, setSequenceDraft] = useState<SequenceDraftItem[]>([]);
  const [loading, setLoading] = useState(false);
  useEffect(() => { onBusyChange(loading); }, [loading, onBusyChange]);
  const [error, setError] = useState<string | null>(null);

  const hasDisplayedEvidence = Boolean(
    dossier || activeProject?.dossier || activeProject?.script || factCheck || renders.length > 0,
  );

  const touchEvidenceActivity = useCallback(() => {
    setIdleExpiresAt(Date.now() + WORKBENCH_EVIDENCE_IDLE_TTL_MS);
  }, []);

  useEffect(() => {
    if (error && pendingFocusToError.current && errorRef.current) {
      pendingFocusToError.current = false;
      errorRef.current.focus({ preventScroll: true });
    }
  }, [error]);

  const runResearch = async () => {
    const selectionGeneration = ++evidenceSelectionGeneration.current;
    const controller = new AbortController();
    const unregister = registerController(controller);
    setLoading(true);
    setError(null);
    try {
      const res = await fetchWithAuth<DossierResponse>("/api/editorial/research", {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({
          topic,
          objective,
          teacher_scope: teacherScope || null,
          max_evidence: 15,
        }),
      });
      if (controller.signal.aborted) return;
      setDossier(res);
      setSavedDossier(false);
      touchEvidenceActivity();
      if (res.lane_errors && res.lane_errors.length > 0) {
        setError(`Some evidence lanes failed: ${res.lane_errors.join("; ")}`);
      }
      if (res.evidence_items.length > 0 && evidenceSelectionGeneration.current === selectionGeneration) {
        setSelectedEvidenceId(res.evidence_items[0].evidence_id);
      }
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "Failed to generate research dossier");
    } finally {
      unregister();
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const loadOpportunities = async () => {
    opportunityController.current?.abort();
    const controller = new AbortController();
    opportunityController.current = controller;
    const unregister = registerController(controller);
    setLoading(true);
    setOpportunityError("");
    setOpportunities([]);
    setOpportunityStatus("loading");
    try {
      const res = await fetchWithAuth<{ opportunities: OpportunityItem[] }>("/api/editorial/opportunities", {
        method: "POST",
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      setOpportunities(res.opportunities || []);
      setOpportunityStatus("ready");
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setOpportunityStatus("error");
      setOpportunityError(e instanceof Error ? e.message : "Failed to load content opportunities");
    } finally {
      unregister();
      if (opportunityController.current === controller) opportunityController.current = null;
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const runFactCheck = async () => {
    if (!dossier) return;
    if (blockType === "exact_quote" && !attributedTeacher.trim()) {
      setError("Attributed teacher is required for an exact quote.");
      return;
    }
    const controller = new AbortController();
    const unregister = registerController(controller);
    setLoading(true);
    setError(null);
    try {
      const block: ScriptBlock = {
        block_id: "b1",
        block_type: blockType,
        text: scriptText,
        teacher_attributed: blockType === "editorial_narration" ? null : attributedTeacher || null,
        evidence_ids: selectedEvidenceId ? [selectedEvidenceId] : [],
      };
      const res = await fetchWithAuth<FactCheckResponse>("/api/editorial/fact-check", {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({
          blocks: [block],
        }),
      });
      if (controller.signal.aborted) return;
      setFactCheck(res);
      touchEvidenceActivity();
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "Fact-check failed");
    } finally {
      unregister();
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const createAndBuildProjectBrief = async (context?: { topic: string; objective: string; targetFormat: string }) => {
    const selectionGeneration = ++evidenceSelectionGeneration.current;
    const controller = new AbortController();
    const unregister = registerController(controller);
    setLoading(true);
    setError(null);
    try {
      const projectTopic = context?.topic ?? topic;
      const projectObjective = context?.objective ?? objective;
      const key = JSON.stringify([projectTopic, projectObjective, context?.targetFormat, teacherScope]);
      if (context && retreatAttempt.current && retreatAttempt.current.key !== key) retreatAttempt.current = null;
      if (context && retreatAttempt.current?.uncertain) {
        throw new Error(t('editorial.retreat.uncertain', 'Project creation could not be confirmed. Load projects and check before trying again.'));
      }
      if (context && !retreatAttempt.current) retreatAttempt.current = { key, uncertain: true };
      const created = retreatAttempt.current?.key === key && retreatAttempt.current.project
        ? retreatAttempt.current.project
        : await fetchWithAuth<EditorialProject>("/api/editorial/projects", {
          method: "POST",
          signal: controller.signal,
          body: JSON.stringify({ title: projectTopic, topic: projectTopic, objective: projectObjective,
            ...(context ? { target_format: context.targetFormat } : {}) }),
        });
      if (controller.signal.aborted) return;
      if (context && retreatAttempt.current) { retreatAttempt.current.project = created; retreatAttempt.current.uncertain = false; }
      setActiveProject(created);
      setRenders([]);
      setPreviewRenderId(null);
      setSequenceDraft([]);
      setProjects((current) => [created, ...current.filter((project) => project.project_id !== created.project_id)]);
      const researched = await fetchWithAuth<EditorialProject>(`/api/editorial/projects/${created.project_id}/dossier`, {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({ topic: projectTopic, objective: projectObjective, teacher_scope: teacherScope || null, max_evidence: 15 }),
      });
      if (controller.signal.aborted) return;
      setActiveProject(researched);
      if (researched.dossier) {
        const projectDossier = researched.dossier;
        setDossier(projectDossier);
        setSavedDossier(true);
        touchEvidenceActivity();
        if (evidenceSelectionGeneration.current === selectionGeneration) {
          setSelectedEvidenceId((current) => projectDossier.evidence_items.some(
            (item) => item.evidence_id === current,
          ) ? current : (projectDossier.evidence_items[0]?.evidence_id ?? ""));
        }
      }
      const briefed = await fetchWithAuth<EditorialProject>(`/api/editorial/projects/${created.project_id}/brief`, {
        method: "POST",
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      setActiveProject(briefed);
      const outlined = await fetchWithAuth<EditorialProject>(`/api/editorial/projects/${created.project_id}/outline`, {
        method: "POST",
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      setActiveProject(outlined);
      setProjects((current) => current.map((project) =>
        project.project_id === outlined.project_id ? outlined : project
      ));
      touchEvidenceActivity();
      if (context) setActiveTab("script");
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "Failed to create editorial brief & outline");
    } finally {
      unregister();
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const prepareRetreat = () => {
    const theme = retreatTheme.trim();
    const audience = retreatAudience.trim();
    const goal = retreatGoal.trim();
    const minutes = Number(retreatMinutes);
    if (theme.length < 2 || !audience || !goal || !Number.isInteger(minutes) || minutes < 1 || minutes > 1440) {
      setError(t('editorial.retreat.invalid', 'Enter a theme, audience, goal and duration between 1 and 1440 minutes.'));
      return;
    }
    const context = `Audience: ${audience}\nSession goal: ${goal}\nDuration: ${minutes} minutes`;
    if (theme.length > 200 || context.length > 1000) {
      setError(t('editorial.retreat.tooLong', 'Please shorten the session details.'));
      return;
    }
    void createAndBuildProjectBrief({ topic: theme, objective: context, targetFormat: 'retreat_session' });
  };

  // Unfinished retreat drafts live on the server (the project snapshot is the durable draft),
  // so a reload or a failed run is resumed from what was already saved instead of starting over.
  const unfinishedRetreats = projects.filter((project) => project.target_format === "retreat_session" && !project.outline);
  const resumeRetreat = async (projectId: string) => {
    const controller = new AbortController();
    const unregister = registerController(controller);
    setLoading(true);
    setError(null);
    try {
      await fetchWithAuth(`/api/editorial/projects/${encodeURIComponent(projectId)}/retreat/resume`, {
        method: "POST",
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      const refreshed = await fetchWithAuth<EditorialProject>(`/api/editorial/projects/${encodeURIComponent(projectId)}`, {
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      setActiveProject(refreshed);
      setProjects((current) => current.map((project) => project.project_id === refreshed.project_id ? refreshed : project));
      touchEvidenceActivity();
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : t('editorial.retreat.resumeError', 'The draft could not be resumed. Try again.'));
    } finally {
      unregister();
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const attachProjectScript = async (append = false) => {
    const hasDossier = Boolean(dossier || activeProject?.dossier);
    if (!activeProject || (append ? !activeProject.script : !hasDossier)) return;
    if (blockType === "exact_quote" && !attributedTeacher.trim()) {
      setError("Attributed teacher is required for an exact quote.");
      return;
    }
    const controller = new AbortController();
    const unregister = registerController(controller);
    setLoading(true);
    setError(null);
    try {
      const block: ScriptBlock = {
        block_id: append ? crypto.randomUUID() : "b1",
        block_type: blockType,
        text: scriptText,
        teacher_attributed: blockType === "editorial_narration" ? null : attributedTeacher || null,
        evidence_ids: selectedEvidenceId ? [selectedEvidenceId] : [],
      };
      const updated = await fetchWithAuth<EditorialProject>(`/api/editorial/projects/${activeProject.project_id}/script`, {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({
          title: activeProject.title,
          topic: activeProject.topic,
          blocks: append ? [...(activeProject.script?.blocks ?? []), block] : [block],
          ...(activeProject.script ? { expected_script_id: activeProject.script.script_id } : {}),
        }),
      });
      if (controller.signal.aborted) return;
      setActiveProject(updated);
      setRenders([]);
      setPreviewRenderId(null);
      setSequenceDraft([]);
      setProjects((current) => current.map((project) =>
        project.project_id === updated.project_id ? updated : project
      ));
      touchEvidenceActivity();
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "Failed to attach script");
    } finally {
      unregister();
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const loadProjects = async () => {
    const controller = new AbortController();
    const unregister = registerController(controller);
    setLoading(true);
    setError(null);
    try {
      const result = await fetchWithAuth<{ projects: EditorialProject[] }>("/api/editorial/projects", {
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      setProjects(result.projects);
      const nextActive = result.projects.find(
        (project) => project.project_id === activeProjectId,
      ) ?? null;
      setActiveProject(nextActive);
      if (nextActive?.dossier || nextActive?.script) touchEvidenceActivity();
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setProjects((current) => current.map(withUnavailableScriptEvidence));
      setActiveProject((current) => current && withUnavailableScriptEvidence(current));
      setError(e instanceof Error ? e.message : "Failed to load editorial projects");
    } finally {
      unregister();
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const transitionProject = async (action: "approve" | "publish") => {
    if (!activeProject) return;
    const controller = new AbortController();
    const unregister = registerController(controller);
    setLoading(true);
    setError(null);
    try {
      const updated = await fetchWithAuth<EditorialProject>(
        `/api/editorial/projects/${activeProject.project_id}/${action}`,
        {
          method: "POST",
          signal: controller.signal,
          ...(action === "approve" ? { body: JSON.stringify({ script_id: activeProject.script?.script_id, notes: approvalNotes }) } : {}),
        },
      );
      if (controller.signal.aborted) return;
      setActiveProject(updated);
      setProjects((current) => current.map((project) =>
        project.project_id === updated.project_id ? updated : project
      ));
      setApprovalNotes("");
      touchEvidenceActivity();
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "Editorial transition failed");
    } finally {
      unregister();
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const loadRenders = async (evidenceId?: string) => {
    if (!activeProject?.script) return;
    const path = `/api/editorial/projects/${activeProject.project_id}/renders`;
    const controller = new AbortController();
    const unregister = registerController(controller);
    setLoading(true);
    setError(null);
    setRenderPollTimedOut(false);
    try {
      if (evidenceId) {
        await fetchWithAuth<EditorialRender>(path, {
          method: "POST",
          signal: controller.signal,
          body: JSON.stringify({ script_id: activeProject.script.script_id, evidence_id: evidenceId }),
        });
      }
      if (controller.signal.aborted) return;
      const result = await fetchWithAuth<{ renders: EditorialRender[] }>(path, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setRenders(result.renders);
      setRenderPollNonce((n) => n + 1);
      touchEvidenceActivity();
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "The editorial renders could not be loaded");
    } finally {
      unregister();
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const queueSequenceRender = async () => {
    if (!activeProject?.script || sequenceDraft.length < 2) return;
    const path = `/api/editorial/projects/${activeProject.project_id}/renders`;
    const controller = new AbortController();
    const unregister = registerController(controller);
    setLoading(true);
    setError(null);
    setRenderPollTimedOut(false);
    try {
      const segments = sequenceDraft.map((item, index) => {
        const start = item.start_time_ms.trim();
        const end = item.end_time_ms.trim();
        if (!start && !end) return { evidence_id: item.evidence_id };
        const startMs = Number(start);
        const endMs = Number(end);
        if (!/^\d+$/.test(start) || !/^\d+$/.test(end) ||
            !Number.isSafeInteger(startMs) || !Number.isSafeInteger(endMs) || endMs <= startMs) {
          throw new Error(`Enter a start and end time in milliseconds for clip ${index + 1}.`);
        }
        return { evidence_id: item.evidence_id, start_time_ms: startMs, end_time_ms: endMs };
      });
      await fetchWithAuth<EditorialRender>(path, {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({ script_id: activeProject.script.script_id, segments }),
      });
      if (controller.signal.aborted) return;
      const result = await fetchWithAuth<{ renders: EditorialRender[] }>(path, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setRenders(result.renders);
      setRenderPollNonce((n) => n + 1);
      touchEvidenceActivity();
    } catch (e) {
      if (controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "The multi-clip sequence render could not be queued");
    } finally {
      unregister();
      if (!controller.signal.aborted) setLoading(false);
    }
  };

  const addBlockToSequence = (block: ScriptBlock) => {
    if (block.block_type !== "exact_quote" || block.evidence_ids.length !== 1) return;
    touchEvidenceActivity();
    setSequenceDraft((current) => current.length >= 16 ? current : [
      ...current,
      {
        block_id: block.block_id,
        evidence_id: block.evidence_ids[0],
        start_time_ms: "",
        end_time_ms: "",
      },
    ]);
  };

  const moveSequenceItem = (index: number, delta: -1 | 1) => {
    touchEvidenceActivity();
    setSequenceDraft((current) => {
      const nextIndex = index + delta;
      if (nextIndex < 0 || nextIndex >= current.length) return current;
      const copy = [...current];
      const [item] = copy.splice(index, 1);
      copy.splice(nextIndex, 0, item);
      return copy;
    });
  };

  const downloadRender = async (renderId: string) => {
    if (!activeProject) return;
    const generation = ++renderDownloadGeneration.current;
    renderDownloadController.current?.abort();
    const controller = new AbortController();
    renderDownloadController.current = controller;
    renderDownloadPending.current = true;
    setLoading(true);
    setError(null);
    try {
      const path = `/api/editorial/projects/${activeProject.project_id}/renders/${renderId}/artifact`;
      const response = await fetchWithAuthResponse(path, { signal: controller.signal });
      const blob = await response.blob();
      if (generation !== renderDownloadGeneration.current || controller.signal.aborted) return;
      const href = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = href;
      link.download = `editorial-${renderId}.mp4`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(href), 30_000);
    } catch (e) {
      if (generation !== renderDownloadGeneration.current || controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "The editorial artifact could not be downloaded");
    } finally {
      if (renderDownloadController.current === controller) renderDownloadController.current = null;
      if (generation === renderDownloadGeneration.current) {
        renderDownloadPending.current = false;
        setLoading(false);
      }
    }
  };

  const downloadDossier = async () => {
    if (!activeProject || !savedDossier) return;
    const projectId = activeProject.project_id;
    const generation = ++dossierDownloadGeneration.current;
    dossierDownloadController.current?.abort();
    const controller = new AbortController();
    dossierDownloadController.current = controller;
    setLoading(true);
    setError(null);
    try {
      const response = await fetchWithAuthResponse(`/api/editorial/projects/${projectId}/dossier/export`, {
        signal: controller.signal,
      });
      const blob = await response.blob();
      if (generation !== dossierDownloadGeneration.current || controller.signal.aborted) return;
      const href = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = href;
      link.download = "research-dossier.json";
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(href), 30_000);
    } catch (e) {
      if (generation !== dossierDownloadGeneration.current || controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "The dossier could not be exported.");
    } finally {
      if (dossierDownloadController.current === controller) dossierDownloadController.current = null;
      if (generation === dossierDownloadGeneration.current) setLoading(false);
    }
  };

  const downloadCaptions = async (renderId: string, format: "vtt" | "srt" | "json" = "vtt") => {
    if (!activeProject) return;
    const generation = ++renderDownloadGeneration.current;
    renderDownloadController.current?.abort();
    const controller = new AbortController();
    renderDownloadController.current = controller;
    renderDownloadPending.current = true;
    setLoading(true);
    setError(null);
    try {
      const suffix = format === "vtt" ? "" : `?format=${format}`;
      const path = `/api/editorial/projects/${activeProject.project_id}/renders/${renderId}/captions${suffix}`;
      const response = await fetchWithAuthResponse(path, { signal: controller.signal });
      const blob = await response.blob();
      if (generation !== renderDownloadGeneration.current || controller.signal.aborted) return;
      const href = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = href;
      link.download = `editorial-${renderId}.${format === "json" ? "captions.json" : format}`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(href), 30_000);
    } catch (e) {
      if (generation !== renderDownloadGeneration.current || controller.signal.aborted || isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "The editorial captions could not be downloaded");
    } finally {
      if (renderDownloadController.current === controller) renderDownloadController.current = null;
      if (generation === renderDownloadGeneration.current) {
        renderDownloadPending.current = false;
        setLoading(false);
      }
    }
  };

  const evidenceStatus = activeProject?.script_evidence_status;
  const scriptEligible = evidenceStatus === "eligible";
  const activeProjectId = activeProject?.project_id;
  const hasPendingRender = renders.some(
    (render) => render.state === "queued" || render.state === "rendering",
  );

  useEffect(() => {
    if (!hasDisplayedEvidence || idleExpiresAt === null || hasPendingRender) return;
    const expire = () => {
      if (Date.now() < idleExpiresAt) return;
      const active = typeof document !== "undefined" ? document.activeElement : null;
      if (active && evidenceAreaRef.current?.contains(active)) {
        pendingFocusToError.current = true;
      }
      evidenceSelectionGeneration.current += 1;
      dossierDownloadGeneration.current += 1;
      renderDownloadGeneration.current += 1;
      abortAllRequests();
      setLoading(false);
      setDossier(null);
      setSavedDossier(false);
      setFactCheck(null);
      setRenders([]);
      setPreviewRenderId(null);
      setSequenceDraft([]);
      setActiveProject(null);
      setProjects([]);
      setScriptText("");
      setSelectedEvidenceId("");
      setAttributedTeacher("");
      setRenderPollTimedOut(false);
      setIdleExpiresAt(null);
      setError(t(
        "editorial.workspace.evidenceWithdrawnIdle",
        "Displayed evidence was cleared after inactivity. Re-run research or reload projects to verify current evidence access.",
      ));
    };
    const timer = window.setTimeout(expire, Math.max(0, idleExpiresAt - Date.now()));
    document.addEventListener("visibilitychange", expire);
    window.addEventListener("pageshow", expire);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", expire);
      window.removeEventListener("pageshow", expire);
    };
  }, [hasDisplayedEvidence, idleExpiresAt, hasPendingRender, abortAllRequests, t]);

  useEffect(() => {
    if (!activeProjectId || !hasPendingRender) return;
    let cancelled = false;
    let activeRequest: AbortController | undefined;
    let timer: number | undefined;
    let attempts = 0;
    const deadlineAt = Date.now() + RENDER_POLL_DEADLINE_MS;
    setRenderPollTimedOut(false);

    const poll = async () => {
      if (cancelled) return;
      if (attempts >= RENDER_POLL_MAX_ATTEMPTS || Date.now() >= deadlineAt) {
        setRenderPollTimedOut(true);
        return;
      }
      attempts += 1;
      const request = new AbortController();
      activeRequest = request;
      const requestTimeoutMs = Math.min(
        RENDER_POLL_REQUEST_TIMEOUT_MS,
        Math.max(250, deadlineAt - Date.now()),
      );
      const deadline = window.setTimeout(() => request.abort(), requestTimeoutMs);
      let keepPolling = true;
      try {
        const result = await fetchWithAuth<{ renders: EditorialRender[] }>(
          `/api/editorial/projects/${activeProjectId}/renders`,
          { signal: request.signal },
        );
        if (!cancelled) {
          setRenders(result.renders);
          keepPolling = result.renders.some(
            (render) => render.state === "queued" || render.state === "rendering",
          );
          if (!keepPolling) {
            setRenderPollTimedOut(false);
            setIdleExpiresAt(Date.now() + WORKBENCH_EVIDENCE_IDLE_TTL_MS);
          }
        }
      } catch (e) {
        if (cancelled) return;
        const status = e && typeof e === "object" && "status" in e ? (e as { status?: unknown }).status : null;
        if (status === 401 || status === 403 || status === 404) {
          keepPolling = false;
          setError(e instanceof Error ? e.message : "The editorial renders could not be loaded");
        }
        // Manual Refresh Renders remains available on transient errors.
      } finally {
        window.clearTimeout(deadline);
        activeRequest = undefined;
      }
      if (!cancelled && keepPolling) {
        const nextDelay = Math.min(
          RENDER_POLL_MAX_INTERVAL_MS,
          Math.round(RENDER_POLL_INITIAL_INTERVAL_MS * Math.pow(1.5, attempts - 1)),
        );
        if (attempts >= RENDER_POLL_MAX_ATTEMPTS || Date.now() + nextDelay >= deadlineAt) {
          setRenderPollTimedOut(true);
        } else {
          timer = window.setTimeout(poll, nextDelay);
        }
      }
    };
    timer = window.setTimeout(poll, RENDER_POLL_INITIAL_INTERVAL_MS);
    return () => {
      cancelled = true;
      activeRequest?.abort();
      window.clearTimeout(timer);
    };
  }, [activeProjectId, hasPendingRender, renderPollNonce]);


  return (
    <div
      className="space-y-6"
      onInput={() => { if (hasDisplayedEvidence) touchEvidenceActivity(); }}
    >
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Editorial Intelligence Workbench</h1>
        <p className="text-sm text-muted-foreground mt-1">
          Source-grounded research dossiers, content gap discovery, and claim-verified scripts requiring human approval.
        </p>
      </div>

      {error && (
        <div
          ref={errorRef}
          tabIndex={-1}
          role="alert"
          className="rounded-lg border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive focus:outline-none"
        >
          {error}
        </div>
      )}

      <Card>
        <CardHeader>
          <CardTitle>{t('editorial.retreat.title', 'Retreat session preparation')}</CardTitle>
          <CardDescription>{t('editorial.retreat.description', 'Create a research dossier and a starting outline for a session. The outline is a template, not a timed agenda; review and edit the script before use.')}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1 text-sm"><span>{t('editorial.retreat.theme', 'Session theme')}</span><Input value={retreatTheme} onChange={(event) => setRetreatTheme(event.target.value)} maxLength={200} /></label>
            <label className="space-y-1 text-sm"><span>{t('editorial.retreat.audience', 'Audience')}</span><Input value={retreatAudience} onChange={(event) => setRetreatAudience(event.target.value)} maxLength={300} /></label>
            <label className="space-y-1 text-sm"><span>{t('editorial.retreat.goal', 'Session goal')}</span><Input value={retreatGoal} onChange={(event) => setRetreatGoal(event.target.value)} maxLength={600} /></label>
            <label className="space-y-1 text-sm"><span>{t('editorial.retreat.duration', 'Duration in minutes')}</span><Input type="number" min={1} max={1440} value={retreatMinutes} onChange={(event) => setRetreatMinutes(event.target.value)} /></label>
          </div>
          <Button type="button" disabled={loading} onClick={prepareRetreat}>{t('editorial.retreat.create', 'Prepare draft session')}</Button>
          <p className="text-xs text-muted-foreground">{t('editorial.retreat.notice', 'This creates a draft. Sources and content require review; nothing is approved or published automatically.')}</p>
          {unfinishedRetreats.length > 0 && <div className="space-y-2 border-t pt-3 text-sm">
            <p className="font-medium">{t('editorial.retreat.unfinished', 'Unfinished retreat drafts')}</p>
            {unfinishedRetreats.map((project) => <div key={project.project_id} className="flex items-center justify-between gap-2">
              <span>{project.title}</span>
              <Button type="button" size="sm" variant="outline" disabled={loading} onClick={() => void resumeRetreat(project.project_id)}>{t('editorial.retreat.resume', 'Resume draft')}</Button>
            </div>)}
          </div>}
        </CardContent>
      </Card>
      <ResearchWorkspacePanel canWrite />
      {activeProject && <ProgramPlanPanel key={activeProject.project_id} projectId={activeProject.project_id} canWrite />}

      <div ref={evidenceAreaRef}>
      <Tabs
        value={activeTab}
        onValueChange={(nextTab) => {
          setActiveTab(nextTab);
          if (hasDisplayedEvidence) touchEvidenceActivity();
          if (nextTab === "opportunities") {
            void loadOpportunities();
          }
        }}
      >
        <TabsList>
          <TabsTrigger value="research" className="gap-1.5">
            <FileSearch className="h-4 w-4" /> Research Dossier
          </TabsTrigger>
          <TabsTrigger value="opportunities" className="gap-1.5">
            <Lightbulb className="h-4 w-4" /> Content Opportunities
          </TabsTrigger>
          <TabsTrigger value="script" className="gap-1.5">
            <FileText className="h-4 w-4" /> Script & Fact-Check
          </TabsTrigger>
        </TabsList>

        <TabsContent value="research" className="space-y-4 mt-4">
          <Card>
            <CardHeader>
              <CardTitle>Generate Sourced Research Dossier</CardTitle>
              <CardDescription>
                Fuses Qdrant passages, Memgraph concept neighborhoods, and verified source metadata.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="grid gap-3 md:grid-cols-3">
                <Input value={topic} onChange={(e) => setTopic(e.target.value)} placeholder="Editorial topic" />
                <Input value={objective} onChange={(e) => setObjective(e.target.value)} placeholder="Editorial objective" />
                <Input value={teacherScope} onChange={(e) => setTeacherScope(e.target.value)} placeholder="Teacher scope (optional teacher id)" />
              </div>
              <Button onClick={runResearch} disabled={loading}>
                <Sparkles className="h-4 w-4 mr-2" />
                {loading ? "Researching Corpus..." : "Build Research Dossier"}
              </Button>
            </CardContent>
          </Card>

          {dossier && (
            <div className="grid gap-4 md:grid-cols-2">
              <Card>
                <CardHeader>
                  <CardTitle className="text-base">Coverage & Underexplored Angles</CardTitle>
                </CardHeader>
                <CardContent className="space-y-3 text-sm">
                  <div className="flex flex-wrap gap-2">
                    <Badge variant="secondary">Sources: {dossier.existing_coverage_count}</Badge>
                    {Object.entries(dossier.teacher_coverage).map(([t, c]) => (
                      <Badge key={t} variant="outline">{t}: {c}</Badge>
                    ))}
                    {Object.entries(dossier.source_type_coverage).map(([st, c]) => (
                      <Badge key={st} variant="outline">{st}: {c}</Badge>
                    ))}
                  </div>
                  <ul className="list-disc pl-5 space-y-1 text-muted-foreground">
                    {dossier.underexplored_angles.map((a, idx) => (
                      <li key={idx}>{a}</li>
                    ))}
                  </ul>
                </CardContent>
              </Card>

              <Card>
                <CardHeader>
                  <CardTitle className="text-base">{savedDossier ? "Saved Evidence & Timestamps" : "Verified Evidence & Timestamps"} ({dossier.evidence_items.length})</CardTitle>
                </CardHeader>
                <CardContent className="space-y-3 max-h-[420px] overflow-y-auto">
                  {savedDossier && <p className="text-sm text-muted-foreground">Saved research snapshot. Source eligibility may have changed.</p>}
                  {savedDossier && activeProject && <Button type="button" variant="outline" disabled={loading} onClick={() => void downloadDossier()}>Download checked dossier</Button>}
                  {Boolean(dossier.potential_conflicts?.length) && (
                    <div className="rounded-md border p-3 text-sm" role="note">
                      <p className="font-medium">Sources may disagree. Review both excerpts before making a claim.</p>
                      <ul className="mt-1 list-disc space-y-1 pl-5 text-muted-foreground">
                        {dossier.potential_conflicts?.map(({ evidence_a, evidence_b }) => (
                          <li key={`${evidence_a}:${evidence_b}`}>
                            {dossier.evidence_items.find((item) => item.evidence_id === evidence_a)?.source_title || evidence_a}
                            {" and "}
                            {dossier.evidence_items.find((item) => item.evidence_id === evidence_b)?.source_title || evidence_b}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {dossier.evidence_items.map((ev) => (
                    <div key={ev.evidence_id} className="rounded-md border p-3 space-y-1.5 text-sm">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium truncate">{ev.source_title || ev.source_url}</span>
                        <div className="flex items-center gap-1 shrink-0">
                          <Badge variant="outline">{ev.teacher_id || "shared"}</Badge>
                          {ev.start_time != null && <Badge variant="secondary">{Math.floor(ev.start_time)}s</Badge>}
                          {ev.page_number != null && <Badge variant="secondary"><BookOpen className="h-3 w-3 mr-1" />p.{ev.page_number}</Badge>}
                        </div>
                      </div>
                      <p className="text-muted-foreground text-xs leading-relaxed">{ev.text}</p>
                      {safeResearchSource(ev.source_url) && <a href={safeResearchSource(ev.source_url)!} target="_blank" rel="noopener noreferrer" className="inline-block text-ojas-ink underline break-all">Open original source <span className="sr-only">(opens in a new tab)</span></a>}
                      <div className="flex items-center justify-between gap-2 pt-1">
                        <span className="font-mono text-[11px] text-muted-foreground truncate">{ev.evidence_id}</span>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          onClick={() => {
                            evidenceSelectionGeneration.current += 1;
                            setSelectedEvidenceId(ev.evidence_id);
                            if (ev.teacher_id) setAttributedTeacher(ev.teacher_id);
                            setScriptText(ev.text);
                            setActiveTab("script");
                          }}
                        >
                          Use in Script
                        </Button>
                      </div>
                    </div>
                  ))}
                </CardContent>
              </Card>
            </div>
          )}
        </TabsContent>

        <TabsContent value="opportunities" className="space-y-4 mt-4">
          <Card>
            <CardHeader>
              <CardTitle>Content Gap & Opportunity Discovery</CardTitle>
              <CardDescription>
                Distinguishes true corpus gaps from uningested books or talks.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              {opportunityStatus === "loading" || opportunityStatus === "idle" ? (
                <p role="status" className="text-sm text-muted-foreground">Loading content opportunities…</p>
              ) : opportunityStatus === "error" ? (
                <div className="space-y-2">
                  <p role="alert">{opportunityError}</p>
                  <Button type="button" variant="outline" onClick={() => void loadOpportunities()}>Retry opportunities</Button>
                </div>
              ) : opportunities.length === 0 ? (
                <p className="text-sm text-muted-foreground">No content opportunities found.</p>
              ) : (
                opportunities.map((o, idx) => (
                  <div key={idx} className="rounded-md border p-3 space-y-1 text-sm">
                    <div className="flex items-center justify-between">
                      <span className="font-medium">{o.topic}</span>
                      <Badge>{o.opportunity_type}</Badge>
                    </div>
                    <p className="text-muted-foreground text-xs">{o.rationale}</p>
                    <p className="text-xs text-amber-600 dark:text-amber-400">{o.ingestion_completeness_note}</p>
                  </div>
                ))
              )}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="script" className="space-y-4 mt-4">
          <Card>
            <CardHeader>
              <CardTitle>Claim-to-Evidence Script Validator</CardTitle>
              <CardDescription>
                Verifies exact quotations and teacher attribution against dossier evidence before human approval.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="grid gap-3 md:grid-cols-3">
                <select
                  className="rounded-md border bg-background px-3 py-2 text-sm"
                  value={blockType}
                  onChange={(e) => setBlockType(e.target.value as ScriptBlock["block_type"])}
                >
                  <option value="exact_quote">Exact Teacher Quotation</option>
                  <option value="faithful_paraphrase">Faithful Paraphrase</option>
                  <option value="editorial_narration">Editorial Narration</option>
                  <option value="ai_explanation">AI Explanation</option>
                  <option value="proposed_connection">Proposed Connection</option>
                </select>
                <Input value={attributedTeacher} onChange={(e) => setAttributedTeacher(e.target.value)} placeholder="Attributed teacher id (required for quotes)" />
                <Input value={selectedEvidenceId} onChange={(e) => {
                  evidenceSelectionGeneration.current += 1;
                  setSelectedEvidenceId(e.target.value);
                }} placeholder="Evidence ID" />
              </div>
              <Textarea
                rows={4}
                value={scriptText}
                onChange={(e) => setScriptText(e.target.value)}
                placeholder="Paste script segment or quotation to verify against the dossier..."
              />
              <div className="flex flex-wrap gap-2">
                <Button onClick={runFactCheck} disabled={loading || !dossier}>
                  Verify Claim & Attribution
                </Button>
                <Button variant="outline" onClick={() => void createAndBuildProjectBrief()} disabled={loading}>
                  Create Project, Brief & Outline
                </Button>
                <Button variant="secondary" onClick={() => attachProjectScript()} disabled={loading || !activeProject || (!dossier && !activeProject?.dossier)}>
                  Attach Script for Review
                </Button>
                {activeProject?.script && (
                  <Button variant="secondary" onClick={() => attachProjectScript(true)} disabled={loading || activeProject.script.blocks.length >= 32}>
                    Append Block for Review
                  </Button>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Button variant="outline" onClick={loadProjects} disabled={loading}>Load Projects</Button>
                {projects.length > 0 && (
                  <select
                    className="rounded-md border bg-background p-2 text-sm"
                    aria-label="Choose an editorial project"
                    value={activeProject?.project_id ?? ""}
                    onChange={(event) => {
                      evidenceSelectionGeneration.current += 1;
                      dossierDownloadGeneration.current += 1;
                      setLoading(false);
                      const project = projects.find((candidate) => candidate.project_id === event.target.value) ?? null;
                      setActiveProject(project);
                      setDossier(project?.dossier ?? null);
                      setSavedDossier(project?.dossier_evidence_status === "saved_snapshot" || Boolean(project?.dossier));
                      if (project?.dossier || project?.script) touchEvidenceActivity();
                      setSelectedEvidenceId(project?.dossier?.evidence_items[0]?.evidence_id ?? "");
                      setApprovalNotes("");
                      setRenders([]);
                      setPreviewRenderId(null);
                      setSequenceDraft([]);
                    }}
                  >
                    <option value="">Choose a project</option>
                    {projects.map((project) => (
                      <option key={project.project_id} value={project.project_id}>
                        {project.title} · {project.status}{project.script && project.script_evidence_status !== "eligible" ? " (historical)" : ""}
                      </option>
                    ))}
                  </select>
                )}
              </div>
              {activeProject && (
                <div className="rounded-md border p-3 space-y-2 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="font-medium">Project: {activeProject.title}</span>
                    <Badge variant={activeProject.status === "approved" && scriptEligible ? "default" : "secondary"}>
                      {activeProject.status}{activeProject.script && !scriptEligible ? " (historical)" : ""}
                    </Badge>
                  </div>
                  {activeProject.script && (
                    <div className="space-y-2">
                      <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
                        <span data-testid="active-script-revision">
                          Script Revision: <code className="font-mono">{activeProject.script.script_id}</code>
                        </span>
                        {activeProject.approved_script_id && (
                          <span data-testid="approved-script-revision">
                            Approved Revision: <code className="font-mono">{activeProject.approved_script_id}</code>
                          </span>
                        )}
                      </div>
                      <p role="status" className={scriptEligible ? "text-muted-foreground" : "font-medium"}>
                        {scriptEligible
                          ? "Script evidence is currently eligible."
                          : evidenceStatus === "ineligible"
                            ? "Script evidence is ineligible. Attach a verified revision to continue."
                            : "Current script evidence eligibility could not be confirmed. Load projects to check again."}
                      </p>
                      <p className="text-muted-foreground">Saved verification: {activeProject.script.verification.summary}</p>
                      <ul className="space-y-2">
                        {activeProject.script.blocks.map((block) => (
                          <li key={block.block_id} className="rounded-md border p-2">
                            <p className="font-medium">{block.block_type.replaceAll("_", " ")}</p>
                            <p className="whitespace-pre-wrap">{block.text}</p>
                            {block.teacher_attributed && <p>Attributed to {block.teacher_attributed}</p>}
                            {block.evidence_ids.length > 0 && <p>Evidence IDs {block.evidence_ids.join(", ")}</p>}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {activeProject.status === "review" && scriptEligible && (
                    <>
                      <p>A separate editor must approve this script.</p>
                      <Input
                        aria-label="Reviewer notes"
                        placeholder="Reviewer notes"
                        value={approvalNotes}
                        onChange={(event) => setApprovalNotes(event.target.value)}
                      />
                      <Button onClick={() => transitionProject("approve")} disabled={loading}>
                        Approve Attached Script
                      </Button>
                    </>
                  )}
                  {activeProject.status === "approved" && scriptEligible && (
                    <Button onClick={() => transitionProject("publish")} disabled={loading}>
                      Mark Project Published
                    </Button>
                  )}
                  {(activeProject.status === "approved" || activeProject.status === "published") &&
                    activeProject.script && scriptEligible && (
                      <div className="space-y-3">
                        <p>Render a clip or an ordered multi-clip sequence from approved exact quotes with licensed media assets.</p>
                        <div className="flex flex-wrap gap-2">
                          {activeProject.script.blocks.map((block) => (
                            block.block_type === "exact_quote" && block.evidence_ids.length === 1 && (
                              <div key={block.block_id} className="flex items-center gap-1">
                                <Button
                                  variant="outline"
                                  onClick={() => loadRenders(block.evidence_ids[0])}
                                  disabled={loading}
                                >
                                  Render Clip {block.block_id}
                                </Button>
                                <Button
                                  variant="secondary"
                                  onClick={() => addBlockToSequence(block)}
                                  disabled={loading || sequenceDraft.length >= 16}
                                >
                                  + Sequence {block.block_id}
                                </Button>
                              </div>
                            )
                          ))}
                          <Button variant="outline" onClick={() => loadRenders()} disabled={loading}>
                            Refresh Renders
                          </Button>
                        </div>
                        {sequenceDraft.length > 0 && (
                          <div className="rounded-md border p-2.5 space-y-2 bg-muted/20">
                            <p className="font-medium">Ordered Multi-Clip Sequence ({sequenceDraft.length} segments)</p>
                            {sequenceDraft.map((item, idx) => (
                              <div key={`${item.block_id}-${idx}`} className="flex flex-wrap items-center gap-2">
                                <Badge variant="outline">#{idx + 1} {item.block_id}</Badge>
                                <span className="font-mono text-[11px]">{item.evidence_id}</span>
                                <Input
                                  aria-label={`Segment ${idx + 1} start ms`}
                                  placeholder="start_ms (optional)"
                                  className="w-32 h-7 text-xs"
                                  value={item.start_time_ms}
                                  onChange={(e) => setSequenceDraft((cur) => cur.map((row, i) => i === idx ? { ...row, start_time_ms: e.target.value } : row))}
                                />
                                <Input
                                  aria-label={`Segment ${idx + 1} end ms`}
                                  placeholder="end_ms (optional)"
                                  className="w-32 h-7 text-xs"
                                  value={item.end_time_ms}
                                  onChange={(e) => setSequenceDraft((cur) => cur.map((row, i) => i === idx ? { ...row, end_time_ms: e.target.value } : row))}
                                />
                                <Button variant="ghost" size="sm" onClick={() => moveSequenceItem(idx, -1)} disabled={idx === 0}>
                                  Up
                                </Button>
                                <Button variant="ghost" size="sm" onClick={() => moveSequenceItem(idx, 1)} disabled={idx === sequenceDraft.length - 1}>
                                  Down
                                </Button>
                                <Button variant="ghost" size="sm" onClick={() => setSequenceDraft((cur) => cur.filter((_, i) => i !== idx))}>
                                  Remove
                                </Button>
                              </div>
                            ))}
                            <Button onClick={queueSequenceRender} disabled={loading || sequenceDraft.length < 2}>
                              Render Ordered Sequence ({sequenceDraft.length})
                            </Button>
                          </div>
                        )}
                        {renderPollTimedOut && hasPendingRender && (
                          <div
                            role="status"
                            data-testid="render-poll-timeout"
                            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
                          >
                            <span>
                              {t(
                                "editorial.workspace.renderPollTimeout",
                                "Automatic render status polling stopped after reaching the check limit. Check again manually to refresh.",
                              )}
                            </span>
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              disabled={loading}
                              onClick={() => void loadRenders()}
                            >
                              {t("editorial.workspace.retryRenderStatus", "Retry status check")}
                            </Button>
                          </div>
                        )}
                        {renders.filter((render) => render.script_id === activeProject.script?.script_id).map((render) => (
                          <div key={render.id} className="rounded-md border p-2 space-y-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <Badge variant="outline">{render.job_kind ?? "single"}</Badge>
                              <Badge variant="secondary">{render.state}</Badge>
                              <Badge variant="outline" data-testid={`render-revision-${render.id}`}>
                                rev {render.script_id}
                              </Badge>
                              {render.caption_status && (
                                <Badge variant="outline">captions: {render.caption_status}</Badge>
                              )}
                              {render.state === "completed" && (
                                <>
                                  <Button
                                    type="button"
                                    variant="secondary"
                                    aria-expanded={previewRenderId === render.id}
                                    onClick={() =>
                                      setPreviewRenderId((cur) => (cur === render.id ? null : render.id))
                                    }
                                    disabled={loading}
                                  >
                                    {previewRenderId === render.id ? "Hide Preview" : "Preview & Captions"}
                                  </Button>
                                  <Button variant="outline" onClick={() => downloadRender(render.id)} disabled={loading}>
                                    Download MP4
                                  </Button>
                                  <Button variant="outline" onClick={() => downloadCaptions(render.id, "vtt")} disabled={loading}>
                                    Download VTT
                                  </Button>
                                  <Button variant="outline" onClick={() => downloadCaptions(render.id, "srt")} disabled={loading}>
                                    Download SRT
                                  </Button>
                                  <Button variant="outline" onClick={() => downloadCaptions(render.id, "json")} disabled={loading}>
                                    Download JSON
                                  </Button>
                                </>
                              )}
                            </div>
                            {render.segments && render.segments.length > 0 && (
                              <ul className="text-[11px] text-muted-foreground space-y-0.5 pl-2">
                                {render.segments.map((seg) => (
                                  <li key={`${render.id}-${seg.position}`}>
                                    #{seg.position + 1} · {seg.evidence_id} ({seg.start_time_ms}–{seg.end_time_ms}ms → {seg.output_start_ms ?? 0}–{seg.output_end_ms ?? 0}ms)
                                  </li>
                                ))}
                              </ul>
                            )}
                            {render.state === "completed" && previewRenderId === render.id && (
                              <EditorialRenderPlayer
                                projectId={activeProject.project_id}
                                renderId={render.id}
                                onClose={() => setPreviewRenderId(null)}
                              />
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  {activeProject.brief && (
                    <p className="text-muted-foreground">Brief Angle: {activeProject.brief.differentiating_angle}</p>
                  )}
                  {activeProject.outline && (
                    <ul className="list-disc pl-4 text-muted-foreground">
                      {activeProject.outline.sections.map((s) => (
                        <li key={s.order}>
                          [{s.epistemic_role}] {s.heading}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}

              {factCheck && (
                <div className="rounded-md border p-3 flex items-center gap-2 text-sm">
                  {factCheck.passed ? (
                    <CheckCircle2 className="h-4 w-4 text-emerald-500" />
                  ) : (
                    <ShieldAlert className="h-4 w-4 text-destructive" />
                  )}
                  <span>{factCheck.summary}</span>
                </div>
              )}
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>
      </div>
    </div>
  );
}


interface OrganizationOption {
  id: string;
  name: string;
  permissions: string[];
}

interface OrganizationProjectSummary {
  project_id: string;
  title: string;
  topic: string;
  status: string;
}

interface OrganizationProjectDetail extends OrganizationProjectSummary {
  has_dossier: boolean;
  script_evidence_status: "no_script" | "eligible" | "ineligible" | "unavailable";
  script?: { script_id: string; blocks: Array<{ block_id: string; text: string }> };
}

function OrganizationProjects({ organization }: { organization: OrganizationOption }) {
  const { t } = useTranslation();
  const [projects, setProjects] = useState<OrganizationProjectSummary[]>([]);
  const [project, setProject] = useState<OrganizationProjectDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [idleExpiresAt, setIdleExpiresAt] = useState<number | null>(null);
  const generation = useRef(0);
  const activeController = useRef<AbortController | null>(null);
  const alertRef = useRef<HTMLParagraphElement | null>(null);
  const projectAreaRef = useRef<HTMLDivElement | null>(null);
  const pendingFocusToError = useRef(false);

  useEffect(() => () => {
    generation.current += 1;
    activeController.current?.abort();
    activeController.current = null;
  }, []);

  useEffect(() => {
    if (error && pendingFocusToError.current && alertRef.current) {
      pendingFocusToError.current = false;
      alertRef.current.focus({ preventScroll: true });
    }
  }, [error]);

  useEffect(() => {
    if ((!project && projects.length === 0) || idleExpiresAt === null) return;
    const expire = () => {
      if (Date.now() < idleExpiresAt) return;
      const active = typeof document !== "undefined" ? document.activeElement : null;
      if (active && projectAreaRef.current?.contains(active)) {
        pendingFocusToError.current = true;
      }
      generation.current += 1;
      activeController.current?.abort();
      activeController.current = null;
      setLoading(false);
      setProject(null);
      setProjects([]);
      setIdleExpiresAt(null);
      setError(t(
        "editorial.workspace.evidenceWithdrawnIdle",
        "Displayed evidence was cleared after inactivity. Re-run research or reload projects to verify current evidence access.",
      ));
    };
    const timer = window.setTimeout(expire, Math.max(0, idleExpiresAt - Date.now()));
    document.addEventListener("visibilitychange", expire);
    window.addEventListener("pageshow", expire);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", expire);
      window.removeEventListener("pageshow", expire);
    };
  }, [project, projects.length, idleExpiresAt, t]);

  const headers = { "X-Organization-ID": organization.id };
  // Explicit grant from the membership list; the server re-checks it on every write.
  // (UI gate only; authorization is enforced by the server per organization on every write.)
  const canWrite = organization.permissions.includes("editorial.write");
  const [newTitle, setNewTitle] = useState("");

  // Creates a project inside the selected organization (X-Organization-ID header scopes the
  // write server-side). Generation guard drops stale results if the org view changed meanwhile.
  const createProject = async () => {
    activeController.current?.abort();
    const controller = new AbortController();
    activeController.current = controller;
    const current = ++generation.current;
    setError(null);
    try {
      await fetchWithAuth("/api/editorial/projects", {
        method: "POST",
        headers,
        signal: controller.signal,
        body: JSON.stringify({ title: newTitle.trim(), topic: newTitle.trim() }),
      });
      if (current !== generation.current || controller.signal.aborted) return;
      setNewTitle("");
      await loadProjects();
    } catch (e) {
      if (current === generation.current && !controller.signal.aborted && !isAbortError(e)) {
        setError(e instanceof Error ? e.message : t("editorial.workspace.error", "The request could not be completed."));
      }
    } finally {
      if (activeController.current === controller) activeController.current = null;
    }
  };

  const loadProjects = async () => {
    activeController.current?.abort();
    const controller = new AbortController();
    activeController.current = controller;
    const current = ++generation.current;
    setProject(null);
    setProjects([]);
    setLoading(true);
    setError(null);
    try {
      const result = await fetchWithAuth<{ projects: OrganizationProjectSummary[] }>("/api/editorial/projects", {
        headers,
        signal: controller.signal,
      });
      if (current === generation.current && !controller.signal.aborted) {
        setProjects(result.projects);
        setIdleExpiresAt(result.projects.length > 0 ? Date.now() + WORKBENCH_EVIDENCE_IDLE_TTL_MS : null);
      }
    } catch (e) {
      if (current === generation.current && !controller.signal.aborted && !isAbortError(e)) {
        setError(e instanceof Error ? e.message : t("editorial.organizations.projectsError", "Projects could not be loaded."));
      }
    } finally {
      if (activeController.current === controller) activeController.current = null;
      if (current === generation.current && !controller.signal.aborted) setLoading(false);
    }
  };

  const selectProject = async (id: string) => {
    activeController.current?.abort();
    const controller = new AbortController();
    activeController.current = controller;
    const current = ++generation.current;
    setProject(null);
    setError(null);
    if (!id) { setLoading(false); return; }
    setLoading(true);
    try {
      const result = await fetchWithAuth<OrganizationProjectDetail>(`/api/editorial/projects/${encodeURIComponent(id)}`, {
        headers,
        signal: controller.signal,
      });
      if (current === generation.current && !controller.signal.aborted) {
        setProject(result);
        setIdleExpiresAt(Date.now() + WORKBENCH_EVIDENCE_IDLE_TTL_MS);
      }
    } catch (e) {
      if (current === generation.current && !controller.signal.aborted && !isAbortError(e)) {
        setError(e instanceof Error ? e.message : t("editorial.organizations.projectError", "Project could not be loaded."));
      }
    } finally {
      if (activeController.current === controller) activeController.current = null;
      if (current === generation.current && !controller.signal.aborted) setLoading(false);
    }
  };

  return <section className="space-y-4" aria-label="Organization projects">
    <h1 className="text-2xl font-semibold">Editorial Intelligence Workbench</h1>
    <p className="text-sm text-muted-foreground">{organization.name}: {canWrite ? t("editorial.workspace.writeNote", "You can create projects, collections and program plans in this organization.") : t("editorial.organizations.projectsReadOnly", "Projects are read-only.")} {t("editorial.organizations.readOnly", "Editing, research, exports and media are unavailable in organization workspaces.")}</p>
    {error && <p ref={alertRef} tabIndex={-1} role="alert" className="focus:outline-none">{error}</p>}
    <Button onClick={() => void loadProjects()} disabled={loading || !organization.permissions.includes("editorial.read")}>{t("editorial.organizations.loadProjects", "Load Projects")}</Button>
    {canWrite && <div className="flex gap-2">
      <Input aria-label={t("editorial.workspace.projectTitle", "Project title")} placeholder={t("editorial.workspace.projectTitle", "Project title")} value={newTitle} maxLength={200} onChange={(e) => setNewTitle(e.target.value)} />
      <Button type="button" disabled={newTitle.trim().length < 2} onClick={() => void createProject()}>{t("editorial.workspace.createProject", "Create project")}</Button>
    </div>}
    {!organization.permissions.includes("editorial.read") && <p>{t("editorial.organizations.noPermission", "You do not have permission to view projects in this organization.")}</p>}
    <div ref={projectAreaRef} className="space-y-4">
      {projects.length > 0 && <label className="block text-sm">{t("editorial.organizations.chooseProject", "Choose an editorial project")}
        <select className="ml-2 rounded-md border bg-background p-2" defaultValue="" onChange={(event) => void selectProject(event.target.value)}>
          <option value="">{t("editorial.organizations.chooseProjectShort", "Choose a project")}</option>
          {projects.map((item) => <option key={item.project_id} value={item.project_id}>{item.title} · {item.status}</option>)}
        </select>
      </label>}
      {project && <Card><CardHeader><CardTitle>{project.title}</CardTitle><CardDescription>{project.topic} · {project.status}</CardDescription></CardHeader>
        <CardContent className="space-y-3 text-sm">
          {project.has_dossier && <p className="font-medium">{t("editorial.organizations.savedResearch", "Saved research")}</p>}
          {project.script && project.script_evidence_status === "eligible" && <><p className="font-medium">{t("editorial.organizations.scriptRevision", "Script revision")}: {project.script.script_id}</p>{project.script.blocks.map((block) => <p key={block.block_id}>{block.text}</p>)}</>}
          {project.script_evidence_status !== "no_script" && project.script_evidence_status !== "eligible" && <p>{t("editorial.organizations.scriptUnavailable", "Script text is unavailable until its evidence is verified.")}</p>}
          {!project.has_dossier && project.script_evidence_status === "no_script" && <p>{t("editorial.organizations.emptyProject", "No saved research or script.")}</p>}
        </CardContent></Card>}
      {project && organization.permissions.includes("editorial.read") && <ProgramPlanPanel key={project.project_id} projectId={project.project_id} organizationId={organization.id} canWrite={canWrite} />}
    </div>
    {organization.permissions.includes("editorial.read") && <ResearchWorkspacePanel organizationId={organization.id} canWrite={canWrite} />}
  </section>;
}

function EditorialWorkspace() {
  const { t } = useTranslation();
  const [organizations, setOrganizations] = useState<OrganizationOption[] | null>(null);
  const [organizationId, setOrganizationId] = useState("");
  const [busy, setBusy] = useState(false);
  const [discoveryLoading, setDiscoveryLoading] = useState(false);
  const [discoveryError, setDiscoveryError] = useState<string | null>(null);
  const discoveryGeneration = useRef(0);
  const discoveryController = useRef<AbortController | null>(null);
  useEffect(() => () => {
    discoveryGeneration.current += 1;
    discoveryController.current?.abort();
    discoveryController.current = null;
  }, []);
  const discover = async () => {
    discoveryController.current?.abort();
    const controller = new AbortController();
    discoveryController.current = controller;
    const current = ++discoveryGeneration.current;
    setDiscoveryLoading(true);
    setDiscoveryError(null);
    try {
      const result = await fetchWithAuth<{ organizations: OrganizationOption[] }>("/api/organizations", {
        signal: controller.signal,
      });
      if (current === discoveryGeneration.current && !controller.signal.aborted) setOrganizations(result.organizations);
    } catch (e) {
      if (current === discoveryGeneration.current && !controller.signal.aborted && !isAbortError(e)) {
        setDiscoveryError(e instanceof Error ? e.message : t("editorial.organizations.discoveryError", "Organizations could not be loaded."));
      }
    } finally {
      if (discoveryController.current === controller) discoveryController.current = null;
      if (current === discoveryGeneration.current && !controller.signal.aborted) setDiscoveryLoading(false);
    }
  };
  const selected = organizations?.find((organization) => organization.id === organizationId);
  return <div className="space-y-4">
    <div className="flex flex-wrap items-center gap-3">
      <Button variant="outline" onClick={() => void discover()} disabled={busy || discoveryLoading || Boolean(organizationId)}>{t("editorial.organizations.find", "Find organizations")}</Button>
      {organizations && <label className="text-sm">{t("editorial.organizations.workspace", "Workspace")}
        <select aria-label={t("editorial.organizations.workspace", "Workspace")} className="ml-2 rounded-md border bg-background p-2" value={organizationId} disabled={busy} onChange={(event) => setOrganizationId(event.target.value)}>
          <option value="">{t("editorial.organizations.defaultWorkspace", "Default editorial workspace")}</option>
          {organizations.map((organization) => <option value={organization.id} key={organization.id}>{organization.name}</option>)}
        </select>
      </label>}
      {organizations?.length === 0 && <span className="text-sm">{t("editorial.organizations.none", "No active organizations available.")}</span>}
    </div>
    {discoveryError && <p role="alert">{discoveryError}</p>}
    {selected ? <OrganizationProjects key={selected.id} organization={selected} /> : <LegacyEditorialWorkbench onBusyChange={setBusy} />}
  </div>;
}

export default function EditorialWorkbenchPage() {
  const [userId, setUserId] = useState<string | null>(null);
  useEffect(() => {
    let active = true;
    let generation = 0;
    const { data: { subscription } } = supabase.auth.onAuthStateChange((_event, session) => {
      generation += 1;
      if (active) setUserId(session?.user?.id ?? null);
    });
    const initial = generation;
    void supabase.auth.getSession().then(({ data: { session } }) => {
      if (active && generation === initial) setUserId(session?.user?.id ?? null);
    }).catch(() => { if (active && generation === initial) setUserId(null); });
    return () => { active = false; subscription.unsubscribe(); };
  }, []);
  return userId ? <EditorialWorkspace key={userId} /> : null;
}
