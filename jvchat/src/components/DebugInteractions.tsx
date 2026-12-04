import {
  useState,
  useEffect,
  useRef,
  useLayoutEffect,
  useCallback,
  useMemo,
} from "react";
import { apiClient } from "../config/api";
import {
  getSelectedAgent,
  getDebugInteractionsPageSize,
  setDebugInteractionsPageSize,
  getDebugInteractionsUserFilter,
  setDebugInteractionsUserFilter,
  DEBUG_INTERACTIONS_PAGE_SIZES,
  type DebugInteractionsPageSize,
} from "../utils/storage";
import { useTheme } from "../context/ThemeContext";
import { JsonViewer } from "./JsonViewer";
import { JsonCodeEditor } from "./JsonCodeEditor";
import { SearchableSelect } from "./ui/searchable-select";
import { tryParseJsonDisplay } from "../utils/tryParseJsonDisplay";
import { truncate } from "../utils/truncate";
import { preserveScroll } from "../utils/preserveScroll";
import {
  observationReplayForMetric,
  resolveRetestTools,
  toolCallsForMetric,
  type DebugToolCall,
} from "../lib/debugToolCalls";
import {
  buildExportV2,
  buildQueryPayload,
  buildReplaySnapshot,
  formatCopyPrompt,
  formatImproveSystemPrompt,
  normalizeLiteLLMModelId,
  parseImportFile,
  unwrapQueryActionResponse,
  type DebugExportSelection,
  type ReplaySnapshot,
} from "../lib/debugReplay";

/** Code / text fields: black in dark theme, off-grey in light theme */
function debugCodePanelClass(isDark: boolean) {
  return isDark
    ? "bg-black border border-zinc-700 text-zinc-200 placeholder-zinc-500"
    : "bg-zinc-100 border border-zinc-300 text-zinc-900 placeholder-zinc-600";
}

/**
 * Build a human-readable label for an observability metric.
 *
 * Bridge observability mixes event types on the same Interaction
 * (helm_shift, model_call, etc.). Without the event_type prefix and a
 * type-specific summary, helm_shift events render as bare "Interaction"
 * rows that the inspector can't fill — produces dead-air gaps in the UI.
 */
function isHarnessJournalMetric(metric: any): boolean {
  return typeof metric?.kind === "string" && metric.kind.startsWith("harness.");
}

function extractResponseText(value: unknown): string {
  if (typeof value === "string") return value.trim();
  if (value == null) return "";
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

/**
 * Response-row label: show what this specific LLM turn produced, truncated by
 * CSS. Never fall back to the interaction-level response — that repeats the
 * same final answer on every turn. Non-string payloads (structured output,
 * tool calls) are shown as JSON strings.
 */
function formatMetricResponseLabel(metric: any): string {
  const data = metric?.data || {};
  if (data.response !== undefined && data.response !== null) {
    const ownResponse = extractResponseText(data.response);
    if (ownResponse) return ownResponse;
  }
  if (Array.isArray(data.tool_calls) && data.tool_calls.length > 0) {
    const toolCalls = extractResponseText(data.tool_calls);
    if (toolCalls) return toolCalls;
  }
  return formatMetricLabel(metric);
}

function formatMetricLabel(metric: any): string {
  if (isHarnessJournalMetric(metric)) {
    return String(metric.kind);
  }
  const data = metric?.data || {};
  const eventType = metric?.event_type || "";
  if (eventType === "helm_shift") {
    const from = data.from_helm || "(start)";
    const to = data.to_helm || "?";
    const src = data.routing_source ? ` · ${data.routing_source}` : "";
    return `helm_shift: ${from} → ${to}${src}`;
  }
  if (eventType === "model_call") {
    const head =
      typeof data.response === "string" && data.response.trim()
        ? data.response
        : data.model || "model_call";
    return `model_call · ${head}`;
  }
  if (eventType) {
    // Surface any other event type explicitly so it's never opaque.
    return eventType;
  }
  // Legacy / unknown payload — fall back to the historical heuristic.
  return data.response || data.model || "Interaction";
}

function ResponseJsonOrText({
  value,
  isDark,
  maxHeight = "min(55vh, 520px)",
}: {
  value: string;
  isDark: boolean;
  maxHeight?: string;
}) {
  const parsed = tryParseJsonDisplay(value);
  if (parsed != null) {
    return (
      <JsonViewer
        data={parsed}
        dark={isDark}
        maxHeight={maxHeight}
      />
    );
  }
  return (
    <div
      className={`rounded-lg border p-4 text-sm ${
        isDark ? "bg-black border-zinc-700" : "bg-zinc-100 border-zinc-300"
      }`}
    >
      <pre
        className={`whitespace-pre-wrap font-mono text-xs ${
          isDark ? "text-zinc-300" : "text-zinc-800"
        }`}
      >
        {value}
      </pre>
    </div>
  );
}

function DebugToolCallCard({
  tool,
  isDark,
}: {
  tool: DebugToolCall;
  isDark: boolean;
}) {
  const hasArgs = Object.keys(tool.args).length > 0;
  const resultText =
    tool.result === undefined
      ? null
      : typeof tool.result === "string"
        ? tool.result
        : JSON.stringify(tool.result, null, 2);
  const parsedResult =
    resultText !== null ? tryParseJsonDisplay(resultText) : null;
  return (
    <div
      className={`rounded-lg border ${
        isDark ? "bg-black border-zinc-700" : "bg-zinc-100 border-zinc-300"
      }`}
    >
      <div
        className={`px-4 py-2 text-sm border-b ${
          isDark ? "border-zinc-700 text-zinc-200" : "border-zinc-300 text-zinc-800"
        }`}
      >
        Used tool: <b>{tool.toolName}</b>
      </div>
      {hasArgs && (
        <div className="px-4 py-2">
          <JsonViewer
            data={tool.args}
            dark={isDark}
            maxHeight="240px"
          />
        </div>
      )}
      {resultText !== null && (
        <div
          className={`px-4 py-2 border-t border-dashed ${
            isDark ? "border-zinc-700" : "border-zinc-300"
          }`}
        >
          <p
            className={`font-semibold text-sm mb-1 ${
              tool.isError
                ? "text-red-500"
                : isDark
                  ? "text-zinc-200"
                  : "text-zinc-800"
            }`}
          >
            Result:
          </p>
          {parsedResult != null ? (
            <JsonViewer
              data={parsedResult}
              dark={isDark}
              maxHeight="400px"
            />
          ) : (
            <pre
              className={`whitespace-pre-wrap font-mono text-xs ${
                isDark ? "text-zinc-300" : "text-zinc-800"
              }`}
            >
              {resultText}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}

interface DebugInteractionsProps {
  onClose?: () => void;
  isEmbedded?: boolean;
}

export function DebugInteractions({
  onClose,
  isEmbedded = false,
}: DebugInteractionsProps) {
  const [parentInteractions, setParentInteractions] = useState<any[]>([]);
  const [modelAction, setModelAction] = useState<any>(null);
  /** All LM actions registered on the agent, keyed by provider name. */
  const [modelActions, setModelActions] = useState<Record<string, any>>({});
  /** Provider selected in the per-interaction replay section. */
  const [selectedProvider, setSelectedProvider] = useState<string>("");
  /** Provider selected in the improve-prompt section. */
  const [improveProvider, setImproveProvider] = useState<string>("");
  const [pagination, setPagination] = useState<{
    page: number;
    page_size: number;
    total: number;
    total_pages: number;
  } | null>(null);
  const [targetAgentId, setTargetAgentId] = useState<string | null>(null);
  const [selectedInteraction, setSelectedInteraction] = useState<any>(null);
  const [selectedParentIndex, setSelectedParentIndex] = useState<number | null>(
    null,
  );
  const [selectedMetricIndex, setSelectedMetricIndex] = useState<number | null>(
    null,
  );
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<any>(null);
  /** Editable model for retest: request_model, else LM action model, else metric model. */
  const [replayModel, setReplayModel] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [darkMode, setDarkMode] = useState(false);
  const { theme: appTheme } = useTheme();
  const [historyText, setHistoryText] = useState("");
  const [showHistory, setShowHistory] = useState(false);
  /** Editable this-turn tool replay (assistant + tool messages after the user). */
  const [replayText, setReplayText] = useState("[]");
  /** Editable tool definitions sent on retest. */
  const [toolsText, setToolsText] = useState("[]");
  const replaySyncKeyRef = useRef("");
  const pendingImportSelectionRef = useRef<DebugExportSelection | null>(null);
  const skipEditorSyncRef = useRef(false);
  const [improveInstruction, setImproveInstruction] = useState("");
  const [improveModel, setImproveModel] = useState("gpt-4o");
  const [improving, setImproving] = useState(false);
  const [improveResult, setImproveResult] = useState("");
  const [selectedUserId, setSelectedUserId] = useState<string | null>(() =>
    getDebugInteractionsUserFilter(),
  );
  const selectedUserIdRef = useRef<string | null>(null);
  const [pageSize, setPageSize] = useState<DebugInteractionsPageSize>(() =>
    getDebugInteractionsPageSize(),
  );
  const pageSizeRef = useRef<DebugInteractionsPageSize>(getDebugInteractionsPageSize());
  pageSizeRef.current = pageSize;
  const targetAgentIdRef = useRef<string | null>(null);
  targetAgentIdRef.current = targetAgentId;
  const [knownUserIds, setKnownUserIds] = useState<string[]>([]);
  const [userNamesByUserId, setUserNamesByUserId] = useState<
    Record<string, string>
  >({});
  /** Full user directory from the memory endpoint (id + display name only). */
  const [allUsers, setAllUsers] = useState<
    { userId: string; name?: string }[]
  >([]);
  const [usersTotal, setUsersTotal] = useState(0);
  const [usersTruncated, setUsersTruncated] = useState(false);
  const [usersLoading, setUsersLoading] = useState(false);
  const [purging, setPurging] = useState(false);
  const [deletingUser, setDeletingUser] = useState(false);
  /** Pending destructive action shown in confirmation modal (scope snapshotted at open). */
  const [memoryConfirm, setMemoryConfirm] = useState<
    | null
    | {
        kind: "purge";
        scope: { conversation_id?: string; user_id?: string };
      }
    | { kind: "delete"; userId: string }
  >(null);

  useEffect(() => {
    selectedUserIdRef.current = selectedUserId;
  }, [selectedUserId]);

  // When a model_call interaction is selected, auto-switch the provider
  // selector to the provider recorded in the metric (observability_metrics
  // → data.provider). Falls back to the first available provider if the
  // recorded one isn't installed on this agent.
  useEffect(() => {
    if (skipEditorSyncRef.current) return;
    if (!selectedInteraction) return;
    if (selectedInteraction.event_type !== "model_call") return;
    const metricProvider = selectedInteraction.data?.provider;
    let nextAction: any = null;
    if (metricProvider && modelActions[metricProvider]) {
      setSelectedProvider(metricProvider);
      nextAction = modelActions[metricProvider];
      setModelAction(nextAction);
    } else {
      const fallback = Object.keys(modelActions)[0] || "";
      if (fallback) {
        setSelectedProvider(fallback);
        nextAction = modelActions[fallback];
        setModelAction(nextAction);
      }
    }
    // Prefer request_model (agent-configured id, e.g. openai/gpt-4.1), never
    // prefer the API-resolved snapshot (gpt-4.1-2025-04-14) when request_model exists.
    setReplayModel(
      selectedInteraction.data?.request_model ||
        nextAction?.context?.model ||
        selectedInteraction.data?.model ||
        "",
    );
  }, [selectedInteraction, modelActions]);

  const userRef = useRef<HTMLTextAreaElement>(null);
  const systemRef = useRef<HTMLTextAreaElement>(null);
  const improveInstructionRef = useRef<HTMLTextAreaElement>(null);
  const improveResultRef = useRef<HTMLTextAreaElement>(null);
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const panelRootRef = useRef<HTMLDivElement>(null);
  const lastFocusedInteractionId = useRef<string | null>(null);
  const initialLoadDone = useRef(false);
  /** `${agentId}|${userId}|${pageSize}` applied by the last page-1 fetch. */
  const appliedFilterKeyRef = useRef<string | null>(null);

  const adjustHeight = (el: HTMLTextAreaElement | null) => {
    if (!el) return;

    // Find the scrolling parent correctly
    const scrollParent = scrollContainerRef.current;
    const scrollPos = scrollParent ? scrollParent.scrollTop : window.scrollY;

    // Temporarily disable transitions to avoid jumping if any exist
    const transition = el.style.transition;
    el.style.transition = "none";

    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;

    el.style.transition = transition;

    // Restore scroll position immediately to prevent jumping
    if (scrollParent) {
      scrollParent.scrollTop = scrollPos;
    } else {
      window.scrollTo(0, scrollPos);
    }
  };

  const scrollPanelToTop = useCallback(() => {
    if (isEmbedded) {
      const el = scrollContainerRef.current;
      if (el) el.scrollTop = 0;
      return;
    }
    if (typeof window === "undefined" || !panelRootRef.current) return;
    const top =
      panelRootRef.current.getBoundingClientRect().top +
      (window.scrollY || window.pageYOffset || 0);
    window.scrollTo({ top, behavior: "auto" });
  }, [isEmbedded]);

  const selectInteraction = useCallback(
    (parentIdx: number, metricIdx: number, parentsData: any[]) => {
      // Selections should always land at the panel top instead of inheriting
      // the previous scroll position (or the editor autofocus position).
      scrollPanelToTop();
      setSelectedParentIndex(parentIdx);
      setSelectedMetricIndex(metricIdx);

      const parent = parentsData[parentIdx];
      if (!parent) return;

      const metric = parent.metrics[metricIdx];
      if (!metric) return;

      const pd = metric.data || {};
      // Get history from metric data or parent's conversation history
      const history = pd.history || parent.conversationHistory || [];
      const metricKey = `${parent.id}:${metricIdx}:${metric.timestamp ?? ""}`;

      setSelectedInteraction({
        id: metric.id || metricKey,
        parentId: parent.id,
        metricIndex: metricIdx,
        // ADR-0009 / observability: every metric carries event_type +
        // data. Surface both so the inspector can render type-specific
        // payloads (helm_shift, model_call, etc.) rather than treating
        // every entry as a model_call (the historical default that
        // produced "[N] Interaction" placeholder rows with empty
        // prompt fields for helm_shift events).
        event_type: metric.event_type || "model_call",
        raw_data: pd,
        data: {
          user_prompt: pd.user_prompt || pd.prompt || "",
          system_prompt: pd.system_prompt || "",
          response: pd.response || "",
          model: pd.model || "",
          request_model: pd.request_model || "",
          provider: pd.provider || "",
          history: history,
          tools: Array.isArray(pd.tools) ? pd.tools : [],
          tool_names: Array.isArray(pd.tool_names) ? pd.tool_names : [],
          tool_calls: Array.isArray(pd.tool_calls) ? pd.tool_calls : [],
          finish_reason: pd.finish_reason || "",
          called_by: pd.called_by || "",
          usage: pd.usage || null,
          temperature: typeof pd.temperature === "number" ? pd.temperature : undefined,
          max_tokens: typeof pd.max_tokens === "number" ? pd.max_tokens : undefined,
          tool_choice: pd.tool_choice,
          parallel_tool_calls:
            typeof pd.parallel_tool_calls === "boolean"
              ? pd.parallel_tool_calls
              : undefined,
        },
      });
      setTestResult(null);
    },
    [scrollPanelToTop],
  );

  const extractUserIdsFromLogs = useCallback((logs: any[]) => {
    const ids = new Set<string>();
    for (const log of logs || []) {
      const uid =
        log.log_data?.user_id || log.log_data?.interaction_data?.user_id;
      if (uid) ids.add(uid);
    }
    return Array.from(ids).sort();
  }, []);

  const mapLogsToParents = useCallback((logs: any[]) => {
    return (logs || [])
      .map((log: any) => {
        const interactionData = log.log_data?.interaction_data || {};
        const metrics = (interactionData.observability_metrics || []).filter(
          (m: any) =>
            !isHarnessJournalMetric(m) && m?.event_type !== "model_attempt",
        );
        const utterance = interactionData.utterance;
        const conversationHistory =
          interactionData.conversation_history || [];
        const user_id =
          log.log_data?.user_id || interactionData.user_id;
        const conversation_id =
          log.log_data?.conversation_id ?? interactionData.conversation_id;
        return {
          id: log.log_id,
          utterance,
          metrics,
          conversationHistory,
          agentTrace: interactionData.agent_trace || [],
          user_id,
          conversation_id,
        };
      })
      .filter((p: any) => p.metrics && p.metrics.length > 0);
  }, []);

  const loadMore = useCallback(async () => {
    if (
      !targetAgentId ||
      !pagination ||
      pagination.page >= pagination.total_pages
    )
      return;
    setLoadingMore(true);
    setError(null);
    try {
      const nextPage = pagination.page + 1;
      const logsResponse = await apiClient.getLogs({
        category: "INTERACTION",
        agent_id: targetAgentId,
        user_id: selectedUserId ?? undefined,
        page: nextPage,
        page_size: pageSize,
      });
      setPagination(logsResponse.pagination);
      const newParents = mapLogsToParents(logsResponse.logs || []);
      setParentInteractions((prev) => [...prev, ...newParents]);
      setKnownUserIds((prev) =>
        [...new Set([...prev, ...extractUserIdsFromLogs(logsResponse.logs || [])])].sort()
      );
    } catch (err: any) {
      setError(err.message || "Failed to load more logs");
    } finally {
      setLoadingMore(false);
    }
  }, [
    targetAgentId,
    pagination,
    selectedUserId,
    mapLogsToParents,
    extractUserIdsFromLogs,
    pageSize,
  ]);

  const initializeDebugSession = useCallback(async () => {
    initialLoadDone.current = false;
    appliedFilterKeyRef.current = null;
    setLoading(true);
    setError(null);
    // Drop the previous agent's directory so a stale list never renders
    // while the new one loads. The picker is hidden during loading.
    setAllUsers([]);
    setUsersTotal(0);
    setUsersTruncated(false);
    setKnownUserIds([]);
    setUserNamesByUserId({});
    // Don't reset selectedUserId to preserve filters on refresh

    let agentsData;
    try {
      agentsData = await apiClient.getAgents();
    } catch (error: any) {
      if (error.response?.status === 401 || error.message?.includes("401")) {
        setError("Session expired. Please log in again.");
      } else {
        setError(error.message || "Authentication failed");
      }
      setLoading(false);
      return;
    }

    try {
      if (!agentsData || !agentsData.agents) throw new Error("No agents found");

      const selectedAgentName = getSelectedAgent();
      const targetAgent = selectedAgentName
        ? agentsData.agents.find(
            (a: any) => a.context?.name === selectedAgentName,
          )
        : agentsData.agents[0];

      if (!targetAgent) throw new Error("No agents found");

      setTargetAgentId(targetAgent.id);

      const actionsData = await apiClient.getActions(targetAgent.id);
      const actions = actionsData.actions || [];
      // Collect language-model actions only. Require *LanguageModelAction so
      // OpenAIEmbeddingModelAction (provider "openai") is not posted to /query.
      // Provider allowlist still drops channel/other actions that happen to
      // expose a provider field (e.g. WhatsAppAction "wwebjs").
      const ALLOWED_PROVIDERS = [
        "openai",
        "ollama",
        "litellm",
        "anthropic",
        "openrouter",
        "groq",
      ] as const;
      const lmActions: Record<string, any> = {};
      for (const a of actions) {
        const provider = a.context?.provider;
        const entity = String(a.entity || "");
        if (
          provider &&
          entity.endsWith("LanguageModelAction") &&
          (ALLOWED_PROVIDERS as readonly string[]).includes(provider)
        ) {
          lmActions[provider] = a;
        }
      }
      setModelActions(lmActions);

      // Prefer OpenAI LM when present; otherwise first LM (often litellm).
      const defaultProvider =
        lmActions["openai"] ? "openai" : Object.keys(lmActions)[0] || "";
      setSelectedProvider(defaultProvider);
      setImproveProvider(defaultProvider);
      setModelAction(lmActions[defaultProvider] || null);

      setUsersLoading(true);
      const [logsResponse, directory] = await Promise.all([
        apiClient.getLogs({
          category: "INTERACTION",
          agent_id: targetAgent.id,
          user_id: selectedUserIdRef.current ?? undefined,
          page: 1,
          page_size: pageSizeRef.current,
        }),
        // The directory is admin-only; a non-admin session must not break
        // the interaction view, so failures degrade to log-derived ids.
        apiClient
          .getAllUsers(targetAgent.id)
          .catch(() => ({ users: [], total: 0, truncated: false })),
      ]);

      setPagination(logsResponse.pagination);

      const parents = mapLogsToParents(logsResponse.logs || []);
      setParentInteractions(parents);

      setAllUsers(directory.users);
      setUsersTotal(directory.total);
      setUsersTruncated(directory.truncated);
      setUserNamesByUserId((prev) => {
        const next = { ...prev };
        for (const user of directory.users) {
          if (user.name) next[user.userId] = user.name;
        }
        return next;
      });

      const userIds = extractUserIdsFromLogs(logsResponse.logs || []);
      setKnownUserIds((prev) =>
        [
          ...new Set([
            ...prev,
            ...directory.users.map((user) => user.userId),
            ...userIds,
          ]),
        ].sort(),
      );

      if (parents.length > 0) {
        const latestParentIdx = 0;
        const latestMetricIdx = parents[latestParentIdx].metrics.length - 1;
        selectInteraction(latestParentIdx, latestMetricIdx, parents);
      }
      appliedFilterKeyRef.current = `${targetAgent.id}|${
        selectedUserIdRef.current ?? ""
      }|${pageSizeRef.current}`;
      initialLoadDone.current = true;
    } catch (err: any) {
      console.error(err);

      if (err.code === "ERR_NETWORK" || err.message === "Network Error") {
        setError(
          "Cannot connect to server. Please check if the jvagent server is running and CORS is enabled.",
        );
      } else {
        setError(err.message || "Failed to load interaction logs");
      }
    } finally {
      setLoading(false);
      setUsersLoading(false);
    }
  }, [selectInteraction, mapLogsToParents, extractUserIdsFromLogs]);

  const hasMorePages = pagination && pagination.page < pagination.total_pages;

  const effectiveParents = useMemo(() => {
    if (!selectedUserId) return parentInteractions;
    return parentInteractions.filter((p) => p.user_id === selectedUserId);
  }, [parentInteractions, selectedUserId]);

  const interactionOptions = useMemo(() => {
    return effectiveParents.map((p, idx) => {
      const showUser =
        knownUserIds.length > 1 && !selectedUserId && Boolean(p.user_id);
      const userName = p.user_id ? userNamesByUserId[p.user_id] : undefined;
      const userLabel = p.user_id
        ? userName
          ? `${userName} (${p.user_id})`
          : p.user_id
        : "";
      const prefix = showUser ? `[${userLabel}] ` : "";
      const text = p.utterance || "(no utterance)";
      return {
        value: idx,
        label: `[${idx + 1}] ${prefix}${truncate(text, showUser ? 80 : 100)}`,
        searchText: [text, p.user_id || "", userLabel, String(idx + 1)].join(
          " ",
        ),
      };
    });
  }, [
    effectiveParents,
    knownUserIds,
    selectedUserId,
    userNamesByUserId,
  ]);

  const selectedMetricToolCalls = useMemo(() => {
    if (selectedParentIndex == null || selectedMetricIndex == null) return [];
    const parent = effectiveParents[selectedParentIndex];
    if (!parent) return [];
    return toolCallsForMetric(
      parent.agentTrace,
      parent.metrics,
      selectedMetricIndex,
    );
  }, [effectiveParents, selectedParentIndex, selectedMetricIndex]);

  const retestTools = useMemo(() => {
    if (!selectedInteraction) {
      return { tools: [] as unknown[], source: "none" as const };
    }
    const parent =
      selectedParentIndex != null
        ? effectiveParents[selectedParentIndex]
        : null;
    return resolveRetestTools({
      tools: selectedInteraction.data?.tools,
      toolNames: selectedInteraction.data?.tool_names,
      toolCalls: selectedInteraction.data?.tool_calls,
      siblingMetrics: parent?.metrics,
    });
  }, [selectedInteraction, selectedParentIndex, effectiveParents]);

  const defaultReplay = useMemo(() => {
    const parent =
      selectedParentIndex != null
        ? effectiveParents[selectedParentIndex]
        : null;
    if (!parent || selectedMetricIndex == null) return [];
    return observationReplayForMetric(
      parent.agentTrace,
      parent.metrics,
      selectedMetricIndex,
    );
  }, [effectiveParents, selectedParentIndex, selectedMetricIndex]);

  const refreshInteractionLogsPage1 = useCallback(async () => {
    const agentId = targetAgentIdRef.current ?? targetAgentId;
    if (!agentId) return;
    setLoading(true);
    setError(null);
    try {
      const logsResponse = await apiClient.getLogs({
        category: "INTERACTION",
        agent_id: agentId,
        user_id: selectedUserId ?? undefined,
        page: 1,
        page_size: pageSize,
      });
      setPagination(logsResponse.pagination);
      const parents = mapLogsToParents(logsResponse.logs || []);
      setParentInteractions(parents);
      setKnownUserIds((prev) =>
        [...new Set([...prev, ...extractUserIdsFromLogs(logsResponse.logs || [])])].sort()
      );
      if (parents.length > 0) {
        selectInteraction(0, parents[0].metrics.length - 1, parents);
      } else {
        setSelectedParentIndex(null);
        setSelectedMetricIndex(null);
        setSelectedInteraction(null);
      }
    } catch (err: any) {
      setError(err.message || "Failed to load logs");
    } finally {
      setLoading(false);
    }
  }, [
    targetAgentId,
    selectedUserId,
    pageSize,
    mapLogsToParents,
    extractUserIdsFromLogs,
    selectInteraction,
  ]);

  const purgeScopeParams = useMemo((): {
    conversation_id?: string;
    user_id?: string;
  } | null => {
    if (!targetAgentId) return null;
    const row =
      selectedParentIndex != null &&
      selectedParentIndex >= 0 &&
      effectiveParents[selectedParentIndex]
        ? effectiveParents[selectedParentIndex]
        : null;
    const cid = row?.conversation_id;
    if (cid) return { conversation_id: cid };
    if (selectedUserId) return { user_id: selectedUserId };
    return null;
  }, [
    targetAgentId,
    selectedParentIndex,
    effectiveParents,
    selectedUserId,
  ]);

  useEffect(() => {
    initializeDebugSession();
  }, [initializeDebugSession]);

  useEffect(() => {
    if (effectiveParents.length === 0) {
      setSelectedParentIndex(null);
      setSelectedMetricIndex(null);
      setSelectedInteraction(null);
      return;
    }
    const currentParent =
      selectedParentIndex != null ? effectiveParents[selectedParentIndex] : null;
    const parentId = selectedInteraction?.parentId;
    const storedMetricIdx = selectedInteraction?.metricIndex;
    const parentWithMetric = parentId
      ? effectiveParents.find((p) => p.id === parentId)
      : null;
    const metricIdx =
      typeof storedMetricIdx === "number" ? storedMetricIdx : -1;
    if (
      parentWithMetric &&
      metricIdx >= 0 &&
      metricIdx < (parentWithMetric.metrics?.length || 0)
    ) {
      const newParentIdx = effectiveParents.indexOf(parentWithMetric);
      if (newParentIdx !== selectedParentIndex || selectedMetricIndex !== metricIdx) {
        selectInteraction(newParentIdx, metricIdx, effectiveParents);
      }
    } else if (
      !currentParent ||
      selectedParentIndex == null ||
      selectedParentIndex >= effectiveParents.length
    ) {
      selectInteraction(0, effectiveParents[0].metrics.length - 1, effectiveParents);
    }
  }, [effectiveParents, selectedUserId]);

  useEffect(() => {
    const agentId = targetAgentIdRef.current;
    if (!initialLoadDone.current || !agentId) return;
    // Guard on the applied agent/user/page-size tuple rather than on the
    // refresh function identity: the identity changes when the agent id is
    // resolved, which otherwise refetched page 1 right after the initial load.
    const key = `${agentId}|${selectedUserId ?? ""}|${pageSize}`;
    if (appliedFilterKeyRef.current === key) return;
    appliedFilterKeyRef.current = key;
    refreshInteractionLogsPage1();
  }, [selectedUserId, pageSize, refreshInteractionLogsPage1]);

  useEffect(() => {
    if (skipEditorSyncRef.current) {
      setShowHistory(true);
      return;
    }
    const historyData = selectedInteraction?.data?.history;
    const hasHistory = Array.isArray(historyData);

    setHistoryText(
      hasHistory && historyData.length > 0
        ? JSON.stringify(historyData, null, 2)
        : "",
    );
    setShowHistory(true); // Always show history section so users can see/edit it

    if (
      selectedInteraction?.id &&
      selectedInteraction.id !== lastFocusedInteractionId.current
    ) {
      lastFocusedInteractionId.current = selectedInteraction.id;
      // Focus without letting the browser scroll the mid-page editor into view.
      setTimeout(
        () => userRef.current?.focus?.({ preventScroll: true }),
        0,
      );
    } else if (!selectedInteraction) {
      lastFocusedInteractionId.current = null;
    }
  }, [selectedInteraction]);

  const replaySyncKey = [
    selectedInteraction?.id ?? "",
    selectedMetricIndex ?? "",
    defaultReplay.length,
    retestTools.source,
    Array.isArray(retestTools.tools) ? retestTools.tools.length : 0,
    // Fingerprint payload size so a log refresh with same id:index still resets.
    (() => {
      try {
        return `${JSON.stringify(defaultReplay).length}:${JSON.stringify(retestTools.tools).length}`;
      } catch {
        return "0";
      }
    })(),
  ].join(":");
  useEffect(() => {
    if (skipEditorSyncRef.current) return;
    if (replaySyncKey === replaySyncKeyRef.current) return;
    replaySyncKeyRef.current = replaySyncKey;
    setReplayText(
      defaultReplay.length > 0 ? JSON.stringify(defaultReplay, null, 2) : "[]",
    );
    setToolsText(
      Array.isArray(retestTools.tools) && retestTools.tools.length > 0
        ? JSON.stringify(retestTools.tools, null, 2)
        : "[]",
    );
  }, [replaySyncKey, defaultReplay, retestTools]);

  useLayoutEffect(() => {
    adjustHeight(userRef.current);
  }, [selectedInteraction?.data.user_prompt, loading]);

  useLayoutEffect(() => {
    adjustHeight(systemRef.current);
  }, [selectedInteraction?.data.system_prompt, loading]);

  useLayoutEffect(() => {
    adjustHeight(improveInstructionRef.current);
  }, [improveInstruction, loading]);

  useLayoutEffect(() => {
    adjustHeight(improveResultRef.current);
  }, [improveResult, loading]);

  useEffect(() => {
    const sel = pendingImportSelectionRef.current;
    if (sel && selectedInteraction) {
      pendingImportSelectionRef.current = null;
      replaySyncKeyRef.current = replaySyncKey;
      let parsedHistory = Array.isArray(selectedInteraction.data?.history)
        ? selectedInteraction.data.history
        : [];
      try {
        const parsed = sel.historyText.trim()
          ? JSON.parse(sel.historyText)
          : [];
        if (Array.isArray(parsed)) parsedHistory = parsed;
      } catch {
        // Keep metric history when the exported editor JSON is invalid.
      }
      setHistoryText(sel.historyText);
      setReplayText(sel.replayText);
      setToolsText(sel.toolsText);
      if (sel.replayModel) setReplayModel(sel.replayModel);
      if (sel.provider && modelActions[sel.provider]) {
        setSelectedProvider(sel.provider);
        setModelAction(modelActions[sel.provider]);
      }
      setTestResult(sel.testResult ?? null);
      setSelectedInteraction((si: any) =>
        si
          ? {
              ...si,
              data: {
                ...si.data,
                user_prompt: sel.user_prompt,
                system_prompt: sel.system_prompt,
                history: parsedHistory,
              },
            }
          : si,
      );
      return;
    }
    if (skipEditorSyncRef.current) {
      skipEditorSyncRef.current = false;
    }
  }, [selectedInteraction, replaySyncKey, modelActions]);

  const liveSnapshot = useCallback(():
    | { ok: true; snapshot: ReplaySnapshot }
    | { ok: false; error: string } => {
    if (!selectedInteraction) {
      return { ok: false, error: "Cannot retest: no interaction selected." };
    }
    return buildReplaySnapshot({
      user: selectedInteraction.data.user_prompt || "",
      system: selectedInteraction.data.system_prompt || "",
      historyText,
      replayText,
      toolsText,
      model: (replayModel || "").trim(),
      provider: selectedProvider || "",
      response: selectedInteraction.data.response || "",
      toolCalls: selectedInteraction.data.tool_calls,
      finishReason: selectedInteraction.data.finish_reason || "",
      calledBy: selectedInteraction.data.called_by,
      usage: selectedInteraction.data.usage,
      toolSource: retestTools.source,
      temperature: selectedInteraction.data.temperature,
      maxTokens: selectedInteraction.data.max_tokens,
      toolChoice: selectedInteraction.data.tool_choice,
      parallelToolCalls: selectedInteraction.data.parallel_tool_calls,
    });
  }, [
    selectedInteraction,
    historyText,
    replayText,
    toolsText,
    replayModel,
    selectedProvider,
    retestTools.source,
  ]);

  const copyLivePrompt = async (withImprove: boolean) => {
    const built = liveSnapshot();
    if (!built.ok) {
      setError(built.error);
      return;
    }
    const text = formatCopyPrompt(
      built.snapshot,
      withImprove ? improveInstruction : undefined,
    );
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      setError("Could not copy to clipboard.");
    }
  };

  const handleTest = async () => {
    if (!selectedInteraction) return;

    const actionId = modelActions[selectedProvider]?.id || modelAction?.id;
    if (!actionId || !modelAction) {
      preserveScroll(() =>
        setTestResult({
          success: false,
          error:
            "Cannot retest: no LanguageModelAction for the selected provider.",
        }),
      );
      return;
    }

    const built = liveSnapshot();
    if (!built.ok) {
      preserveScroll(() =>
        setTestResult({ success: false, error: built.error }),
      );
      return;
    }
    const snapshot = built.snapshot;

    if (!(snapshot.user || "").trim()) {
      preserveScroll(() =>
        setTestResult({
          success: false,
          error: "Cannot retest: user prompt is empty.",
        }),
      );
      return;
    }

    const originalToolCalls = selectedInteraction.data.tool_calls || [];
    const finishReason = selectedInteraction.data.finish_reason || "";
    const needsTools =
      originalToolCalls.length > 0 || finishReason === "tool_calls";
    if (needsTools && snapshot.tools.length === 0) {
      preserveScroll(() =>
        setTestResult({
          success: false,
          error:
            "Cannot retest: tool definitions were not recorded on this model_call and no tool names are available to reconstruct them.",
        }),
      );
      return;
    }

    if (!snapshot.model) {
      preserveScroll(() =>
        setTestResult({
          success: false,
          error:
            "Cannot retest: model is empty. Set a model id (e.g. openai/gpt-4.1).",
        }),
      );
      return;
    }

    preserveScroll(() => {
      setTesting(true);
      setTestResult(null);
    });

    try {
      const payload = buildQueryPayload(snapshot);
      const data = unwrapQueryActionResponse(
        await apiClient.queryAction(actionId, payload),
      );
      preserveScroll(() =>
        setTestResult({
          success: true,
          response: data.response,
          data,
        }),
      );
    } catch (error: any) {
      preserveScroll(() =>
        setTestResult({
          success: false,
          error: error.message,
        }),
      );
    } finally {
      setTesting(false);
    }
  };

  const handleImprovePrompt = async () => {
    if (!selectedInteraction || !modelAction || !improveInstruction) return;

    const built = liveSnapshot();
    if (!built.ok) {
      preserveScroll(() => setImproveResult(`Error: ${built.error}`));
      return;
    }

    preserveScroll(() => {
      setImproving(true);
      setImproveResult("");
    });

    try {
      const improvePayload = {
        prompt: formatCopyPrompt(built.snapshot, improveInstruction),
        system: formatImproveSystemPrompt(),
        model: normalizeLiteLLMModelId(improveModel),
        provider: improveProvider || undefined,
        history: [],
      };

      const improveActionId =
        modelActions[improveProvider]?.id || modelAction?.id;
      const data = unwrapQueryActionResponse(
        await apiClient.queryAction(improveActionId, improvePayload),
      );
      preserveScroll(() =>
        setImproveResult(typeof data.response === "string" ? data.response : ""),
      );
    } catch (error: any) {
      preserveScroll(() => setImproveResult(`Error: ${error.message}`));
    } finally {
      setImproving(false);
    }
  };

  const formatMemoryActionError = (err: any): string => {
    const d = err.response?.data;
    if (typeof d?.detail === "string") return d.detail;
    if (Array.isArray(d?.detail)) {
      return d.detail.map((x: { msg?: string }) => x.msg ?? JSON.stringify(x)).join("; ");
    }
    if (d?.message && typeof d.message === "string") return d.message;
    return err.message || "Request failed";
  };

  const requestPurgeConfirm = () => {
    if (!targetAgentId || !purgeScopeParams) return;
    setMemoryConfirm({ kind: "purge", scope: { ...purgeScopeParams } });
  };

  const requestDeleteUserConfirm = () => {
    if (!targetAgentId || !selectedUserId) return;
    setMemoryConfirm({ kind: "delete", userId: selectedUserId });
  };

  const confirmPurgeMemory = async () => {
    if (!targetAgentId || memoryConfirm?.kind !== "purge") return;
    const scope = memoryConfirm.scope;
    setMemoryConfirm(null);
    setPurging(true);
    setError(null);
    try {
      await apiClient.purgeAgentMemory(targetAgentId, scope);
      await refreshInteractionLogsPage1();
    } catch (err: any) {
      setError(formatMemoryActionError(err));
    } finally {
      setPurging(false);
    }
  };

  const confirmDeleteUserMemory = async () => {
    if (!targetAgentId || memoryConfirm?.kind !== "delete") return;
    const userId = memoryConfirm.userId;
    setMemoryConfirm(null);
    setDeletingUser(true);
    setError(null);
    try {
      await apiClient.deleteAgentMemoryUser(targetAgentId, userId);
      await refreshInteractionLogsPage1();
    } catch (err: any) {
      setError(formatMemoryActionError(err));
    } finally {
      setDeletingUser(false);
    }
  };

  useEffect(() => {
    if (!memoryConfirm) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMemoryConfirm(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [memoryConfirm]);

  const handleExport = () => {
    if (parentInteractions.length === 0) return;

    const dataToExport = buildExportV2({
      parentInteractions,
      pagination,
      selectedParentIndex,
      selectedMetricIndex,
      selection: selectedInteraction
        ? {
            user_prompt: selectedInteraction.data?.user_prompt || "",
            system_prompt: selectedInteraction.data?.system_prompt || "",
            historyText,
            replayText,
            toolsText,
            replayModel,
            provider: selectedProvider,
            testResult,
          }
        : null,
      agentId: targetAgentId,
    });

    const blob = new Blob([JSON.stringify(dataToExport, null, 2)], {
      type: "application/json",
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `interactions_${new Date().getTime()}.json`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  };

  const handleImport = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    const reader = new FileReader();
    reader.onload = (event) => {
      try {
        const content = event.target?.result as string;
        const imported = parseImportFile(JSON.parse(content));

        if (imported.kind === "invalid") {
          setError(imported.error);
          e.target.value = "";
          return;
        }

        if (imported.kind === "v2" || imported.kind === "v1") {
          if (imported.kind === "v2" && imported.selection) {
            skipEditorSyncRef.current = true;
            pendingImportSelectionRef.current = imported.selection;
          }
          preserveScroll(() => {
            setParentInteractions(imported.parentInteractions);
            setPagination((imported.pagination as typeof pagination) || null);
            if (imported.parentInteractions.length > 0) {
              selectInteraction(
                imported.selectedParentIndex,
                imported.selectedMetricIndex,
                imported.parentInteractions,
              );
            }
          });
        } else {
          preserveScroll(() => {
            if (parentInteractions.length === 0) {
              setSelectedParentIndex(null);
              setSelectedMetricIndex(null);
            }
            setSelectedInteraction(imported.interaction);
            setTestResult(imported.testResult);
          });
        }
      } catch (err) {
        console.error("Import failed", err);
        setError("Failed to parse import file");
      }
      e.target.value = "";
    };
    reader.readAsText(file);
  };

  const formatUserLabel = (userId: string) => {
    const name = userNamesByUserId[userId];
    return name ? `${name} (${userId})` : userId;
  };

  const userSelectOptions = useMemo(() => {
    const byId = new Map<
      string,
      { value: string; label: string; searchText: string }
    >();
    for (const user of allUsers) {
      byId.set(user.userId, {
        value: user.userId,
        label: user.name ? `${user.name} (${user.userId})` : user.userId,
        searchText: `${user.name ?? ""} ${user.userId}`,
      });
    }
    // Keep users seen in logs (or a stale persisted filter) selectable even
    // when the directory is unavailable.
    for (const id of knownUserIds) {
      if (byId.has(id)) continue;
      const name = userNamesByUserId[id];
      byId.set(id, {
        value: id,
        label: name ? `${name} (${id})` : id,
        searchText: `${name ?? ""} ${id}`,
      });
    }
    if (selectedUserId && !byId.has(selectedUserId)) {
      const name = userNamesByUserId[selectedUserId];
      byId.set(selectedUserId, {
        value: selectedUserId,
        label: name ? `${name} (${selectedUserId})` : selectedUserId,
        searchText: `${name ?? ""} ${selectedUserId}`,
      });
    }
    const entries = Array.from(byId.values()).sort((a, b) =>
      a.label.localeCompare(b.label),
    );
    return [{ value: "", label: "All users", searchText: "all users" }, ...entries];
  }, [allUsers, knownUserIds, userNamesByUserId, selectedUserId]);

  const effectiveDarkMode = isEmbedded ? appTheme === "dark" : darkMode;

  useEffect(() => {
    if (!isEmbedded || !onClose) return;
    const handleEscape = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", handleEscape);
    return () => window.removeEventListener("keydown", handleEscape);
  }, [isEmbedded, onClose]);

  const headerButtons = (
    <div className="flex items-center gap-2">
      {!isEmbedded && (
        <button
          onClick={() => setDarkMode(!effectiveDarkMode)}
          className={`px-3 py-1.5 rounded text-sm ${effectiveDarkMode ? "bg-zinc-700 hover:bg-zinc-600" : "bg-white hover:bg-zinc-100"} border ${effectiveDarkMode ? "border-zinc-600" : "border-zinc-300"}`}
        >
          {effectiveDarkMode ? "☀️ Light" : "🌙 Dark"}
        </button>
      )}
      <button
        onClick={initializeDebugSession}
        disabled={loading}
        className={
          isEmbedded
            ? `px-3 py-2 text-sm rounded-lg disabled:opacity-50 disabled:cursor-not-allowed transition-colors flex items-center gap-2 ${effectiveDarkMode ? "text-zinc-300 bg-zinc-700 hover:bg-zinc-600" : "text-zinc-700 bg-zinc-100 hover:bg-zinc-200"}`
            : `px-3 py-1.5 rounded text-sm disabled:opacity-50 disabled:cursor-not-allowed ${effectiveDarkMode ? "bg-zinc-700 hover:bg-zinc-600" : "bg-white hover:bg-zinc-100"} border ${effectiveDarkMode ? "border-zinc-600" : "border-zinc-300"}`
        }
        title="Refresh"
      >
        {isEmbedded ? (
          <>
            <svg
              className={`w-4 h-4 ${loading ? "animate-spin" : ""}`}
              fill="none"
              stroke="currentColor"
              viewBox="0 0 24 24"
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth={2}
                d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"
              />
            </svg>
            <span className="hidden sm:inline">Refresh</span>
          </>
        ) : (
          "🔄 Refresh"
        )}
      </button>
      <button
        onClick={handleExport}
        disabled={parentInteractions.length === 0}
        className={
          isEmbedded
            ? `px-3 py-2 text-sm rounded-lg disabled:opacity-50 disabled:cursor-not-allowed transition-colors ${effectiveDarkMode ? "text-zinc-300 bg-zinc-700 hover:bg-zinc-600" : "text-zinc-700 bg-zinc-100 hover:bg-zinc-200"}`
            : `px-3 py-1.5 rounded text-sm disabled:opacity-50 disabled:cursor-not-allowed ${effectiveDarkMode ? "bg-zinc-700 hover:bg-zinc-600" : "bg-white hover:bg-zinc-100"} border ${effectiveDarkMode ? "border-zinc-600" : "border-zinc-300"}`
        }
        title="Export"
      >
        {isEmbedded ? "Export" : "📤 Export"}
      </button>
      <label
        className={
          isEmbedded
            ? `px-3 py-2 text-sm rounded-lg cursor-pointer transition-colors ${effectiveDarkMode ? "text-zinc-300 bg-zinc-700 hover:bg-zinc-600" : "text-zinc-700 bg-zinc-100 hover:bg-zinc-200"}`
            : `px-3 py-1.5 rounded text-sm cursor-pointer ${effectiveDarkMode ? "bg-zinc-700 hover:bg-zinc-600" : "bg-white hover:bg-zinc-100"} border ${effectiveDarkMode ? "border-zinc-600" : "border-zinc-300"}`
        }
      >
        {isEmbedded ? "Import" : "📥 Import"}
        <input
          type="file"
          accept=".json"
          className="hidden"
          onChange={handleImport}
        />
      </label>
      {isEmbedded && onClose && (
        <button
          onClick={onClose}
          className={`p-2 rounded-lg transition-colors ${effectiveDarkMode ? "text-zinc-400 hover:text-zinc-100 hover:bg-zinc-700" : "text-zinc-600 hover:text-zinc-900 hover:bg-zinc-100"}`}
          title="Close"
          aria-label="Close debug interactions"
        >
          <svg
            className="w-5 h-5"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2}
              d="M6 18L18 6M6 6l12 12"
            />
          </svg>
        </button>
      )}
    </div>
  );

  const content = (
    <div
      ref={panelRootRef}
      className={`${isEmbedded ? `rounded-lg shadow-xl w-full h-full max-w-[95vw] max-h-[95vh] flex flex-col ${effectiveDarkMode ? "bg-zinc-900 text-zinc-100" : "bg-white"}` : `min-h-screen p-6 ${effectiveDarkMode ? "bg-zinc-900 text-zinc-100" : "bg-zinc-50 text-zinc-900"}`}`}
      onClick={(e) => isEmbedded && e.stopPropagation()}
    >
      {/* Header - matches GraphViewer when embedded */}
      <div
        className={
          isEmbedded
            ? `flex-shrink-0 border-b px-4 sm:px-6 py-4 flex items-center justify-between ${effectiveDarkMode ? "border-zinc-700" : "border-zinc-200"}`
            : "flex justify-between items-center mb-6"
        }
      >
        <h2
          className={
            isEmbedded
              ? `text-xl sm:text-2xl font-semibold ${effectiveDarkMode ? "text-zinc-100" : "text-zinc-900"}`
              : "text-2xl font-bold"
          }
        >
          {isEmbedded ? "Debug Interactions" : "Debug Interactions"}
        </h2>
        {headerButtons}
      </div>

      <div
        ref={!isEmbedded ? scrollContainerRef : undefined}
        className={
          isEmbedded ? "flex-1 overflow-hidden relative" : "max-w-full mx-auto"
        }
      >
        {isEmbedded && loading && (
          <div className={`absolute inset-0 flex items-center justify-center ${effectiveDarkMode ? "bg-zinc-900" : "bg-white"}`}>
            <div className="text-center">
              <div className={`animate-spin rounded-full h-12 w-12 border-b-2 mx-auto ${effectiveDarkMode ? "border-zinc-400" : "border-zinc-600"}`} />
              <p className={`mt-4 ${effectiveDarkMode ? "text-zinc-400" : "text-zinc-600"}`}>Loading interactions...</p>
            </div>
          </div>
        )}

        {isEmbedded && error && !loading && parentInteractions.length === 0 && (
          <div className={`absolute inset-0 flex items-center justify-center p-4 ${effectiveDarkMode ? "bg-zinc-900" : "bg-white"}`}>
            <div className={`rounded-lg p-6 max-w-md w-full ${effectiveDarkMode ? "bg-red-900/30 border border-red-800" : "bg-red-50 border border-red-200"}`}>
              <h3 className={`text-lg font-semibold mb-2 ${effectiveDarkMode ? "text-red-300" : "text-red-800"}`}>
                Error Loading Interactions
              </h3>
              <p className={`mb-4 ${effectiveDarkMode ? "text-red-300" : "text-red-700"}`}>{error}</p>
              <button
                onClick={() => {
                  setError(null);
                  initializeDebugSession();
                }}
                className={`w-full px-4 py-2 text-white rounded-lg transition-colors ${effectiveDarkMode ? "bg-red-600 hover:bg-red-500" : "bg-red-600 hover:bg-red-700"}`}
              >
                Retry
              </button>
            </div>
          </div>
        )}

        <div
          ref={isEmbedded ? scrollContainerRef : undefined}
          className={
            isEmbedded &&
            (loading || (error && parentInteractions.length === 0))
              ? "hidden"
              : isEmbedded
                ? "h-full overflow-y-auto p-4 sm:p-6"
                : ""
          }
        >
          {/* Error Display - inline for transient errors or when not embedded */}
          {error && (
            <div className={`border p-4 rounded-lg mb-4 flex justify-between items-center ${effectiveDarkMode ? "bg-red-900/30 border-red-800 text-red-300" : "bg-red-50 border-red-200 text-red-700"}`}>
              <span>{error}</span>
              <button
                onClick={() => setError(null)}
                className={`font-bold ${effectiveDarkMode ? "text-red-300 hover:text-red-100" : "text-red-700 hover:text-red-900"}`}
              >
                ×
              </button>
            </div>
          )}

          {/* Interaction Selector */}
          {!loading &&
            (parentInteractions.length > 0 ||
              userSelectOptions.length > 1 ||
              (selectedUserId && initialLoadDone.current)) && (
            <div
              className={`rounded-lg shadow-sm p-4 mb-6 border ${effectiveDarkMode ? "bg-zinc-800 border-zinc-700" : "bg-white border-zinc-200"}`}
            >
              <div className="mb-4 flex flex-col gap-4 xl:flex-row xl:flex-wrap xl:items-end xl:justify-between max-w-5xl">
                <div className="flex flex-col sm:flex-row gap-4 flex-1 min-w-0">
                {(userSelectOptions.length > 1 || selectedUserId) && (
                  <div className="min-w-0 max-w-sm flex-1">
                    <label
                      htmlFor="debug-user-select"
                      className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                    >
                      User
                    </label>
                    <SearchableSelect<string>
                      id="debug-user-select"
                      ariaLabel="Users"
                      value={selectedUserId ?? ""}
                      options={userSelectOptions}
                      onChange={(v) => {
                        const next = v === "" ? null : v;
                        setSelectedUserId(next);
                        setDebugInteractionsUserFilter(next);
                      }}
                      disabled={loading || deletingUser}
                      isDark={effectiveDarkMode}
                      emptyMessage="No matching users"
                      footerHint={
                        usersLoading
                          ? "Loading users…"
                          : usersTruncated
                            ? `Showing first ${allUsers.length} of ${usersTotal} users`
                            : undefined
                      }
                    />
                  </div>
                )}
                <div>
                  <label className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}>
                    Interactions per page
                  </label>
                  <select
                    className={`w-full max-w-xs p-2 rounded text-sm ${debugCodePanelClass(effectiveDarkMode)}`}
                    value={pageSize}
                    onChange={(e) => {
                      const n = Number(e.target.value);
                      if (
                        !DEBUG_INTERACTIONS_PAGE_SIZES.includes(
                          n as DebugInteractionsPageSize,
                        )
                      )
                        return;
                      setDebugInteractionsPageSize(n as DebugInteractionsPageSize);
                      setPageSize(n as DebugInteractionsPageSize);
                    }}
                  >
                    {DEBUG_INTERACTIONS_PAGE_SIZES.map((n) => (
                      <option key={n} value={n}>
                        {n}
                      </option>
                    ))}
                  </select>
                </div>
                </div>
                <div className="flex flex-wrap gap-2 shrink-0 items-end">
                  <button
                    type="button"
                    onClick={requestPurgeConfirm}
                    disabled={
                      loading ||
                      purging ||
                      deletingUser ||
                      !purgeScopeParams ||
                      !targetAgentId
                    }
                    title={
                      purgeScopeParams
                        ? undefined
                        : "Select a user or an interaction that includes conversation metadata"
                    }
                    className={
                      isEmbedded
                        ? `px-3 py-2 text-sm rounded-lg disabled:opacity-50 disabled:cursor-not-allowed transition-colors ${effectiveDarkMode ? "text-red-300 bg-red-950/40 hover:bg-red-900/55 border border-red-800/80" : "text-red-800 bg-red-50 hover:bg-red-100 border border-red-200"}`
                        : `px-3 py-1.5 rounded text-sm disabled:opacity-50 disabled:cursor-not-allowed ${effectiveDarkMode ? "bg-red-950/40 hover:bg-red-900/55 border border-red-800 text-red-300" : "bg-red-50 hover:bg-red-100 border border-red-200 text-red-800"}`
                    }
                  >
                    {purging ? "Purging…" : isEmbedded ? "Purge" : "🗑 Purge"}
                  </button>
                  <button
                    type="button"
                    onClick={requestDeleteUserConfirm}
                    disabled={
                      loading ||
                      purging ||
                      deletingUser ||
                      !targetAgentId ||
                      !selectedUserId
                    }
                    className={
                      isEmbedded
                        ? `px-3 py-2 text-sm rounded-lg disabled:opacity-50 disabled:cursor-not-allowed transition-colors ${effectiveDarkMode ? "text-red-300 bg-red-950/40 hover:bg-red-900/55 border border-red-800/80" : "text-red-800 bg-red-50 hover:bg-red-100 border border-red-200"}`
                        : `px-3 py-1.5 rounded text-sm disabled:opacity-50 disabled:cursor-not-allowed ${effectiveDarkMode ? "bg-red-950/40 hover:bg-red-900/55 border border-red-800 text-red-300" : "bg-red-50 hover:bg-red-100 border border-red-200 text-red-800"}`
                    }
                  >
                    {deletingUser ? "Deleting…" : isEmbedded ? "Delete user" : "🗑 Delete user"}
                  </button>
                </div>
              </div>
              {effectiveParents.length === 0 && selectedUserId ? (
                <p className={`text-sm ${effectiveDarkMode ? "text-zinc-400" : "text-zinc-500"}`}>
                  No interactions for this user in the current view.
                </p>
              ) : (
              <div className="space-y-4">
                <div>
                  <label
                    htmlFor="debug-interaction-select"
                    className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                  >
                    Interaction
                  </label>
                  <SearchableSelect
                    id="debug-interaction-select"
                    ariaLabel="Interactions"
                    value={selectedParentIndex}
                    options={interactionOptions}
                    onChange={(idx) =>
                      selectInteraction(idx, 0, effectiveParents)
                    }
                    placeholder={
                      interactionOptions.length > 0
                        ? "Select interaction"
                        : "No interactions"
                    }
                    disabled={loading || interactionOptions.length === 0}
                    isDark={effectiveDarkMode}
                    emptyMessage="No matching interactions"
                    footerHint={
                      hasMorePages
                        ? "Load more interactions below to search older entries."
                        : undefined
                    }
                  />
                </div>

                {selectedParentIndex !== null &&
                  (effectiveParents[selectedParentIndex]?.metrics?.length ?? 0) >
                    0 && (
                    <div>
                      <label
                        className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                      >
                        Responses
                      </label>
                      <div
                        role="group"
                        aria-label="Responses"
                        className="flex flex-col gap-1.5 max-h-60 overflow-y-auto"
                      >
                        {effectiveParents[selectedParentIndex].metrics.map(
                          (m: any, mi: number) => {
                            const active = mi === selectedMetricIndex;
                            const label = formatMetricResponseLabel(m);
                            return (
                              <button
                                key={mi}
                                type="button"
                                aria-pressed={active}
                                disabled={loading}
                                title={label}
                                onClick={() =>
                                  selectInteraction(
                                    selectedParentIndex,
                                    mi,
                                    effectiveParents,
                                  )
                                }
                                className={`w-full flex items-center gap-2 px-2.5 py-1.5 rounded-md border text-xs font-mono text-left transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
                                  active
                                    ? effectiveDarkMode
                                      ? "bg-zinc-600 text-white border-zinc-500"
                                      : "bg-zinc-800 text-white border-zinc-800"
                                    : effectiveDarkMode
                                      ? "bg-zinc-900 text-zinc-300 border-zinc-600 hover:bg-zinc-700"
                                      : "bg-white text-zinc-700 border-zinc-300 hover:bg-zinc-100"
                                }`}
                              >
                                <span className="flex-shrink-0 opacity-70">
                                  [{mi + 1}]
                                </span>
                                <span className="min-w-0 flex-1 truncate">
                                  {label}
                                </span>
                              </button>
                            );
                          },
                        )}
                      </div>
                    </div>
                  )}
              </div>
              )}
              {hasMorePages && (
                <div className="mt-4 flex justify-center">
                  <button
                    onClick={loadMore}
                    disabled={loadingMore}
                    className={`px-3 py-2 text-sm disabled:opacity-50 disabled:cursor-not-allowed transition-colors ${isEmbedded ? (effectiveDarkMode ? "text-zinc-300 bg-zinc-700 rounded-lg hover:bg-zinc-600" : "text-zinc-700 bg-zinc-100 rounded-lg hover:bg-zinc-200") : `rounded ${effectiveDarkMode ? "bg-zinc-700 hover:bg-zinc-600" : "bg-zinc-100 hover:bg-zinc-200"} border ${effectiveDarkMode ? "border-zinc-600" : "border-zinc-300"}`}`}
                  >
                    {loadingMore ? "Loading..." : "Load more"}
                  </button>
                </div>
              )}
            </div>
          )}

          {/* Loading State - non-embedded only; embedded uses overlay */}
          {!isEmbedded && loading && (
            <div
              className={`${effectiveDarkMode ? "bg-zinc-800" : "bg-white"} rounded-lg shadow-sm p-12 text-center border ${effectiveDarkMode ? "border-zinc-700" : "border-zinc-200"}`}
            >
              <div className="text-lg">Loading interactions...</div>
            </div>
          )}

          {/* Main Content */}
          {!loading && selectedInteraction && (
            <div
              className={`rounded-lg shadow-sm p-6 border ${effectiveDarkMode ? "bg-zinc-800 border-zinc-700" : "bg-white border-zinc-200"}`}
            >
              <div className="space-y-6">
                {/* Event Type badge — every metric carries an
                    event_type; surfacing it inline makes the inspector
                    self-describing (helm_shift events used to render
                    blank because the UI assumed model_call). */}
                {selectedInteraction.event_type && (
                  <div className="flex items-center gap-2">
                    <span
                      className={`inline-flex items-center px-2 py-0.5 rounded text-xs font-mono ${
                        effectiveDarkMode
                          ? "bg-zinc-700 text-zinc-200 border border-zinc-600"
                          : "bg-zinc-100 text-zinc-800 border border-zinc-300"
                      }`}
                    >
                      event_type: {selectedInteraction.event_type}
                    </span>
                  </div>
                )}
                {/* Non-model_call events (helm_shift, etc.) carry no
                    prompts. Show the raw data block first so the
                    operator has full observability of the event payload
                    — gaps that prompted Wave 9c. */}
                {selectedInteraction.event_type !== "model_call" &&
                  selectedInteraction.raw_data && (
                    <div>
                      <label
                        className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                      >
                        Event Data
                      </label>
                      <JsonViewer
                        data={selectedInteraction.raw_data}
                        dark={effectiveDarkMode}
                        maxHeight="min(55vh, 520px)"
                      />
                    </div>
                  )}
                {selectedMetricToolCalls.length > 0 && (
                  <div>
                    <label
                      className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                    >
                      Tool Calls
                    </label>
                    <div className="space-y-3">
                      {selectedMetricToolCalls.map((tool) => (
                        <DebugToolCallCard
                          key={tool.segmentId}
                          tool={tool}
                          isDark={effectiveDarkMode}
                        />
                      ))}
                    </div>
                  </div>
                )}
                {/* Prompt/history/model surfaces only apply to
                    model_call entries. helm_shift events carry no
                    prompts; hiding the placeholders avoids the empty
                    text-area gaps that prompted Wave 9c. */}
                {selectedInteraction.event_type === "model_call" && (
                  <>
                    {/* User Prompt */}
                    <div>
                      <label
                        className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                      >
                        User Prompt
                      </label>
                      <textarea
                        ref={userRef}
                        value={selectedInteraction.data.user_prompt}
                        onChange={(e) => {
                          setSelectedInteraction({
                            ...selectedInteraction,
                            data: {
                              ...selectedInteraction.data,
                              user_prompt: e.target.value,
                            },
                          });
                        }}
                        className={`w-full p-3 rounded text-sm font-mono ${debugCodePanelClass(effectiveDarkMode)}`}
                        style={{ overflow: "hidden" }}
                      />
                    </div>
                    {/* System Prompt */}
                    <div>
                      <label
                        className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                      >
                        System Prompt
                      </label>
                      <textarea
                        ref={systemRef}
                        value={selectedInteraction.data.system_prompt}
                        onChange={(e) => {
                          setSelectedInteraction({
                            ...selectedInteraction,
                            data: {
                              ...selectedInteraction.data,
                              system_prompt: e.target.value,
                            },
                          });
                        }}
                        className={`w-full p-3 rounded text-sm font-mono ${debugCodePanelClass(effectiveDarkMode)}`}
                        style={{ overflow: "hidden" }}
                      />
                    </div>
                  </>
                )}
                {/* History - Only show if exists AND model_call event */}
                {selectedInteraction.event_type === "model_call" && showHistory && (
                  <div>
                    <label className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}>
                      History (JSON)
                    </label>
                    <div
                      className="w-full"
                      onBlur={(e) => {
                        if (e.currentTarget.contains(e.relatedTarget as Node))
                          return;
                        try {
                          const parsed = historyText
                            ? JSON.parse(historyText)
                            : [];
                          setSelectedInteraction((si: any) =>
                            si
                              ? { ...si, data: { ...si.data, history: parsed } }
                              : si,
                          );
                        } catch (err) {
                          console.error("Invalid JSON for history:", err);
                        }
                      }}
                    >
                      <JsonCodeEditor
                        value={historyText}
                        onChange={setHistoryText}
                        dark={effectiveDarkMode}
                        height="min(320px, 42vh)"
                        className="rounded-md"
                      />
                    </div>
                  </div>
                )}
                {selectedInteraction.event_type === "model_call" && (
                  <div>
                    <label
                      className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                    >
                      This-turn tool replay (JSON)
                    </label>
                    <p
                      className={`text-xs mb-2 ${effectiveDarkMode ? "text-zinc-500" : "text-zinc-500"}`}
                    >
                      Earlier ticks of this turn, sent after the user prompt.
                      Empty on the first tick. Edit before Re-run.
                    </p>
                    <JsonCodeEditor
                      value={replayText}
                      onChange={setReplayText}
                      dark={effectiveDarkMode}
                      height="min(280px, 36vh)"
                      className="rounded-md"
                    />
                  </div>
                )}
                {selectedInteraction.event_type === "model_call" && (
                  <div>
                    <label
                      className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                    >
                      Tools (JSON)
                    </label>
                    <p
                      className={`text-xs mb-2 ${effectiveDarkMode ? "text-zinc-500" : "text-zinc-500"}`}
                    >
                      Tool definitions sent with Re-run. Stubs have names
                      only when schemas were not recorded.
                    </p>
                    <JsonCodeEditor
                      value={toolsText}
                      onChange={setToolsText}
                      dark={effectiveDarkMode}
                      height="min(280px, 36vh)"
                      className="rounded-md"
                    />
                  </div>
                )}
                {/* Model — one editable field for retest (request_model preferred). */}
                {selectedInteraction.event_type === "model_call" && (
                  <div>
                    <div className="flex items-end gap-3">
                      <div className="flex-1">
                        <label
                          className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                        >
                          Model
                        </label>
                        <input
                          type="text"
                          value={replayModel}
                          onChange={(e) => setReplayModel(e.target.value)}
                          placeholder="e.g. openai/gpt-4.1"
                          className={`w-full p-2 rounded text-sm font-mono ${debugCodePanelClass(effectiveDarkMode)}`}
                        />
                      </div>
                      <div className="w-40">
                        <label
                          className={`block text-sm font-medium mb-2 ${effectiveDarkMode ? "text-zinc-300" : ""}`}
                        >
                          Provider
                        </label>
                        <select
                          value={selectedProvider}
                          onChange={(e) => {
                            const p = e.target.value;
                            setSelectedProvider(p);
                            setModelAction(modelActions[p] || null);
                            if (!selectedInteraction.data?.request_model) {
                              setReplayModel(
                                modelActions[p]?.context?.model ||
                                  selectedInteraction.data?.model ||
                                  "",
                              );
                            }
                          }}
                          className={`w-full p-2 rounded text-sm font-mono ${debugCodePanelClass(effectiveDarkMode)}`}
                        >
                          {Object.keys(modelActions).length === 0 && (
                            <option value="">No LM actions</option>
                          )}
                          {Object.entries(modelActions).map(
                            ([p]: [string, any]) => (
                              <option key={p} value={p}>
                                {p}
                              </option>
                            ),
                          )}
                        </select>
                      </div>
                    </div>
                    {(selectedInteraction.data.finish_reason ||
                      selectedInteraction.data.called_by ||
                      selectedInteraction.data.usage) && (
                      <p
                        className={`text-xs mt-2 ${effectiveDarkMode ? "text-zinc-500" : "text-zinc-500"}`}
                      >
                        {[
                          selectedInteraction.data.finish_reason
                            ? `finish_reason: ${selectedInteraction.data.finish_reason}`
                            : null,
                          selectedInteraction.data.called_by
                            ? `called_by: ${selectedInteraction.data.called_by}`
                            : null,
                          selectedInteraction.data.usage?.total_tokens != null
                            ? `tokens: ${selectedInteraction.data.usage.total_tokens}`
                            : null,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </p>
                    )}
                  </div>
                )}
                {/* Re-run model call — LM /query with tools; does not execute tools. */}
                {selectedInteraction.event_type === "model_call" && (
                  <div className="flex flex-col items-end gap-1">
                    <div className="flex items-center gap-2">
                      <button
                        onClick={() => void copyLivePrompt(false)}
                        className="px-6 py-2 bg-zinc-600 text-white rounded-lg font-medium hover:bg-zinc-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                        title="Copy the full request and expected result"
                      >
                        Copy Prompt
                      </button>
                      <button
                        onClick={handleTest}
                        disabled={testing || !modelAction}
                        title={
                          !modelAction
                            ? "No LanguageModelAction for the selected provider"
                            : "Calls the LM with saved prompts and tool schemas. Proposed tool_calls are returned; tools are not executed."
                        }
                        className="px-6 py-2 bg-zinc-600 text-white rounded-lg font-medium hover:bg-zinc-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                      >
                        {testing ? "Re-running..." : "Re-run model call"}
                      </button>
                    </div>
                    <span
                      className={`text-xs ${effectiveDarkMode ? "text-zinc-500" : "text-zinc-500"}`}
                    >
                      LM only — tools proposed, not executed
                    </span>
                    {retestTools.source === "stub" && (
                        <span
                          className={`text-xs text-right max-w-xs ${
                            effectiveDarkMode
                              ? "text-amber-400"
                              : "text-amber-700"
                          }`}
                        >
                          Schemas were not recorded on this turn, so argument
                          fidelity may drift.
                        </span>
                      )}
                    {!modelAction && (
                      <span className="text-xs text-red-500">
                        No LanguageModelAction for this provider
                      </span>
                    )}
                  </div>
                )}
                {/* Test Result — show response and tool_calls when present. */}
                {testResult && (
                  <div>
                    <label className="block text-sm font-medium mb-2">
                      Test Result
                    </label>
                    <div
                      className={`rounded-lg border p-4 text-sm space-y-3 ${
                        effectiveDarkMode
                          ? "bg-black border-zinc-700"
                          : "bg-zinc-100 border-zinc-300"
                      }`}
                    >
                      {testResult.success ? (
                        (() => {
                          const toolCalls = testResult.data?.tool_calls ?? [];
                          const tr =
                            testResult.data?.response ??
                            testResult.response ??
                            "";
                          const hasTools =
                            Array.isArray(toolCalls) && toolCalls.length > 0;
                          const tp =
                            typeof tr === "string" && tr
                              ? tryParseJsonDisplay(tr)
                              : null;
                          if (!hasTools && !tr) {
                            return (
                              <pre
                                className={`whitespace-pre-wrap font-mono text-xs ${
                                  effectiveDarkMode
                                    ? "text-green-400"
                                    : "text-green-800"
                                }`}
                              >
                                (empty response, no tool_calls)
                              </pre>
                            );
                          }
                          return (
                            <>
                              {hasTools && (
                                <div>
                                  <p
                                    className={`font-semibold text-sm mb-1 ${
                                      effectiveDarkMode
                                        ? "text-zinc-200"
                                        : "text-zinc-800"
                                    }`}
                                  >
                                    tool_calls
                                  </p>
                                  <JsonViewer
                                    data={toolCalls}
                                    dark={effectiveDarkMode}
                                    maxHeight="min(55vh, 520px)"
                                  />
                                </div>
                              )}
                              {!!tr &&
                                (tp != null ? (
                                  <div>
                                    <p
                                      className={`font-semibold text-sm mb-1 ${
                                        effectiveDarkMode
                                          ? "text-zinc-200"
                                          : "text-zinc-800"
                                      }`}
                                    >
                                      response
                                    </p>
                                    <JsonViewer
                                      data={tp}
                                      dark={effectiveDarkMode}
                                      maxHeight="min(55vh, 520px)"
                                    />
                                  </div>
                                ) : (
                                  <pre
                                    className={`whitespace-pre-wrap font-mono text-xs ${
                                      effectiveDarkMode
                                        ? "text-green-400"
                                        : "text-green-800"
                                    }`}
                                  >
                                    {tr}
                                  </pre>
                                ))}
                            </>
                          );
                        })()
                      ) : (
                        <div
                          className={
                            effectiveDarkMode ? "text-red-400" : "text-red-700"
                          }
                        >
                          <div className="font-medium mb-2">Error</div>
                          <div>{testResult.error}</div>
                        </div>
                      )}
                    </div>
                  </div>
                )}
                {/* show Original Response below test result for quick comparison */}
                {selectedInteraction.data.response && (
                  <div>
                    <label className="block text-sm font-medium mb-2">
                      Original Response
                    </label>
                    <ResponseJsonOrText
                      value={selectedInteraction.data.response}
                      isDark={effectiveDarkMode}
                    />
                  </div>
                )}
                {Array.isArray(selectedInteraction.data.tool_calls) &&
                  selectedInteraction.data.tool_calls.length > 0 && (
                    <div>
                      <label className="block text-sm font-medium mb-2">
                        Original tool_calls
                      </label>
                      <JsonViewer
                        data={selectedInteraction.data.tool_calls}
                        dark={effectiveDarkMode}
                        maxHeight="min(40vh, 360px)"
                      />
                    </div>
                  )}
              </div>
            </div>
          )}

          {/* Improve Prompt Section — model_call only. */}
          {!loading &&
            selectedInteraction &&
            selectedInteraction.event_type === "model_call" && (
            <div
              className={`rounded-lg shadow-sm p-6 border mt-6 ${effectiveDarkMode ? "bg-zinc-800 border-zinc-700" : "bg-white border-zinc-200"}`}
            >
              <h2 className={`text-xl font-semibold mb-4 ${effectiveDarkMode ? "text-zinc-100" : ""}`}>Improve Prompt</h2>
              <div className="space-y-4">
                <div>
                  <label className="block text-sm font-medium mb-2">
                    Improvement Instruction
                  </label>
                  <textarea
                    ref={improveInstructionRef}
                    value={improveInstruction}
                    onChange={(e) => setImproveInstruction(e.target.value)}
                    placeholder="Describe how you want to improve the prompts..."
                    className={`w-full p-3 rounded text-sm ${debugCodePanelClass(effectiveDarkMode)}`}
                    style={{ overflow: "hidden" }}
                  />
                </div>
                <div>
                  <div className="flex items-end gap-3">
                    <div className="flex-1">
                      <label className="block text-sm font-medium mb-2">
                        Model for Improvement
                      </label>
                      <input
                        type="text"
                        value={improveModel}
                        onChange={(e) => setImproveModel(e.target.value)}
                        className={`w-full p-2 rounded text-sm font-mono ${debugCodePanelClass(effectiveDarkMode)}`}
                      />
                    </div>
                    <div className="w-40">
                      <label className="block text-sm font-medium mb-2">
                        Provider
                      </label>
                      <select
                        value={improveProvider}
                        onChange={(e) => setImproveProvider(e.target.value)}
                        className={`w-full p-2 rounded text-sm font-mono ${debugCodePanelClass(effectiveDarkMode)}`}
                      >
                        {Object.keys(modelActions).length === 0 && (
                          <option value="">No LM actions</option>
                        )}
                        {Object.entries(modelActions).map(
                          ([p]: [string, any]) => (
                            <option key={p} value={p}>
                              {p}
                            </option>
                          ),
                        )}
                      </select>
                    </div>
                  </div>
                </div>
                <div className="flex justify-end gap-2">
                  <button
                    onClick={() => void copyLivePrompt(true)}
                    className="px-6 py-2 bg-zinc-600 text-white rounded-lg font-medium hover:bg-zinc-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                  >
                    Copy Prompt
                  </button>
                  <button
                    onClick={handleImprovePrompt}
                    disabled={improving || !modelAction || !improveInstruction}
                    className="px-6 py-2 bg-purple-600 text-white rounded-lg font-medium hover:bg-purple-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                  >
                    {improving ? "Improving..." : "✨ Improve Prompt"}
                  </button>
                </div>
                {improveResult && (
                  <div>
                    <label className="block text-sm font-medium mb-2">
                      Improvement Result
                    </label>
                    <textarea
                      ref={improveResultRef}
                      value={improveResult}
                      onChange={(e) => setImproveResult(e.target.value)}
                      className={`w-full p-3 rounded text-sm font-mono ${debugCodePanelClass(effectiveDarkMode)}`}
                      style={{ overflow: "hidden" }}
                    />
                  </div>
                )}
              </div>
            </div>
          )}

          {/* Empty State */}
          {!loading &&
            !selectedInteraction &&
            parentInteractions.length === 0 && (
              <div
                className={`${effectiveDarkMode ? "bg-zinc-800 text-zinc-400" : "bg-white text-zinc-500"} rounded-lg shadow-sm p-12 text-center border ${effectiveDarkMode ? "border-zinc-700" : "border-zinc-200"}`}
              >
                No interaction logs available. Ensure database logging is
                enabled with INTERACTION level, then try refreshing.
              </div>
            )}
        </div>
      </div>

      {memoryConfirm && (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="memory-confirm-title"
          className="fixed inset-0 z-[60] flex items-center justify-center p-4 bg-black/60"
          onClick={(e) => {
            if (e.target === e.currentTarget) setMemoryConfirm(null);
          }}
        >
          <div
            className={`max-w-md w-full rounded-xl shadow-xl border p-6 ${effectiveDarkMode ? "bg-zinc-800 border-zinc-600 text-zinc-100" : "bg-white border-zinc-200 text-zinc-900"}`}
            onClick={(e) => e.stopPropagation()}
          >
            {memoryConfirm.kind === "purge" && (
              <>
                <h3
                  id="memory-confirm-title"
                  className={`text-lg font-semibold mb-2 ${effectiveDarkMode ? "text-zinc-100" : "text-zinc-900"}`}
                >
                  Confirm purge
                </h3>
                <p className={`text-sm mb-6 ${effectiveDarkMode ? "text-zinc-300" : "text-zinc-600"}`}>
                  {memoryConfirm.scope.conversation_id
                    ? "Purge this conversation from agent memory? Associated interactions will be removed. This cannot be undone."
                    : memoryConfirm.scope.user_id
                      ? `Purge all conversations for user "${formatUserLabel(memoryConfirm.scope.user_id)}" on this agent? Associated interactions will be removed. This cannot be undone.`
                      : "Purge conversation data? This cannot be undone."}
                </p>
                <div className="flex justify-end gap-2">
                  <button
                    type="button"
                    onClick={() => setMemoryConfirm(null)}
                    className={`px-4 py-2 text-sm rounded-lg font-medium ${effectiveDarkMode ? "text-zinc-200 bg-zinc-700 hover:bg-zinc-600" : "text-zinc-700 bg-zinc-100 hover:bg-zinc-200"}`}
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    onClick={() => void confirmPurgeMemory()}
                    disabled={purging}
                    className="px-4 py-2 text-sm rounded-lg font-medium text-white bg-red-600 hover:bg-red-700 disabled:opacity-50 disabled:cursor-not-allowed"
                  >
                    {purging ? "Purging…" : "Confirm purge"}
                  </button>
                </div>
              </>
            )}
            {memoryConfirm.kind === "delete" && (
              <>
                <h3
                  id="memory-confirm-title"
                  className={`text-lg font-semibold mb-2 ${effectiveDarkMode ? "text-zinc-100" : "text-zinc-900"}`}
                >
                  Confirm delete user
                </h3>
                <p className={`text-sm mb-6 ${effectiveDarkMode ? "text-zinc-300" : "text-zinc-600"}`}>
                  Permanently delete memory for user &quot;
                  {formatUserLabel(memoryConfirm.userId)}&quot; on this agent (user node
                  and connected data)? This cannot be undone.
                </p>
                <div className="flex justify-end gap-2">
                  <button
                    type="button"
                    onClick={() => setMemoryConfirm(null)}
                    className={`px-4 py-2 text-sm rounded-lg font-medium ${effectiveDarkMode ? "text-zinc-200 bg-zinc-700 hover:bg-zinc-600" : "text-zinc-700 bg-zinc-100 hover:bg-zinc-200"}`}
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    onClick={() => void confirmDeleteUserMemory()}
                    disabled={deletingUser}
                    className="px-4 py-2 text-sm rounded-lg font-medium text-white bg-red-600 hover:bg-red-700 disabled:opacity-50 disabled:cursor-not-allowed"
                  >
                    {deletingUser ? "Deleting…" : "Confirm delete"}
                  </button>
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );

  if (isEmbedded) {
    return (
      <div
        className={`fixed inset-0 z-50 flex items-center justify-center p-4 ${effectiveDarkMode ? "bg-black/70" : "bg-black/50"}`}
        onClick={(e) => {
          if (e.target === e.currentTarget && onClose) {
            onClose();
          }
        }}
      >
        {content}
      </div>
    );
  }

  return content;
}
