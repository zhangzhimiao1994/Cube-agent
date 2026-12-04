import { z } from "zod";
import { validatePreviewRequest, validatePreviewResponse, type PreviewAppRequest, type PreviewAppResponse } from "../preview/transport";

const PrincipalSchema = z.object({
  user_id: z.string(),
  tenant_id: z.string(),
  role: z.string(),
});

const MeSchema = z.object({
  user_id: z.string(),
  tenant_id: z.string(),
  username: z.string(),
  role: z.string(),
  permissions: z.array(z.string()),
});

export type CurrentUser = z.infer<typeof MeSchema>;

const TokenResponseSchema = z.object({
  access_token: z.string(),
  token_type: z.string(),
  principal: PrincipalSchema,
});

type Principal = z.infer<typeof PrincipalSchema>;

const TOKEN_STORAGE_KEY = "agent_hub_access_token";
const TENANT_STORAGE_KEY = "agent_hub_tenant_id";

const ROLE_PERMISSIONS: Record<string, string[]> = {
  super_admin: ["*"],
  admin: [
    "config:*",
    "agent:*",
    "skill:read",
    "skill:use",
    "skill:write",
    "skill:approve",
    "mcp:read",
    "mcp:use",
    "mcp:write",
    "memory:*",
    "hermes:*",
    "run:*",
    "plugin:read",
    "plugin:use",
    "plugin:write",
    "plugin:approve",
    "user:read",
    "user:write",
    "audit:read",
  ],
  operator: [
    "run:create",
    "run:read",
    "run:pause",
    "run:resume",
    "run:cancel",
    "config:read",
    "skill:read",
    "skill:use",
    "mcp:read",
    "mcp:use",
    "plugin:read",
    "plugin:use",
  ],
  viewer: [
    "run:read",
    "config:read",
    "skill:read",
    "skill:use",
    "mcp:read",
    "mcp:use",
    "plugin:read",
    "plugin:use",
  ],
};

function safeSessionGet(key: string): string | null {
  try {
    return window.sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function safeSessionSet(key: string, value: string): void {
  try {
    window.sessionStorage.setItem(key, value);
  } catch {
    // Ignore storage failures; the in-memory token still works for the current page lifetime.
  }
}

function safeSessionRemove(key: string): void {
  try {
    window.sessionStorage.removeItem(key);
  } catch {
    // Ignore storage failures.
  }
}

let accessToken = safeSessionGet(TOKEN_STORAGE_KEY);

function currentAccessToken(): string | null {
  return accessToken ?? safeSessionGet(TOKEN_STORAGE_KEY);
}

function principalToCurrentUser(principal: Principal): CurrentUser {
  return {
    user_id: principal.user_id,
    tenant_id: principal.tenant_id,
    username: `${principal.role}:${principal.user_id.slice(0, 8)}`,
    role: principal.role,
    permissions: ROLE_PERMISSIONS[principal.role] ?? [],
  };
}

function archiveContentType(filename: string): string {
  const lowered = filename.toLowerCase();
  if (lowered.endsWith(".zip")) return "application/zip";
  if (lowered.endsWith(".tar")) return "application/x-tar";
  if (lowered.endsWith(".tar.gz") || lowered.endsWith(".tgz")) return "application/gzip";
  return "application/octet-stream";
}
function encodedFilenameHeader(filename: string): { encoded: string; encoding: "percent" } {
  return { encoded: encodeURIComponent(filename), encoding: "percent" };
}

function rememberSession(token: string, principal: Principal): CurrentUser {
  accessToken = token;
  safeSessionSet(TOKEN_STORAGE_KEY, token);
  safeSessionSet(TENANT_STORAGE_KEY, principal.tenant_id);
  return principalToCurrentUser(principal);
}

function clearSession(): void {
  accessToken = null;
  safeSessionRemove(TOKEN_STORAGE_KEY);
  safeSessionRemove(TENANT_STORAGE_KEY);
}

export function rememberedTenantId(): string {
  return safeSessionGet(TENANT_STORAGE_KEY) ?? "";
}

function uncachedPath(path: string, method: string | undefined): string {
  if ((method ?? "GET").toUpperCase() !== "GET") return path;
  if (!path.startsWith("/api/")) return path;
  const separator = path.includes("?") ? "&" : "?";
  return `${path}${separator}_=${Date.now().toString(36)}`;
}

const UserSchema = z.object({
  id: z.string(),
  username: z.string(),
  role: z.string(),
  disabled: z.boolean(),
  feishu_open_id: z.string().nullable(),
  protected: z.boolean(),
});

export type ManagedUser = z.infer<typeof UserSchema>;

const ModelDeploymentSchema = z.object({
  id: z.string(),
  provider: z.string(),
  api_base: z.string(),
  api_protocol: z.enum(["openai_compatible", "anthropic_messages"]).default("openai_compatible"),
  upstream_model: z.string(),
  logical_model: z.string(),
  capabilities: z.array(z.string()),
  credential_ref: z.string(),
  quota_scope: z.string(),
  max_concurrency: z.number(),
  target_utilization: z.number(),
  reserved_capacity: z.number(),
  rpm: z.number().nullable(),
  tpm: z.number().nullable(),
  queue_timeout_seconds: z.number(),
  fallback: z.string().nullable(),
  weight: z.number(),
  effective_slots: z.number(),
  saturation_policy: z.string(),
});

export type ModelDeployment = z.infer<typeof ModelDeploymentSchema>;

const SecretReferenceSchema = z.object({
  ref: z.string(),
  last_four: z.string(),
});

export type SecretReference = z.infer<typeof SecretReferenceSchema>;

const DiffSchema = z.object({
  added: z.array(z.string()),
  removed: z.array(z.string()),
  changed: z.array(z.string()),
});

export type ConfigDiff = z.infer<typeof DiffSchema>;

const NamedResourceSchema = z.object({
  id: z.string(),
  name: z.string(),
  enabled: z.boolean(),
  role: z.string().nullable().optional(),
  prompt: z.string().nullable().optional(),
  model: z.string().nullable().optional(),
  skills: z.array(z.string()).optional(),
});

export type NamedResource = z.infer<typeof NamedResourceSchema>;

const WorkflowResourceSchema = NamedResourceSchema.extend({
  mode: z.enum(["auto", "direct", "dispatch", "discuss", "hybrid"]).nullable().optional(),
  task_type: z.string().nullable().optional(),
  allow_main_agent_override: z.boolean().default(false),
  allow_temporary_agents: z.boolean().default(false),
  temporary_agent_policy: z.string().nullable().optional(),
  role_selection_policy: z.string().nullable().optional(),
  agent_ids: z.array(z.string()).optional(),
  objective: z.string().nullable().optional(),
  steps: z.array(z.string()).optional(),
  deliverables: z.array(z.string()).optional(),
  decision_policy: z.string().nullable().optional(),
});

export type WorkflowResource = z.infer<typeof WorkflowResourceSchema>;

const OpenClawRemoteAdapterConfigSchema = z.object({
  platform: z.enum(["linux", "windows", "macos"]),
  target_type: z.enum(["server", "computer", "desktop", "filesystem", "screen"]),
  target: z.string(),
  base_url: z.string(),
  credential_ref: z.string(),
});

const PluginPackageSubprocessRegistrationStatusSchema = z.enum([
  "disabled",
  "no_adapter_ids",
  "unsupported_isolation_backend",
  "missing_isolation_launcher",
  "launcher_path_not_absolute",
  "launcher_not_found",
  "launcher_not_executable",
  "launcher_probe_failed",
  "ready",
]);

// Editable configuration and response-only readiness have separate contracts.
const ReviewCostSchema = z.string().refine((value) => {
  if (!/^-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$/.test(value)) return false;
  const [mantissa, exponent = "0"] = value.toLowerCase().split("e");
  const scale = (mantissa.split(".")[1]?.length ?? 0) - Number(exponent);
  return scale <= 6 && Number.isFinite(Number(value)) && Number(value) >= 0 && Number(value) <= 1_000_000;
}, "审查预算须为 0 至 1000000 的十进制字符串，最多六位小数。");
const REVIEW_INT64_FIELDS = new Set([
  "max_reviews_per_run", "denial_breaker_consecutive", "denial_breaker_denials", "denial_breaker_window",
]);
// UI-entered numbers stay safe integers; only exact response tokens become bigint.
const StoredReviewCountSchema = z.union([
  z.number().int().min(1).max(Number.MAX_SAFE_INTEGER),
  z.bigint().min(1n).max(9223372036854775807n),
], { error: "审查计数须为安全范围内的正整数；服务器已有的精确 int64 值可原样保留。" });
const ApprovalReviewConfigSchema = z.object({
  schema_version: z.literal(1).default(1),
  engine: z.enum(["rules", "rules_then_model"]).default("rules"),
  reviewer_logical_model: z.string().regex(/^[a-z0-9][a-z0-9_-]{0,127}$/, "审查模型 alias 格式无效。").nullable().default(null),
  require_distinct_model: z.boolean().default(false),
  timeout_seconds: z.number({ error: "审查超时须为有效数字。" }).min(1, "审查超时须在 1 至 60 秒之间。").max(60, "审查超时须在 1 至 60 秒之间。").default(15),
  max_input_tokens: z.number({ error: "输入 token 上限须为有效数字。" }).int("输入 token 上限须为整数。").min(1, "输入 token 上限至少为 1。").max(1_000_000, "输入 token 上限不能超过 1000000。").default(4096),
  max_output_tokens: z.number({ error: "输出 token 上限须为有效数字。" }).int("输出 token 上限须为整数。").min(1, "输出 token 上限至少为 1。").max(1_000_000, "输出 token 上限不能超过 1000000。").default(512),
  max_reviews_per_run: StoredReviewCountSchema.default(8),
  max_transport_attempts_per_review: z.literal(1).default(1),
  max_cost_usd_per_run: ReviewCostSchema.default("0.00"),
  denial_breaker_consecutive: StoredReviewCountSchema.default(3),
  denial_breaker_denials: StoredReviewCountSchema.default(10),
  denial_breaker_window: StoredReviewCountSchema.default(50),
}).strict().superRefine((value, context) => {
  if (value.engine === "rules_then_model" && !value.reviewer_logical_model) context.addIssue({ code: "custom", message: "请选择已有审查模型 alias。" });
  if (value.engine === "rules_then_model" && Number(value.max_cost_usd_per_run) <= 0) context.addIssue({ code: "custom", message: "独立模型审查预算必须大于 0。" });
  if (value.denial_breaker_consecutive > value.denial_breaker_denials || value.denial_breaker_denials > value.denial_breaker_window) context.addIssue({ code: "custom", message: "拒绝熔断限制须满足：连续次数 ≤ 拒绝次数 ≤ 窗口大小。" });
});
export type ApprovalReviewConfig = z.infer<typeof ApprovalReviewConfigSchema>;
export function defaultApprovalReview(): ApprovalReviewConfig { return ApprovalReviewConfigSchema.parse({}); }
export function validateApprovalReview(value: unknown): ApprovalReviewConfig {
  const parsed = ApprovalReviewConfigSchema.safeParse(value);
  if (!parsed.success) throw new Error(parsed.error.issues[0]?.message ?? "审查配置无效。");
  return parsed.data;
}
const ApprovalReviewReadinessSchema = z.object({
  status: z.enum(["ready", "not_ready"]), reason_code: z.string(), supported_scope: z.array(z.string()).optional(),
});

const SystemSettingsSchema = z.object({
  approval_review: ApprovalReviewConfigSchema.nullish().transform((value) => value ?? defaultApprovalReview()),
  approval_review_readiness: ApprovalReviewReadinessSchema.optional().catch(undefined),
  default_mode: z.enum(["auto", "direct", "dispatch", "discuss", "hybrid"]),
  default_workflow_id: z.string().nullable(),
  default_execution_backend: z
    .enum(["systemd", "docker", "ssh", "modal", "daytona", "vercel"])
    .default("systemd"),
  default_permission_mode: z.enum(["default", "auto_review", "read_only"]).default("default"),
  default_sandbox_profile: z.enum(["none", "read_only", "restricted", "workspace_write"]).default("workspace_write"),
  supported_permission_modes: z.array(z.enum(["default", "auto_review", "read_only"])).default([]),
  default_agent_ids: z.array(z.string()),
  log_level: z.enum(["warning", "error"]),
  hermes_enabled: z.boolean(),
  safe_tools_enabled: z.boolean(),
  require_approval_for_tools: z.boolean(),
  tool_approval_mode: z.enum(["ask", "auto_review"]).default("ask"),
  allow_main_agent_override: z.boolean().default(false),
  allow_temporary_agents: z.boolean().default(false),
  vibe_coding_enabled: z.boolean().default(false),
  multimedia_generation_enabled: z.boolean().default(false),
  openclaw_enabled: z.boolean().default(false),
  openclaw_mode: z.enum(["ask", "read_only", "auto_review", "trusted_auto"]).default("ask"),
  openclaw_allowed_commands: z.array(z.array(z.string())).default([]),
  openclaw_remote_adapters: z.array(OpenClawRemoteAdapterConfigSchema).default([]),
  temporary_agent_policy: z.string().default(
    "主 Agent 发现角色池缺少必要能力时，必须先说明原因并取得用户确认，再临时加入子 Agent。",
  ),
  channel_entry: z.string(),
  attachment_retention_days: z.number(),
  attachment_max_mb: z.number(),
  plugin_package_subprocess_registration_status: PluginPackageSubprocessRegistrationStatusSchema.nullable()
    .default(null)
    .catch(null),
});

// Optional additions keep typed legacy fixtures/callers compatible. GETs normalize configuration.
export type SystemSettings = Omit<z.infer<typeof SystemSettingsSchema>, "approval_review" | "approval_review_readiness"> & {
  approval_review?: ApprovalReviewConfig;
  approval_review_readiness?: z.infer<typeof ApprovalReviewReadinessSchema>;
};
const SystemSettingsWriteSchema = SystemSettingsSchema.omit({
  supported_permission_modes: true, approval_review_readiness: true, plugin_package_subprocess_registration_status: true,
});

async function readSettingsResponse(response: Response): Promise<unknown> {
  return JSON.parse(await response.text(), (key: string, value: unknown, context?: { source: string }) => {
    if (!REVIEW_INT64_FIELDS.has(key) || typeof value !== "number" || Number.isSafeInteger(value)) return value;
    // Never reconstruct an integer from the already-rounded JS number.
    if (!context?.source || !/^-?\d+$/.test(context.source)) {
      throw new ApiError("当前浏览器无法无损读取审查计数，请更新浏览器后重试。", response.status, "invalid_response");
    }
    return BigInt(context.source);
  });
}

function serializeSettingsBody({ approval_review, ...settings }: { approval_review: ApprovalReviewConfig } & Record<string, unknown>): string {
  // The validated review contract is flat. Emit its exact int64 values as JSON
  // numbers without a global bigint hook, string sentinel, or JSON.rawJSON dependency.
  const fields = Object.entries(approval_review).map(([key, value]) =>
    `${JSON.stringify(key)}:${typeof value === "bigint" ? value.toString() : JSON.stringify(value)}`,
  );
  return `${JSON.stringify(settings).slice(0, -1)},"approval_review":{${fields.join(",")}}}`;
}

const ExecutionBackendSchema = z.object({
  id: z.enum(["systemd", "docker", "ssh", "modal", "daytona", "vercel"]),
  name: z.string(),
  adapter: z.string(),
  description: z.string(),
  isolation: z.string(),
  cost: z.string(),
  available: z.boolean(),
  reason: z.string().nullable(),
  supported_sandbox_profiles: z.array(z.string()),
});

export type ExecutionBackend = z.infer<typeof ExecutionBackendSchema>;

const OpenClawOperationRequestSchema = z.object({
  platform: z.enum(["linux", "windows", "macos"]),
  kind: z.enum(["server_command", "desktop_action", "screen_read", "file_read"]),
  target: z.string(),
  argv: z.array(z.string()),
  risk_level: z.enum(["low", "medium", "high"]),
  reason: z.string(),
  session_id: z.string().optional(),
});

export type OpenClawOperationRequest = z.infer<typeof OpenClawOperationRequestSchema>;

const OpenClawOperationSchema = z.object({
  id: z.string(),
  status: z.enum(["waiting_user_approval", "approved", "rejected", "executed"]),
  approval_id: z.string(),
  requires_user_approval: z.boolean(),
  platform: z.string(),
  kind: z.string(),
  operation: z.record(z.string(), z.unknown()),
  approval_summary: z.string(),
  requested_by: z.string(),
  created_at: z.string(),
  resolved_by: z.string().nullable().optional(),
  resolved_at: z.string().nullable().optional(),
  execution: z.record(z.string(), z.unknown()).nullable().optional(),
});

export type OpenClawOperation = z.infer<typeof OpenClawOperationSchema>;

const OpenClawExecutionSchema = z.object({
  operation: OpenClawOperationSchema,
  exit_code: z.number(),
  stdout: z.string(),
  stderr: z.string(),
  truncated: z.boolean(),
});

export type OpenClawExecution = z.infer<typeof OpenClawExecutionSchema>;

const OpenClawAdapterSchema = z.object({
  platform: z.enum(["linux", "windows", "macos"]),
  kind: z.enum(["server_command", "desktop_action", "screen_read", "file_read"]),
  target_type: z.enum(["server", "computer", "desktop", "filesystem", "screen"]),
  status: z.enum(["available", "adapter_unavailable"]),
  execution_host: z.string(),
  requires_user_approval: z.boolean(),
  supports_read_only: z.boolean(),
  description: z.string(),
});

export type OpenClawAdapter = z.infer<typeof OpenClawAdapterSchema>;

const OpenClawSessionRequestSchema = z.object({
  platform: z.enum(["linux", "windows", "macos"]),
  target_type: z.enum(["server", "computer", "desktop"]),
  target: z.string(),
  purpose: z.string(),
});

export type OpenClawSessionRequest = z.infer<typeof OpenClawSessionRequestSchema>;

const OpenClawSessionSchema = z.object({
  id: z.string(),
  status: z.enum(["active", "paused", "stopped", "adapter_unavailable"]),
  adapter_status: z.enum(["available", "adapter_unavailable"]),
  mode: z.enum(["ask", "read_only", "auto_review", "trusted_auto"]),
  platform: z.string(),
  target_type: z.string(),
  target: z.string(),
  purpose: z.string(),
  execution_host: z.string(),
  requested_by: z.string(),
  created_at: z.string(),
  updated_at: z.string(),
  stopped_at: z.string().nullable().optional(),
  operation_ids: z.array(z.string()),
});

export type OpenClawSession = z.infer<typeof OpenClawSessionSchema>;


const EvolutionRoundSchema = z.object({
  round: z.number(),
  changed_dimension: z.string(),
  candidate_summary: z.string(),
  score_before: z.number(),
  score_after: z.number(),
  delta: z.number(),
  tests_passed: z.boolean(),
  regression_detected: z.boolean(),
  accepted: z.boolean(),
  recommendation: z.string(),
  stop_reason: z.string().nullable(),
  judge_summary: z.string(),
  artifact_refs: z.array(z.string()),
  tokens_used: z.number(),
  elapsed_seconds: z.number(),
  created_at: z.string(),
});

const EvolutionNextRoundPlanSchema = z.object({
  run_id: z.string(),
  round: z.number(),
  action: z.string(),
  task_title: z.string(),
  task_prompt: z.string(),
  baseline_agent_id: z.string(),
  candidate_agent_ids: z.array(z.string()),
  evaluator_agent_id: z.string(),
  memory_policy: z.string(),
  required_output_schema: z.record(z.string(), z.string()),
  previous_rounds: z.array(z.string()),
});

const EvolutionNextRoundExecutionSchema = z.object({
  evolution_run_id: z.string(),
  round: z.number(),
  action: z.string(),
  execution_run_id: z.string(),
  execution_conversation_id: z.string(),
  status: z.string(),
  task_title: z.string(),
  task_prompt: z.string(),
});

const EvolutionRunSchema = z.object({
  id: z.string(),
  kind: z.string(),
  title: z.string(),
  objective: z.string(),
  mode: z.string(),
  source_skill_ids: z.array(z.string()),
  source_conversation_id: z.string().nullable().optional().default(null),
  source_run_id: z.string().nullable().optional().default(null),
  target_artifact_type: z.string(),
  baseline_agent_id: z.string().nullable().optional().default(null),
  candidate_agent_ids: z.array(z.string()).optional().default([]),
  evaluator_agent_id: z.string().nullable().optional().default(null),
  approval_policy: z.string().optional().default("ask"),
  approval_status: z.string().optional().default("pending"),
  approved_by: z.string().nullable().optional().default(null),
  approved_at: z.string().nullable().optional().default(null),
  approval_note: z.string().optional().default(""),
  iteration_policy: z.string().optional().default("score_gated"),
  memory_policy: z.string().optional().default("summarize_between_rounds"),
  next_action: z.string().optional().default("request_approval"),
  status: z.string(),
  max_rounds: z.number(),
  min_delta: z.number(),
  budget_tokens: z.number(),
  budget_minutes: z.number(),
  rubric: z.array(z.string()),
  rounds: z.array(EvolutionRoundSchema),
  created_by: z.string(),
  created_at: z.string(),
  updated_at: z.string(),
  stop_reason: z.string().nullable(),
});

export type EvolutionRun = z.infer<typeof EvolutionRunSchema>;
export type EvolutionNextRoundPlan = z.infer<typeof EvolutionNextRoundPlanSchema>;
export type EvolutionNextRoundExecution = z.infer<typeof EvolutionNextRoundExecutionSchema>;
export type EvolutionRunRequest = {
  kind: "skill_distillation" | "skill_optimization" | "media_strategy" | "academic_research" | "custom";
  title: string;
  objective: string;
  mode?: "auto" | "direct" | "dispatch" | "discuss" | "hybrid";
  source_skill_ids?: string[];
  source_conversation_id?: string | null;
  source_run_id?: string | null;
  target_artifact_type?: "skill" | "strategy" | "research_gap" | "paper_plan" | "media_plan" | "custom";
  baseline_agent_id?: string | null;
  candidate_agent_ids?: string[];
  evaluator_agent_id?: string | null;
  approval_policy?: "ask" | "auto" | "manual";
  iteration_policy?: "score_gated" | "fixed_rounds" | "manual_review";
  memory_policy?: "none" | "summarize_between_rounds" | "full_ledger";
  max_rounds?: number;
  min_delta?: number;
  budget_tokens?: number;
  budget_minutes?: number;
  rubric?: string[];
};

export type EvolutionApprovalRequest = {
  approved: boolean;
  baseline_agent_id?: string | null;
  evaluator_agent_id?: string | null;
  note?: string;
};

export type EvolutionRoundRequest = {
  changed_dimension: string;
  candidate_summary: string;
  score_before: number;
  score_after: number;
  tests_passed?: boolean;
  regression_detected?: boolean;
  accepted?: boolean | null;
  judge_summary?: string;
  artifact_refs?: string[];
  tokens_used?: number;
  elapsed_seconds?: number;
};
const MainAgentModelConfigSchema = z.object({
  provider: z.string(),
  api_base: z.string(),
  api_protocol: z.enum(["openai_compatible", "anthropic_messages"]),
  upstream_model: z.string(),
  credential_ref: z.string(),
  capabilities: z.array(z.string()),
  max_concurrency: z.number().default(1),
});

const MainAgentConfigSchema = z.object({
  model: MainAgentModelConfigSchema.nullable(),
  control_mode: z.enum(["supervisor", "planner", "reviewer", "autonomous"]),
  decision_policy: z.string(),
  operating_style: z.string().default("control the room, clarify goals, choose mode and roles, decide conflicts, review failures"),
  direct_answerer: z.string().default("main_agent"),
  hermes_policy: z.enum(["off", "observe", "suggest", "confirm_before_apply"]),
  max_review_rounds: z.number(),
});

export type MainAgentConfig = z.infer<typeof MainAgentConfigSchema>;

const ConfigRevisionSchema = z.object({
  id: z.string(),
  version: z.number(),
  status: z.string(),
  document: z.object({
    models: z.record(z.string(), z.unknown()),
    agents: z.array(z.unknown()),
  }),
  created_by: z.string().nullable(),
  created_at: z.string(),
  notification_status: z.string().optional(),
});

export type ConfigRevision = z.infer<typeof ConfigRevisionSchema>;

const ExecutionActivitySchema = z.object({
  is_active: z.boolean(),
  deadline_at: z.string().datetime({ offset: true }).nullable(),
  evaluated_at: z.string().datetime({ offset: true }),
  reason: z.enum(["active", "terminal", "deadline_elapsed", "worker_not_released"]),
}).strict();

const RunListItemSchema = z.object({
  id: z.string(),
  status: z.string(),
  mode: z.string(),
  version: z.number().optional(),
  conversation_id: z.string().nullable().optional(),
  conversation_title: z.string().nullable().optional(),
  conversation_archived_at: z.string().nullable().optional(),
  request: z.string().optional(),
  created_at: z.string().nullable().optional(),
  queue_wait_ms: z.number(),
  capacity_wait_ms: z.number(),
  cost_usd: z.string(),
  execution_activity: ExecutionActivitySchema.nullable().optional(),
});

export type RunListItem = z.infer<typeof RunListItemSchema>;

const ConversationQuestionSearchItemSchema = z.object({
  run_id: z.string(),
  conversation_id: z.string(),
  project_id: z.string().nullable(),
  conversation_title: z.string().nullable(),
  question: z.string(),
  created_at: z.string(),
});

const ConversationQuestionSearchResultSchema = z.object({
  items: z.array(ConversationQuestionSearchItemSchema),
  next_cursor: z.string().nullable(),
});

export type ConversationQuestionSearchItem = z.infer<typeof ConversationQuestionSearchItemSchema>;
export type ConversationQuestionSearchResult = z.infer<typeof ConversationQuestionSearchResultSchema>;

const TemporaryAgentProposalSchema = z.object({
  id: z.string(),
  name: z.string(),
  role: z.string(),
  prompt: z.string(),
  reason: z.string(),
  missing_capability: z.string(),
  model: z.string().optional(),
  suggested_skills: z.array(z.string()),
  permanentizable: z.boolean(),
});

const ScheduleProposalSchema = z.object({
  name: z.string(),
  message: z.string(),
  mode: z.enum(["auto", "direct", "dispatch", "discuss", "hybrid"]),
  workflow_id: z.string(),
  kind: z.enum(["one_time", "cron"]),
  timezone: z.string(),
  misfire_policy: z.enum(["fire_once", "skip"]),
  budget: z.number(),
  run_at: z.string().nullable().optional(),
  cron: z.string().nullable().optional(),
  summary: z.string(),
  metadata: z.record(z.string(), z.string()),
});

const EvolutionProposalSchema = z.object({
  kind: z.enum(["skill_distillation", "skill_optimization", "media_strategy", "academic_research", "custom"]),
  title: z.string(),
  objective: z.string(),
  mode: z.enum(["auto", "direct", "dispatch", "discuss", "hybrid"]),
  source_skill_ids: z.array(z.string()),
  source_conversation_id: z.string().nullable().optional(),
  source_run_id: z.string().nullable().optional(),
  target_artifact_type: z.enum(["skill", "strategy", "research_gap", "paper_plan", "media_plan", "custom"]),
  baseline_agent_id: z.string().nullable().optional(),
  candidate_agent_ids: z.array(z.string()).default([]),
  evaluator_agent_id: z.string().nullable().optional(),
  approval_policy: z.enum(["ask", "auto", "manual"]),
  iteration_policy: z.enum(["score_gated", "fixed_rounds", "manual_review"]),
  memory_policy: z.enum(["none", "summarize_between_rounds", "full_ledger"]),
  max_rounds: z.number(),
  min_delta: z.number(),
  budget_tokens: z.number(),
  budget_minutes: z.number(),
  rubric: z.array(z.string()),
  summary: z.string(),
  metadata: z.record(z.string(), z.string()),
});
const OpenClawProposalSchema = z.object({
  kind: z.enum(["server_command", "desktop_action", "screen_read", "file_read"]),
  platform: z.enum(["auto", "linux", "windows", "macos"]),
  target_type: z.enum(["server", "computer", "desktop", "filesystem", "screen"]),
  target: z.string(),
  operation_text: z.string(),
  source_conversation_id: z.string().nullable().optional(),
  summary: z.string(),
  metadata: z.record(z.string(), z.string()),
});
const ProjectPreflightProposalSchema = z.object({
  kind: z.literal("project_architecture_preflight"),
  title: z.string(),
  request: z.string(),
  mode: z.enum(["auto", "direct", "dispatch", "discuss", "hybrid"]),
  project_id: z.string(),
  workspace_session_id: z.string(),
  capability: z.literal("project.preflight_architecture"),
  plan_path: z.string(),
  graph_path: z.string(),
  requires_constraints_and_skills_reading: z.boolean(),
  approval_policy: z.enum(["ask_before_execute"]),
  summary: z.string(),
  metadata: z.record(z.string(), z.string()),
});
const RepairProposalSchema = z.object({
  kind: z.literal("self_repair"),
  title: z.string(),
  summary: z.string(),
  repair_action: z.string(),
  failure_kind: z.string(),
  source_run_id: z.string(),
  source_event_sequence: z.number(),
  attempt: z.number().optional().default(1),
  max_attempts: z.number().optional().default(1),
  instruction: z.string().optional().default(""),
  requires_approval: z.boolean(),
  replay_safe: z.boolean(),
  automatic_execution: z.boolean(),
  fingerprint: z.string(),
  recovery_strategy: z.string().optional(),
  orchestration_recovery_hint: z.string().optional(),
  resolution_kind: z.string().optional(),
  resolution_label: z.string().optional(),
  pauses_run: z.boolean().optional(),
});

const CapabilityInstallProposalSchema = z.object({
  entry_id: z.string(),
  plan_id: z.string(),
  name_cn: z.string(),
  summary_cn: z.string(),
  query: z.string(),
  plugin_id: z.string(),
  capabilities: z.array(z.string()).default([]),
  risks: z.array(z.string()).default([]),
  permission_summary: z.array(z.string()).default([]),
  requires_confirmation: z.boolean(),
});

const SubmittedRunSchema = z.object({
  id: z.string(),
  tenant_id: z.string(),
  status: z.string(),
  mode: z.string().nullable(),
  decision_token: z.string().nullable(),
  version: z.number(),
  clarification_reason: z.string().nullable(),
  conversation_id: z.string().nullable().optional(),
  reference_conversation_id: z.string().nullable().optional(),
  project_id: z.string().nullable().optional(),
  project_label: z.string().nullable().optional(),
  workspace_session_id: z.string().nullable().optional(),
  workspace_session_path: z.string().nullable().optional(),
  workspace_artifacts_path: z.string().nullable().optional(),
  sandbox_profile: z.string().nullable().optional(),
  execution_backend: z
    .enum(["systemd", "docker", "ssh", "modal", "daytona", "vercel"])
    .default("systemd"),
  requested_permissions: z.array(z.string()).default([]),
  temporary_agent_proposal: TemporaryAgentProposalSchema.nullable().optional(),
  schedule_proposal: ScheduleProposalSchema.nullable().optional(),
  evolution_proposal: EvolutionProposalSchema.nullable().optional(),
  openclaw_proposal: OpenClawProposalSchema.nullable().optional(),
  project_preflight_proposal: ProjectPreflightProposalSchema.nullable().optional(),
  repair_proposal: RepairProposalSchema.nullable().optional(),
  capability_install_proposal: CapabilityInstallProposalSchema.nullable().optional(),
});

export type SubmittedRun = z.infer<typeof SubmittedRunSchema>;

export type ManagedWorkspaceProjectInput = {
  schema_version: 1;
  kind: "managed_workspace";
  editable_paths: string[];
};

const workspaceZipSha256 = z.string().regex(/^[a-f0-9]{64}$/);
export const WorkspaceSourceZipSchema = z.discriminatedUnion("kind", [
  z.strictObject({ kind: z.literal("upload"), attachment_id: z.string().regex(/^att_[a-f0-9]{32}$/), sha256: workspaceZipSha256 }),
  z.strictObject({ kind: z.literal("generated"), run_id: z.uuid(), artifact_id: z.uuid(), sha256: workspaceZipSha256 }),
]);
export type WorkspaceSourceZip = z.infer<typeof WorkspaceSourceZipSchema>;

export const WorkspaceZipIdempotencyKeySchema = z.string().regex(/^[A-Za-z0-9._:-]{1,90}$/);
const WorkspaceSourceZipImportBodySchema = z.strictObject({
  project_id: z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/),
  workspace_session_id: z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/),
  source: WorkspaceSourceZipSchema,
});
const PendingWorkspaceZipImportSchema = z.strictObject({
  idempotency_key: WorkspaceZipIdempotencyKeySchema,
  body: WorkspaceSourceZipImportBodySchema,
}).nullable();

const ConversationQueueItemSchema = z.object({
  id: z.string(),
  conversation_id: z.string(),
  predecessor_run_id: z.string(),
  successor_run_id: z.string(),
  message: z.string(),
  position: z.number().int().positive(),
  status: z.enum(["queued", "redirecting", "released", "cancelled", "running", "completed", "failed"]),
  version: z.number().int().positive(),
  attachment_count: z.number().int().nonnegative(),
  references: z.record(z.string(), z.unknown()).default({}),
  failure_detail: z.string().nullable(),
  created_at: z.string(),
  updated_at: z.string(),
});

export type ConversationQueueItem = z.infer<typeof ConversationQueueItemSchema>;

const RunEventSchema = z.object({
  sequence: z.number(),
  kind: z.string(),
  message: z.string(),
  summary: z.string().nullable().optional(),
  created_at: z.string(),
  actor: z.string().nullable().optional(),
  participants: z.array(z.string()).default([]),
  tool_call_id: z.string().nullable().optional(),
  tool_name: z.string().nullable().optional(),
  step_id: z.string().nullable().optional(),
  approval_id: z.string().nullable().optional(),
  action: z.string().nullable().optional(),
  decision: z.string().nullable().optional(),
  payload: z.record(z.string(), z.unknown()).default({}),
  artifact: z
    .object({
      id: z.string(),
      kind: z.string(),
      title: z.string(),
      text: z.string().nullable().optional(),
      filename: z.string().nullable().optional(),
      mime_type: z.string().nullable().optional(),
      size_bytes: z.number().nullable().optional(),
      sha256: z.string().nullable().optional(),
      download_url: z.string().nullable().optional(),
      presentation: z.string().nullable().optional(),
    })
    .nullable()
    .optional(),
});

const RunArtifactSchema = z.object({
  id: z.string(),
  kind: z.string(),
  title: z.string(),
  text: z.string().nullable().optional(),
  filename: z.string().nullable().optional(),
  mime_type: z.string().nullable().optional(),
  size_bytes: z.number().nullable().optional(),
  sha256: z.string().nullable().optional(),
  download_url: z.string().nullable().optional(),
  presentation: z.string().nullable().optional(),
});

const FailureDiagnosticSchema = z.object({
  category: z.string(),
  stage: z.string(),
  reason: z.string(),
  recommendation: z.string(),
  sequence: z.number(),
  actor: z.string().nullable().optional(),
  step_id: z.string().nullable().optional(),
  tool_name: z.string().nullable().optional(),
  tool_call_id: z.string().nullable().optional(),
  failure_kind: z.string().nullable().optional(),
  status_code: z.string().nullable().optional(),
  logical_model: z.string().nullable().optional(),
  error_stage: z.string().nullable().optional(),
  error_category: z.string().nullable().optional(),
  error_code: z.string().nullable().optional(),
  retryable: z.boolean().nullable().optional(),
  resolution_phase: z.enum(["inspection", "resolution", "freeze", "publication"]).nullable().optional(),
  resolution_progress: z.enum(["unobserved", "resolution_completed", "freeze_pending", "freeze_completed", "publication_pending", "publication_completed"]).nullable().optional(),
  resolution_progress_evidence: z.enum(["none", "validated_root_status"]).nullable().optional(),
  original_deadline_expired: z.boolean().nullable().optional(),
  approval_id: z.string().nullable().optional(),
  action: z.string().nullable().optional(),
  wrapped_by: z.number().nullable().optional(),
}).superRefine((diagnostic, context) => {
  const { resolution_phase: phase, resolution_progress: progress,
    resolution_progress_evidence: evidence, original_deadline_expired: expired } = diagnostic;
  if (phase == null && progress == null && evidence == null && expired == null) return;
  if (!phase || !progress || !evidence || expired === undefined
      || evidence !== (progress === "unobserved" ? "none" : "validated_root_status")) {
    context.addIssue({ code: "custom", message: "Invalid resolution timeout observation" });
  }
});

const ToolLifecycleSchema = z.object({
  tool_call_id: z.string(),
  tool_name: z.string(),
  status: z.string(),
  operation_kind: z.string(),
  actor: z.string().nullable().optional(),
  step_id: z.string().nullable().optional(),
  started_sequence: z.number().nullable().optional(),
  terminal_sequence: z.number().nullable().optional(),
  sequences: z.array(z.number()).default([]),
  approval_id: z.string().nullable().optional(),
  replay_safe: z.boolean().nullable().optional(),
  argument_bytes: z.number().nullable().optional(),
  output_bytes: z.number().nullable().optional(),
  exit_code: z.number().nullable().optional(),
  artifact_id: z.string().nullable().optional(),
  failure_kind: z.string().nullable().optional(),
});

const ModelOutcomeSummarySchema = z.object({
  completion_count: z.number().default(0),
  fallback_used: z.boolean().default(false),
  fallback_attempt_count: z.number().default(0),
  requested_logical_models: z.array(z.string()).default([]),
  actual_logical_models: z.array(z.string()).default([]),
  attempted_logical_models: z.array(z.string()).default([]),
  provider_ids: z.array(z.string()).default([]),
  last_requested_logical_model: z.string().nullable().optional(),
  last_logical_model: z.string().nullable().optional(),
  last_provider_id: z.string().nullable().optional(),
});

const OrchestrationProtocolSummarySchema = z.object({
  protocol: z.string(),
  status: z.enum(["planned", "active", "blocked", "completed", "unknown"]).default("unknown"),
  role_count: z.number().int().nonnegative().default(0),
  handoff_count: z.number().int().nonnegative().default(0),
  contract_count: z.number().int().nonnegative().default(0),
  blocked_contract_count: z.number().int().nonnegative().default(0),
  truncated: z.boolean().default(false),
});

const ModelCapabilityNegotiationSummarySchema = z.object({
  role_count: z.number().int().nonnegative().default(0),
  satisfied_count: z.number().int().nonnegative().default(0),
  missing_count: z.number().int().nonnegative().default(0),
  unknown_count: z.number().int().nonnegative().default(0),
  missing_capability_counts: z.record(z.string(), z.number().int().nonnegative()).default({}),
  truncated: z.boolean().default(false),
});

const CapabilityExecutionSummarySchema = z.object({
  permission_boundary: z.literal("runtime_capability_gateway"),
  role_count: z.number().int().nonnegative().default(0),
  capability_count: z.number().int().nonnegative().default(0),
  inventory_count: z.number().int().nonnegative().default(0),
  failure_code_count: z.number().int().nonnegative().default(0),
  failure_code_counts: z.record(z.string(), z.number().int().nonnegative()).default({}),
  truncated: z.boolean().default(false),
});

const RuntimeRecoverySummarySchema = z.object({
  recovery_count: z.number().int().nonnegative().default(0),
  last_completed_steps: z.number().int().nonnegative().default(0),
  last_total_steps: z.number().int().nonnegative().default(0),
  model_status_counts: z.record(z.string(), z.number().int().nonnegative()).default({}),
  tool_status_counts: z.record(z.string(), z.number().int().nonnegative()).default({}),
  review_artifacts: z.number().int().nonnegative().default(0),
});

const SelfRepairRecoverySummarySchema = z.object({
  status: z.literal("active"),
  recovery_strategy: z.enum([
    "retry_blocked_contract_chain_after_replanning",
    "switch_to_available_model_and_retry",
    "repair_plugin_endpoint_or_adapter_and_retry",
    "repair_mcp_server_or_adapter_and_retry",
  ]),
  orchestration_recovery_hint: z.literal("retry_blocked_contract_chain").nullable().optional(),
  replan_scope: z.enum(["blocked_contract_chain", "model_capability_roles", "plugin_runtime", "mcp_runtime"]),
  reuse_completed_artifacts: z.boolean(),
  retry_blocked_contracts_only: z.boolean(),
  automatic_execution: z.boolean(),
});

const RunDetailSchema = RunListItemSchema.extend({
  request: z.string(),
  events: z.array(RunEventSchema),
  artifacts: z.array(RunArtifactSchema),
  explicit_details: z.record(z.string(), z.string()),
  failure_diagnostics: z.array(FailureDiagnosticSchema).default([]),
  tool_lifecycle: z.array(ToolLifecycleSchema).default([]),
  model_outcome_summary: z.preprocess(
    (value) => value ?? {},
    ModelOutcomeSummarySchema,
  ),
  orchestration_protocol_summary: z.preprocess(
    (value) => value ?? null,
    OrchestrationProtocolSummarySchema.nullable(),
  ),
  model_capability_negotiation_summary: z.preprocess(
    (value) => value ?? null,
    ModelCapabilityNegotiationSummarySchema.nullable(),
  ).optional(),
  capability_execution_summary: z.preprocess(
    (value) => value ?? null,
    CapabilityExecutionSummarySchema.nullable(),
  ).optional(),
  runtime_recovery_summary: z.preprocess(
    (value) => value ?? null,
    RuntimeRecoverySummarySchema.nullable(),
  ).optional(),
  self_repair_recovery_summary: z.preprocess(
    (value) => value ?? null,
    SelfRepairRecoverySummarySchema.nullable(),
  ).optional(),
  decision_token: z.string().nullable().optional(),
  approval_id: z.string().nullable().optional(),
  temporary_agent_proposal: TemporaryAgentProposalSchema.nullable().optional(),
  schedule_proposal: ScheduleProposalSchema.nullable().optional(),
  evolution_proposal: EvolutionProposalSchema.nullable().optional(),
  openclaw_proposal: OpenClawProposalSchema.nullable().optional(),
  project_preflight_proposal: ProjectPreflightProposalSchema.nullable().optional(),
  repair_proposal: RepairProposalSchema.nullable().optional(),
  capability_install_proposal: CapabilityInstallProposalSchema.nullable().optional(),
});

const RunDeleteSchema = z.object({
  id: z.string(),
  deleted: z.boolean(),
});

const BulkFailureSchema = z.object({
  id: z.string(),
  code: z.string(),
  message: z.string(),
});

const RunBulkDeleteSchema = z.object({
  deleted: z.array(RunDeleteSchema),
  failed: z.array(BulkFailureSchema),
});

export type RunDetail = z.infer<typeof RunDetailSchema>;
const CapabilityApprovalEventSchema = z.object({
  sequence: z.number().int().positive(),
  kind: z.enum(["approval.requested", "approval.resolved"]),
  run_id: z.string(),
  approval_id: z.string().min(1),
  created_at: z.string(),
  tool_name: z.string().nullable().optional(),
  action: z.string().nullable().optional(),
  decision: z.enum(["approved", "rejected"]).nullable().optional(),
  payload: z.object({
    capability: z.string().optional(),
    operation: z.string().optional(),
    decision_scope: z.enum(["once", "conversation"]).optional(),
    approval_expired: z.boolean().optional(),
  }).default({}),
});
const CapabilityApprovalsSchema = z.object({
  items: z.array(CapabilityApprovalEventSchema),
  ready: z.boolean(),
  conversation_approval_available: z.boolean().default(false),
  conversation_approval_id: z.string().min(1).nullable().optional(),
  conversation_approval_version: z.number().int().positive().nullable().optional(),
});
export type CapabilityApprovalEvent = z.infer<typeof CapabilityApprovalEventSchema>;

const ModelReviewUuidSchema = z.string().regex(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
const PublicModelReviewSchema = z.object({
  id: z.string().regex(/^model-review:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i),
  created_at: z.string().datetime({ offset: true }),
  status: z.enum(["pending", "allow", "deny", "needs_human", "unknown"]),
  risk: z.enum(["low", "medium", "high", "unknown"]).nullable(),
  reason_code: z.enum(["authorized_action", "outside_authorized_scope", "protected_resource", "untrusted_content",
    "unclear_impact", "missing_context", "policy_requires_human", "accounting_unknown", "review_timeout",
    "review_unavailable", "review_invalid_response", "review_unknown", "review_cancelled"]).nullable(),
  reviewer: z.literal("independent_model"),
  tool_name: z.literal("workspace.write_text"),
});
const ModelReviewPageSchema = z.object({ items: z.array(PublicModelReviewSchema), next_cursor: ModelReviewUuidSchema.nullable() });
export type PublicModelReview = z.infer<typeof PublicModelReviewSchema>;
export type ModelReviewPage = z.infer<typeof ModelReviewPageSchema>;
export type RunDeleteResult = z.infer<typeof RunDeleteSchema>;
export type BulkFailure = z.infer<typeof BulkFailureSchema>;
export type RunBulkDeleteResult = z.infer<typeof RunBulkDeleteSchema>;

const ConversationMetadataSchema = z.object({
  conversation_id: z.string(),
  title: z.string().nullable().optional(),
  project_id: z.string().nullable().optional(),
  project_label: z.string().nullable().optional(),
  workspace_path: z.string().nullable().optional(),
  archived_at: z.string().nullable().optional(),
  created_at: z.string().nullable().optional(),
  updated_at: z.string().nullable().optional(),
});

const ConversationSchema = ConversationMetadataSchema.extend({
  runs: z.array(RunDetailSchema),
});

export type Conversation = z.infer<typeof ConversationSchema>;
export type ConversationMetadata = z.infer<typeof ConversationMetadataSchema>;
export type ConversationCreateRequest = {
  conversation_id: string;
  title?: string;
  project_id: string;
  project_label?: string | null;
  workspace_path: string;
};
export type ConversationUpdateRequest = {
  title?: string;
  archived?: boolean;
};

const ProjectWorkspaceSchema = z.object({
  project_id: z.string(),
  label: z.string(),
  workspace_path: z.string(),
  legacy_workspace_count: z.number().int().positive().default(1),
  created_at: z.string().nullable().optional(),
  updated_at: z.string().nullable().optional(),
});

export type ProjectWorkspace = z.infer<typeof ProjectWorkspaceSchema>;
export type ProjectWorkspaceCreateRequest = {
  project_id: string;
  label: string;
  workspace_path: string;
};

const WorkspaceFileSchema = z.object({
  path: z.string(),
  filename: z.string(),
  mime_type: z.string(),
  size_bytes: z.number(),
  sha256: z.string(),
  download_url: z.string(),
});

const WorkspaceFileListSchema = z.object({
  items: z.array(WorkspaceFileSchema),
  bundle_download_url: z.string(),
});

const WorkspaceDirectoryListSchema = z.object({
  project_id: z.string(),
  platform: z.enum(["windows", "linux", "other"]),
  separator: z.enum(["/", "\\"]),
  configured_root: z.string(),
  logical_root: z.string(),
  directories: z.array(z.string()),
  native_picker_available: z.boolean().default(false),
  unavailable_reason: z.string().nullable().default(null),
});

const WorkspaceDirectorySelectionSchema = z.object({
  session_id: z.string(),
});

export type WorkspaceDirectoryList = z.infer<typeof WorkspaceDirectoryListSchema>;

export type WorkspaceFile = z.infer<typeof WorkspaceFileSchema>;
export type WorkspaceFileList = z.infer<typeof WorkspaceFileListSchema>;

const PreviewUuid = z.string().regex(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
const PreviewLabel = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/);
const PreviewDisplayPath = z.string().min(1).max(512).regex(/^[A-Za-z0-9_./-]+$/)
  .refine((value) => value.split("/").every((part) => part.length > 0 && !part.startsWith(".")));
const PreviewTimestamp = z.string().max(40).datetime({ offset: true });

export const PreviewIdentityV1Schema = z.object({
  preview_id: PreviewUuid,
  kind: z.enum(["static", "dynamic"]),
  tenant_id: PreviewUuid,
  user_id: PreviewUuid.nullable(),
  project_id: PreviewLabel,
  conversation_id: PreviewLabel,
  workspace_session_id: PreviewLabel,
  runtime_handle: z.string().regex(/^[0-9a-f]{32}$/).nullable(),
  source: z.object({ scheme: z.enum(["preview-broker-tree-v2", "preview-static-tree-v1"]),
    sha256: z.string().regex(/^[0-9a-f]{64}$/) }).strict(),
  display_root: z.union([z.literal("."), PreviewDisplayPath]),
  display_entrypoint: PreviewDisplayPath,
}).strict().refine((value) => value.kind === "dynamic"
  ? value.runtime_handle !== null && value.source.scheme === "preview-broker-tree-v2"
  : value.runtime_handle === null && value.source.scheme === "preview-static-tree-v1");

const previewBrokerResources = ["attachment", "unit_build", "unit_install", "unit_probe", "unit_start",
  "cgroup_build", "cgroup_install", "cgroup_probe", "cgroup_start", "mount_unit", "work_path", "owned_directory"] as const;
const previewStaticResources = ["serving_thread", "listener", "accepted_threads", "accepted_sockets",
  "proxy_operations", "proxy_sockets"] as const;
const previewManagerResources = ["capability", "snapshot"] as const;
const previewUnobserved = ["private_network_namespace", "private_port", "other_mount_namespaces"];
function previewSuccessfulResults(resource: string): string[] {
  if (resource.startsWith("cgroup_")) return ["absent", "empty"];
  if (resource.startsWith("unit_")) return ["inactive", "failed"];
  if (resource === "mount_unit") return ["inactive"];
  if (resource === "work_path") return ["absent", "not_mountpoint"];
  if (resource === "capability") return ["revoked"];
  if (["listener", "accepted_sockets", "proxy_sockets"].includes(resource)) return ["closed"];
  if (["snapshot", "owned_directory"].includes(resource)) return ["absent"];
  return ["attachment", "serving_thread"].includes(resource) ? ["exited"] : ["drained"];
}

export const PreviewResourceObservationSchema = z.object({
  resource: z.enum([...previewBrokerResources, ...previewStaticResources, ...previewManagerResources]),
  observer: z.enum(["broker", "manager"]),
  observed_at: PreviewTimestamp,
  result: z.enum(["absent", "empty", "inactive", "failed", "not_mountpoint", "revoked", "closed",
    "exited", "drained", "present", "unknown"]),
  reason_code: z.enum(["observed", "not_attempted", "observation_failed", "resource_present", "budget_exhausted",
    "interrupted", "persistence_failed", "unbound_owner"]),
  load_state: z.enum(["loaded", "not-found"]).nullable(),
  active_state: z.enum(["inactive", "failed"]).nullable(),
  main_pid: z.literal(0).nullable(),
  identity_match: z.literal(true).nullable(),
}).strict().refine((fact) => {
  if (fact.observer !== (previewBrokerResources.some((r) => r === fact.resource) ? "broker" : "manager")) return false;
  const success = previewSuccessfulResults(fact.resource);
  if (![...success, "present", "unknown"].includes(fact.result)) return false;
  if ((fact.resource.startsWith("unit_") || fact.resource === "mount_unit") && success.includes(fact.result)) {
    return fact.identity_match === true && fact.load_state !== null && fact.active_state === fact.result
      && (fact.load_state !== "not-found" || fact.result === "inactive")
      && (fact.resource === "mount_unit" ? fact.main_pid === null : fact.main_pid === 0);
  }
  return [fact.load_state, fact.active_state, fact.main_pid, fact.identity_match].every((value) => value === null);
});

export const CleanupReceiptV1Schema = z.object({
  schema_version: z.literal(1), identity: PreviewIdentityV1Schema, observation_id: PreviewUuid,
  requested_at: PreviewTimestamp, observed_at: PreviewTimestamp,
  reason: z.enum(["explicit", "expired", "replaced", "disconnect", "shutdown", "recovery"]),
  status: z.enum(["pending", "confirmed", "unknown"]),
  coverage: z.enum(["dynamic-systemd-tmpfs-v1", "static-loopback-v1"]),
  observations: z.array(PreviewResourceObservationSchema).max(32),
  unobserved: z.array(z.string()).max(3),
}).strict().refine((receipt) => {
  const dynamic = receipt.identity.kind === "dynamic";
  const required = [...(dynamic ? previewBrokerResources : previewStaticResources), ...previewManagerResources];
  const status = receipt.observations.some((fact) => fact.result === "unknown") ? "unknown"
    : receipt.observations.some((fact) => fact.result === "present") ? "pending" : "confirmed";
  return receipt.coverage === (dynamic ? "dynamic-systemd-tmpfs-v1" : "static-loopback-v1")
    && JSON.stringify(receipt.unobserved) === JSON.stringify(dynamic ? previewUnobserved : [])
    && JSON.stringify(receipt.observations.map((fact) => fact.resource)) === JSON.stringify(required)
    && receipt.status === status && Date.parse(receipt.requested_at) <= Date.parse(receipt.observed_at)
    && receipt.observations.every((fact) => Date.parse(fact.observed_at) <= Date.parse(receipt.observed_at));
});

function samePreviewIdentity(a: z.infer<typeof PreviewIdentityV1Schema>, b: z.infer<typeof PreviewIdentityV1Schema>): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

export const PreviewCleanupRecordSchema = z.object({
  identity: PreviewIdentityV1Schema, cleanup_receipt: CleanupReceiptV1Schema.nullable(),
  retention_expires_at: PreviewTimestamp.nullable(),
}).strict().refine((record) => record.cleanup_receipt === null
  || samePreviewIdentity(record.identity, record.cleanup_receipt.identity));
export type PreviewIdentityV1 = z.infer<typeof PreviewIdentityV1Schema>;
export type CleanupReceiptV1 = z.infer<typeof CleanupReceiptV1Schema>;
export type PreviewCleanupRecord = z.infer<typeof PreviewCleanupRecordSchema>;

export const WebPreviewSchema = z.object({
  id: z.string(),
  status: z.enum(["starting", "ready", "stopping", "stopped", "failed", "expired"]),
  preview_url: z.string().nullable(),
  lease_expires_at: z.string().nullable(),
  application_transport: z.boolean().optional(),
  identity: PreviewIdentityV1Schema,
  cleanup_url: z.string(),
  cleanup_receipt: CleanupReceiptV1Schema.nullable(),
}).strict().refine((preview) => preview.id === preview.identity.preview_id
  && preview.cleanup_url === `/api/v1/web-previews/${preview.id}/cleanup`
  && (preview.cleanup_receipt === null || samePreviewIdentity(preview.identity, preview.cleanup_receipt.identity)));

export type WebPreview = z.infer<typeof WebPreviewSchema>;
export type WebPreviewStartRequest = {
  conversation_id: string;
  project_id: string;
  workspace_session_id: string;
  root?: string;
};

const SkillSourceProvenanceSchema = z.object({
  source_id: z.string(),
  sync_id: z.string(),
  repository_url: z.string(),
  ref: z.string(),
  commit_sha: z.string(),
  source_path: z.string().nullable().optional(),
  archive_sha256: z.string(),
  synced_at: z.string(),
});

const SkillVersionSchema = z.object({
  id: z.string(),
  status: z.string().optional().default("unknown"),
  source_filename: z.string().nullable().optional(),
  package_version_id: z.string().nullable().optional(),
  content_sha256: z.string().nullable().optional(),
  created_at: z.string().nullable().optional(),
  updated_at: z.string().nullable().optional(),
  is_current: z.boolean(),
  source: SkillSourceProvenanceSchema.nullable().optional(),
});

const SkillSchema = z.object({
  id: z.string(),
  name: z.string(),
  status: z.string(),
  scan_diff: z.array(z.string()),
  requested_permissions: z.array(z.string()),
  source_filename: z.string().nullable().optional(),
  package_version_id: z.string().nullable().optional(),
  content_sha256: z.string().nullable().optional(),
  current_version_id: z.string().nullable().optional(),
  versions: z.array(SkillVersionSchema).optional().default([]),
  source: SkillSourceProvenanceSchema.nullable().optional(),
});

export type Skill = z.infer<typeof SkillSchema>;
export type SkillVersion = z.infer<typeof SkillVersionSchema>;
export type SkillSourceProvenance = z.infer<typeof SkillSourceProvenanceSchema>;

const SkillSourceSchema = z.object({
  id: z.string(),
  name: z.string(),
  repository_url: z.string(),
  ref: z.string(),
  subdirectory: z.string().default(""),
  enabled: z.boolean().default(true),
  credential_ref: z.string().nullable().optional(),
  has_credential: z.boolean().default(false),
  expected_commit_sha: z.string().nullable().optional(),
  expected_archive_sha256: z.string().nullable().optional(),
  trust_state: z.enum(["untrusted", "trusted", "revoked"]).default("untrusted"),
  trusted_by: z.string().nullable().optional(),
  trusted_at: z.string().nullable().optional(),
  trust_reason: z.string().default(""),
  sync_state: z.enum(["never", "syncing", "succeeded", "failed"]).default("never"),
  last_sync_id: z.string().nullable().optional(),
  resolved_commit_sha: z.string().nullable().optional(),
  archive_sha256: z.string().nullable().optional(),
  source_archive_bytes: z.number().nullable().optional(),
  last_synced_at: z.string().nullable().optional(),
  last_error: z.string().nullable().optional(),
  linked_skill_ids: z.array(z.string()).default([]),
  active_revision_id: z.string().nullable().optional(),
});

export type SkillSource = z.infer<typeof SkillSourceSchema>;
export type SkillSourceCreateInput = {
  id?: string;
  name: string;
  repository_url: string;
  ref?: string;
  subdirectory?: string;
  enabled?: boolean;
  credential_ref?: string | null;
  expected_commit_sha?: string | null;
  expected_archive_sha256?: string | null;
};
export type SkillSourceUpdateInput = Partial<
  Pick<
    SkillSourceCreateInput,
    "name" | "ref" | "subdirectory" | "enabled" | "credential_ref" | "expected_commit_sha" | "expected_archive_sha256"
  >
>;

const SkillBulkDeleteSchema = z.object({
  deleted: z.array(z.string()),
  failed: z.array(BulkFailureSchema),
});

export type SkillBulkDeleteResult = z.infer<typeof SkillBulkDeleteSchema>;

const SkillArchiveSkippedSchema = z.object({
  path: z.string(),
  reason: z.string(),
});

const SkillArchiveUploadSchema = z.object({
  filename: z.string(),
  bundle: z.boolean(),
  items: z.array(SkillSchema),
  skipped: z.array(SkillArchiveSkippedSchema).default([]),
});

export type SkillArchiveUpload = z.infer<typeof SkillArchiveUploadSchema>;

const SkillSourceRevisionItemSchema = z.object({
  skill_name: z.string(),
  version_id: z.string(),
  source_path: z.string().nullable().optional(),
  content_sha256: z.string(),
  archive_sha256: z.string(),
});

const SkillSourceRevisionSchema = z.object({
  id: z.string(),
  source_id: z.string(),
  sync_id: z.string(),
  commit_sha: z.string(),
  archive_sha256: z.string(),
  created_at: z.string(),
  items: z.array(SkillSourceRevisionItemSchema),
  previous_revision_id: z.string().nullable().optional(),
  previous_active_mapping: z.record(z.string(), z.string()).default({}),
  active_mapping: z.record(z.string(), z.string()).default({}),
  is_active: z.boolean().default(false),
});

export type SkillSourceRevision = z.infer<typeof SkillSourceRevisionSchema>;
export type SkillSourceRevisionItem = z.infer<typeof SkillSourceRevisionItemSchema>;

const SkillSourceSyncSchema = z.object({
  source: SkillSourceSchema,
  upload: SkillArchiveUploadSchema,
  revision: SkillSourceRevisionSchema,
});

export type SkillSourceSync = z.infer<typeof SkillSourceSyncSchema>;

const AttachmentUploadSchema = z.object({
  id: z.string(),
  filename: z.string(),
  kind: z.string(),
  content_type: z.string(),
  size_bytes: z.number(),
  sha256: z.string(),
  expires_at: z.string(),
});

export type AttachmentUpload = z.infer<typeof AttachmentUploadSchema>;

const AttachmentListSchema = z.object({
  items: z.array(AttachmentUploadSchema),
});

const AttachmentDeleteSchema = z.object({
  id: z.string(),
  deleted: z.boolean(),
});

const AttachmentBulkDeleteSchema = z.object({
  deleted: z.array(z.string()),
  failed: z.array(BulkFailureSchema),
});

const MultimediaGenerationSchema = z.object({
  kind: z.enum(["image", "video", "audio"]),
  logical_model: z.string(),
  deployment_id: z.string(),
  text: z.string().nullable(),
});

export type MultimediaGeneration = z.infer<typeof MultimediaGenerationSchema>;

const ScheduleSchema = z.object({
  id: z.string(),
  name: z.string(),
  status: z.string(),
  kind: z.enum(["one_time", "cron"]),
  mode: z.enum(["auto", "direct", "dispatch", "discuss", "hybrid"]),
  workflow_id: z.string(),
  message: z.string(),
  timezone: z.string(),
  next_fire_at: z.string().nullable(),
  run_at: z.string().nullable(),
  cron: z.string().nullable(),
  misfire_policy: z.enum(["fire_once", "skip"]),
  budget: z.number(),
  metadata: z.record(z.string(), z.string()),
});

export type Schedule = z.infer<typeof ScheduleSchema>;

export type ScheduleCreatePayload = {
  name: string;
  message: string;
  mode: "auto" | "direct" | "dispatch" | "discuss" | "hybrid";
  workflow_id: string;
  kind: "one_time" | "cron";
  run_at?: string | null;
  cron?: string | null;
  timezone: string;
  misfire_policy: "fire_once" | "skip";
  budget: number;
  metadata: Record<string, string>;
};

const McpServerSchema = z.object({
  id: z.string(),
  name: z.string(),
  health: z.string(),
  allowed_tools: z.array(z.string()),
  transport: z.string().default("streamable_http"),
  command: z.string().nullable().default(null),
  args: z.array(z.string()).default([]),
  url: z.string().nullable().default(null),
  executable_allowlist: z.array(z.string()).default([]),
  domain_allowlist: z.array(z.string()).default([]),
  timeout_seconds: z.number().default(10),
});

export type McpServer = z.infer<typeof McpServerSchema>;

const JsonObjectSchema = z.record(z.string(), z.unknown());

const PluginAdapterObjectJsonSchema = JsonObjectSchema.superRefine((schema, context) => {
  if (schema.type !== undefined && schema.type !== "object") {
    context.addIssue({
      code: z.ZodIssueCode.custom,
      message: "plugin adapter descriptor schema must describe an object",
      path: ["type"],
    });
  }
  if (
    schema.properties !== undefined &&
    (!schema.properties || typeof schema.properties !== "object" || Array.isArray(schema.properties))
  ) {
    context.addIssue({
      code: z.ZodIssueCode.custom,
      message: "plugin adapter descriptor properties must be an object",
      path: ["properties"],
    });
  }
  if (
    schema.required !== undefined &&
    (!Array.isArray(schema.required) || schema.required.some((field) => typeof field !== "string"))
  ) {
    context.addIssue({
      code: z.ZodIssueCode.custom,
      message: "plugin adapter descriptor required fields must be strings",
      path: ["required"],
    });
  }
  if (
    schema.additionalProperties !== undefined &&
    typeof schema.additionalProperties !== "boolean" &&
    (!schema.additionalProperties ||
      typeof schema.additionalProperties !== "object" ||
      Array.isArray(schema.additionalProperties))
  ) {
    context.addIssue({
      code: z.ZodIssueCode.custom,
      message: "plugin adapter descriptor additionalProperties must be a boolean or object",
      path: ["additionalProperties"],
    });
  }
});

const PluginCapabilitySchema = z.object({
  id: z.string(),
  adapter: z.string().default("plugin_runtime"),
  permission_class: z.string().default("plugin.use"),
  sandbox_profile: z.string().default("remote_connector"),
  policy_effect: z.enum(["inherit", "allow", "require_approval", "deny"]).default("inherit"),
  replay_safe: z.boolean().default(false),
  aliases: z.array(z.string()).default([]),
  capability_config: JsonObjectSchema.default({}),
  input_schema: JsonObjectSchema.nullable().default(null),
  output_schema: JsonObjectSchema.nullable().default(null),
});

const PluginPackageMetadataSchema = z.object({
  schema_version: z.literal(1).default(1),
  kind: z.enum(["manifest_only", "adapter_package"]).default("manifest_only"),
  package_version: z.string().nullable().default(null),
  provenance: z
    .object({
      source: z.enum(["upload", "marketplace", "registry", "git", "url"]).default("upload"),
      source_id: z.string().nullable().default(null),
      source_url: z.string().nullable().default(null),
      publisher: z.string().nullable().default(null),
      description: z.string().nullable().default(null),
    })
    .optional(),
  adapter_id: z.string().nullable().default(null),
  sdk_api_version: z.string().nullable().default(null),
  signature: z
    .object({
      algorithm: z.literal("ed25519"),
      key_id: z.string(),
      value: z.string(),
    })
    .nullable()
    .default(null),
  signature_verification: z
    .enum(["not_provided", "not_verified", "untrusted_key", "verified", "failed"])
    .default("not_provided"),
  verified_public_key_sha256: z.string().nullable().default(null),
  signature_trust_expires_at: z.string().nullable().default(null),
  approval_state: z
    .enum(["not_required", "pending", "approved", "rejected"])
    .default("not_required"),
  approval_reason: z.string().default(""),
  approved_by: z.string().nullable().default(null),
  approved_at: z.string().nullable().default(null),
  activation_state: z
    .enum([
      "not_applicable",
      "blocked_unsigned",
      "blocked_unverified_signature",
      "blocked_untrusted_key",
      "blocked_failed_signature",
      "blocked_pending_approval",
      "blocked_rejected_approval",
      "blocked_unsupported_runtime",
      "verified_scan_only",
      "eligible",
    ])
    .default("not_applicable"),
  activation_reason: z.string().default(""),
  runtime: z.enum(["none", "python", "node", "container", "mcp_remote"]).default("none"),
  entrypoint: z.string().nullable().default(null),
  isolation: z
    .enum(["none", "remote_connector", "in_process", "local_process", "container", "mcp_remote"])
    .default("none"),
  install_mode: z.enum(["scan_only", "runtime_registered"]).default("scan_only"),
  dependencies: z
    .array(
      z.object({
        kind: z.literal("python").default("python"),
        source: z.literal("pypi").default("pypi"),
        name: z.string(),
        version: z.string(),
      }),
    )
    .default([]),
  artifact: z
    .object({
      storage_key: z.string(),
      content_sha256: z.string(),
      file_count: z.number(),
      total_size_bytes: z.number(),
      stored_at: z.string(),
      quarantine_state: z.literal("stored").default("stored"),
    })
    .nullable()
    .default(null),
});

const PluginResourceSchema = z.object({
  id: z.string(),
  name: z.string(),
  enabled: z.boolean().default(true),
  description: z.string().nullable().default(null),
  version: z.string().default("local"),
  source_filename: z.string().nullable().default(null),
  content_sha256: z.string().nullable().default(null),
  package_metadata: PluginPackageMetadataSchema.nullable().default(null),
  resource_config: JsonObjectSchema.default({}),
  endpoint_url: z.string().nullable().default(null),
  domain_allowlist: z.array(z.string()).default([]),
  timeout_seconds: z.number().default(10),
  credential_ref: z.string().nullable().default(null),
  credential_header: z.string().default("X-Plugin-Credential"),
  credential_scheme: z.string().default("Bearer"),
  capabilities: z.array(PluginCapabilitySchema).default([]),
  status: z.string(),
  health: z.string(),
  last_error_type: z.string().nullable().default(null),
});

export type PluginCapability = z.infer<typeof PluginCapabilitySchema>;
export type PluginResource = z.infer<typeof PluginResourceSchema>;

const PluginArchiveInstallSchema = z.object({
  filename: z.string(),
  content_sha256: z.string(),
  plugin: PluginResourceSchema,
});

export type PluginArchiveInstall = z.infer<typeof PluginArchiveInstallSchema>;

const CapabilityInstallerPluginRequestSchema = z
  .object({
    id: z.string(),
    name: z.string(),
    enabled: z.boolean().default(true),
    capabilities: z.array(PluginCapabilitySchema).default([]),
  })
  .passthrough();

const CapabilityCatalogEntrySchema = z.object({
  id: z.string(),
  name_cn: z.string(),
  summary_cn: z.string(),
  aliases: z.array(z.string()).default([]),
  risks: z.array(z.string()).default([]),
  permission_summary: z.array(z.string()).default([]),
  plugin: CapabilityInstallerPluginRequestSchema,
});

const CapabilityInstallPlanSchema = z.object({
  id: z.string(),
  status: z.enum(["planned", "cancelled", "installed", "failed", "rolled_back"]),
  entry_id: z.string(),
  name_cn: z.string(),
  summary_cn: z.string(),
  query: z.string(),
  plugin_id: z.string(),
  capabilities: z.array(z.string()).default([]),
  risks: z.array(z.string()).default([]),
  permission_summary: z.array(z.string()).default([]),
  rollback_strategy: z.literal("restore_previous_plugin_or_delete_installed_plugin"),
  requires_confirmation: z.boolean(),
  plugin_request: CapabilityInstallerPluginRequestSchema,
});

const CapabilityInstallerCatalogSchema = z.object({
  entries: z.array(CapabilityCatalogEntrySchema).default([]),
});

const CapabilityInstallerResolveSchema = z.object({
  matches: z.array(CapabilityCatalogEntrySchema).default([]),
});

const CapabilityInstallerPlanResponseSchema = z.object({
  plan: CapabilityInstallPlanSchema,
});

const CapabilityInstallerInstallResponseSchema = z.object({
  plan: CapabilityInstallPlanSchema,
  plugin: PluginResourceSchema,
});

export type CapabilityCatalogEntry = z.infer<typeof CapabilityCatalogEntrySchema>;
export type CapabilityInstallPlan = z.infer<typeof CapabilityInstallPlanSchema>;
export type CapabilityInstallerCatalog = z.infer<typeof CapabilityInstallerCatalogSchema>;
export type CapabilityInstallerResolve = z.infer<typeof CapabilityInstallerResolveSchema>;
export type CapabilityInstallerPlanResponse = z.infer<
  typeof CapabilityInstallerPlanResponseSchema
>;
export type CapabilityInstallerInstallResponse = z.infer<
  typeof CapabilityInstallerInstallResponseSchema
>;

export type CapabilityInstallerPlanPayload = {
  entry_id: string;
  query: string;
};

export type CapabilityInstallerInstallPayload = CapabilityInstallerPlanPayload & {
  plan_id: string;
  confirm: boolean;
};

const PluginHandoverIdentifierSchema = z.string().min(1).max(128)
  .regex(/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/)
  .refine((value) => value === value.trim());
const PluginHandoverUUIDSchema = z.string().length(36)
  .regex(/^[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}$/);
const PluginHandoverIdSchema = z.string().length(67).regex(/^gh-[a-f0-9]{64}$/);
const PluginHandoverDigestSchema = z.string().length(64).regex(/^[a-f0-9]{64}$/);
const PluginHandoverDateSchema = z.iso.datetime({ offset: true }).max(64);
// Match Python's code-point limit without relying on Zod's string-length semantics.
const PluginHandoverPathsSchema = z.array(z.string().min(1)
  .refine((path) => [...path].length <= 255).refine((path) => (
  !/[\\:%\x00-\x1f]/.test(path)
  && path.split("/").every((part) => part !== "" && part !== "." && part !== "..")
))).min(1).max(200).refine((paths) => new Set(paths).size === paths.length);
const PluginHandoverWorkspaceSourceSchema = z.object({
  kind: z.literal("workspace"),
  project_id: PluginHandoverIdentifierSchema,
  session_id: PluginHandoverIdentifierSchema,
  paths: PluginHandoverPathsSchema,
}).strict();
const PluginHandoverSourceSchema = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("artifact"), artifact_id: PluginHandoverUUIDSchema }).strict(),
  PluginHandoverWorkspaceSourceSchema,
]);
const PluginHandoverCreateInputSchema = z.object({
  source: PluginHandoverSourceSchema,
  expires_at: PluginHandoverDateSchema,
}).strict();
const PluginHandoverIdentityInputSchema = z.object({
  expected_version: z.number().int().positive(),
  plan_hash: PluginHandoverDigestSchema,
}).strict();
const PluginHandoverConfirmInputSchema = PluginHandoverIdentityInputSchema.extend({
  key_id: PluginHandoverIdentifierSchema,
});

// Storage receipts can reference historical string artifact IDs, unlike new HTTP plans.
const PluginHandoverReceiptSchema = z.object({
  schema_version: z.literal(1),
  handover_id: PluginHandoverIdSchema,
  run_id: PluginHandoverUUIDSchema,
  creator_id: PluginHandoverUUIDSchema,
  installer_id: PluginHandoverUUIDSchema.nullable(),
  version: z.number().int().positive(),
  status: z.enum(["planned", "awaiting_signature", "pending", "cancelled", "failed"]),
  created_at: PluginHandoverDateSchema,
  updated_at: PluginHandoverDateSchema,
  expires_at: PluginHandoverDateSchema,
  source: z.discriminatedUnion("kind", [
    z.object({ kind: z.literal("artifact"), artifact_id: PluginHandoverIdentifierSchema }).strict(),
    PluginHandoverWorkspaceSourceSchema,
  ]),
  source_manifest_sha256: PluginHandoverDigestSchema,
  plan_hash: PluginHandoverDigestSchema,
  plugin_id: PluginHandoverIdentifierSchema,
  plugin_version: z.string().min(1).max(128),
  permissions: z.array(PluginHandoverIdentifierSchema).max(256),
  risk_summary: z.array(PluginHandoverIdentifierSchema).max(64),
  signature_payload_sha256: PluginHandoverDigestSchema.nullable(),
  archive_sha256: PluginHandoverDigestSchema.nullable(),
  key_id: PluginHandoverIdentifierSchema.nullable(),
  receipt_id: PluginHandoverIdentifierSchema.nullable(),
  audit_id: PluginHandoverIdentifierSchema.nullable(),
  committed_at: PluginHandoverDateSchema.nullable(),
  result: z.literal("blocked_pending_approval").nullable(),
  source_grant_id: z.string().length(67).regex(/^sg-[a-f0-9]{64}$/).nullable(),
  source_grant_binding_sha256: PluginHandoverDigestSchema.nullable(),
}).strict().refine((receipt) => (
  (receipt.source_grant_id === null) === (receipt.source_grant_binding_sha256 === null)
));

export type PluginHandoverSource = z.infer<typeof PluginHandoverSourceSchema>;
export type PluginHandoverCreateInput = z.infer<typeof PluginHandoverCreateInputSchema>;
export type PluginHandoverIdentityInput = z.infer<typeof PluginHandoverIdentityInputSchema>;
export type PluginHandoverConfirmInput = z.infer<typeof PluginHandoverConfirmInputSchema>;
export type PluginHandoverReceipt = z.infer<typeof PluginHandoverReceiptSchema>;

const PluginScanReportIdSchema = z.string().regex(/^gs-[a-f0-9]{64}$/).length(67);
const PluginScanCoverageSchema = z.enum(["complete", "incomplete"]);
const PluginScanBodySchema = z.object({
  schema_version: z.literal(1),
  scanner_id: z.string().min(1), ruleset_id: z.string().min(1),
  rules_sha256: PluginHandoverDigestSchema, parser_id: z.string().min(1),
  limits: z.record(z.string(), z.json()),
  subject: z.object({
    run_id: PluginHandoverUUIDSchema, handover_id: PluginHandoverIdSchema,
    plan_hash: PluginHandoverDigestSchema,
    verified_package: z.object({
      key_id: PluginHandoverIdentifierSchema, archive_sha256: PluginHandoverDigestSchema,
    }).catchall(z.json()),
  }).catchall(z.json()),
  coverage: PluginScanCoverageSchema,
  members: z.array(z.object({ path: z.string(), member_sha256: PluginHandoverDigestSchema,
    size_bytes: z.number().int().nonnegative(), status: z.enum(["scanned", "nonexecuting", "unsupported", "incomplete"]),
    reason: z.string().nullable() }).catchall(z.json())),
  findings: z.array(z.object({ rule_id: z.string(), category: z.string(), path: z.string(),
    member_sha256: PluginHandoverDigestSchema, line: z.number().int().positive(),
    column: z.number().int().nonnegative(), explanation: z.string() }).catchall(z.json())),
  incomplete_reasons: z.array(z.string()), limitations: z.string(),
}).catchall(z.json());
const PluginScanReportSchema = z.object({
  schema_version: z.literal(1), report_id: PluginScanReportIdSchema,
  report_sha256: PluginHandoverDigestSchema, created_at: PluginHandoverDateSchema,
  coverage: PluginScanCoverageSchema, body: PluginScanBodySchema,
}).refine((report) => report.coverage === report.body.coverage
  && (report.coverage !== "complete" || report.body.incomplete_reasons.length === 0));
export type PluginScanReport = z.infer<typeof PluginScanReportSchema>;

const PluginSigningKeySchema = z.object({
  key_id: z.string(),
  algorithm: z.literal("ed25519"),
  public_key: z.string(),
  trusted: z.boolean().default(true),
  not_before: z.string().nullable().default(null),
  not_after: z.string().nullable().default(null),
});

export type PluginSigningKey = z.infer<typeof PluginSigningKeySchema>;

export type PluginSigningKeyPayload = {
  key_id: string;
  algorithm: "ed25519";
  public_key: string;
  not_before?: string | null;
  not_after?: string | null;
};

export type PluginPackageApprovalPayload = {
  reason?: string;
  scan_report_id?: string;
  scan_report_sha256?: string;
};

export type PluginResourcePayload = {
  id: string;
  name: string;
  enabled: boolean;
  description?: string | null;
  version?: string;
  resource_config?: Record<string, unknown>;
  endpoint_url?: string | null;
  domain_allowlist?: string[];
  timeout_seconds?: number;
  credential_ref?: string | null;
  credential_header?: string;
  credential_scheme?: string;
  capabilities?: PluginCapability[];
};

const PluginAdapterCapabilityContractSchema = z.object({
  schema_version: z.number(),
  declared_sandbox_profiles: z.array(z.string()).default([]),
  runtime_sandbox_profiles: z.array(z.string()).default([]),
});

const PluginAdapterDescriptorSchema = z.object({
  id: z.string(),
  name: z.string(),
  description: z.string().nullable().default(null),
  resource_schema: PluginAdapterObjectJsonSchema,
  capability_schema: PluginAdapterObjectJsonSchema,
  argument_schema: PluginAdapterObjectJsonSchema,
  capability_contract: PluginAdapterCapabilityContractSchema.default({
    schema_version: 1,
    declared_sandbox_profiles: [],
    runtime_sandbox_profiles: [],
  }),
  failure_codes: z.array(z.string()).default([]),
});

export type PluginAdapterDescriptor = z.infer<typeof PluginAdapterDescriptorSchema>;

const CapabilityManifestPackageDependencyLockSchema = z.object({
  status: z.enum(["unsupported"]),
  install_policy: z.enum(["not_configured", "offline_cache"]),
  cache_status: z.enum(["missing", "present"]),
  allowlist_status: z.enum(["missing", "allowed", "not_allowed"]),
  sha256: z.string().regex(/^[a-f0-9]{64}$/),
  dependency_count: z.number().int().min(1).max(32),
  dependencies: z.array(
    z.object({
      kind: z.enum(["python"]),
      source: z.enum(["pypi"]),
      name: z.string().min(1).max(128),
      version: z.string().min(1).max(128),
    }),
  ).max(32),
});

const CapabilityManifestItemSchema = z.object({
  id: z.string(),
  kind: z.string(),
  adapter: z.string(),
  plugin_id: z.string().optional(),
  permission_class: z.string(),
  sandbox_profile: z.string(),
  policy_effect: z.enum(["inherit", "allow", "require_approval", "deny"]).default("inherit"),
  available: z.boolean(),
  availability_reason: z.string().nullable(),
  replay_safe: z.boolean(),
  aliases: z.array(z.string()).default([]),
  input_schema: JsonObjectSchema.nullable().default(null),
  output_schema: JsonObjectSchema.nullable().default(null),
  package_dependency_lock: CapabilityManifestPackageDependencyLockSchema.optional(),
});

const CapabilityManifestSchema = z.object({
  schema_version: z.number(),
  capabilities: z.array(CapabilityManifestItemSchema),
});

export type CapabilityManifestItem = z.infer<typeof CapabilityManifestItemSchema>;
export type CapabilityManifest = z.infer<typeof CapabilityManifestSchema>;

const ChannelRuntimeStatusSchema = z.object({
  status: z.string(),
  ready: z.boolean(),
  connection_attempts: z.number(),
  reconnects: z.number(),
  received_events: z.number(),
  submitted_messages: z.number(),
  ignored_events: z.number(),
  failures: z.number(),
  last_error_type: z.string().nullable(),
  last_error_message: z.string().nullable(),
});
const ChannelStatusSchema = z.object({
  id: z.string(),
  name: z.string(),
  status: z.string(),
  transports: z.array(z.string()),
  webhook_path: z.string().nullable(),
  public_webhook_url: z.string().nullable(),
  missing: z.array(z.string()),
  configured: z.array(z.string()).default([]),
  configured_sources: z.record(z.string(), z.string()).default({}),
  command_aliases: z.record(z.string(), z.string()).default({}),
  notes: z.array(z.string()),
  runtime: ChannelRuntimeStatusSchema.nullable().optional(),
});

export type ChannelStatus = z.infer<typeof ChannelStatusSchema>;

const ChannelConfigSaveSchema = z.object({
  id: z.string(),
  saved: z.array(z.string()),
  status: ChannelStatusSchema,
});

export type ChannelConfigSave = z.infer<typeof ChannelConfigSaveSchema>;

const MemoryRecordSchema = z.object({
  id: z.string(),
  scope: z.string(),
  value: z.string(),
  heat: z.number().default(0.5),
  locked: z.boolean().default(false),
  project_id: z.string().nullable().default(null),
  conversation_id: z.string().nullable().default(null),
  summary_period: z.enum(["none", "day", "week", "month"]).default("none"),
  recall_count: z.number().default(0),
  last_recalled_at: z.string().nullable().default(null),
  layer: z.enum(["working", "episodic", "core"]).default("core"),
  category: z
    .enum(["preference", "fact", "task", "summary", "decision", "lesson", "other"])
    .default("other"),
  confidence: z.number().min(0).max(1).default(1),
  owner_actor_id: z.string().nullable().default(null),
});

export type MemoryRecord = z.infer<typeof MemoryRecordSchema>;

const AuditEventSchema = z.object({
  id: z.string(),
  actor: z.string(),
  action: z.string(),
  resource: z.string(),
  details: z.record(z.string(), z.string()).default({}),
  created_at: z.string(),
});

export type AuditEvent = z.infer<typeof AuditEventSchema>;

const LogEntrySchema = z.object({
  id: z.string(),
  category: z.string(),
  level: z.string(),
  title: z.string(),
  message: z.string(),
  source: z.string(),
  details: z.record(z.string(), z.string()),
  created_at: z.string(),
});

export type LogEntry = z.infer<typeof LogEntrySchema>;

const HermesInsightSchema = z.object({
  id: z.string(),
  category: z.enum(["conversation", "scheduler"]).default("conversation"),
  outcome: z.string(),
  lesson: z.string(),
  summary: z.string(),
  user_summary: z.string().nullable().optional(),
  run_id: z.string().nullable(),
  conversation_id: z.string().nullable(),
  confirmed_at: z.string().nullable(),
  rejected_at: z.string().nullable().default(null),
  reviewed_by: z.string().nullable().default(null),
  tags: z.array(z.string()),
  weight: z.number(),
  memory_type: z.string().default("conversation_advice"),
  target: z.string().default("main_agent"),
  confidence: z.number().default(0.5),
  noise_risk: z.number().default(0),
  applies_to_modes: z.array(z.string()).default([]),
  candidate_source: z.string().default("manual_feedback"),
  candidate_type: z.enum(["memory", "rule", "skill", "ui_rule", "test_rule"]).default("memory"),
  requires_approval: z.boolean().default(true),
  activation_status: z.enum(["pending_approval", "active", "approved_pending_skill_lifecycle", "rejected"]).default("pending_approval"),
  auto_activate: z.boolean().default(false),
  activation_pipeline: z.string().default("hermes_confirm_promote_memory"),
  evidence_summary: z.string().nullable().default(null),
  source_artifact_count: z.number().default(0),
  source_artifact_types: z.array(z.string()).default([]),
  promoted_memory_id: z.string().nullable().default(null),
  promotion_status: z.enum(["pending_review", "approved", "rejected", "ledger_only"]).default("pending_review"),
  created_at: z.string(),
});

export type HermesInsight = z.infer<typeof HermesInsightSchema>;

const HermesJourneyChangeSchema = z.object({
  version: z.number(),
  action: z.string(),
  actor: z.string(),
  details: z.record(z.string(), z.string()),
  created_at: z.string(),
});

export type HermesJourneyChange = z.infer<typeof HermesJourneyChangeSchema>;

const HermesJourneyPageSchema = z.object({
  items: z.array(z.object({
    insight: HermesInsightSchema,
    changes: z.array(HermesJourneyChangeSchema),
  })),
  total: z.number(),
  page: z.number(),
  page_size: z.number(),
  pages: z.number(),
  status_counts: z.record(z.string(), z.number()),
});

export type HermesJourneyPage = z.infer<typeof HermesJourneyPageSchema>;

const HermesBulkConfirmSchema = z.object({
  confirmed: z.array(HermesInsightSchema),
  failed: z.array(BulkFailureSchema),
});

export type HermesBulkConfirmResult = z.infer<typeof HermesBulkConfirmSchema>;

const HermesBulkDeleteSchema = z.object({
  deleted: z.array(z.string()),
  failed: z.array(BulkFailureSchema),
});

export type HermesBulkDeleteResult = z.infer<typeof HermesBulkDeleteSchema>;

const OperationStatusSchema = z.object({
  status: z.string(),
});

export type OperationStatus = z.infer<typeof OperationStatusSchema>;

const HermesRecommendationSchema = z.object({
  recommended_mode: z.string(),
  recommended_model: z.string().nullable(),
  recommended_skills: z.array(z.string()),
  confidence: z.number(),
  reasons: z.array(z.string()),
  requires_approval: z.boolean(),
});

export type HermesRecommendation = z.infer<typeof HermesRecommendationSchema>;

const ErrorDetailValueSchema = z.union([z.string(), z.number(), z.boolean(), z.null()]);

const ErrorEnvelopeSchema = z.object({
  error: z.union([
    z.string(),
    z.object({
      code: z.string(),
      message: z.string(),
      details: z.record(z.string(), ErrorDetailValueSchema).optional(),
    }),
  ]),
});

export type ApiErrorDetails = Record<string, string | number | boolean | null>;

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly code: string = "request_failed",
    public readonly errorId: string | null = null,
    public readonly details: ApiErrorDetails | null = null,
  ) {
    super(message);
  }
}

export const API_ERROR_DETAIL_DISPLAY_KEYS = [
  "logical_model",
  "provider",
  "upstream_model",
  "status_code",
  "http_status",
  "failure_kind",
  "stage",
  "step_id",
  "tool_name",
  "tool_call_id",
  "approval_id",
  "hint",
] as const;

const API_ERROR_FAILURE_KIND_LABELS: Record<string, string> = {
  runtime_failure: "运行阶段失败",
  step_failure: "执行步骤失败",
  tool_failure: "工具调用失败",
  model_timeout: "模型调用超时",
  model_rate_limited: "模型限流",
  model_provider_unavailable: "模型服务暂不可用",
  model_provider_transient_failed: "模型服务临时失败",
  model_capability_missing: "模型缺少所需能力",
  model_credential_unavailable: "模型凭据不可用",
  model_quota_or_billing_unavailable: "模型额度或账单不可用",
  model_deployment_unavailable: "模型部署不可用",
  model_request_contract_invalid: "模型请求契约无效",
  plugin_runtime_unavailable: "插件运行时不可用",
  plugin_credential_unavailable: "插件凭据不可用",
  plugin_arguments_invalid: "插件参数无效",
  plugin_result_contract_invalid: "插件结果契约无效",
  plugin_sandbox_unavailable: "插件沙箱不可用",
  mcp_runtime_unavailable: "MCP 服务不可用",
  mcp_configuration_invalid: "MCP 配置不可用",
  missing_failure_event: "缺少失败事件",
  empty_response: "模型返回空响应",
  nonzero_exit: "命令非零退出",
  capability_failed: "能力调用失败",
  invalid_request: "请求参数无效",
  selector_missing: "选择器缺失",
  network_timeout: "网络超时",
};

export function formatApiErrorDetailValue(key: string, value: string | number | boolean | null): string {
  if (key === "failure_kind" && typeof value === "string") {
    return API_ERROR_FAILURE_KIND_LABELS[value] ?? value;
  }
  return String(value);
}

const API_ERROR_CODE_LABELS: Record<string, string> = {
  model_check_failed: "模型检测失败",
  model_unavailable: "模型不可用",
  service_unavailable: "服务暂不可用",
  invalid_credentials: "账号或密码无效",
  invalid_bootstrap: "初始化码无效",
  invalid_error_response: "错误响应格式无效",
  permission_denied: "权限不足",
  not_found: "资源不存在",
  request_failed: "请求失败",
};

function formatApiErrorCode(code: string): string {
  return API_ERROR_CODE_LABELS[code] ?? code;
}

function formatApiErrorDetails(details: ApiErrorDetails | null): string {
  if (!details) return "";
  return API_ERROR_DETAIL_DISPLAY_KEYS.flatMap((key) => {
    const value = details[key];
    if (value === null || typeof value === "undefined" || value === "") return [];
    return [`${key}=${formatApiErrorDetailValue(key, value)}`];
  }).join(", ");
}

export function formatApiError(error: unknown, fallback: string): string {
  if (!(error instanceof ApiError)) {
    return error instanceof Error && error.message ? `${fallback}: ${error.message}` : fallback;
  }
  const parts = [formatApiErrorCode(error.code), `HTTP ${error.status}`];
  if (error.errorId) parts.push(`error ${error.errorId}`);
  const details = formatApiErrorDetails(error.details);
  if (details) parts.push(`details ${details}`);
  return `${fallback}: ${error.message} (${parts.join(", ")})`;
}

async function errorFromResponse(response: Response): Promise<ApiError> {
  const errorId = response.headers.get("x-error-id");
  const fallbackMessage = response.statusText || "request failed";
  try {
    const payload: unknown = await response.json();
    const parsed = ErrorEnvelopeSchema.safeParse(payload);
    if (parsed.success) {
      const error = parsed.data.error;
      if (typeof error === "string") {
        return new ApiError(error || fallbackMessage, response.status, "request_failed", errorId);
      }
      return new ApiError(error.message, response.status, error.code, errorId, error.details ?? null);
    }
  } catch {
    return new ApiError(fallbackMessage, response.status, "invalid_error_response", errorId);
  }
  return new ApiError(fallbackMessage, response.status, "invalid_error_response", errorId);
}

async function request<T>(
  path: string,
  init: RequestInit,
  schema: z.ZodType<T>,
  decodeResponse?: (response: Response) => Promise<unknown>,
): Promise<T> {
  let response: Response;
  const token = currentAccessToken();
  try {
    response = await fetch(uncachedPath(path, init.method), {
      ...init,
      cache: "no-store",
      credentials: "include",
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(init.headers ?? {}),
      },
    });
  } catch {
    throw new ApiError("network request failed", 0, "network_error");
  }
  if (!response.ok) {
    throw await errorFromResponse(response);
  }
  let payload: unknown;
  try {
    payload = decodeResponse ? await decodeResponse(response) : await response.json();
  } catch (error) {
    if (error instanceof TypeError || (error instanceof DOMException && error.name === "AbortError")) {
      throw new ApiError("network response interrupted", 0, "network_error");
    }
    throw error;
  }
  const parsed = schema.safeParse(payload);
  if (!parsed.success) {
    throw new ApiError(
      `response schema validation failed for ${path}`,
      response.status,
      "invalid_response",
    );
  }
  return parsed.data;
}

async function requestNoContent(path: string, init: RequestInit): Promise<void> {
  let response: Response;
  const token = currentAccessToken();
  try {
    response = await fetch(uncachedPath(path, init.method), {
      ...init,
      cache: "no-store",
      credentials: "include",
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(init.headers ?? {}),
      },
    });
  } catch {
    throw new ApiError("network request failed", 0, "network_error");
  }
  if (!response.ok) {
    throw await errorFromResponse(response);
  }
}

async function requestBinary<T>(
  path: string,
  init: RequestInit,
  schema: z.ZodType<T>,
): Promise<T> {
  let response: Response;
  const token = currentAccessToken();
  try {
    response = await fetch(uncachedPath(path, init.method), {
      ...init,
      cache: "no-store",
      credentials: "include",
      headers: {
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(init.headers ?? {}),
      },
    });
  } catch {
    throw new ApiError("network request failed", 0, "network_error");
  }
  if (!response.ok) {
    throw await errorFromResponse(response);
  }
  let payload: unknown;
  try {
    payload = await response.json();
  } catch (error) {
    if (error instanceof TypeError || (error instanceof DOMException && error.name === "AbortError")) {
      throw new ApiError("network response interrupted", 0, "network_error");
    }
    throw error;
  }
  const parsed = schema.safeParse(payload);
  if (!parsed.success) {
    throw new ApiError(
      `response schema validation failed for ${path}`,
      response.status,
      "invalid_response",
    );
  }
  return parsed.data;
}

const GENERATED_ARTIFACT_DOWNLOAD_PATH =
  /^\/api\/v1\/(?:admin\/)?runs\/[^/]+\/artifacts\/[^/]+\/download$/;
const DownloadURL = URL;
const SAFE_WORKSPACE_SEGMENT = /^[a-z0-9][a-z0-9_-]{0,63}$/;

function isSafeWorkspaceSegment(value: string): boolean {
  return SAFE_WORKSPACE_SEGMENT.test(value);
}

function isSafeWorkspaceRelativePath(value: string): boolean {
  if (!value || value !== value.trim() || value.length > 512) return false;
  if (value.includes("\\") || value.startsWith("/") || value.includes("//")) return false;
  return value.split("/").every((part) => part.length > 0 && part !== "." && part !== "..");
}

function isSupportedWorkspaceDownloadPath(path: string): boolean {
  let parsed: URL;
  try {
    parsed = new DownloadURL(path, "http://agent-hub.local");
  } catch {
    return false;
  }
  if (parsed.origin !== "http://agent-hub.local") return false;
  const bundleMatch = parsed.pathname.match(
    /^\/api\/v1\/workspaces\/projects\/([^/]+)\/sessions\/([^/]+)\/bundle\/download$/,
  );
  if (bundleMatch) {
    return (
      parsed.search === "" &&
      isSafeWorkspaceSegment(bundleMatch[1]) &&
      isSafeWorkspaceSegment(bundleMatch[2])
    );
  }
  const fileMatch = parsed.pathname.match(
    /^\/api\/v1\/workspaces\/projects\/([^/]+)\/sessions\/([^/]+)\/files\/download$/,
  );
  if (!fileMatch || !isSafeWorkspaceSegment(fileMatch[1]) || !isSafeWorkspaceSegment(fileMatch[2])) {
    return false;
  }
  const pathValues = parsed.searchParams.getAll("path");
  return pathValues.length === 1 && isSafeWorkspaceRelativePath(pathValues[0]);
}

async function requestDownload(path: string): Promise<Blob> {
  if (
    !GENERATED_ARTIFACT_DOWNLOAD_PATH.test(path) &&
    !isSupportedWorkspaceDownloadPath(path)
  ) {
    throw new ApiError("unsupported download URL", 0, "invalid_download_url");
  }
  let response: Response;
  const token = currentAccessToken();
  try {
    response = await fetch(uncachedPath(path, "GET"), {
      cache: "no-store",
      credentials: "include",
      headers: {
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
    });
  } catch {
    throw new ApiError("network request failed", 0, "network_error");
  }
  if (!response.ok) {
    throw await errorFromResponse(response);
  }
  return response.blob();
}

function checkedPluginHandoverInput<T>(schema: z.ZodType<T>, value: unknown): T {
  const parsed = schema.safeParse(value);
  if (!parsed.success) {
    throw new ApiError("invalid handover request", 422, "request_validation");
  }
  return parsed.data;
}

function pluginHandoverPath(runId: string, ...handoverIds: string[]): string {
  const run = checkedPluginHandoverInput(PluginHandoverUUIDSchema, runId);
  const base = `/api/v1/runs/${encodeURIComponent(run)}/plugin-handovers`;
  return [base, ...handoverIds.map((id) => (
    encodeURIComponent(checkedPluginHandoverInput(PluginHandoverIdSchema, id))
  ))].join("/");
}

export const api = {
  async scanPluginHandover(runId: string, handoverId: string, keyId: string,
    archive: Blob, idempotencyKey: string): Promise<PluginScanReport> {
    const path = pluginHandoverPath(runId, handoverId);
    const key_id = checkedPluginHandoverInput(PluginHandoverIdentifierSchema, keyId);
    const key = checkedPluginHandoverInput(PluginHandoverIdentifierSchema, idempotencyKey);
    if (!(archive instanceof Blob) || !archive.size) {
      throw new ApiError("invalid scan archive", 422, "request_validation");
    }
    if (archive.size > 2_000_000) throw new ApiError("scan archive is too large", 413, "request_too_large");
    const report = await requestBinary(`${path}/scan-reports?${new URLSearchParams({ key_id })}`, {
      method: "POST", body: archive,
      headers: { "Content-Type": "application/zip", "Idempotency-Key": key },
    }, PluginScanReportSchema);
    if (report.body.subject.run_id !== runId || report.body.subject.handover_id !== handoverId
      || report.body.subject.verified_package.key_id !== keyId) {
      throw new ApiError("scan report identity mismatch", 200, "invalid_response");
    }
    return report;
  },
  async pluginHandoverScanReport(runId: string, handoverId: string, reportId: string): Promise<PluginScanReport> {
    const path = pluginHandoverPath(runId, handoverId);
    const id = checkedPluginHandoverInput(PluginScanReportIdSchema, reportId);
    const report = await request(`${path}/scan-reports/${encodeURIComponent(id)}`, { method: "GET" }, PluginScanReportSchema);
    if (report.report_id !== id || report.body.subject.run_id !== runId || report.body.subject.handover_id !== handoverId) {
      throw new ApiError("scan report identity mismatch", 200, "invalid_response");
    }
    return report;
  },
  async createPluginHandover(
    runId: string, input: PluginHandoverCreateInput, idempotencyKey: string,
  ): Promise<PluginHandoverReceipt> {
    const path = pluginHandoverPath(runId);
    const body = checkedPluginHandoverInput(PluginHandoverCreateInputSchema, input);
    const key = checkedPluginHandoverInput(PluginHandoverIdentifierSchema, idempotencyKey);
    return request(path, {
      method: "POST", body: JSON.stringify(body), headers: { "Idempotency-Key": key },
    }, PluginHandoverReceiptSchema);
  },
  async pluginHandover(runId: string, handoverId: string): Promise<PluginHandoverReceipt> {
    return request(pluginHandoverPath(runId, handoverId), { method: "GET" }, PluginHandoverReceiptSchema);
  },
  async cancelPluginHandover(
    runId: string, handoverId: string, input: PluginHandoverIdentityInput,
  ): Promise<PluginHandoverReceipt> {
    const path = pluginHandoverPath(runId, handoverId);
    const body = checkedPluginHandoverInput(PluginHandoverIdentityInputSchema, input);
    return request(`${path}/cancel`, {
      method: "POST", body: JSON.stringify(body),
    }, PluginHandoverReceiptSchema);
  },
  async confirmPluginHandover(
    runId: string, handoverId: string, input: PluginHandoverConfirmInput,
    archive: Blob, idempotencyKey: string,
  ): Promise<PluginHandoverReceipt> {
    const path = pluginHandoverPath(runId, handoverId);
    const fields = checkedPluginHandoverInput(PluginHandoverConfirmInputSchema, input);
    const key = checkedPluginHandoverInput(PluginHandoverIdentifierSchema, idempotencyKey);
    if (!(archive instanceof Blob) || archive.size === 0) {
      throw new ApiError("invalid handover archive", 422, "request_validation");
    }
    if (archive.size > 2_000_000) {
      throw new ApiError("handover archive is too large", 413, "request_too_large");
    }
    const query = new URLSearchParams({
      expected_version: String(fields.expected_version), plan_hash: fields.plan_hash,
      confirm: "true", key_id: fields.key_id,
    });
    return requestBinary(`${path}/confirm?${query.toString()}`, {
      method: "POST", body: archive,
      headers: { "Content-Type": "application/zip", "Idempotency-Key": key },
    }, PluginHandoverReceiptSchema);
  },
  me(): Promise<CurrentUser> {
    return request("/api/v1/auth/me", { method: "GET" }, PrincipalSchema).then((principal) =>
      principalToCurrentUser(principal),
    );
  },
  login(username: string, password: string, tenant_id = ""): Promise<CurrentUser> {
    const trimmedTenantId = tenant_id.trim();
    return request(
      "/api/v1/auth/login",
      {
        method: "POST",
        body: JSON.stringify({
          ...(trimmedTenantId ? { tenant_id: trimmedTenantId } : {}),
          username,
          password,
        }),
      },
      TokenResponseSchema,
    ).then((response) => rememberSession(response.access_token, response.principal));
  },
  setup(code: string, username: string, password: string): Promise<CurrentUser> {
    return request(
      "/api/v1/setup",
      { method: "POST", body: JSON.stringify({ code, username, password }) },
      TokenResponseSchema,
    ).then((response) => rememberSession(response.access_token, response.principal));
  },
  async logout(): Promise<void> {
    clearSession();
  },
  users(): Promise<ManagedUser[]> {
    return request("/api/v1/users", { method: "GET" }, z.array(UserSchema));
  },
  changeUserRole(userId: string, role: string): Promise<ManagedUser> {
    return request(
      `/api/v1/users/${userId}/role`,
      { method: "PATCH", body: JSON.stringify({ role }) },
      UserSchema,
    );
  },
  createUser(payload: { username: string; password: string; role: string }): Promise<ManagedUser> {
    return request(
      "/api/v1/users",
      { method: "POST", body: JSON.stringify(payload) },
      UserSchema,
    );
  },
  updateUser(
    userId: string,
    payload: { username?: string; role?: string; disabled?: boolean },
  ): Promise<ManagedUser> {
    return request(
      `/api/v1/users/${userId}`,
      { method: "PATCH", body: JSON.stringify(payload) },
      UserSchema,
    );
  },
  setUserDisabled(userId: string, disabled: boolean): Promise<ManagedUser> {
    return request(
      `/api/v1/users/${userId}/disabled`,
      { method: "PATCH", body: JSON.stringify({ disabled }) },
      UserSchema,
    );
  },
  resetUserPassword(userId: string, password: string): Promise<ManagedUser> {
    return request(
      `/api/v1/users/${userId}/password`,
      { method: "PATCH", body: JSON.stringify({ password }) },
      UserSchema,
    );
  },
  async deleteUser(userId: string): Promise<void> {
    await requestNoContent(`/api/v1/users/${userId}`, { method: "DELETE" });
  },
  models(): Promise<ModelDeployment[]> {
    return request("/api/v1/admin/models", { method: "GET" }, z.array(ModelDeploymentSchema));
  },
  createModel(payload: Omit<ModelDeployment, "id" | "effective_slots" | "saturation_policy">) {
    return request(
      "/api/v1/admin/models",
      { method: "POST", body: JSON.stringify(payload) },
      ModelDeploymentSchema,
    );
  },
  updateModel(id: string, payload: Omit<ModelDeployment, "id" | "effective_slots" | "saturation_policy">) {
    return request(
      `/api/v1/admin/models/${encodeURIComponent(id)}`,
      { method: "PUT", body: JSON.stringify(payload) },
      ModelDeploymentSchema,
    );
  },
  async deleteModel(id: string): Promise<void> {
    await requestNoContent(`/api/v1/admin/models/${encodeURIComponent(id)}`, { method: "DELETE" });
  },
  createSecret(label: string, value: string): Promise<SecretReference> {
    return request(
      "/api/v1/admin/secrets",
      { method: "POST", body: JSON.stringify({ label, value }) },
      SecretReferenceSchema,
    );
  },
  probeModel(quota_scope: string, desired_concurrency: number) {
    return request(
      "/api/v1/admin/models/probe",
      { method: "POST", body: JSON.stringify({ quota_scope, desired_concurrency }) },
      z.object({ recommended_concurrency: z.number(), warning: z.string() }),
    );
  },
  diffConfig(yaml: string): Promise<ConfigDiff> {
    return request(
      "/api/v1/admin/config/diff",
      { method: "POST", body: JSON.stringify({ yaml }) },
      DiffSchema,
    );
  },
  publishConfig(expected_version: number) {
    return request(
      "/api/v1/admin/config/publish",
      { method: "POST", body: JSON.stringify({ expected_version }) },
      z.object({ version: z.number(), status: z.string() }),
    );
  },
  currentConfig(): Promise<ConfigRevision> {
    return request("/api/v1/config/current", { method: "GET" }, ConfigRevisionSchema);
  },
  createConfigDraft(document: { agents: unknown[]; models: Record<string, unknown> }) {
    return request(
      "/api/v1/config/drafts",
      { method: "POST", body: JSON.stringify(document) },
      ConfigRevisionSchema,
    );
  },
  publishConfigDraft(revisionId: string) {
    return request(
      `/api/v1/config/drafts/${revisionId}/publish`,
      { method: "POST" },
      ConfigRevisionSchema,
    );
  },
  agents(): Promise<NamedResource[]> {
    return request("/api/v1/admin/agents", { method: "GET" }, z.array(NamedResourceSchema));
  },
  createAgent(payload: NamedResource): Promise<NamedResource> {
    return request(
      "/api/v1/admin/agents",
      { method: "POST", body: JSON.stringify(payload) },
      NamedResourceSchema,
    );
  },
  deleteAgent(id: string): Promise<{ status: string }> {
    return request(
      `/api/v1/admin/agents/${encodeURIComponent(id)}`,
      { method: "DELETE" },
      z.object({ status: z.string() }),
    );
  },
  workflows(): Promise<WorkflowResource[]> {
    return request(
      "/api/v1/admin/workflows",
      { method: "GET" },
      z.array(WorkflowResourceSchema),
    );
  },
  createWorkflow(payload: WorkflowResource): Promise<WorkflowResource> {
    return request(
      "/api/v1/admin/workflows",
      { method: "POST", body: JSON.stringify(payload) },
      WorkflowResourceSchema,
    );
  },
  deleteWorkflow(id: string): Promise<{ status: string }> {
    return request(
      `/api/v1/admin/workflows/${encodeURIComponent(id)}`,
      { method: "DELETE" },
      z.object({ status: z.string() }),
    );
  },
  settings(): Promise<SystemSettings> {
    return request("/api/v1/admin/settings", { method: "GET" }, SystemSettingsSchema, readSettingsResponse);
  },
  executionBackends(): Promise<ExecutionBackend[]> {
    return request(
      "/api/v1/admin/execution-backends",
      { method: "GET" },
      z.array(ExecutionBackendSchema),
    );
  },
  updateSettings(payload: SystemSettings): Promise<SystemSettings> {
    const { default_permission_mode, default_sandbox_profile, ...legacy } = SystemSettingsWriteSchema.parse(payload);
    const supported_permission_modes = payload.supported_permission_modes;
    const body = supported_permission_modes.length > 0
      ? { ...legacy, default_permission_mode, default_sandbox_profile }
      : legacy;
    return request(
      "/api/v1/admin/settings",
      { method: "PUT", body: serializeSettingsBody(body) },
      SystemSettingsSchema,
      readSettingsResponse,
    );
  },
  createOpenClawOperationFromRun(runId: string): Promise<OpenClawOperation> {
    return request(
      `/api/v1/admin/openclaw/operations/from-run/${encodeURIComponent(runId)}`,
      { method: "POST" },
      OpenClawOperationSchema,
    );
  },
  createOpenClawOperation(payload: OpenClawOperationRequest): Promise<OpenClawOperation> {
    return request(
      "/api/v1/admin/openclaw/operations",
      { method: "POST", body: JSON.stringify(payload) },
      OpenClawOperationSchema,
    );
  },
  resolveOpenClawOperation(id: string, decision: "approve" | "reject"): Promise<OpenClawOperation> {
    return request(
      `/api/v1/admin/openclaw/operations/${encodeURIComponent(id)}`,
      { method: "PATCH", body: JSON.stringify({ decision }) },
      OpenClawOperationSchema,
    );
  },
  executeOpenClawOperation(id: string): Promise<OpenClawExecution> {
    return request(
      `/api/v1/admin/openclaw/operations/${encodeURIComponent(id)}/execute`,
      { method: "POST" },
      OpenClawExecutionSchema,
    );
  },
  openClawAdapters(): Promise<OpenClawAdapter[]> {
    return request(
      "/api/v1/admin/openclaw/adapters",
      { method: "GET" },
      z.array(OpenClawAdapterSchema),
    );
  },
  createOpenClawSession(payload: OpenClawSessionRequest): Promise<OpenClawSession> {
    return request(
      "/api/v1/admin/openclaw/sessions",
      { method: "POST", body: JSON.stringify(payload) },
      OpenClawSessionSchema,
    );
  },
  openClawSessions(): Promise<OpenClawSession[]> {
    return request(
      "/api/v1/admin/openclaw/sessions",
      { method: "GET" },
      z.array(OpenClawSessionSchema),
    );
  },
  updateOpenClawSession(id: string, action: "pause" | "resume" | "stop"): Promise<OpenClawSession> {
    return request(
      `/api/v1/admin/openclaw/sessions/${encodeURIComponent(id)}`,
      { method: "PATCH", body: JSON.stringify({ action }) },
      OpenClawSessionSchema,
    );
  },
  evolutionRuns(): Promise<EvolutionRun[]> {
    return request("/api/v1/admin/evolution-runs", { method: "GET" }, z.array(EvolutionRunSchema));
  },
  createEvolutionRun(payload: EvolutionRunRequest): Promise<EvolutionRun> {
    return request(
      "/api/v1/admin/evolution-runs",
      { method: "POST", body: JSON.stringify(payload) },
      EvolutionRunSchema,
    );
  },
  evolutionNextRoundPlan(id: string): Promise<EvolutionNextRoundPlan> {
    return request(
      `/api/v1/admin/evolution-runs/${encodeURIComponent(id)}/next-round-plan`,
      { method: "GET" },
      EvolutionNextRoundPlanSchema,
    );
  },
  executeEvolutionNextRound(id: string): Promise<EvolutionNextRoundExecution> {
    return request(
      `/api/v1/admin/evolution-runs/${encodeURIComponent(id)}/execute-next-round`,
      { method: "POST" },
      EvolutionNextRoundExecutionSchema,
    );
  },
  ingestEvolutionExecutionRun(id: string, executionRunId: string): Promise<EvolutionRun> {
    return request(
      `/api/v1/admin/evolution-runs/${encodeURIComponent(id)}/execution-runs/${encodeURIComponent(executionRunId)}/ingest`,
      { method: "POST" },
      EvolutionRunSchema,
    );
  },
  approveEvolutionRun(id: string, payload: EvolutionApprovalRequest): Promise<EvolutionRun> {
    return request(
      `/api/v1/admin/evolution-runs/${encodeURIComponent(id)}/approve`,
      { method: "POST", body: JSON.stringify(payload) },
      EvolutionRunSchema,
    );
  },
  recordEvolutionRound(id: string, payload: EvolutionRoundRequest): Promise<EvolutionRun> {
    return request(
      `/api/v1/admin/evolution-runs/${encodeURIComponent(id)}/rounds`,
      { method: "POST", body: JSON.stringify(payload) },
      EvolutionRunSchema,
    );
  },
  mainAgent(): Promise<MainAgentConfig> {
    return request("/api/v1/admin/main-agent", { method: "GET" }, MainAgentConfigSchema);
  },
  updateMainAgent(
    payload: MainAgentConfig,
  ): Promise<MainAgentConfig> {
    return request(
      "/api/v1/admin/main-agent",
      { method: "PUT", body: JSON.stringify(payload) },
      MainAgentConfigSchema,
    );
  },
  createRun(payload: {
    message: string;
    mode: "auto" | "direct" | "dispatch" | "discuss" | "hybrid";
    agent_ids?: string[];
    direct_model?: string | null;
    workflow_id?: string | null;
    reference_workflow_id?: string | null;
    allow_workflow_adjustment?: boolean;
    conversation_id?: string | null;
    reference_conversation_id?: string | null;
    project_id?: string | null;
    project_label?: string | null;
    workspace_session_id?: string | null;
    sandbox_profile?: "none" | "read_only" | "restricted" | "workspace_write";
    permission_mode?: "default" | "auto_review" | "read_only";
    execution_backend?: "systemd" | "docker" | "ssh" | "modal" | "daytona" | "vercel";
    requested_permissions?: string[];
    attachment_ids?: string[];
    vibe_coding?: boolean;
    skip_evolution_proposal?: boolean;
    project_input?: ManagedWorkspaceProjectInput;
  }): Promise<SubmittedRun> {
    return request(
      "/api/v1/runs",
      { method: "POST", body: JSON.stringify(payload) },
      SubmittedRunSchema,
    );
  },
  queueConversationMessage(
    conversationId: string,
    idempotencyKey: string,
    payload: {
      message: string;
      mode: "auto" | "direct" | "dispatch" | "discuss" | "hybrid";
      attachment_ids?: string[];
      reference_conversation_id?: string | null;
      project_id?: string | null;
      project_label?: string | null;
      workspace_session_id?: string | null;
      sandbox_profile?: "none" | "read_only" | "restricted" | "workspace_write";
      permission_mode?: "default" | "auto_review" | "read_only";
      execution_backend?: "systemd" | "docker" | "ssh" | "modal" | "daytona" | "vercel";
      requested_permissions?: string[];
      project_input?: ManagedWorkspaceProjectInput;
    },
  ): Promise<ConversationQueueItem> {
    return request(
      `/api/v1/admin/conversations/${encodeURIComponent(conversationId)}/queue`,
      {
        method: "POST",
        headers: { "Idempotency-Key": idempotencyKey },
        body: JSON.stringify(payload),
      },
      ConversationQueueItemSchema,
    );
  },
  conversationQueue(conversationId: string): Promise<ConversationQueueItem[]> {
    return request(
      `/api/v1/admin/conversations/${encodeURIComponent(conversationId)}/queue`,
      { method: "GET" },
      z.array(ConversationQueueItemSchema),
    );
  },
  editConversationQueueItem(
    queueItemId: string,
    payload: { version: number; message: string },
  ): Promise<ConversationQueueItem> {
    return request(
      `/api/v1/admin/conversation-queue/${encodeURIComponent(queueItemId)}`,
      { method: "PATCH", body: JSON.stringify(payload) },
      ConversationQueueItemSchema,
    );
  },
  redirectConversationQueueItem(
    queueItemId: string,
    payload: { version: number },
  ): Promise<ConversationQueueItem> {
    return request(
      `/api/v1/admin/conversation-queue/${encodeURIComponent(queueItemId)}/redirect`,
      { method: "POST", body: JSON.stringify(payload) },
      ConversationQueueItemSchema,
    );
  },
  cancelConversationQueueItem(
    queueItemId: string,
    payload: { version: number },
  ): Promise<ConversationQueueItem> {
    return request(
      `/api/v1/admin/conversation-queue/${encodeURIComponent(queueItemId)}`,
      { method: "DELETE", body: JSON.stringify(payload) },
      ConversationQueueItemSchema,
    );
  },
  uploadAttachment(file: File, conversationId?: string): Promise<AttachmentUpload> {
    const filename = encodedFilenameHeader(file.name);
    const query = conversationId ? `?${new URLSearchParams({ conversation_id: conversationId })}` : "";
    return requestBinary(
      `/api/v1/runs/attachments/upload${query}`,
      {
        method: "POST",
        body: file,
        headers: {
          "Content-Type": file.type || "application/octet-stream",
          "X-Agent-Hub-Filename": filename.encoded,
          "X-Agent-Hub-Filename-Encoding": filename.encoding,
        },
      },
      AttachmentUploadSchema,
    );
  },
  attachments(): Promise<AttachmentUpload[]> {
    return request("/api/v1/runs/attachments", { method: "GET" }, AttachmentListSchema).then((result) => result.items);
  },
  deleteAttachment(id: string): Promise<{ id: string; deleted: boolean }> {
    return request(
      `/api/v1/runs/attachments/${encodeURIComponent(id)}`,
      { method: "DELETE" },
      AttachmentDeleteSchema,
    );
  },
  bulkDeleteAttachments(ids: string[]): Promise<{ deleted: string[]; failed: { id: string; code: string; message: string }[] }> {
    return request(
      "/api/v1/runs/attachments/bulk-delete",
      { method: "POST", body: JSON.stringify({ ids }) },
      AttachmentBulkDeleteSchema,
    );
  },
  generateMultimedia(payload: {
    kind: "image" | "video" | "audio";
    logical_model: string;
    prompt: string;
  }): Promise<MultimediaGeneration> {
    return request(
      "/api/v1/admin/multimedia/generate",
      { method: "POST", body: JSON.stringify(payload) },
      MultimediaGenerationSchema,
    );
  },
  schedules(): Promise<Schedule[]> {
    return request("/api/v1/admin/schedules", { method: "GET" }, z.array(ScheduleSchema));
  },
  createSchedule(payload: ScheduleCreatePayload): Promise<Schedule> {
    return request(
      "/api/v1/admin/schedules",
      { method: "POST", body: JSON.stringify(payload) },
      ScheduleSchema,
    );
  },
  tickSchedules(now: string): Promise<{ fired: string[] }> {
    return request(
      "/api/v1/admin/schedules/tick",
      { method: "POST", body: JSON.stringify({ now }) },
      z.object({ fired: z.array(z.string()) }),
    );
  },
  deleteSchedule(id: string): Promise<{ id: string; deleted: boolean }> {
    return request(
      `/api/v1/admin/schedules/${encodeURIComponent(id)}`,
      { method: "DELETE" },
      z.object({ id: z.string(), deleted: z.boolean() }),
    );
  },
  chooseMode(
    id: string,
    payload: {
      mode: "direct" | "dispatch" | "discuss" | "hybrid";
      decision_token: string;
      version: number;
      operator_note?: string;
    },
  ): Promise<SubmittedRun> {
    return request(
      `/api/v1/runs/${encodeURIComponent(id)}/choose-mode`,
      { method: "POST", body: JSON.stringify(payload) },
      SubmittedRunSchema,
    );
  },
  approveTemporaryAgent(
    id: string,
    payload: { decision_token: string; version: number },
  ): Promise<SubmittedRun> {
    return request(
      `/api/v1/runs/${encodeURIComponent(id)}/approve-temporary-agent`,
      { method: "POST", body: JSON.stringify(payload) },
      SubmittedRunSchema,
    );
  },
  reviseTemporaryAgent(
    id: string,
    payload: { decision_token: string; version: number; feedback: string },
  ): Promise<SubmittedRun> {
    return request(
      `/api/v1/runs/${encodeURIComponent(id)}/revise-temporary-agent`,
      { method: "POST", body: JSON.stringify(payload) },
      SubmittedRunSchema,
    );
  },
  acceptSelfRepair(
    id: string,
    payload: { decision_token: string; version: number },
  ): Promise<SubmittedRun> {
    return request(
      `/api/v1/runs/${encodeURIComponent(id)}/accept-repair`,
      { method: "POST", body: JSON.stringify(payload) },
      SubmittedRunSchema,
    );
  },
  approveProjectPreflight(
    id: string,
    payload: { decision_token: string; version: number },
  ): Promise<SubmittedRun> {
    return request(
      `/api/v1/runs/${encodeURIComponent(id)}/approve-project-preflight`,
      { method: "POST", body: JSON.stringify(payload) },
      SubmittedRunSchema,
    );
  },
  approveCapability(
    id: string,
    payload: { approval_id: string; version: number; scope?: "once" | "conversation" },
  ): Promise<SubmittedRun> {
    return request(
      `/api/v1/runs/${encodeURIComponent(id)}/approve-capability`,
      { method: "POST", body: JSON.stringify(payload) },
      SubmittedRunSchema,
    );
  },
  async capabilityApprovals(id: string, signal?: AbortSignal) {
    const history = await request(
      `/api/v1/runs/${encodeURIComponent(id)}/capability-approvals`,
      { method: "GET", signal },
      CapabilityApprovalsSchema,
    );
    if (history.items.some((event) => event.run_id !== id)) {
      throw new ApiError("approval history scope mismatch", 200, "invalid_response");
    }
    return history;
  },
  modelReviews(id: string, { cursor, signal }: { cursor?: string; signal?: AbortSignal } = {}): Promise<ModelReviewPage> {
    if (cursor !== undefined && !ModelReviewUuidSchema.safeParse(cursor).success) throw new Error("模型审查分页 cursor 必须是 UUID。");
    const query = new URLSearchParams({ limit: "50", ...(cursor ? { cursor } : {}) });
    return request(`/api/v1/runs/${encodeURIComponent(id)}/model-reviews?${query}`, { method: "GET", signal }, ModelReviewPageSchema);
  },
  rejectCapability(
    id: string,
    payload: { approval_id: string; version: number },
  ): Promise<SubmittedRun> {
    return request(
      `/api/v1/runs/${encodeURIComponent(id)}/reject-capability`,
      { method: "POST", body: JSON.stringify(payload) },
      SubmittedRunSchema,
    );
  },
  runs(): Promise<RunListItem[]> {
    return request("/api/v1/admin/runs", { method: "GET" }, z.array(RunListItemSchema));
  },
  searchConversationQuestions(options: {
    query: string;
    projectId?: string;
    archived: boolean;
    cursor?: string;
    limit?: number;
  }): Promise<ConversationQuestionSearchResult> {
    const params = new URLSearchParams({
      q: options.query,
      archived: String(options.archived),
      limit: String(options.limit ?? 20),
    });
    if (options.projectId?.trim()) params.set("project_id", options.projectId.trim());
    if (options.cursor?.trim()) params.set("cursor", options.cursor.trim());
    return request(
      `/api/v1/admin/conversation-questions/search?${params.toString()}`,
      { method: "GET" },
      ConversationQuestionSearchResultSchema,
    );
  },
  run(id: string): Promise<RunDetail> {
    return request(`/api/v1/admin/runs/${id}`, { method: "GET" }, RunDetailSchema);
  },
  conversation(conversationId: string): Promise<Conversation> {
    return request(
      `/api/v1/admin/conversations/${encodeURIComponent(conversationId)}`,
      { method: "GET" },
      ConversationSchema,
    );
  },
  conversations(archived = false): Promise<ConversationMetadata[]> {
    return request(
      `/api/v1/admin/conversations?archived=${archived ? "true" : "false"}`,
      { method: "GET" },
      z.array(ConversationMetadataSchema),
    );
  },
  projectWorkspaces(): Promise<ProjectWorkspace[]> {
    return request(
      "/api/v1/admin/project-workspaces",
      { method: "GET" },
      z.array(ProjectWorkspaceSchema),
    );
  },
  createProjectWorkspace(payload: ProjectWorkspaceCreateRequest): Promise<ProjectWorkspace> {
    return request(
      "/api/v1/admin/project-workspaces",
      { method: "POST", body: JSON.stringify(payload) },
      ProjectWorkspaceSchema,
    );
  },
  createConversation(payload: ConversationCreateRequest): Promise<ConversationMetadata> {
    return request(
      "/api/v1/admin/conversations",
      { method: "POST", body: JSON.stringify(payload) },
      ConversationMetadataSchema,
    );
  },
  updateConversation(conversationId: string, payload: ConversationUpdateRequest): Promise<ConversationMetadata> {
    return request(
      `/api/v1/admin/conversations/${encodeURIComponent(conversationId)}`,
      { method: "PATCH", body: JSON.stringify(payload) },
      ConversationMetadataSchema,
    );
  },
  workspaceFiles(projectId: string, sessionId: string): Promise<WorkspaceFileList> {
    return request(
      `/api/v1/workspaces/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/files`,
      { method: "GET" },
      WorkspaceFileListSchema,
    );
  },
  pendingConversationSourceZipImport(conversationId: string, projectId: string, sessionId: string, signal?: AbortSignal) {
    const query = new URLSearchParams({ project_id: projectId, workspace_session_id: sessionId });
    return request(
      `/api/v1/admin/conversations/${encodeURIComponent(conversationId)}/workspace/import?${query}`,
      { method: "GET", signal },
      PendingWorkspaceZipImportSchema,
    );
  },
  importConversationSourceZip(
    conversationId: string,
    payload: z.infer<typeof WorkspaceSourceZipImportBodySchema>,
    idempotencyKey?: string,
  ) {
    const source = payload.source;
    const key = idempotencyKey ?? (source.kind === "upload"
      ? `zip-${source.attachment_id}` : `zip-${source.run_id}-${source.artifact_id}`);
    return request(
      `/api/v1/admin/conversations/${encodeURIComponent(conversationId)}/workspace/import`,
      { method: "POST", body: JSON.stringify(payload), headers: { "Idempotency-Key": key } },
      z.object({ import_id: z.string().uuid(), file_count: z.number().int().positive(), size_bytes: z.number().int().nonnegative() }),
    );
  },
  workspaceDirectories(projectId: string): Promise<WorkspaceDirectoryList> {
    return request(
      `/api/v1/workspaces/projects/${encodeURIComponent(projectId)}/directories`,
      { method: "GET" },
      WorkspaceDirectoryListSchema,
    );
  },
  selectNativeWorkspaceDirectory(projectId: string): Promise<z.infer<typeof WorkspaceDirectorySelectionSchema>> {
    return request(
      `/api/v1/workspaces/projects/${encodeURIComponent(projectId)}/directories/select-native`,
      { method: "POST" },
      WorkspaceDirectorySelectionSchema,
    );
  },
  pauseRun(id: string): Promise<RunDetail> {
    return request(`/api/v1/admin/runs/${id}/pause`, { method: "POST" }, RunDetailSchema);
  },
  resumeRun(id: string): Promise<RunDetail> {
    return request(`/api/v1/admin/runs/${id}/resume`, { method: "POST" }, RunDetailSchema);
  },
  cancelRun(id: string): Promise<RunDetail> {
    return request(`/api/v1/admin/runs/${id}/cancel`, { method: "POST" }, RunDetailSchema);
  },
  deleteRun(id: string): Promise<RunDeleteResult> {
    return request(`/api/v1/admin/runs/${id}`, { method: "DELETE" }, RunDeleteSchema);
  },
  bulkDeleteRuns(ids: string[]): Promise<RunBulkDeleteResult> {
    return request(
      "/api/v1/admin/runs/bulk-delete",
      { method: "POST", body: JSON.stringify({ ids }) },
      RunBulkDeleteSchema,
    );
  },
  skills(): Promise<Skill[]> {
    return request("/api/v1/admin/skills", { method: "GET" }, z.array(SkillSchema));
  },
  skillSources(): Promise<SkillSource[]> {
    return request("/api/v1/admin/skill-sources", { method: "GET" }, z.array(SkillSourceSchema));
  },
  createSkillSource(payload: SkillSourceCreateInput): Promise<SkillSource> {
    return request(
      "/api/v1/admin/skill-sources",
      { method: "POST", body: JSON.stringify(payload) },
      SkillSourceSchema,
    );
  },
  updateSkillSource(id: string, payload: SkillSourceUpdateInput): Promise<SkillSource> {
    return request(
      `/api/v1/admin/skill-sources/${encodeURIComponent(id)}`,
      { method: "PATCH", body: JSON.stringify(payload) },
      SkillSourceSchema,
    );
  },
  trustSkillSource(id: string, reason: string): Promise<SkillSource> {
    return request(
      `/api/v1/admin/skill-sources/${encodeURIComponent(id)}/trust`,
      { method: "POST", body: JSON.stringify({ reason }) },
      SkillSourceSchema,
    );
  },
  revokeSkillSourceTrust(id: string, reason: string): Promise<SkillSource> {
    return request(
      `/api/v1/admin/skill-sources/${encodeURIComponent(id)}/revoke-trust`,
      { method: "POST", body: JSON.stringify({ reason }) },
      SkillSourceSchema,
    );
  },
  syncSkillSource(id: string): Promise<SkillSourceSync> {
    return request(
      `/api/v1/admin/skill-sources/${encodeURIComponent(id)}/sync`,
      { method: "POST" },
      SkillSourceSyncSchema,
    );
  },
  importSkillSourceSnapshot(id: string, commitSha: string, archive: File): Promise<SkillSourceSync> {
    const body = new FormData();
    body.set("commit_sha", commitSha);
    body.set("archive", archive);
    return requestBinary(
      `/api/v1/admin/skill-sources/${encodeURIComponent(id)}/import-snapshot`,
      { method: "POST", body },
      SkillSourceSyncSchema,
    );
  },
  skillSourceRevisions(id: string): Promise<SkillSourceRevision[]> {
    return request(
      `/api/v1/admin/skill-sources/${encodeURIComponent(id)}/revisions`,
      { method: "GET" },
      z.array(SkillSourceRevisionSchema),
    );
  },
  activateSkillSourceRevision(id: string, revisionId: string): Promise<SkillSourceRevision> {
    return request(
      `/api/v1/admin/skill-sources/${encodeURIComponent(id)}/revisions/${encodeURIComponent(revisionId)}/activate`,
      { method: "POST" },
      SkillSourceRevisionSchema,
    );
  },
  rollbackSkillSourceRevision(id: string, revisionId: string): Promise<SkillSourceRevision> {
    return request(
      `/api/v1/admin/skill-sources/${encodeURIComponent(id)}/revisions/${encodeURIComponent(revisionId)}/rollback`,
      { method: "POST" },
      SkillSourceRevisionSchema,
    );
  },
  deleteSkillSource(id: string): Promise<{ status: string }> {
    return request(
      `/api/v1/admin/skill-sources/${encodeURIComponent(id)}`,
      { method: "DELETE" },
      z.object({ status: z.string() }),
    );
  },
  uploadSkill(filename: string): Promise<Skill> {
    return request(
      "/api/v1/admin/skills",
      { method: "POST", body: JSON.stringify({ filename }) },
      SkillSchema,
    );
  },
  uploadSkillArchive(file: File, strategy?: "overwrite" | "new_version"): Promise<SkillArchiveUpload> {
    const filename = encodedFilenameHeader(file.name);
    const query = strategy ? `?strategy=${strategy}` : "";
    return requestBinary(
      `/api/v1/admin/skills/upload${query}`,
      {
        method: "POST",
        body: file,
        headers: {
          "Content-Type": archiveContentType(file.name),
          "X-Agent-Hub-Skill-Filename": filename.encoded,
          "X-Agent-Hub-Skill-Filename-Encoding": filename.encoding,
        },
      },
      SkillArchiveUploadSchema,
    );
  },
  activateSkillVersion(skillId: string, versionId: string): Promise<Skill> {
    return request(
      `/api/v1/admin/skills/${encodeURIComponent(skillId)}/versions/${encodeURIComponent(versionId)}/activate`,
      { method: "POST" },
      SkillSchema,
    );
  },
  downloadGeneratedArtifact(path: string): Promise<Blob> {
    return requestDownload(path);
  },
  startWebPreview(payload: WebPreviewStartRequest): Promise<WebPreview> {
    return request(
      "/api/v1/web-previews/start",
      { method: "POST", body: JSON.stringify(payload) },
      WebPreviewSchema,
    );
  },
  getWebPreviewCleanup(id: string): Promise<PreviewCleanupRecord> {
    return request(`/api/v1/web-previews/${encodeURIComponent(id)}/cleanup`, {}, PreviewCleanupRecordSchema);
  },
  async webPreviewForConversation(conversationId: string): Promise<WebPreview | null> {
    try {
      return await request(
        `/api/v1/web-previews/conversations/${encodeURIComponent(conversationId)}`,
        { method: "GET" },
        WebPreviewSchema,
      );
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    }
  },
  renewWebPreview(id: string): Promise<WebPreview> {
    return request(
      `/api/v1/web-previews/${encodeURIComponent(id)}/renew`,
      { method: "POST" },
      WebPreviewSchema,
    );
  },
  stopWebPreview(id: string, options: { keepalive?: boolean } = {}): Promise<WebPreview> {
    return request(
      `/api/v1/web-previews/${encodeURIComponent(id)}`,
      { method: "DELETE", keepalive: options.keepalive },
      WebPreviewSchema,
    );
  },
  async requestWebPreviewApplication(id: string, payload: PreviewAppRequest, signal: AbortSignal): Promise<PreviewAppResponse> {
    const body = validatePreviewRequest(payload);
    const result = await request(
      `/api/v1/web-previews/${encodeURIComponent(id)}/app-request`,
      { method: "POST", body: JSON.stringify(body), signal },
      z.object({ status_code: z.number().int(), headers: z.array(z.tuple([z.string(), z.string()])), body_base64: z.string() }).strict(),
    );
    return validatePreviewResponse(result);
  },
  approveSkill(id: string): Promise<Skill> {
    return request(`/api/v1/admin/skills/${id}/approve`, { method: "POST" }, SkillSchema);
  },
  deleteSkill(id: string): Promise<{ status: string }> {
    return request(
      `/api/v1/admin/skills/${encodeURIComponent(id)}`,
      { method: "DELETE" },
      z.object({ status: z.string() }),
    );
  },
  bulkDeleteSkills(ids: string[]): Promise<SkillBulkDeleteResult> {
    return request(
      "/api/v1/admin/skills/bulk-delete",
      { method: "POST", body: JSON.stringify({ ids }) },
      SkillBulkDeleteSchema,
    );
  },
  mcpServers(): Promise<McpServer[]> {
    return request("/api/v1/admin/mcp", { method: "GET" }, z.array(McpServerSchema));
  },
  capabilityManifest(): Promise<CapabilityManifest> {
    return request(
      "/api/v1/admin/capabilities/manifest",
      { method: "GET" },
      CapabilityManifestSchema,
    );
  },
  createMcpServer(payload: {
    id: string;
    name: string;
    allowed_tools: string[];
    transport: string;
    command?: string | null;
    args?: string[];
    url?: string | null;
    executable_allowlist?: string[];
    domain_allowlist?: string[];
    timeout_seconds?: number;
  }): Promise<McpServer> {
    return request(
      "/api/v1/admin/mcp",
      { method: "POST", body: JSON.stringify(payload) },
      McpServerSchema,
    );
  },
  deleteMcpServer(id: string): Promise<{ status: string }> {
    return request(
      `/api/v1/admin/mcp/${encodeURIComponent(id)}`,
      { method: "DELETE" },
      z.object({ status: z.string() }),
    );
  },
  plugins(): Promise<PluginResource[]> {
    return request("/api/v1/admin/plugins", { method: "GET" }, z.array(PluginResourceSchema));
  },
  pluginAdapters(): Promise<PluginAdapterDescriptor[]> {
    return request(
      "/api/v1/admin/plugins/adapters",
      { method: "GET" },
      z.array(PluginAdapterDescriptorSchema),
    );
  },
  createPlugin(payload: PluginResourcePayload): Promise<PluginResource> {
    return request(
      "/api/v1/admin/plugins",
      { method: "POST", body: JSON.stringify(payload) },
      PluginResourceSchema,
    );
  },
  pluginSigningKeys(): Promise<PluginSigningKey[]> {
    return request(
      "/api/v1/admin/plugins/signing-keys",
      { method: "GET" },
      z.array(PluginSigningKeySchema),
    );
  },
  upsertPluginSigningKey(payload: PluginSigningKeyPayload): Promise<PluginSigningKey> {
    return request(
      "/api/v1/admin/plugins/signing-keys",
      { method: "POST", body: JSON.stringify(payload) },
      PluginSigningKeySchema,
    );
  },
  deletePluginSigningKey(keyId: string): Promise<{ status: string }> {
    return request(
      `/api/v1/admin/plugins/signing-keys/${encodeURIComponent(keyId)}`,
      { method: "DELETE" },
      z.object({ status: z.string() }),
    );
  },
  uploadPluginArchive(file: File): Promise<PluginArchiveInstall> {
    const filename = encodedFilenameHeader(file.name);
    return requestBinary(
      "/api/v1/admin/plugins/install",
      {
        method: "POST",
        body: file,
        headers: {
          "Content-Type": archiveContentType(file.name),
          "X-Agent-Hub-Plugin-Filename": filename.encoded,
          "X-Agent-Hub-Plugin-Filename-Encoding": filename.encoding,
        },
      },
      PluginArchiveInstallSchema,
    );
  },
  capabilityInstallerCatalog(): Promise<CapabilityInstallerCatalog> {
    return request(
      "/api/v1/admin/capability-installer/catalog",
      { method: "GET" },
      CapabilityInstallerCatalogSchema,
    );
  },
  resolveCapabilityInstall(query: string): Promise<CapabilityInstallerResolve> {
    return request(
      "/api/v1/admin/capability-installer/resolve",
      { method: "POST", body: JSON.stringify({ query }) },
      CapabilityInstallerResolveSchema,
    );
  },
  planCapabilityInstall(
    payload: CapabilityInstallerPlanPayload,
  ): Promise<CapabilityInstallerPlanResponse> {
    return request(
      "/api/v1/admin/capability-installer/plan",
      { method: "POST", body: JSON.stringify(payload) },
      CapabilityInstallerPlanResponseSchema,
    );
  },
  cancelCapabilityInstall(
    payload: CapabilityInstallerPlanPayload,
  ): Promise<CapabilityInstallerPlanResponse> {
    return request(
      "/api/v1/admin/capability-installer/cancel",
      { method: "POST", body: JSON.stringify(payload) },
      CapabilityInstallerPlanResponseSchema,
    );
  },
  installCapability(
    payload: CapabilityInstallerInstallPayload,
  ): Promise<CapabilityInstallerInstallResponse> {
    return request(
      "/api/v1/admin/capability-installer/install",
      { method: "POST", body: JSON.stringify(payload) },
      CapabilityInstallerInstallResponseSchema,
    );
  },
  rollbackCapabilityInstall(
    payload: CapabilityInstallerPlanPayload,
  ): Promise<CapabilityInstallerPlanResponse> {
    return request(
      "/api/v1/admin/capability-installer/rollback",
      { method: "POST", body: JSON.stringify(payload) },
      CapabilityInstallerPlanResponseSchema,
    );
  },
  async approvePluginPackage(id: string, payload: PluginPackageApprovalPayload): Promise<PluginResource> {
    if (payload.scan_report_id !== undefined || payload.scan_report_sha256 !== undefined) {
      checkedPluginHandoverInput(PluginScanReportIdSchema, payload.scan_report_id);
      checkedPluginHandoverInput(PluginHandoverDigestSchema, payload.scan_report_sha256);
    }
    return request(
      `/api/v1/admin/plugins/${encodeURIComponent(id)}/package/approve`,
      { method: "POST", body: JSON.stringify(payload) },
      PluginResourceSchema,
    );
  },
  rejectPluginPackage(id: string, payload: PluginPackageApprovalPayload): Promise<PluginResource> {
    return request(
      `/api/v1/admin/plugins/${encodeURIComponent(id)}/package/reject`,
      { method: "POST", body: JSON.stringify(payload) },
      PluginResourceSchema,
    );
  },
  startPlugin(id: string): Promise<PluginResource> {
    return request(
      `/api/v1/admin/plugins/${encodeURIComponent(id)}/start`,
      { method: "POST" },
      PluginResourceSchema,
    );
  },
  enablePlugin(id: string): Promise<PluginResource> {
    return request(
      `/api/v1/admin/plugins/${encodeURIComponent(id)}/enable`,
      { method: "POST" },
      PluginResourceSchema,
    );
  },
  disablePlugin(id: string): Promise<PluginResource> {
    return request(
      `/api/v1/admin/plugins/${encodeURIComponent(id)}/disable`,
      { method: "POST" },
      PluginResourceSchema,
    );
  },
  stopPlugin(id: string): Promise<PluginResource> {
    return request(
      `/api/v1/admin/plugins/${encodeURIComponent(id)}/stop`,
      { method: "POST" },
      PluginResourceSchema,
    );
  },
  reloadPlugin(id: string): Promise<PluginResource> {
    return request(
      `/api/v1/admin/plugins/${encodeURIComponent(id)}/reload`,
      { method: "POST" },
      PluginResourceSchema,
    );
  },
  uninstallPlugin(id: string): Promise<{ status: string }> {
    return request(
      `/api/v1/admin/plugins/${encodeURIComponent(id)}/uninstall`,
      { method: "POST" },
      z.object({ status: z.string() }),
    );
  },
  deletePlugin(id: string): Promise<{ status: string }> {
    return request(
      `/api/v1/admin/plugins/${encodeURIComponent(id)}`,
      { method: "DELETE" },
      z.object({ status: z.string() }),
    );
  },
  channels(): Promise<ChannelStatus[]> {
    return request("/api/v1/admin/channels", { method: "GET" }, z.array(ChannelStatusSchema));
  },
  saveChannelConfig(id: string, payload: { values: Record<string, string> }): Promise<ChannelConfigSave> {
    return request(
      `/api/v1/admin/channels/${encodeURIComponent(id)}/config`,
      { method: "POST", body: JSON.stringify(payload) },
      ChannelConfigSaveSchema,
    );
  },
  clearChannelConfig(id: string): Promise<ChannelConfigSave> {
    return request(
      `/api/v1/admin/channels/${encodeURIComponent(id)}/config`,
      { method: "DELETE" },
      ChannelConfigSaveSchema,
    );
  },
  memory(): Promise<MemoryRecord[]> {
    return request("/api/v1/admin/memory", { method: "GET" }, z.array(MemoryRecordSchema));
  },
  createMemory(payload: {
    id: string;
    scope: string;
    value: string;
    layer?: MemoryRecord["layer"];
    category?: MemoryRecord["category"];
    confidence?: number;
    project_id?: string | null;
    conversation_id?: string | null;
  }): Promise<MemoryRecord> {
    return request(
      "/api/v1/admin/memory",
      { method: "POST", body: JSON.stringify(payload) },
      MemoryRecordSchema,
    );
  },
  updateMemory(id: string, payload: Partial<Omit<MemoryRecord, "id" | "scope" | "owner_actor_id">>): Promise<MemoryRecord> {
    return request(
      `/api/v1/admin/memory/${encodeURIComponent(id)}`,
      { method: "PATCH", body: JSON.stringify(payload) },
      MemoryRecordSchema,
    );
  },
  lockMemory(id: string): Promise<MemoryRecord> {
    return request(
      `/api/v1/admin/memory/${encodeURIComponent(id)}/lock`,
      { method: "POST" },
      MemoryRecordSchema,
    );
  },
  unlockMemory(id: string): Promise<MemoryRecord> {
    return request(
      `/api/v1/admin/memory/${encodeURIComponent(id)}/unlock`,
      { method: "POST" },
      MemoryRecordSchema,
    );
  },
  async forgetMemory(id: string): Promise<void> {
    await requestNoContent(`/api/v1/admin/memory/${encodeURIComponent(id)}`, { method: "DELETE" });
  },
  audit(action?: string): Promise<AuditEvent[]> {
    const query = action ? `?action=${encodeURIComponent(action)}` : "";
    return request(`/api/v1/admin/audit${query}`, { method: "GET" }, z.array(AuditEventSchema));
  },
  logs(category?: string): Promise<LogEntry[]> {
    const query = category ? `?category=${encodeURIComponent(category)}` : "";
    return request(`/api/v1/admin/logs${query}`, { method: "GET" }, z.array(LogEntrySchema));
  },
  hermesInsights(): Promise<HermesInsight[]> {
    return request("/api/v1/admin/hermes", { method: "GET" }, z.array(HermesInsightSchema));
  },
  hermesJourney(params: {
    page: number;
    pageSize: number;
    category?: "conversation" | "scheduler";
    status?: "pending_review" | "approved" | "rejected" | "ledger_only";
    source?: string;
    query?: string;
  }): Promise<HermesJourneyPage> {
    const query = new URLSearchParams({ page: String(params.page), page_size: String(params.pageSize) });
    if (params.category) query.set("category", params.category);
    if (params.status) query.set("status", params.status);
    if (params.source) query.set("source", params.source);
    if (params.query?.trim()) query.set("q", params.query.trim());
    return request(`/api/v1/admin/hermes/journey?${query.toString()}`, { method: "GET" }, HermesJourneyPageSchema);
  },
  hermesInsight(id: string): Promise<HermesInsight> {
    return request(`/api/v1/admin/hermes/${encodeURIComponent(id)}`, { method: "GET" }, HermesInsightSchema);
  },
  hermesInsightHistory(id: string): Promise<HermesJourneyChange[]> {
    return request(
      `/api/v1/admin/hermes/${encodeURIComponent(id)}/history`,
      { method: "GET" },
      z.array(HermesJourneyChangeSchema),
    );
  },
  confirmHermesInsight(id: string): Promise<HermesInsight> {
    return request(`/api/v1/admin/hermes/${encodeURIComponent(id)}/confirm`, { method: "POST" }, HermesInsightSchema);
  },
  rejectHermesInsight(id: string): Promise<HermesInsight> {
    return request(`/api/v1/admin/hermes/${encodeURIComponent(id)}/reject`, { method: "POST" }, HermesInsightSchema);
  },
  rollbackHermesInsight(id: string): Promise<HermesInsight> {
    return request(`/api/v1/admin/hermes/${encodeURIComponent(id)}/rollback`, { method: "POST" }, HermesInsightSchema);
  },
  deleteHermesInsight(id: string): Promise<OperationStatus> {
    return request(`/api/v1/admin/hermes/${encodeURIComponent(id)}`, { method: "DELETE" }, OperationStatusSchema);
  },
  bulkConfirmHermesInsights(ids: string[]): Promise<HermesBulkConfirmResult> {
    return request(
      "/api/v1/admin/hermes/bulk-confirm",
      { method: "POST", body: JSON.stringify({ ids }) },
      HermesBulkConfirmSchema,
    );
  },
  bulkDeleteHermesInsights(ids: string[]): Promise<HermesBulkDeleteResult> {
    return request(
      "/api/v1/admin/hermes/bulk-delete",
      { method: "POST", body: JSON.stringify({ ids }) },
      HermesBulkDeleteSchema,
    );
  },
  recordHermesFeedback(payload: {
    run_id?: string | null;
    conversation_id?: string | null;
    category?: "conversation" | "scheduler";
    outcome: "success" | "failure" | "neutral";
    lesson: string;
    tags: string[];
    weight: number;
  }): Promise<HermesInsight> {
    return request(
      "/api/v1/admin/hermes/feedback",
      { method: "POST", body: JSON.stringify(payload) },
      HermesInsightSchema,
    );
  },
  recommendWithHermes(payload: {
    task: string;
    mode_candidates: string[];
    model_candidates: string[];
    skill_candidates: string[];
  }): Promise<HermesRecommendation> {
    return request(
      "/api/v1/admin/hermes/recommend",
      { method: "POST", body: JSON.stringify(payload) },
      HermesRecommendationSchema,
    );
  },
};
