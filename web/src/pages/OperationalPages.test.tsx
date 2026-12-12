import { readFileSync } from "node:fs";

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

import type {
  ChannelStatus,
  ExecutionBackend,
  EvolutionRun,
  PluginAdapterDescriptor,
  PluginResource,
  PluginSigningKey,
  RunDetail,
  RunListItem,
  WorkspaceDirectoryList,
} from "../api/client";
import { AppRoutes, TestApp } from "../app/router";
import { AuthProvider } from "../auth/AuthProvider";

const runId = "22222222-2222-4222-8222-222222222222";
const secondRunId = "33333333-3333-4333-8333-333333333333";
const conversationCreatedAt = "2026-08-07T00:00:00Z";
const conversationTimestamp = new Date(conversationCreatedAt)
  .toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  })
  .replace(/\//g, "-");
const conversationHistoryTitle = `给我做一个短视频脚本方案。 · ${conversationTimestamp}`;
const escapedConversationHistoryTitle = conversationHistoryTitle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const conversationOpenButtonName = new RegExp(`进入会话 ${escapedConversationHistoryTitle}`);
const conversationBranchButtonName = new RegExp(`按原思路新建分支 ${escapedConversationHistoryTitle}`);
const conversationDeleteButtonName = new RegExp(`删除会话 ${escapedConversationHistoryTitle}`);
const runListItem: RunListItem = {
  id: runId,
  status: "running",
  mode: "dispatch",
  version: 1,
  conversation_id: "conv-previous",
  request: "给我做一个短视频脚本方案。",
  created_at: conversationCreatedAt,
  queue_wait_ms: 120,
  capacity_wait_ms: 40,
  cost_usd: "0.0132",
};

const runDetail: RunDetail = {
  ...runListItem,
  request: "给我做一个短视频脚本方案。",
  events: [
    {
      sequence: 1,
      kind: "queued",
      message: "Run accepted and queued.",
      created_at: conversationCreatedAt,
      participants: [],
      payload: {},
    },
    {
      sequence: 2,
      kind: "model.started",
      message: "model.started",
      created_at: "2026-08-07T00:00:00.500Z",
      actor: "copywriter",
      participants: [],
      tool_name: null,
      step_id: null,
      action: null,
      decision: null,
      payload: {
        model: "qwen-max",
      },
    },
    {
      sequence: 3,
      kind: "artifact.created",
      message: "artifact.created",
      created_at: "2026-08-07T00:00:01Z",
      actor: "copywriter",
      participants: [],
      tool_name: "artifact_writer",
      step_id: "write-script",
      action: null,
      decision: null,
      payload: {
        summary: "写入短视频脚本",
        result: "得到一版可拍摄脚本文案",
        api_key: "[redacted]",
      },
    },
    {
      sequence: 4,
      kind: "discussion.completed",
      message: "导演、文案和剪辑师完成讨论，主 Agent 采用可拍摄性最高的方案。",
      created_at: "2026-08-07T00:00:02Z",
      actor: "director",
      participants: ["director", "copywriter", "editor"],
      tool_name: null,
      step_id: null,
      action: null,
      decision: "adopt",
      payload: {
        director_opinion: "导演认为要优先可拍摄性。",
        copywriter_opinion: "文案建议强化开头钩子。",
        editor_opinion: "剪辑师建议三段式节奏。",
        main_agent_judgement: "主 Agent 选择可拍摄性最高且风险最低的方案。",
        result: "采用可拍摄性最高的方案",
      },
    },
  ],
  artifacts: [
    {
      id: "artifact-1",
      kind: "markdown",
      title: "短视频脚本",
      text: "这是最终回复正文：导演、文案和剪辑师已经汇总出一个短视频脚本方案。",
    },
  ],
  explicit_details: {
    workflow_id: "short-video-dispatch",
    workflow_adjustment_policy: "ask_before_apply",
    selected_agent_ids: "director,copywriter,editor",
    routing_reason: "workflow selected explicitly",
    conversation_id: "conv-previous",
  },
  failure_diagnostics: [],
  tool_lifecycle: [],
  model_outcome_summary: {
    completion_count: 0,
    fallback_used: false,
    fallback_attempt_count: 0,
    requested_logical_models: [],
    actual_logical_models: [],
    attempted_logical_models: [],
    provider_ids: [],
  },
  orchestration_protocol_summary: null,
};

const settings = {
  default_mode: "auto",
  default_workflow_id: null,
  default_execution_backend: "systemd",
  default_agent_ids: [],
  log_level: "warning",
  hermes_enabled: true,
  safe_tools_enabled: true,
  require_approval_for_tools: true,
  tool_approval_mode: "auto_review",
  allow_main_agent_override: true,
  allow_temporary_agents: true,
  vibe_coding_enabled: true,
  temporary_agent_policy: "全局策略：缺少专业能力时先询问用户，再临时加入子 Agent。",
  channel_entry: "web",
  attachment_retention_days: 7,
  attachment_max_mb: 25,
};

const executionBackends: ExecutionBackend[] = [
  {
    id: "systemd",
    name: "本机 systemd 隔离",
    adapter: "SystemdSkillSandbox",
    description: "本机隔离执行",
    isolation: "DynamicUser + 私有网络",
    cost: "本机资源",
    available: true,
    reason: null,
    supported_sandbox_profiles: ["read_only", "restricted", "workspace_write"],
  },
  {
    id: "docker",
    name: "Docker 容器隔离",
    adapter: "DockerSkillSandbox",
    description: "容器隔离执行",
    isolation: "只读容器",
    cost: "本机容器资源",
    available: true,
    reason: null,
    supported_sandbox_profiles: ["read_only", "restricted", "workspace_write"],
  },
];

const mainAgent = {
  model: null,
  control_mode: "supervisor",
  decision_policy: "按证据、风险和产物质量裁决。",
  operating_style: "控场优先，直连时选择明确的模型/API回答。",
  direct_answerer: "",
  hermes_policy: "confirm_before_apply",
  max_review_rounds: 2,
};
const baseChannels: ChannelStatus[] = [
  {
    id: "feishu",
    name: "飞书",
    status: "missing_config",
    transports: ["webhook", "websocket"],
    webhook_path: "/channels/feishu/events",
    public_webhook_url: null,
    missing: ["FEISHU_APP_ID"],
    configured: ["FEISHU_TRANSPORT"],
    configured_sources: { FEISHU_TRANSPORT: "environment" },
    command_aliases: {},
    notes: ["Webhook 已挂载在主 API 服务。"],
  },
  {
    id: "custom_webhook",
    name: "自定义 Webhook",
    status: "missing_config",
    transports: ["webhook"],
    webhook_path: "/channels/custom/events",
    public_webhook_url: null,
    missing: ["CUSTOM_WEBHOOK_TOKEN"],
    configured: [],
    configured_sources: {},
    command_aliases: {},
    notes: ["用于兼容其他支持 HTTP Webhook 的聊天软件。"],
  },
];

const secondRunListItem: RunListItem = {
  ...runListItem,
  id: secondRunId,
  status: "completed",
  mode: "direct",
};

const hermesInsight = {
  id: "hermes_run_11111111111111111111111111111111",
  outcome: "success",
  category: "conversation",
  lesson: "Use group chat when debate review is required.",
  summary: "Learned success pattern: Use group chat when debate review is required. Tags: debate, review. Weight: 5.",
  user_summary: "对话记忆记录了一条有效经验：需要争议评审时优先使用群聊讨论。",
  run_id: runId,
  conversation_id: "conv-architecture-1",
  confirmed_at: null,
  tags: ["debate", "review"],
  weight: 5,
  created_at: "2026-08-07T00:04:00Z",
};

const secondHermesInsight = {
  ...hermesInsight,
  id: "hermes_run_22222222222222222222222222222222",
  outcome: "failure",
  category: "scheduler",
  lesson: "Ask for confirmation before changing the workflow role pool.",
  summary: "Learned failure pattern: Ask for confirmation before changing the workflow role pool. Tags: workflow, approval. Weight: 4.",
  user_summary: "调度观察记录了一条风险提醒：修改工作流角色池前需要先确认。",
  conversation_id: "conv-workflow-2",
  confirmed_at: null,
  tags: ["workflow", "approval"],
  weight: 4,
  created_at: "2026-08-07T00:06:00Z",
};

const agents = [
  {
    id: "director",
    name: "导演",
    enabled: true,
    role: "导演",
    prompt: "负责选题、分镜和最终把关。",
    model: "main",
    skills: [],
  },
  {
    id: "copywriter",
    name: "文案生成",
    enabled: true,
    role: "文案生成",
    prompt: "负责脚本与口播。",
    model: "main",
    skills: [],
  },
  {
    id: "editor",
    name: "剪辑师",
    enabled: true,
    role: "剪辑师",
    prompt: "负责镜头节奏和剪辑建议。",
    model: "main",
    skills: [],
  },
  {
    id: "analyst-unbound",
    name: "未绑定模型分析师",
    enabled: true,
    role: "经济分析师",
    prompt: "用于验证直连前必须检查模型/API。",
    model: "missing-model",
    skills: [],
  },
];

const models = [
  {
    id: "model-main",
    provider: "deepseek",
    api_base: "https://api.deepseek.com/v1",
    api_protocol: "openai_compatible",
    upstream_model: "deepseek-v4-flash",
    logical_model: "main",
    capabilities: ["chat"],
    credential_ref: "secret://main",
    quota_scope: "deepseek",
    max_concurrency: 4,
    target_utilization: 0.7,
    reserved_capacity: 0,
    rpm: 60,
    tpm: null,
    queue_timeout_seconds: 30,
    fallback: null,
    weight: 1,
    effective_slots: 3,
    saturation_policy: "queue",
  },
  {
    id: "model-coder",
    provider: "qwen",
    api_base: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    api_protocol: "openai_compatible",
    upstream_model: "qwen-max",
    logical_model: "coder",
    capabilities: ["chat", "code"],
    credential_ref: "secret://coder",
    quota_scope: "qwen",
    max_concurrency: 2,
    target_utilization: 0.7,
    reserved_capacity: 0,
    rpm: 60,
    tpm: null,
    queue_timeout_seconds: 30,
    fallback: null,
    weight: 1,
    effective_slots: 1,
    saturation_policy: "queue",
  },
];


const evolutionRun: EvolutionRun = {
  id: "evolution_11111111111111111111111111111111",
  kind: "skill_optimization",
  title: "Darwin Skill 迭代",
  objective: "用固定评测集优化 darwin-skill，未达标不发布。",
  mode: "hybrid",
  source_skill_ids: ["darwin-skill"],
  source_conversation_id: "conv-evolution-darwin",
  source_run_id: null,
  target_artifact_type: "skill",
  baseline_agent_id: "agent-main-m3",
  candidate_agent_ids: ["agent-coder", "agent-reviewer"],
  evaluator_agent_id: "agent-evaluator",
  approval_policy: "ask",
  approval_status: "approved",
  approved_by: "11111111-1111-4111-8111-111111111111",
  approved_at: "2026-08-14T09:59:00Z",
  approval_note: "人工确认基准 agent。",
  iteration_policy: "score_gated",
  memory_policy: "summarize_between_rounds",
  next_action: "run_next_round",
  status: "running",
  max_rounds: 5,
  min_delta: 2,
  budget_tokens: 200000,
  budget_minutes: 120,
  rubric: ["实测表现", "反例覆盖"],
  rounds: [
    {
      round: 1,
      changed_dimension: "实测表现",
      candidate_summary: "补充测试 prompt 并降低自评偏差。",
      score_before: 72,
      score_after: 76.5,
      delta: 4.5,
      tests_passed: true,
      regression_detected: false,
      accepted: true,
      recommendation: "continue",
      stop_reason: null,
      judge_summary: "两个测试 prompt 均优于基线。",
      artifact_refs: ["artifact://generated-skill/darwin-v2"],
      tokens_used: 12000,
      elapsed_seconds: 180,
      created_at: "2026-08-14T10:00:00Z",
    },
  ],
  created_by: "11111111-1111-4111-8111-111111111111",
  created_at: "2026-08-14T09:00:00Z",
  updated_at: "2026-08-14T10:00:00Z",
  stop_reason: null,
};
const workflows = [
  {
    id: "short-video-dispatch",
    name: "短视频派单",
    enabled: true,
    mode: "dispatch",
    allow_main_agent_override: false,
    allow_temporary_agents: false,
    temporary_agent_policy: "旧工作流内策略应被全局设置取代。",
    task_type: "短视频内容生产",
    role_selection_policy: "导演、文案、剪辑师参与；不默认派给程序员。",
    agent_ids: ["director", "copywriter", "editor"],
    objective: "产出短视频脚本方案",
    steps: ["拆解需求", "角色分工", "汇总产物"],
    deliverables: ["脚本", "分镜", "剪辑建议"],
    decision_policy: "主 Agent 汇总裁决",
  },
];

const capabilityManifest = {
  schema_version: 1,
  capabilities: [
    {
      id: "calculator.evaluate",
      kind: "builtin",
      adapter: "runtime_builtin",
      permission_class: "calculator.evaluate",
      sandbox_profile: "in_process",
      available: true,
      availability_reason: null,
      replay_safe: true,
      aliases: ["calculator"],
    },
    {
      id: "workspace.read",
      kind: "builtin",
      adapter: "runtime_builtin",
      permission_class: "file.read",
      sandbox_profile: "workspace_read",
      available: false,
      availability_reason: "workspace_root_not_configured",
      replay_safe: true,
      aliases: ["workspace_read"],
    },
    {
      id: "summarizer",
      kind: "skill",
      adapter: "skill_sandbox",
      permission_class: "skill.use",
      sandbox_profile: "systemd_skill_sandbox",
      policy_effect: "inherit",
      available: true,
      availability_reason: null,
      replay_safe: false,
      aliases: [],
    },
    {
      id: "calendar.create_event",
      kind: "plugin",
      adapter: "http_json",
      permission_class: "calendar.write",
      sandbox_profile: "remote_connector",
      policy_effect: "require_approval",
      available: true,
      availability_reason: null,
      replay_safe: false,
      aliases: ["calendar_create"],
    },
  ],
};

const calendarPlugin: PluginResource = {
  id: "calendar",
  name: "Calendar HTTP",
  enabled: true,
  description: "Calendar connector",
  version: "local",
  endpoint_url: "https://plugins.example/invoke",
  domain_allowlist: ["plugins.example"],
  resource_config: { workflow_id: "daily_report" },
  timeout_seconds: 4,
  credential_ref: "secret://calendar",
  credential_header: "X-Plugin-Key",
  credential_scheme: "",
  source_filename: "calendar-plugin.zip",
  content_sha256: "abc123",
  package_metadata: {
    schema_version: 1,
    kind: "adapter_package",
    package_version: "1.2.3",
    provenance: {
      source: "marketplace",
      source_id: "calendar/plugin",
      source_url: "https://plugins.example/marketplace/calendar",
      publisher: "Calendar Labs",
      description: "Trusted calendar adapter listing",
    },
    adapter_id: "calendar_python",
    sdk_api_version: "1.0",
    signature: {
      algorithm: "ed25519",
      key_id: "calendar-prod",
      value: "A".repeat(86),
    },
    signature_verification: "not_verified",
    verified_public_key_sha256: null,
    signature_trust_expires_at: "2026-10-09T04:00:00Z",
    approval_state: "pending",
    approval_reason: "adapter package requires plugin approval before activation",
    approved_by: null,
    approved_at: null,
    activation_state: "blocked_unverified_signature",
    activation_reason: "package signature has not been verified by the server",
    runtime: "python",
    entrypoint: "adapter/main.py",
    isolation: "local_process",
    install_mode: "scan_only",
    dependencies: [],
    artifact: null,
  },
  capabilities: [
    {
      id: "calendar.create_event",
      adapter: "http_json",
          permission_class: "calendar.write",
          sandbox_profile: "remote_connector",
          policy_effect: "require_approval",
          replay_safe: false,
          aliases: ["calendar_create"],
          capability_config: {},
          input_schema: {
            type: "object",
            required: ["title"],
            properties: { title: { type: "string" } },
          },
          output_schema: null,
        },
      ],
  status: "running",
  health: "healthy",
  last_error_type: null,
};

const pluginAdapterDescriptors: PluginAdapterDescriptor[] = [
  {
    id: "http_json",
    name: "HTTP JSON",
    description: "POSTs plugin invocations to an allowlisted HTTP endpoint.",
    resource_schema: {
      type: "object",
      required: ["endpoint_url", "domain_allowlist"],
      properties: {
        endpoint_url: { type: "string", format: "uri" },
        domain_allowlist: { type: "array", items: { type: "string" } },
        credential_ref: { type: "string" },
      },
    },
    capability_schema: {
      type: "object",
      required: ["id"],
      properties: {
        input_schema: { type: "object" },
        output_schema: { type: "object" },
      },
    },
    argument_schema: {
      type: "object",
      additionalProperties: true,
    },
    capability_contract: {
      schema_version: 1,
      declared_sandbox_profiles: ["http_read"],
      runtime_sandbox_profiles: ["http_read", "remote_connector"],
    },
    failure_codes: ["plugin.timeout", "plugin.endpoint_unavailable"],
  },
  {
    id: "workflow",
    name: "Workflow",
    description: "Runs a registered workflow as a plugin capability.",
    resource_schema: {
      type: "object",
      required: ["workflow_id"],
      properties: {
        workflow_id: { type: "string" },
      },
    },
    capability_schema: {
      type: "object",
      required: ["id"],
      properties: {
        permission_class: { type: "string", default: "workflow.run" },
        sandbox_profile: { type: "string", default: "workflow_sandbox" },
        policy_effect: { type: "string", default: "require_approval" },
        replay_safe: { type: "boolean", default: true },
        input_schema: { type: "object" },
        output_schema: { type: "object" },
      },
    },
    argument_schema: {
      type: "object",
      additionalProperties: true,
    },
    capability_contract: {
      schema_version: 1,
      declared_sandbox_profiles: ["in_process"],
      runtime_sandbox_profiles: ["remote_connector"],
    },
    failure_codes: ["plugin.adapter_unavailable"],
  },
];

const pluginSigningKeys: PluginSigningKey[] = [
  {
    key_id: "calendar-prod",
    algorithm: "ed25519",
    public_key: "A".repeat(43),
    trusted: true,
    not_before: "2026-09-08T00:00:00Z",
    not_after: "2026-10-08T00:00:00Z",
  },
];

function jsonResponse(payload: unknown, init: ResponseInit = {}) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
    ...init,
  });
}

async function openProcessDetailGroup(_user: ReturnType<typeof userEvent.setup>, record: HTMLElement, label: string) {
  const group = await within(record).findByRole("region", { name: `${label}详情内容` });
  expect(screen.queryByRole("dialog", { name: `${label}详情` })).toBeNull();
  return group;
}

async function findExpandedProcessRecord() {
  const records = await screen.findAllByRole("region", { name: "记录详情" });
  return records[records.length - 1].closest("article") as HTMLElement;
}

async function collapseProcessRecord(user: ReturnType<typeof userEvent.setup>, record: HTMLElement) {
  const trigger = within(record).getByRole("button", { name: /^展开记录 /, expanded: true });
  await user.click(trigger);
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(within(record).queryByRole("region", { name: "记录详情" })).toBeNull();
}

async function openAgentWorkbench(user: ReturnType<typeof userEvent.setup>, stream: HTMLElement) {
  const existing = screen.queryByRole("dialog", { name: "Agent 工作席详情" });
  if (existing) return existing;
  await user.click(within(stream).getByRole("button", { name: /Agent 工作席/ }));
  return screen.findByRole("dialog", { name: "Agent 工作席详情" });
}

function drawerBackdrop(drawer: HTMLElement) {
  const backdrop = drawer.parentElement;
  expect(backdrop).not.toBeNull();
  expect(backdrop?.classList.contains("process-drawer-backdrop")).toBe(true);
  return backdrop as HTMLElement;
}

async function openWorkbenchView(
  user: ReturnType<typeof userEvent.setup>,
  workbench: HTMLElement,
  name: "摘要" | "真实调度记录",
) {
  await user.click(within(workbench).getByRole("tab", { name }));
  expect(within(workbench).getByRole("tab", { name }).getAttribute("aria-selected")).toBe("true");
  return workbench;
}

function queryWorkbenchActionButton(workbench: HTMLElement, name: RegExp) {
  const actionLists = Array.from(workbench.querySelectorAll(".agent-cluster-actions"));
  for (const actionList of actionLists) {
    const match = within(actionList as HTMLElement).queryAllByRole("button", { name })[0];
    if (match) return match;
  }
  return within(workbench).queryAllByRole("button", { name })[0] ?? null;
}

function getWorkbenchActions(workbench: HTMLElement) {
  return within(workbench).queryByLabelText("过程轨迹")
    ?? within(workbench).getByLabelText("Agent 工作席动作");
}

async function openWorkbenchProcessButton(
  user: ReturnType<typeof userEvent.setup>,
  stream: HTMLElement,
  name: RegExp,
) {
  const workbench = await openAgentWorkbench(user, stream);

  await openWorkbenchView(user, workbench, "真实调度记录");
  const actionMatch = queryWorkbenchActionButton(workbench, name);
  if (actionMatch) return actionMatch;
  return within(workbench).getByRole("button", { name });
}

describe("operational management pages", () => {
  const requests: Array<{ body: unknown; headers: Record<string, string>; method: string; path: string }> = [];
  const zipImportPath = "/api/v1/admin/conversations/conv-previous/workspace/import";
  const serverZipRecovery = {
    idempotency_key: "server-reserved-zip:42",
    body: {
      project_id: "default",
      workspace_session_id: "conv-previous",
      source: { kind: "upload", attachment_id: "att_fedcba9876543210fedcba9876543210", sha256: "f".repeat(64) },
    },
  };
  let visibleRunListItem = runListItem;
  let visibleRunDetail = runDetail;
  let visibleConversationRuns = [runDetail];
  let visibleRunListItems = [runListItem];
  let visibleAgents = agents;
  let visibleModels = models;
  let visibleWorkflows = workflows;
  let deletedRunIds = new Set<string>();
  let deletedHermesIds = new Set<string>();
  let visibleEvolutionRuns = [evolutionRun];
  let visibleChannels = baseChannels;
  let visibleCapabilityManifest = capabilityManifest;
  let visiblePlugins: PluginResource[] = [calendarPlugin];
  let visiblePluginAdapterDescriptors = pluginAdapterDescriptors;
  let visiblePluginSigningKeys = pluginSigningKeys;
  let failCapabilityManifest = false;
  let currentPrincipalRole = "super_admin";
  let currentPrincipalUserId = "11111111-1111-4111-8111-111111111111";
  let currentPrincipalTenantId = "33333333-3333-4333-8333-333333333333";
  let loseWorkspaceImportResponse = false;
  let workspaceImportSourceMissing = false;
  let pendingZipOnServer: typeof serverZipRecovery | null = null;
  let pendingZipReadGate: Promise<void> | null = null;
  let visibleWorkspaceFiles = {
    items: [] as Array<{
      path: string;
      filename: string;
      mime_type: string;
      size_bytes: number;
      sha256: string;
      download_url: string;
    }>,
    bundle_download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/bundle/download",
  };
  let visibleWorkspaceDirectories: WorkspaceDirectoryList = {
    project_id: "default",
    platform: "linux",
    separator: "/",
    configured_root: "/var/lib/agent-hub/workspaces",
    logical_root: "33333333-3333-4333-8333-333333333333/projects/default/sessions",
    directories: ["conv-previous", "main", "scratch"],
    native_picker_available: false,
    unavailable_reason: "remote_client",
  };
  let createdEvolutionRun: typeof evolutionRun | null = null;
  let failNextAttachmentUpload = false;
  let holdActiveConversationRequest = false;
  let visibleSettings: typeof settings & { supported_permission_modes?: string[] } = settings;
  let visibleExecutionBackends = executionBackends;
  let failExecutionBackendProbe = false;
  let visibleConversationMetadata = {
    conversation_id: "conv-previous",
    title: "短视频脚本方案",
    project_id: "default",
    project_label: "默认项目",
    workspace_path: "conv-previous",
    archived_at: null as string | null,
    created_at: "2026-08-07T08:00:00Z",
    updated_at: "2026-08-07T08:00:00Z",
  };
  let createdConversationMetadataList: Array<typeof visibleConversationMetadata> = [];
  let visibleConversationQueue: Array<{
    id: string;
    conversation_id: string;
    predecessor_run_id: string;
    successor_run_id: string;
    message: string;
    position: number;
    status: "queued" | "redirecting" | "cancelled";
    version: number;
    attachment_count: number;
    references: Record<string, unknown>;
    failure_detail: null;
    created_at: string;
    updated_at: string;
  }> = [];
  let hideVisibleConversationMetadata = false;
  let visibleProjectWorkspaces = [
    {
      project_id: "default",
      label: "默认项目",
      workspace_path: "main",
      created_at: "2026-08-07T08:00:00Z",
      updated_at: "2026-08-07T08:00:00Z",
    },
  ];

  beforeEach(() => {
    requests.length = 0;
    visibleRunListItem = { ...runListItem, status: "completed" };
    visibleRunDetail = { ...runDetail, status: "completed" };
    visibleConversationRuns = [visibleRunDetail];
    visibleRunListItems = [visibleRunListItem];
    visibleAgents = agents;
    visibleModels = models;
    visibleWorkflows = workflows;
    deletedRunIds = new Set<string>();
    deletedHermesIds = new Set<string>();
    visibleEvolutionRuns = [evolutionRun];
    visibleChannels = baseChannels;
    visibleCapabilityManifest = capabilityManifest;
    visiblePlugins = [calendarPlugin];
    visiblePluginAdapterDescriptors = pluginAdapterDescriptors;
    visiblePluginSigningKeys = pluginSigningKeys;
    failCapabilityManifest = false;
    currentPrincipalRole = "super_admin";
    currentPrincipalUserId = "11111111-1111-4111-8111-111111111111";
    currentPrincipalTenantId = "33333333-3333-4333-8333-333333333333";
    loseWorkspaceImportResponse = false;
    workspaceImportSourceMissing = false;
    pendingZipOnServer = null;
    pendingZipReadGate = null;
    visibleWorkspaceFiles = {
      items: [],
      bundle_download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/bundle/download",
    };
    visibleWorkspaceDirectories = {
      project_id: "default",
      platform: "linux",
      separator: "/",
      configured_root: "/var/lib/agent-hub/workspaces",
      logical_root: "33333333-3333-4333-8333-333333333333/projects/default/sessions",
      directories: ["conv-previous", "main", "scratch"],
      native_picker_available: false,
      unavailable_reason: "remote_client",
    };
    createdEvolutionRun = null;
    failNextAttachmentUpload = false;
    holdActiveConversationRequest = false;
    visibleSettings = settings;
    visibleExecutionBackends = executionBackends;
    failExecutionBackendProbe = false;
    visibleConversationMetadata = {
      conversation_id: "conv-previous",
      title: "短视频脚本方案",
      project_id: "default",
      project_label: "默认项目",
      workspace_path: "conv-previous",
      archived_at: null,
      created_at: "2026-08-07T08:00:00Z",
      updated_at: "2026-08-07T08:00:00Z",
    };
    createdConversationMetadataList = [];
    visibleConversationQueue = [];
    hideVisibleConversationMetadata = false;
    visibleProjectWorkspaces = [
      {
        project_id: "default",
        label: "默认项目",
        workspace_path: "main",
        created_at: "2026-08-07T08:00:00Z",
        updated_at: "2026-08-07T08:00:00Z",
      },
    ];
    vi.stubGlobal("confirm", vi.fn(() => true));
    window.sessionStorage.setItem("agent_hub_access_token", "owner-token");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const requestPath = String(input);
        const path = new URL(requestPath, "https://agent-hub.test").pathname;
        const method = init?.method ?? "GET";
        const requestHeaders = Object.fromEntries(new Headers(init?.headers).entries());
        if (init?.body && typeof init.body === "string") {
          requests.push({ path, method, headers: requestHeaders, body: JSON.parse(init.body) });
        } else {
          requests.push({ path, method, headers: requestHeaders, body: null });
        }
        if (path === "/api/v1/auth/me") {
          return jsonResponse({
            user_id: currentPrincipalUserId,
            tenant_id: currentPrincipalTenantId,
            role: currentPrincipalRole,
          });
        }
        if (path === "/api/v1/admin/runs") {
          return jsonResponse(visibleRunListItems.filter((item) => !deletedRunIds.has(item.id)));
        }
        if (path === "/api/v1/admin/project-workspaces" && method === "GET") {
          return jsonResponse(visibleProjectWorkspaces);
        }
        if (path === "/api/v1/admin/project-workspaces" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          const created = {
            project_id: String(body.project_id),
            label: String(body.label),
            workspace_path: String(body.workspace_path),
            created_at: "2026-09-27T00:00:00Z",
            updated_at: "2026-09-27T00:00:00Z",
          };
          visibleProjectWorkspaces = [created, ...visibleProjectWorkspaces];
          return jsonResponse(created, { status: 201 });
        }
        const workspaceDirectoriesMatch = path.match(/^\/api\/v1\/workspaces\/projects\/([^/]+)\/directories$/);
        const nativeWorkspaceDirectoryMatch = path.match(/^\/api\/v1\/workspaces\/projects\/([^/]+)\/directories\/select-native$/);
        if (workspaceDirectoriesMatch && method === "GET") {
          return jsonResponse(visibleWorkspaceDirectories);
        }
        if (nativeWorkspaceDirectoryMatch && method === "POST") {
          return jsonResponse({
            session_id: "plugin",
            path: `${visibleWorkspaceDirectories.configured_root}${visibleWorkspaceDirectories.separator}plugin`,
          });
        }
        if (path === `/api/v1/admin/runs/${runId}` && method === "DELETE") {
          deletedRunIds.add(runId);
          return jsonResponse({ id: runId, deleted: true });
        }
        if (path === `/api/v1/admin/runs/${secondRunId}` && method === "DELETE") {
          deletedRunIds.add(secondRunId);
          return jsonResponse({ id: secondRunId, deleted: true });
        }
        if (path === "/api/v1/admin/runs/bulk-delete" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : { ids: [] };
          const ids = Array.isArray(body.ids) ? body.ids : [];
          ids.forEach((id: unknown) => deletedRunIds.add(String(id)));
          return jsonResponse({
            deleted: ids.map((id: unknown) => ({ id, deleted: true })),
            failed: [],
          });
        }
        if (path === `/api/v1/admin/runs/${runId}`) {
          if (deletedRunIds.has(runId)) {
            return jsonResponse({ error: { code: "not_found", message: "not found" } }, { status: 404 });
          }
          return jsonResponse(visibleRunDetail);
        }
        if (path === "/api/v1/admin/conversations" && method === "GET") {
          const archived = new URL(requestPath, "https://agent-hub.test").searchParams.get("archived") === "true";
          return jsonResponse(
            [
              ...(hideVisibleConversationMetadata ? [] : [visibleConversationMetadata]),
              ...createdConversationMetadataList,
            ].filter(
              (item) => Boolean(item.archived_at) === archived,
            ),
          );
        }
        if (path === "/api/v1/admin/conversations" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          const createdConversationMetadata = {
            conversation_id: String(body.conversation_id),
            title: String(body.title ?? ""),
            project_id: String(body.project_id),
            project_label: String(body.project_label ?? ""),
            workspace_path: String(body.workspace_path),
            archived_at: null,
            created_at: "2026-09-26T08:00:00Z",
            updated_at: "2026-09-26T08:00:00Z",
          };
          createdConversationMetadataList.push(createdConversationMetadata);
          return jsonResponse(createdConversationMetadata);
        }
        const queueConversationMatch = path.match(/^\/api\/v1\/admin\/conversations\/([^/]+)\/queue$/);
        if (queueConversationMatch && method === "GET") {
          return jsonResponse(visibleConversationQueue);
        }
        if (queueConversationMatch && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          const queued = {
            id: `queue-${visibleConversationQueue.length + 1}`,
            conversation_id: decodeURIComponent(queueConversationMatch[1]),
            predecessor_run_id: runId,
            successor_run_id: secondRunId,
            message: String(body.message ?? ""),
            position: visibleConversationQueue.length + 1,
            status: "queued" as const,
            version: 1,
            attachment_count: Array.isArray(body.attachment_ids) ? body.attachment_ids.length : 0,
            references: {},
            failure_detail: null,
            created_at: "2026-09-26T08:00:00Z",
            updated_at: "2026-09-26T08:00:00Z",
          };
          visibleConversationQueue.push(queued);
          return jsonResponse(queued);
        }
        const queueItemMatch = path.match(/^\/api\/v1\/admin\/conversation-queue\/([^/]+)(\/redirect)?$/);
        if (queueItemMatch) {
          const itemIndex = visibleConversationQueue.findIndex((item) => item.id === queueItemMatch[1]);
          const current = visibleConversationQueue[itemIndex];
          if (!current) return jsonResponse({ error: { code: "conversation_queue_not_found", message: "not found" } }, { status: 404 });
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          const updated = {
            ...current,
            ...(method === "PATCH" ? { message: String(body.message ?? current.message) } : {}),
            ...(method === "DELETE" ? { status: "cancelled" as const } : {}),
            ...(method === "POST" && queueItemMatch[2] ? { status: "redirecting" as const } : {}),
            version: current.version + 1,
            updated_at: "2026-09-26T08:01:00Z",
          };
          visibleConversationQueue[itemIndex] = updated;
          return jsonResponse(updated);
        }
        if (path === "/api/v1/admin/conversations/conv-previous" && method === "PATCH") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          visibleConversationMetadata = {
            ...visibleConversationMetadata,
            ...(typeof body.title === "string" ? { title: body.title } : {}),
            ...(body.archived === true ? { archived_at: "2026-09-26T08:00:00Z" } : {}),
            ...(body.archived === false ? { archived_at: null } : {}),
          };
          return jsonResponse(visibleConversationMetadata);
        }
        if (path === zipImportPath && method === "GET") {
          const search = new URL(requestPath, "https://agent-hub.test").searchParams;
          if (search.get("project_id") !== "default" || search.get("workspace_session_id") !== "conv-previous") {
            return jsonResponse(null);
          }
          if (pendingZipReadGate) await pendingZipReadGate;
          return jsonResponse(pendingZipOnServer);
        }
        if (path === zipImportPath && method === "POST") {
          if (loseWorkspaceImportResponse) {
            loseWorkspaceImportResponse = false;
            throw new TypeError("Failed to fetch");
          }
          if (workspaceImportSourceMissing) {
            return jsonResponse({ error: { code: "not_found", message: "source ZIP was not found" } }, { status: 404 });
          }
          pendingZipOnServer = null;
          return jsonResponse({
            import_id: "44444444-4444-4444-8444-444444444444", file_count: 2, size_bytes: 128,
          }, { status: 201 });
        }
        if (path === "/api/v1/admin/conversations/conv-previous") {
          return jsonResponse({ ...visibleConversationMetadata, runs: visibleConversationRuns });
        }
        const createdConversation = createdConversationMetadataList.find((item) =>
          path === `/api/v1/admin/conversations/${encodeURIComponent(item.conversation_id)}`,
        );
        if (createdConversation && method === "GET") {
          return jsonResponse({ ...createdConversation, runs: [] });
        }
        if (path === "/api/v1/workspaces/projects/default/sessions/conv-previous/files") {
          return jsonResponse(visibleWorkspaceFiles);
        }
        if (path === `/api/v1/admin/conversations/${runDetail.explicit_details.conversation_id}`) {
          if (holdActiveConversationRequest) {
            return new Promise<Response>(() => undefined);
          }
          return jsonResponse({ conversation_id: runDetail.explicit_details.conversation_id, runs: visibleConversationRuns });
        }
        if (path === `/api/v1/admin/runs/${runId}/pause`) {
          return jsonResponse({ ...runDetail, status: "paused" });
        }
        if (path === `/api/v1/admin/runs/${runId}/cancel`) {
          visibleRunListItems = visibleRunListItems.map((item) =>
            item.id === runId ? { ...item, status: "cancelled" } : item,
          );
          visibleRunDetail = { ...visibleRunDetail, status: "cancelled" };
          visibleConversationRuns = visibleConversationRuns.map((item) =>
            item.id === runId ? { ...item, status: "cancelled" } : item,
          );
          return jsonResponse(visibleRunDetail);
        }
        if (path === "/api/v1/runs" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          const message = String(body.message ?? "");
          if (body.skip_evolution_proposal === true) {
            return jsonResponse({
              id: secondRunId,
              tenant_id: "33333333-3333-4333-8333-333333333333",
              status: "queued",
              mode: body.mode === "auto" ? "dispatch" : body.mode,
              decision_token: null,
              version: 1,
              clarification_reason: null,
              conversation_id: typeof body.conversation_id === "string" ? body.conversation_id : null,
              reference_conversation_id:
                typeof body.reference_conversation_id === "string" ? body.reference_conversation_id : null,
            });
          }
          if (message.includes("二次确认")) {
            return jsonResponse({
              id: runId,
              tenant_id: "33333333-3333-4333-8333-333333333333",
              status: "waiting_user_mode",
              mode: null,
              decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
              version: 1,
              clarification_reason: "routing_requires_user_choice",
            });
          }
          if (message.includes("self repair")) {
            return jsonResponse({
              id: runId,
              tenant_id: "33333333-3333-4333-8333-333333333333",
              status: "failed",
              mode: "dispatch",
              decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
              version: 4,
              clarification_reason: null,
              conversation_id: typeof body.conversation_id === "string" ? body.conversation_id : null,
              repair_proposal: {
                kind: "self_repair",
                title: "受控自修复建议",
                summary: "运行失败已分类，可在审批后创建一次受控修复重试。",
                repair_action: "draft_repair_proposal",
                failure_kind: "runtime_failure",
                source_run_id: runId,
                source_event_sequence: 2,
                attempt: 1,
                max_attempts: 1,
                instruction: "只执行一次受控修复。",
                recovery_strategy: "switch_to_available_model_and_retry",
                orchestration_recovery_hint: "retry_blocked_contract_chain",
                requires_approval: true,
                replay_safe: false,
                automatic_execution: false,
                fingerprint: "a".repeat(64),
              },
            });
          }
          if (message.includes("进化 darwin-skill")) {
            return jsonResponse({
              id: runId,
              tenant_id: "33333333-3333-4333-8333-333333333333",
              status: "waiting_approval",
              mode: "hybrid",
              decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
              version: 1,
              clarification_reason: "evolution_requires_user_confirmation",
              conversation_id: typeof body.conversation_id === "string" ? body.conversation_id : null,
              evolution_proposal: {
                kind: "skill_optimization",
                title: "Skill 进化任务",
                objective: message,
                mode: "hybrid",
                source_skill_ids: ["darwin-skill"],
                source_conversation_id: typeof body.conversation_id === "string" ? body.conversation_id : null,
                source_run_id: null,
                target_artifact_type: "skill",
                baseline_agent_id: "main-agent",
                candidate_agent_ids: ["worker-agent", "reviewer-agent"],
                evaluator_agent_id: "evaluator-agent",
                approval_policy: "ask",
                iteration_policy: "score_gated",
                memory_policy: "summarize_between_rounds",
                max_rounds: 5,
                min_delta: 2,
                budget_tokens: 200000,
                budget_minutes: 120,
                rubric: ["实测表现", "反例覆盖", "人工验收"],
                summary: "主 Agent 判断这条消息适合进入进化任务。",
                metadata: {
                  source: "chat_evolution_proposal",
                  requires_user_confirmation: "true",
                },
              },
            });
          }
          if (message.includes("OpenClaw")) {
            return jsonResponse({
              id: runId,
              tenant_id: "33333333-3333-4333-8333-333333333333",
              status: "waiting_approval",
              mode: "dispatch",
              decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
              version: 1,
              clarification_reason: "openclaw_requires_user_confirmation",
              conversation_id: typeof body.conversation_id === "string" ? body.conversation_id : null,
              openclaw_proposal: {
                kind: "server_command",
                platform: "linux",
                target_type: "server",
                target: "linux-server",
                operation_text: message,
                source_conversation_id: typeof body.conversation_id === "string" ? body.conversation_id : null,
                summary: "主 Agent 检测到 OpenClaw 服务器操作请求。",
                metadata: {
                  source: "chat_openclaw_proposal",
                  requires_user_confirmation: "true",
                },
              },
            });
          }
          if (message.includes("创建计划任务") && message.includes("每天9点提醒")) {
            return jsonResponse({
              id: runId,
              tenant_id: "33333333-3333-4333-8333-333333333333",
              status: "waiting_approval",
              mode: "dispatch",
              decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
              version: 1,
              clarification_reason: "schedule_requires_user_confirmation",
              schedule_proposal: {
                name: "chat-daily-schedule",
                message,
                mode: "dispatch",
                workflow_id: "scheduled_task",
                kind: "cron",
                timezone: "Asia/Shanghai",
                misfire_policy: "fire_once",
                budget: 16384,
                run_at: null,
                cron: "0 9 * * *",
                summary: "每天 09:00 执行。",
                metadata: {
                  source: "chat_schedule_proposal",
                  requires_user_confirmation: "true",
                },
              },
            });
          }
          if (message.includes("网页") || message.toLowerCase().includes("web page")) {
            return jsonResponse({
              id: runId,
              tenant_id: "33333333-3333-4333-8333-333333333333",
              status: "waiting_approval",
              mode: "dispatch",
              decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
              version: 1,
              clarification_reason: "temporary_agent_requires_user_approval",
              temporary_agent_proposal: {
                id: "temp-web-engineer",
                name: "Temporary Web Engineer",
                role: "Web Engineer",
                prompt: "把方案落成网页并说明验证步骤。",
                reason: "当前角色池缺少 software_engineering 能力。",
                missing_capability: "software_engineering",
                suggested_skills: ["frontend"],
                permanentizable: true,
              },
            });
          }
          return jsonResponse({
            id: runId,
            tenant_id: "33333333-3333-4333-8333-333333333333",
            status: "queued",
            mode: "dispatch",
            decision_token: null,
            version: 1,
            clarification_reason: null,
            conversation_id: typeof body.conversation_id === "string" ? body.conversation_id : null,
            reference_conversation_id:
              typeof body.reference_conversation_id === "string" ? body.reference_conversation_id : null,
          });
        }
        if (path === `/api/v1/runs/${runId}/choose-mode` && method === "POST") {
          return jsonResponse({
            id: runId,
            tenant_id: "33333333-3333-4333-8333-333333333333",
            status: "queued",
            mode: "discuss",
            decision_token: null,
            version: 2,
            clarification_reason: null,
          });
        }
        if (path === `/api/v1/runs/${runId}/approve-temporary-agent` && method === "POST") {
          return jsonResponse({
            id: runId,
            tenant_id: "33333333-3333-4333-8333-333333333333",
            status: "queued",
            mode: "dispatch",
            decision_token: null,
            version: 2,
            clarification_reason: null,
          });
        }
        if (path === `/api/v1/runs/${runId}/revise-temporary-agent` && method === "POST") {
          return jsonResponse({
            id: runId,
            tenant_id: "33333333-3333-4333-8333-333333333333",
            status: "queued",
            mode: "dispatch",
            decision_token: null,
            version: 2,
            clarification_reason: null,
          });
        }
        if (path === `/api/v1/runs/${runId}/accept-repair` && method === "POST") {
          return jsonResponse({
            id: runId,
            tenant_id: "33333333-3333-4333-8333-333333333333",
            status: "queued",
            mode: "dispatch",
            decision_token: null,
            version: 5,
            clarification_reason: null,
            repair_proposal: {
              kind: "self_repair",
              title: "受控自修复建议",
              summary: "运行失败已分类，可在审批后创建一次受控修复重试。",
              repair_action: "draft_repair_proposal",
              failure_kind: "runtime_failure",
              source_run_id: runId,
              source_event_sequence: 2,
              attempt: 1,
              max_attempts: 1,
              instruction: "只执行一次受控修复。",
              requires_approval: true,
              replay_safe: false,
              automatic_execution: false,
              fingerprint: "a".repeat(64),
            },
          });
        }
        if (path === `/api/v1/runs/${runId}/approve-capability` && method === "POST") {
          return jsonResponse({
            id: runId,
            tenant_id: "33333333-3333-4333-8333-333333333333",
            status: "queued",
            mode: "dispatch",
            decision_token: null,
            version: 6,
            clarification_reason: null,
          });
        }
        if (path === `/api/v1/runs/${runId}/reject-capability` && method === "POST") {
          return jsonResponse({
            id: runId,
            tenant_id: "33333333-3333-4333-8333-333333333333",
            status: "cancelled",
            mode: "dispatch",
            decision_token: null,
            version: 6,
            clarification_reason: null,
          });
        }
        if (path === "/api/v1/admin/settings") {
          return jsonResponse(visibleSettings);
        }
        if (path === "/api/v1/admin/execution-backends") {
          if (failExecutionBackendProbe) {
            return jsonResponse(
              { error: { code: "service_unavailable", message: "execution backend probe failed" } },
              { status: 503 },
            );
          }
          return jsonResponse(visibleExecutionBackends);
        }
        if (path === "/api/v1/admin/main-agent") {
          return jsonResponse(mainAgent);
        }
        if (path === `/api/v1/admin/openclaw/operations/from-run/${runId}` && method === "POST") {
          return jsonResponse(
            {
              id: "openclaw_from_chat_1",
              status: "waiting_user_approval",
              approval_id: "openclaw_from_chat_1_approval",
              requires_user_approval: true,
              platform: "linux",
              kind: "server_command",
              operation: {
                platform: "linux",
                kind: "server_command",
                target: "linux-server",
                argv: ["date"],
                risk_level: "medium",
                reason: "Created from chat proposal.",
              },
              approval_summary: "OpenClaw linux server command from chat proposal.",
              requested_by: "11111111-1111-4111-8111-111111111111",
              created_at: "2026-08-15T02:00:00Z",
              resolved_by: null,
              resolved_at: null,
              execution: null,
            },
            { status: 202 },
          );
        }
        if (path === "/api/v1/admin/schedules" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          return jsonResponse({
            id: "44444444-4444-4444-8444-444444444444",
            status: "active",
            next_fire_at: "2026-08-15T01:00:00Z",
            ...body,
          });
        }
        if (path === "/api/v1/admin/agents" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          visibleAgents = [
            ...visibleAgents.filter((agent) => agent.id !== body.id),
            {
              id: String(body.id),
              name: String(body.name),
              enabled: Boolean(body.enabled ?? true),
              role: String(body.role),
              prompt: String(body.prompt),
              model: String(body.model),
              skills: Array.isArray(body.skills) ? body.skills : [],
            },
          ];
          return jsonResponse(body);
        }
        if (path === "/api/v1/admin/agents") {
          return jsonResponse(visibleAgents);
        }
        if (path === "/api/v1/admin/models") {
          return jsonResponse(visibleModels);
        }
        if (path === "/api/v1/admin/skills/upload" && method === "POST") {
          return jsonResponse({
            filename: "uploaded-skill.zip",
            bundle: false,
            items: [
              {
                id: "skill-uploaded-from-chat",
                name: "uploaded_skill",
                version: "1.0.0",
                status: "scanned",
                requested_permissions: ["tool:filesystem.read"],
                scan_diff: ["content sha256: abc123", "entry point: main.py"],
              },
            ],
          });
        }
        if (path === "/api/v1/admin/skills/skill-uploaded-from-chat/approve" && method === "POST") {
          return jsonResponse({
            id: "skill-uploaded-from-chat",
            name: "uploaded_skill",
            version: "1.0.0",
            status: "enabled",
            requested_permissions: ["tool:filesystem.read"],
            scan_diff: ["content sha256: abc123", "entry point: main.py", "approved by production admin"],
          });
        }
        if (path === "/api/v1/admin/evolution-runs" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          createdEvolutionRun = {
            ...evolutionRun,
            id: "evolution_22222222222222222222222222222222",
            title: String(body.title ?? "新进化任务"),
            objective: String(body.objective ?? ""),
            source_skill_ids: Array.isArray(body.source_skill_ids) ? body.source_skill_ids : [],
            baseline_agent_id: typeof body.baseline_agent_id === "string" ? body.baseline_agent_id : "",
            candidate_agent_ids: Array.isArray(body.candidate_agent_ids) ? body.candidate_agent_ids : [],
            evaluator_agent_id: typeof body.evaluator_agent_id === "string" ? body.evaluator_agent_id : "",
            approval_policy: typeof body.approval_policy === "string" ? body.approval_policy : "ask",
            approval_status: "pending",
            approved_by: "",
            approved_at: "",
            approval_note: "",
            iteration_policy: typeof body.iteration_policy === "string" ? body.iteration_policy : "score_gated",
            memory_policy: typeof body.memory_policy === "string" ? body.memory_policy : "summarize_between_rounds",
            next_action: "request_approval",
            rounds: [],
            status: "waiting_approval",
          };
          visibleEvolutionRuns = [createdEvolutionRun, ...visibleEvolutionRuns];
          return jsonResponse(createdEvolutionRun);
        }
        const approveEvolutionMatch = path.match(/^\/api\/v1\/admin\/evolution-runs\/(evolution_[a-f0-9]+)\/approve$/);
        if (approveEvolutionMatch && method === "POST") {
          const id = approveEvolutionMatch[1];
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          const current = visibleEvolutionRuns.find((run) => run.id === id) ?? evolutionRun;
          const approved = {
            ...current,
            status: body.approved === false ? "stopped" : "running",
            approval_status: body.approved === false ? "rejected" : "approved",
            approved_by: "11111111-1111-4111-8111-111111111111",
            approved_at: "2026-08-14T10:10:00Z",
            approval_note: String(body.note ?? "人工确认基准 agent。"),
            baseline_agent_id: typeof body.baseline_agent_id === "string" ? body.baseline_agent_id : current.baseline_agent_id,
            evaluator_agent_id: typeof body.evaluator_agent_id === "string" ? body.evaluator_agent_id : current.evaluator_agent_id,
            next_action: body.approved === false ? "stop" : "run_next_round",
          };
          visibleEvolutionRuns = visibleEvolutionRuns.map((run) => (run.id === id ? approved : run));
          if (createdEvolutionRun?.id === id) createdEvolutionRun = approved;
          return jsonResponse(approved);
        }
        const roundEvolutionMatch = path.match(/^\/api\/v1\/admin\/evolution-runs\/(evolution_[a-f0-9]+)\/rounds$/);
        if (roundEvolutionMatch && method === "POST") {
          const id = roundEvolutionMatch[1];
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          const current = visibleEvolutionRuns.find((run) => run.id === id) ?? evolutionRun;
          const round = {
            round: current.rounds.length + 1,
            changed_dimension: String(body.changed_dimension ?? ""),
            candidate_summary: String(body.candidate_summary ?? ""),
            score_before: Number(body.score_before ?? 0),
            score_after: Number(body.score_after ?? 0),
            delta: Number(body.score_after ?? 0) - Number(body.score_before ?? 0),
            tests_passed: Boolean(body.tests_passed),
            regression_detected: Boolean(body.regression_detected),
            accepted: body.accepted === true,
            recommendation: body.regression_detected ? "rollback" : "continue",
            stop_reason: body.regression_detected ? "tests regressed or score did not improve" : null,
            judge_summary: String(body.judge_summary ?? ""),
            artifact_refs: Array.isArray(body.artifact_refs) ? body.artifact_refs : [],
            tokens_used: Number(body.tokens_used ?? 0),
            elapsed_seconds: Number(body.elapsed_seconds ?? 0),
            created_at: "2026-08-14T10:12:00Z",
          };
          const updated = {
            ...current,
            rounds: [...current.rounds, round],
            status: body.regression_detected ? "stopped" : "running",
            next_action: body.regression_detected ? "rollback_candidate" : "run_next_round",
            stop_reason: body.regression_detected ? "tests regressed or score did not improve" : current.stop_reason,
          };
          visibleEvolutionRuns = visibleEvolutionRuns.map((run) => (run.id === id ? updated : run));
          if (createdEvolutionRun?.id === id) createdEvolutionRun = updated;
          return jsonResponse(updated);
        }
        const nextRoundPlanMatch = path.match(/^\/api\/v1\/admin\/evolution-runs\/(evolution_[a-f0-9]+)\/next-round-plan$/);
        if (nextRoundPlanMatch && method === "GET") {
          const id = nextRoundPlanMatch[1];
          const current = visibleEvolutionRuns.find((run) => run.id === id) ?? evolutionRun;
          return jsonResponse({
            run_id: id,
            round: current.rounds.length + 1,
            action: "run_next_round",
            task_title: `${current.title} / round ${current.rounds.length + 1}`,
            task_prompt: [
              `Evolution run: ${current.title}`,
              `Objective: ${current.objective}`,
              `Source skills: ${current.source_skill_ids.join(", ") || "none"}`,
              "固定评测集比较基准和候选，输出 score_before 和 score_after。",
            ].join("\n"),
            baseline_agent_id: current.baseline_agent_id,
            candidate_agent_ids: current.candidate_agent_ids,
            evaluator_agent_id: current.evaluator_agent_id,
            memory_policy: current.memory_policy,
            required_output_schema: {
              score_before: "Baseline score before candidate changes.",
              score_after: "Candidate score after changes.",
            },
            previous_rounds: current.rounds.map((round) => `round ${round.round}: ${round.recommendation}`),
          });
        }
        const executeEvolutionMatch = path.match(/^\/api\/v1\/admin\/evolution-runs\/(evolution_[a-f0-9]+)\/execute-next-round$/);
        if (executeEvolutionMatch && method === "POST") {
          const id = executeEvolutionMatch[1];
          const current = visibleEvolutionRuns.find((run) => run.id === id) ?? evolutionRun;
          return jsonResponse({
            evolution_run_id: id,
            round: current.rounds.length + 1,
            action: "run_next_round",
            execution_run_id: "44444444-4444-4444-8444-444444444444",
            execution_conversation_id: `${id}-round-${current.rounds.length + 1}`,
            status: "queued",
            task_title: `${current.title} / round ${current.rounds.length + 1}`,
            task_prompt: "Execute one bounded evolution round.",
          });
        }
        const ingestEvolutionMatch = path.match(/^\/api\/v1\/admin\/evolution-runs\/(evolution_[a-f0-9]+)\/execution-runs\/([0-9a-f-]+)\/ingest$/);
        if (ingestEvolutionMatch && method === "POST") {
          const id = ingestEvolutionMatch[1];
          const executionRunId = ingestEvolutionMatch[2];
          const current = visibleEvolutionRuns.find((run) => run.id === id) ?? evolutionRun;
          const round = {
            round: current.rounds.length + 1,
            changed_dimension: "执行结果导入",
            candidate_summary: "执行运行产物已导入。",
            score_before: 76,
            score_after: 81,
            delta: 5,
            tests_passed: true,
            regression_detected: false,
            accepted: true,
            recommendation: "accept_candidate",
            stop_reason: null,
            judge_summary: "从执行运行产物自动导入。",
            artifact_refs: [`run://${executionRunId}`],
            tokens_used: 2048,
            elapsed_seconds: 120,
            created_at: "2026-08-14T10:13:00Z",
          };
          const updated = {
            ...current,
            rounds: [...current.rounds, round],
            status: "running",
            next_action: "run_next_round",
          };
          visibleEvolutionRuns = visibleEvolutionRuns.map((run) => (run.id === id ? updated : run));
          if (createdEvolutionRun?.id === id) createdEvolutionRun = updated;
          return jsonResponse(updated);
        }
        if (path === "/api/v1/admin/evolution-runs") {
          return jsonResponse(visibleEvolutionRuns);
        }
        if (path === "/api/v1/admin/channels") {
          return jsonResponse(visibleChannels);
        }
        if (path === "/api/v1/admin/channels/custom_webhook/config" && method === "POST") {
          visibleChannels = visibleChannels.map((channel) =>
            channel.id === "custom_webhook" ? { ...channel, status: "configured", missing: [] } : channel,
          );
          return jsonResponse({ id: "custom_webhook", saved: ["CUSTOM_WEBHOOK_TOKEN"], status: visibleChannels.find((channel) => channel.id === "custom_webhook") });
        }
        if (path === "/api/v1/admin/channels/custom_webhook/config" && method === "DELETE") {
          visibleChannels = visibleChannels.map((channel) =>
            channel.id === "custom_webhook" ? { ...channel, status: "missing_config", missing: ["CUSTOM_WEBHOOK_TOKEN"] } : channel,
          );
          return jsonResponse({ id: "custom_webhook", saved: [], status: visibleChannels.find((channel) => channel.id === "custom_webhook") });
        }
        if (path === "/api/v1/admin/skills") {
          return jsonResponse([]);
        }
        if (path === "/api/v1/runs/attachments/upload" && method === "POST") {
          if (failNextAttachmentUpload) {
            failNextAttachmentUpload = false;
            throw new TypeError("Failed to fetch");
          }
          const headers = init?.headers instanceof Headers ? init.headers : new Headers(init?.headers);
          const rawFilename = headers.get("X-Agent-Hub-Filename") ?? "screen.png";
          const filename = headers.get("X-Agent-Hub-Filename-Encoding") === "percent" ? decodeURIComponent(rawFilename) : rawFilename;
          const contentType = headers.get("Content-Type") ?? "image/png";
          const archive = /\.(?:zip|tar|tgz|gz|bz2|xz|zst|rar|7z|cab|iso|jar|war|ear|apk|ipa)$/i.test(filename);
          return jsonResponse({
            id: "att_0123456789abcdef0123456789abcdef",
            filename,
            kind: archive ? "archive" : contentType.startsWith("image/") ? "image" : "context",
            content_type: contentType,
            size_bytes: 128,
            sha256: "a".repeat(64),
            expires_at: "2026-08-17T00:00:00Z",
          });
        }
        if (path === "/api/v1/workspaces/projects/default/sessions/conv-previous/files/download") {
          return {
            ok: true,
            status: 200,
            blob: async () => ({
              text: async () => "print('hello from workspace')\n",
            }),
          } as Response;
        }
        if (path === "/api/v1/workspaces/projects/default/sessions/conv-previous/bundle/download") {
          return {
            ok: true,
            status: 200,
            blob: async () => ({
              text: async () => "PK\x03\x04",
            }),
          } as Response;
        }
        if (path === "/api/v1/admin/workflows") {
          return jsonResponse(visibleWorkflows);
        }
        if (path === "/api/v1/admin/hermes") {
          return jsonResponse([hermesInsight, secondHermesInsight].filter((item) => !deletedHermesIds.has(item.id)));
        }
        if (path === "/api/v1/admin/hermes/hermes_run_11111111111111111111111111111111" && method === "DELETE") {
          deletedHermesIds.add("hermes_run_11111111111111111111111111111111");
          return jsonResponse({ status: "deleted" });
        }
        if (path === "/api/v1/admin/hermes/hermes_run_11111111111111111111111111111111") {
          return jsonResponse(hermesInsight);
        }
        if (path === "/api/v1/admin/hermes/hermes_run_11111111111111111111111111111111/confirm" && method === "POST") {
          return jsonResponse({ ...hermesInsight, confirmed_at: "2026-08-07T00:05:00Z" });
        }
        if (path === "/api/v1/admin/hermes/hermes_run_22222222222222222222222222222222") {
          return jsonResponse(secondHermesInsight);
        }
        if (path === "/api/v1/admin/hermes/hermes_run_22222222222222222222222222222222/confirm" && method === "POST") {
          return jsonResponse({ ...secondHermesInsight, confirmed_at: "2026-08-07T00:07:00Z" });
        }
        if (path === "/api/v1/admin/hermes/bulk-confirm" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : { ids: [] };
          const ids = Array.isArray(body.ids) ? body.ids : [];
          return jsonResponse({
            confirmed: ids.map((id: unknown) =>
              id === "hermes_run_22222222222222222222222222222222"
                ? { ...secondHermesInsight, confirmed_at: "2026-08-07T00:07:00Z" }
                : { ...hermesInsight, confirmed_at: "2026-08-07T00:05:00Z" },
            ),
            failed: [],
          });
        }
        if (path === "/api/v1/admin/hermes/bulk-delete" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : { ids: [] };
          const ids = Array.isArray(body.ids) ? body.ids : [];
          ids.forEach((id: unknown) => {
            if (typeof id === "string") deletedHermesIds.add(id);
          });
          return jsonResponse({ deleted: ids, failed: [] });
        }
        if (path === "/api/v1/admin/mcp") {
          return jsonResponse([{ id: "filesystem", name: "Filesystem MCP", health: "healthy", allowed_tools: ["read_file"] }]);
        }
        if (path === "/api/v1/admin/plugins" && method === "GET") {
          return jsonResponse(visiblePlugins);
        }
        if (path === "/api/v1/admin/plugins/adapters" && method === "GET") {
          return jsonResponse(visiblePluginAdapterDescriptors);
        }
        if (path === "/api/v1/admin/plugins/signing-keys" && method === "GET") {
          return jsonResponse(visiblePluginSigningKeys);
        }
        if (path === "/api/v1/admin/plugins/signing-keys" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          const saved = { ...body, trusted: true };
          visiblePluginSigningKeys = [saved];
          return jsonResponse(saved);
        }
        if (path === "/api/v1/admin/plugins/signing-keys/calendar-prod" && method === "DELETE") {
          visiblePluginSigningKeys = [];
          visiblePlugins = [
            {
              ...calendarPlugin,
              package_metadata: calendarPlugin.package_metadata
                ? {
                    ...calendarPlugin.package_metadata,
                    signature_verification: "untrusted_key",
                    activation_state: "blocked_untrusted_key",
                    activation_reason: "package signature key is not trusted for this tenant",
                  }
                : null,
            },
          ];
          return jsonResponse({ status: "deleted" });
        }
        if (path === "/api/v1/admin/plugins" && method === "POST") {
          const body = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {};
          const saved = {
            ...body,
            description: body.description ?? null,
            version: body.version ?? "local",
            endpoint_url: body.endpoint_url ?? null,
            domain_allowlist: body.domain_allowlist ?? [],
            timeout_seconds: body.timeout_seconds ?? 10,
            credential_ref: body.credential_ref ?? null,
            credential_header: body.credential_header ?? "X-Plugin-Credential",
            credential_scheme: body.credential_scheme ?? "Bearer",
            capabilities: body.capabilities ?? [],
            status: body.enabled === false ? "disabled" : "stopped",
            health: body.enabled === false ? "disabled" : "stopped",
            last_error_type: null,
          };
          visiblePlugins = [saved];
          return jsonResponse(saved);
        }
        if (path === "/api/v1/admin/plugins/install" && method === "POST") {
          visiblePlugins = [calendarPlugin];
          return jsonResponse({
            filename: "calendar-plugin.zip",
            content_sha256: "abc123",
            plugin: calendarPlugin,
          });
        }
        if (path === "/api/v1/admin/plugins/calendar/reload" && method === "POST") {
          return jsonResponse(calendarPlugin);
        }
        if (path === "/api/v1/admin/plugins/calendar/start" && method === "POST") {
          return jsonResponse(calendarPlugin);
        }
        if (path === "/api/v1/admin/plugins/calendar/disable" && method === "POST") {
          return jsonResponse({ ...calendarPlugin, enabled: false, status: "disabled", health: "disabled" });
        }
        if (path === "/api/v1/admin/plugins/calendar/enable" && method === "POST") {
          return jsonResponse({ ...calendarPlugin, enabled: true, status: "stopped", health: "stopped" });
        }
        if (path === "/api/v1/admin/plugins/calendar/stop" && method === "POST") {
          return jsonResponse({ ...calendarPlugin, status: "stopped", health: "stopped" });
        }
        if (path === "/api/v1/admin/plugins/calendar" && method === "DELETE") {
          visiblePlugins = [];
          return jsonResponse({ status: "deleted" });
        }
        if (path === "/api/v1/admin/capabilities/manifest") {
          if (failCapabilityManifest) {
            return jsonResponse(
              { error: { code: "permission_denied", message: "plugin read permission required" } },
              { status: 403 },
            );
          }
          return jsonResponse(visibleCapabilityManifest);
        }
        if (path === "/api/v1/admin/memory") {
          return jsonResponse([
            {
              id: "project-policy",
              scope: "tenant",
              value: "Only non-dangerous operations may run without approval.",
              heat: 0.82,
              locked: true,
              project_id: "cube-agent",
              conversation_id: "handoff",
              summary_period: "week",
              recall_count: 3,
              last_recalled_at: "2026-08-29T09:00:00Z",
            },
          ]);
        }
        if (path.startsWith("/api/v1/admin/logs")) {
          const logs = [
            {
              id: "model-error-1",
              category: "model_error",
              level: "error",
              title: "模型配置与调用错误",
              message: "provider returned status=401",
              source: "models.create",
              details: { provider: "deepseek", status_code: "401" },
              created_at: "2026-08-07T00:01:00Z",
            },
            {
              id: "model-warning-1",
              category: "model_error",
              level: "warning",
              title: "模型配置与调用警告",
              message: "anthropic preflight latency is high",
              source: "models.probe",
              details: { provider: "anthropic", status_code: "slow" },
              created_at: "2026-08-07T00:01:30Z",
            },
            {
              id: "mode-error-1",
              category: "mode_error",
              level: "error",
              title: "模式运行错误",
              message: "dispatch runtime failed",
              source: "runs.execute",
              details: { mode: "dispatch", run_id: runId },
              created_at: "2026-08-07T00:02:00Z",
            },
            {
              id: "audit-1",
              category: "audit",
              level: "info",
              title: "审计日志",
              message: "config.publish",
              source: "admin.audit",
              details: { resource: "configuration", actor: "system" },
              created_at: "2026-08-07T00:03:00Z",
            },
            {
              id: "audit-login-1",
              category: "audit",
              level: "info",
              title: "审计日志",
              message: "auth.login",
              source: "auth.login",
              details: { action: "auth.login", actor: "owner", user_id: "owner", ip: "127.0.0.1" },
              created_at: "2026-08-07T00:03:10Z",
            },
            {
              id: "audit-run-submit-1",
              category: "audit",
              level: "info",
              title: "审计日志",
              message: "run.submit",
              source: "admin.audit",
              details: {
                action: "run.submit",
                actor: "11111111-1111-4111-8111-111111111111",
                user_id: "11111111-1111-4111-8111-111111111111",
                user_role: "super_admin",
                resource: runId,
                run_id: runId,
                conversation_id: "conv-audit-user-1",
                reference_conversation_id: "conv-previous",
                mode: "auto",
                accepted_mode: "dispatch",
                status: "queued",
                message_preview: "请继续优化这个方案",
              },
              created_at: "2026-08-07T00:03:30Z",
            },
          ];
          const url = new URL(requestPath, "https://agent-hub.test");
          const category = url.searchParams.get("category");
          return jsonResponse(category ? logs.filter((item) => item.category === category) : logs);
        }
        return jsonResponse({ error: { code: "not_found", message: "not found" } }, { status: 404 });
      }),
    );
  });

  afterEach(() => {
    cleanup();
    document.body.style.overflow = "";
    document.body.style.touchAction = "";
    document.documentElement.style.overflow = "";
    window.sessionStorage.clear();
    vi.unstubAllGlobals();
  });

  async function openRunConfig(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByRole("button", { name: "更多消息工具" }));
    await user.click(screen.getByRole("menuitem", { name: "运行设置" }));
  }

  async function expandRunConfigDetails(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByText("详细设置"));
  }

  async function openProjectConversationManager(user: ReturnType<typeof userEvent.setup>) {
    if (document.querySelector(".chat-console.history-drawer-open")) return;
    await user.click(screen.getByRole("button", { name: "打开项目与会话" }));
  }

  async function openNewProjectDialog(user: ReturnType<typeof userEvent.setup>) {
    await openProjectConversationManager(user);
    await user.click(screen.getByRole("button", { name: "创建项目" }));
    return screen.getByRole("dialog", { name: "新建项目工作区" });
  }

  async function openNewConversationDialog(user: ReturnType<typeof userEvent.setup>) {
    await openProjectConversationManager(user);
    await user.click(screen.getByRole("button", { name: /在.+中新建会话/ }));
    return screen.getByRole("dialog", { name: "新建会话" });
  }

  it("shows run operations and supports pause control on the detail page", async () => {
    visibleRunListItem = runListItem;
    visibleRunDetail = runDetail;
    visibleRunListItems = [visibleRunListItem];
    visibleConversationRuns = [visibleRunDetail];
    render(<TestApp initialPath={`/runs/${runId}`} />);

    expect(await screen.findByRole("heading", { name: "运行详情" }, { timeout: 5_000 })).not.toBeNull();
    expect(screen.getByRole("heading", { name: "运行中" })).not.toBeNull();
    expect(screen.getByText("markdown：短视频脚本")).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "暂停" }));

    await waitFor(() => expect(screen.getByRole("heading", { name: "已暂停" })).not.toBeNull());
  });

  it("shows generated artifact downloads on the run detail artifact archive", async () => {
    visibleRunDetail = {
      ...runDetail,
      artifacts: [
        {
          id: "artifact-final-docx",
          kind: "tool_result",
          title: "交付文档",
          text: null,
          filename: "delivery-plan.docx",
          mime_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          size_bytes: 4096,
          sha256: "a".repeat(64),
          download_url: `/api/v1/admin/runs/${runId}/artifacts/artifact-final-docx/download`,
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath={`/runs/${runId}`} />);

    expect(await screen.findByRole("heading", { name: "运行详情" })).not.toBeNull();
    const archive = screen.getByRole("heading", { name: "产物" }).closest("article");
    expect(archive).not.toBeNull();
    const download = within(archive as HTMLElement).getByRole("button", { name: /下载 delivery-plan\.docx/ });
    expect(download).not.toBeNull();
    expect(within(archive as HTMLElement).getByText(/4\.0 KB/)).not.toBeNull();
  });

  it("renders run detail as a Vibe Engineer debugging summary", async () => {
    const user = userEvent.setup();
    visibleRunListItem = runListItem;
    visibleRunDetail = {
      ...runDetail,
      explicit_details: {
        ...runDetail.explicit_details,
        harness_provider: "openai",
        harness_logical_model: "vibe_engineer",
        harness_capabilities: "reasoning, tools, sandbox",
        credential_ref: "secret://private",
      },
      failure_diagnostics: [
        {
          category: "tool",
          stage: "tool.failed",
          reason: "terminal command failed",
          recommendation: "查看工具链路中的失败步骤，然后重试或改派。",
          sequence: 4,
          actor: "engineer",
          step_id: "implementation",
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          failure_kind: "nonzero_exit",
          status_code: null,
          logical_model: null,
          approval_id: null,
          action: null,
          wrapped_by: null,
        },
      ],
      tool_lifecycle: [
        {
          tool_call_id: "call_terminal",
          tool_name: "run_safe_command",
          status: "failed",
          operation_kind: "terminal",
          actor: "engineer",
          step_id: "implementation",
          started_sequence: 2,
          terminal_sequence: 4,
          sequences: [2, 4],
          approval_id: "approval_terminal",
          replay_safe: false,
          argument_bytes: 42,
          output_bytes: 128,
          exit_code: 1,
          artifact_id: "artifact_terminal",
          failure_kind: "nonzero_exit",
        },
      ],
      events: [
        {
          sequence: 1,
          kind: "harness.started",
          message: "harness.started",
          summary: "Vibe Engineer harness started",
          created_at: "2026-08-07T00:00:01Z",
          actor: null,
          participants: [],
          payload: { logical_model: "vibe_engineer", provider: "openai" },
        },
        {
          sequence: 2,
          kind: "tool.started",
          message: "tool.started",
          summary: "terminal command started",
          created_at: "2026-08-07T00:00:02Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "implementation",
          payload: {
            status: "started",
            operation_kind: "terminal",
            argument_bytes: 42,
          },
        },
        {
          sequence: 3,
          kind: "model.text_delta",
          message: "private output chunk",
          summary: "text chunk",
          created_at: "2026-08-07T00:00:03Z",
          actor: "engineer",
          participants: [],
          step_id: "implementation",
          payload: {
            delta_kind: "visible_text",
            text_bytes: 96,
            text: "private-token output",
          },
        },
        {
          sequence: 4,
          kind: "tool.failed",
          message: "tool.failed",
          summary: "terminal command failed",
          created_at: "2026-08-07T00:00:04Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "implementation",
          payload: {
            status: "failed",
            operation_kind: "terminal",
            output_bytes: 128,
            exit_code: 1,
            failure_kind: "nonzero_exit",
            stdout: "private-token output",
          },
        },
      ],
    };
    visibleRunListItems = [visibleRunListItem];
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath={`/runs/${runId}`} />);

    expect(await screen.findByRole("status", { name: /任务态势，执行异常/ })).not.toBeNull();
    const processRegion = screen.getByRole("region", { name: "Agent 集群动作" });
    const eventLogHeading = screen.getByRole("heading", { name: "事件日志" });
    expect(processRegion.compareDocumentPosition(eventLogHeading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const processCards = within(processRegion).getAllByRole("button");
    expect(processCards).toHaveLength(1);
    const workbenchCard = within(processRegion).getByRole("button", { name: /Agent 工作席/ });
    await user.click(workbenchCard);
    const actionDrawer = screen.getByRole("dialog", { name: "Agent 工作席详情" });
    await user.click(within(actionDrawer).getByRole("button", { name: "动作与文件" }));
    const workbenchActions = getWorkbenchActions(actionDrawer);
    const toolCards = within(workbenchActions).getAllByRole("button", { name: /工具动作/ });
    expect(toolCards.length).toBeGreaterThan(0);
    await user.click(toolCards[0]);
    expect(within(actionDrawer).getByRole("group", { name: "运行详情摘要" })).not.toBeNull();
    expect(processRegion.textContent).not.toContain("tool.failed");
    expect(processRegion.textContent).not.toContain("model.text_delta");
    expect(processRegion.textContent).not.toContain("stdout");
    expect(processRegion.textContent).not.toContain("private-token output");
    expect(screen.getByRole("heading", { name: "运行中" })).not.toBeNull();
    expect(screen.getByRole("heading", { name: "派单式" })).not.toBeNull();
    const toolSection = screen.getByRole("region", { name: "工具链路" });
    expect(toolSection).not.toBeNull();
    expect(within(toolSection).getAllByText("终端").length).toBeGreaterThan(0);
    expect(within(toolSection).getByText("退出码 1")).not.toBeNull();
    expect(within(toolSection).getByText("审批 approval_terminal")).not.toBeNull();
    expect(within(toolSection).getByText("不可回放")).not.toBeNull();
    expect(within(toolSection).getByText("产物 artifact_terminal")).not.toBeNull();
    expect(screen.getByRole("region", { name: "故障诊断" })).not.toBeNull();
    expect(screen.getByText("查看工具链路中的失败步骤，然后重试或改派。")).not.toBeNull();
    expect(screen.getByText("Harness 服务商")).not.toBeNull();
    expect(screen.getByText("openai")).not.toBeNull();
    expect(screen.queryByText("tool.failed")).toBeNull();
    expect(screen.queryByText("model.text_delta")).toBeNull();
    expect(screen.queryByText("credential_ref")).toBeNull();
    expect(screen.queryByText("secret://private")).toBeNull();
    expect(screen.queryByText("private-token output")).toBeNull();
  });

  it("surfaces run-detail execution intents without raw payload leakage", async () => {
    visibleRunDetail = {
      ...runDetail,
      status: "waiting_approval",
      events: [
        {
          sequence: 1,
          kind: "tool.started",
          message: "tool.started",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command private-token",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            status: "running",
            operation_kind: "terminal",
            replay_safe: false,
            command: "cat private-token.txt",
          },
        },
        {
          sequence: 2,
          kind: "step.retrying",
          message: "step.retrying",
          created_at: "2026-08-07T00:00:02Z",
          actor: "main_agent",
          participants: ["engineer"],
          tool_name: null,
          tool_call_id: null,
          step_id: "engineer_step",
          action: "retry_terminal",
          decision: null,
          payload: {
            attempt: 2,
            reason: "private output should stay hidden",
            replay_safe: false,
          },
        },
        {
          sequence: 3,
          kind: "approval.requested",
          message: "approval.requested",
          created_at: "2026-08-07T00:00:03Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          tool_call_id: null,
          step_id: null,
          approval_id: "approval_retry_terminal",
          action: "retry_terminal",
          decision: null,
          payload: {
            requires_approval: true,
            replay_safe: false,
            task: "是否允许重试终端命令",
          },
        },
        {
          sequence: 4,
          kind: "self_repair.proposed",
          message: "self_repair.proposed",
          created_at: "2026-08-07T00:00:04Z",
          actor: "main_agent",
          participants: ["engineer"],
          tool_name: null,
          tool_call_id: null,
          step_id: "engineer_step",
          action: "retry_with_fallback",
          decision: null,
          payload: {
            repair_action: "switch_model",
            failure_kind: "model_timeout",
            requires_approval: true,
            output: "private output",
          },
        },
      ],
      artifacts: [],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath={`/runs/${runId}`} />);

    expect(await screen.findByRole("heading", { name: "运行详情" })).not.toBeNull();
    const intentRegion = screen.getByRole("region", { name: "执行意图" });
    expect(within(intentRegion).getByText("回放意图")).not.toBeNull();
    expect(within(intentRegion).getByText("重试意图")).not.toBeNull();
    expect(within(intentRegion).getByText("审批意图")).not.toBeNull();
    expect(within(intentRegion).getByText("修复意图")).not.toBeNull();
    expect(within(intentRegion).getAllByText("不可回放").length).toBeGreaterThan(0);
    expect(within(intentRegion).getAllByText("重试终端步骤").length).toBeGreaterThan(0);
    expect(within(intentRegion).queryByText("retry_terminal")).toBeNull();
    expect(within(intentRegion).getByText("切换模型后重试")).not.toBeNull();
    expect(within(intentRegion).getByText("模型调用超时")).not.toBeNull();
    expect(intentRegion.textContent).not.toContain("switch_model");
    expect(intentRegion.textContent).not.toContain("model_timeout");
    expect(intentRegion.textContent).not.toContain("private-token");
    expect(intentRegion.textContent).not.toContain("private output");
  });

  it("falls back to separated run-detail diagnostics from events without raw leakage", async () => {
    visibleRunDetail = {
      ...runDetail,
      status: "failed",
      failure_diagnostics: [],
      events: [
        {
          sequence: 1,
          kind: "tool.failed",
          message: "cat private-token.txt failed with private output",
          summary: "terminal failed",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command private-token",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            status: "failed",
            operation_kind: "terminal",
            failure_kind: "nonzero_exit private output",
            exit_code: 1,
            output_bytes: 128,
            name: "run_safe_command private output",
            stdout: "private output",
          },
        },
        {
          sequence: 2,
          kind: "step.failed",
          message: "wrapped tool failure",
          summary: "wrapped tool failure",
          created_at: "2026-08-07T00:00:02Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          tool_call_id: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {},
        },
        {
          sequence: 3,
          kind: "runtime.failed",
          message: "model gateway failed: status=503 private-token",
          summary: "model gateway failed",
          created_at: "2026-08-07T00:00:03Z",
          actor: "reviewer",
          participants: [],
          tool_name: null,
          tool_call_id: null,
          step_id: "review_step",
          action: null,
          decision: null,
          payload: {
            logical_model: "qwen-max private-token",
            status_code: "503",
            traceback: "private output",
          },
        },
        {
          sequence: 4,
          kind: "approval.requested",
          message: "approval.requested",
          summary: "approval requested",
          created_at: "2026-08-07T00:00:04Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          tool_call_id: null,
          step_id: null,
          approval_id: "approval_retry_terminal",
          action: "retry_terminal private output",
          decision: null,
          payload: { requires_approval: true, replay_safe: false },
        },
        {
          sequence: 5,
          kind: "model.failed",
          message: "model failed with secret prompt private-token",
          summary: "model failed",
          created_at: "2026-08-07T00:00:05Z",
          actor: "planner",
          participants: [],
          tool_name: null,
          tool_call_id: null,
          step_id: "planner_step",
          action: null,
          decision: null,
          payload: {
            logical_model: "deepseek-r1 private-token",
            status_code: 429,
            prompt: "private output",
          },
        },
      ],
      artifacts: [],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath={`/runs/${runId}`} />);

    const diagnostics = await screen.findByRole("region", { name: "故障诊断" });
    expect(within(diagnostics).getByText("工具执行失败")).not.toBeNull();
    expect(within(diagnostics).getAllByText("模型链路失败")).toHaveLength(2);
    expect(within(diagnostics).getByText("等待人工确认")).not.toBeNull();
    expect(within(diagnostics).getByText("终端")).not.toBeNull();
    expect(within(diagnostics).getAllByText("模型链路")).toHaveLength(2);
    expect(within(diagnostics).getByText(/审批 approval_retry_terminal/)).not.toBeNull();
    expect(diagnostics.textContent).not.toContain("private-token");
    expect(diagnostics.textContent).not.toContain("private output");
  });

  it("keeps empty model response diagnostics actionable on the detail page", async () => {
    visibleRunDetail = {
      ...runDetail,
      status: "failed",
      failure_diagnostics: [
        {
          category: "model",
          stage: "model_response",
          reason: "hybrid dispatch failed: model gateway failed: model response text is empty",
          recommendation:
            "模型返回了空内容；先压缩输入和历史上下文，必要时拆分提示、标记模型 fallback 或切换备用模型后重试。",
          sequence: 7,
          actor: "writer",
          step_id: "draft",
          logical_model: "deepseek-chat",
          failure_kind: "empty_response",
          error_stage: "model_response",
          error_category: "empty_response",
          error_code: "model.empty_response",
          retryable: true,
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath={`/runs/${runId}`} />);

    const diagnostics = await screen.findByRole("region", { name: "故障诊断" });
    expect(within(diagnostics).getByText("模型链路失败")).not.toBeNull();
    expect(within(diagnostics).getAllByText(/模型返回了空内容/).length).toBeGreaterThan(0);
    expect(within(diagnostics).getByText(/错误码 模型空响应/)).not.toBeNull();
    expect(diagnostics.textContent).not.toContain("model.empty_response");
    expect(within(diagnostics).getByText(/位置 model_response/)).not.toBeNull();
    expect(within(diagnostics).getByText(/可重试 是/)).not.toBeNull();
    expect(within(diagnostics).getByText(/压缩输入和历史上下文/)).not.toBeNull();
    expect(within(diagnostics).getByText(/fallback/)).not.toBeNull();
  });

  it("keeps unknown run detail event kinds debuggable without showing raw codes in the summary", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "checkpoint.saved",
          message: "checkpoint.saved",
          summary: "保存第一版 harness checkpoint",
          created_at: "2026-08-07T00:00:01Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: "checkpoint_step",
          action: null,
          decision: null,
          payload: {},
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath={`/runs/${runId}`} />);

    expect(await screen.findByRole("heading", { name: "事件日志" })).not.toBeNull();
    const processRegion = screen.getByRole("region", { name: "Agent 集群动作" });
    const eventLog = screen.getByRole("heading", { name: "事件日志" }).closest("article") as HTMLElement;
    expect(within(eventLog).getByText("检查点保存")).not.toBeNull();
    expect(within(eventLog).queryByText("checkpoint.saved")).toBeNull();
    const workbenchCard = within(processRegion).getByRole("button", { name: /Agent 工作席/ });
    await user.click(workbenchCard);
    const workbenchDrawer = screen.getByRole("dialog", { name: "Agent 工作席详情" });
    await user.click(within(workbenchDrawer).getByRole("button", { name: "动作与文件" }));
    const workbenchActions = getWorkbenchActions(workbenchDrawer);
    const checkpointCard = within(workbenchActions).getByRole("button", { name: /保存第一版 harness checkpoint/ });
    await user.click(checkpointCard);
    await user.click(within(workbenchDrawer).getByRole("button", { name: /^证据/ }));
    const evidenceDetail = await screen.findByRole("dialog", { name: "证据详情" });
    expect(within(evidenceDetail).getByText("原始事件类型")).not.toBeNull();
    expect(within(evidenceDetail).getByText("checkpoint.saved")).not.toBeNull();
  });

  it("shows observer notices as scheduler guidance on the detail page", async () => {
    visibleRunDetail = {
      ...runDetail,
      events: [
        ...runDetail.events,
        {
          sequence: 5,
          kind: "observer.notice",
          message: "observer.notice",
          created_at: "2026-08-07T00:00:03Z",
          actor: "reviewer",
          participants: [],
          tool_name: null,
          step_id: null,
          action: null,
          decision: null,
          payload: {
            trigger: "model_capacity_pressure",
            action: "reschedule_or_reassign_model",
            recommendation: "switch_to_available_model_and_retry",
            severity: "warning",
            source_kind: "step.failed",
            source_sequence: 4,
            failure_events: 1,
            retry_events: 0,
            message_events: 3,
            artifact_events: 1,
          },
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath={`/runs/${runId}`} />);

    expect(await screen.findByRole("heading", { name: "调度观察" })).not.toBeNull();
    expect(screen.getByText("模型容量拥堵")).not.toBeNull();
    expect(screen.getByText("建议改派模型或重新调度")).not.toBeNull();
    expect(screen.getByText("恢复建议：切换到有容量的同类模型，保留已有产物后重试。")).not.toBeNull();
    expect(screen.getByText(/来源：执行步骤 #4/)).not.toBeNull();
    expect(screen.queryByText("null")).toBeNull();
  });

  it("shows safe timestamped run detail timeline summaries", async () => {
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "model.text_delta",
          message: "partial answer with private context",
          summary: "model output progress",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            delta_kind: "text",
            text_bytes: 64,
            text: "private context",
          },
        },
        {
          sequence: 2,
          kind: "tool.completed",
          message: "cat private-token.txt printed private output",
          summary: "terminal check completed",
          created_at: "2026-08-07T00:00:03Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            status: "completed",
            operation_kind: "terminal",
            stdout: "private output",
          },
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath={`/runs/${runId}`} />);

    expect(await screen.findByRole("heading", { name: "事件日志" })).not.toBeNull();
    const eventLog = screen.getByRole("heading", { name: "事件日志" }).closest("article") as HTMLElement;
    expect(within(eventLog).getByText("#1")).not.toBeNull();
    expect(within(eventLog).getByText("2026-08-07T00:00:01Z")).not.toBeNull();
    expect(within(eventLog).getByText("模型输出")).not.toBeNull();
    expect(within(eventLog).getByText("model output progress")).not.toBeNull();
    expect(within(eventLog).getByText("#2")).not.toBeNull();
    expect(within(eventLog).getByText("工具完成")).not.toBeNull();
    expect(within(eventLog).getByText("terminal check completed")).not.toBeNull();
    expect(within(eventLog).queryByText("model.text_delta")).toBeNull();
    expect(within(eventLog).queryByText(/partial answer with private context/)).toBeNull();
    expect(within(eventLog).queryByText(/private-token/)).toBeNull();
    expect(within(eventLog).queryByText(/private output/)).toBeNull();
  });

  it("aggregates model delta chunks in the run detail timeline", async () => {
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "model.text_delta",
          message: "first private output chunk",
          summary: "text chunk",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            delta_kind: "visible_text",
            text_bytes: 64,
            chunk_index: 1,
            phase: "implementation",
            text: "private output",
          },
        },
        {
          sequence: 2,
          kind: "model.text_delta",
          message: "second private output chunk",
          summary: "text chunk",
          created_at: "2026-08-07T00:00:03Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            delta_kind: "visible_text",
            text_bytes: 32,
            chunk_index: 2,
            phase: "implementation",
            text: "private output",
          },
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath={`/runs/${runId}`} />);

    expect(await screen.findByRole("heading", { name: "事件日志" })).not.toBeNull();
    const eventLog = screen.getByRole("heading", { name: "事件日志" }).closest("article") as HTMLElement;
    expect(within(eventLog).getByText("#1-2")).not.toBeNull();
    expect(within(eventLog).getByText("模型输出")).not.toBeNull();
    expect(within(eventLog).getByText("模型正在生成，2 个分片，96 bytes，2.0s")).not.toBeNull();
    expect(within(eventLog).queryByText("model.text_delta")).toBeNull();
    expect(within(eventLog).queryByText("#1")).toBeNull();
    expect(within(eventLog).queryByText("#2")).toBeNull();
    expect(within(eventLog).queryByText(/private output/)).toBeNull();
  });

  it("stops the current running chat from the conversation composer", async () => {
    visibleRunListItem = runListItem;
    visibleRunDetail = runDetail;
    visibleRunListItems = [visibleRunListItem];
    visibleConversationRuns = [visibleRunDetail];
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(await screen.findByRole("button", { name: conversationOpenButtonName }));
    await user.click(await screen.findByRole("button", { name: "停止生成" }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === `/api/v1/admin/runs/${runId}/cancel`)).toMatchObject({
        method: "POST",
      }),
    );
    expect(await screen.findByText("已停止当前运行。你可以继续发送新消息。")).not.toBeNull();
  });

  it("stops the active run instead of a blocked queued successor", async () => {
    const queuedRun = {
      ...runDetail,
      id: secondRunId,
      status: "queued",
      request: "排队中的后续消息",
      created_at: "2026-08-07T00:01:00Z",
    };
    visibleRunListItem = runListItem;
    visibleRunDetail = runDetail;
    visibleRunListItems = [runListItem, queuedRun];
    visibleConversationRuns = [runDetail, queuedRun];
    visibleConversationQueue = [
      {
        id: "queue-stop-target",
        conversation_id: "conv-previous",
        predecessor_run_id: runId,
        successor_run_id: secondRunId,
        message: "排队中的后续消息",
        position: 1,
        status: "queued",
        version: 1,
        attachment_count: 0,
        references: {},
        failure_detail: null,
        created_at: "2026-08-07T00:01:00Z",
        updated_at: "2026-08-07T00:01:00Z",
      },
    ];
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    const conversationButtons = await screen.findAllByRole("button", { name: /进入会话/ });
    await user.click(conversationButtons[0]);
    await screen.findByRole("button", { name: "停止生成" });
    await user.click(await screen.findByRole("button", { name: "停止生成" }));

    await waitFor(() =>
      expect(requests.some((request) => request.path === `/api/v1/admin/runs/${runId}/cancel`)).toBe(true),
    );
    expect(
      requests.some((request) => request.path === `/api/v1/admin/runs/${secondRunId}/cancel`),
    ).toBe(false);
  });

  it("queues, edits, redirects, and cancels messages while a run is active", async () => {
    visibleRunListItem = runListItem;
    visibleRunDetail = runDetail;
    visibleRunListItems = [visibleRunListItem];
    visibleConversationRuns = [visibleRunDetail];
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(await screen.findByRole("button", { name: conversationOpenButtonName }));
    expect(screen.queryByRole("button", { name: /插话/ })).toBeNull();
    const composer = screen.getByRole("form", { name: "发送消息" });
    const composerInput = within(composer).getByRole("textbox", { name: "消息" });
    await user.type(composerInput, "先排队处理这条");
    await user.click(within(composer).getByRole("button", { name: "排队" }));

    expect(await screen.findByText("先排队处理这条")).not.toBeNull();
    expect(screen.getByText("消息已排队，将在当前任务结束后执行。")).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "编辑排队信息" }));
    const editor = screen.getByRole("textbox", { name: "编辑排队信息" });
    await user.clear(editor);
    await user.type(editor, "编辑后的排队信息");
    await user.click(screen.getByRole("button", { name: "保存" }));
    expect(await screen.findByText("编辑后的排队信息")).not.toBeNull();

    await user.click(screen.getByRole("button", { name: "改变方向" }));
    expect(await screen.findByText(/已请求改变方向/)).not.toBeNull();
    expect(vi.mocked(window.confirm)).toHaveBeenCalledWith(
      "停止当前任务，并改为优先执行这条排队信息？",
    );

    await user.type(composerInput, "这条稍后取消");
    await user.click(within(composer).getByRole("button", { name: "排队" }));
    expect(await screen.findByText("这条稍后取消")).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "取消排队" }));
    await waitFor(() => expect(screen.queryByText("这条稍后取消")).toBeNull());
    expect(requests.some((request) => request.path.endsWith("/redirect") && request.method === "POST")).toBe(true);
    expect(requests.some((request) => request.path.includes("/conversation-queue/") && request.method === "DELETE")).toBe(true);
  });

  it("keeps reference workflows advisory while main-agent routing stays automatic", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(screen.getByRole("region", { name: "主对话内容" })).not.toBeNull();
    expect(screen.queryByText("1 · 会话")).toBeNull();
    expect(screen.queryByText("2 · 对话")).toBeNull();
    expect(screen.queryByText("3 · 设置 / 详情")).toBeNull();
    const conversationPage = screen.getByRole("form", { name: "发送消息" }).closest("section") as HTMLElement;
    expect(within(conversationPage).queryByText(/Skill 进化/)).toBeNull();

    await openRunConfig(user);
    await expandRunConfigDetails(user);
    await user.selectOptions(screen.getByLabelText("参考方案"), "short-video-dispatch");
    expect(screen.getByText(/仅供主 Agent 参考/)).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "给我做一个短视频脚本方案。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    await screen.findByText(/这是最终回复正文/);
    expect(screen.queryByRole("link", { name: "查看运行详情" })).toBeNull();
    expect(screen.queryByRole("status", { name: /任务态势/ })).toBeNull();
    expect(screen.getByText(/这轮回复使用/)).not.toBeNull();
    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "给我做一个短视频脚本方案。",
        mode: "auto",
        reference_workflow_id: "short-video-dispatch",
        allow_workflow_adjustment: false,
        agent_ids: [],
      },
    });
  });

  it("uses project workspace chosen at conversation creation with run sandbox choices", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" }, { timeout: 5000 })).not.toBeNull();
    const projectDialog = await openNewProjectDialog(user);
    await user.type(within(projectDialog).getByLabelText("项目名称"), "魔方 Agent");
    await user.type(within(projectDialog).getByLabelText("项目 ID"), "mofang-agent");
    await user.clear(within(projectDialog).getByLabelText("共享工作区名称"));
    await user.type(within(projectDialog).getByLabelText("共享工作区名称"), "app");
    await user.click(within(projectDialog).getByRole("button", { name: "创建项目" }));
    const newConversation = screen.getByRole("dialog", { name: "新建会话" });
    expect((within(newConversation).getByLabelText("所属项目") as HTMLSelectElement).value).toBe("mofang-agent");
    await user.click(within(newConversation).getByRole("button", { name: "创建会话" }));
    await user.click(screen.getByRole("button", { name: /沙箱权限/ }));
    await user.click(within(screen.getByRole("menu", { name: "沙箱权限" })).getByRole("menuitemradio", { name: /^默认权限/ }));
    await openRunConfig(user);
    await expandRunConfigDetails(user);
    await user.selectOptions(screen.getByLabelText("执行环境"), "docker");
    expect(screen.getByText(/工作区：projects\/mofang-agent\/sessions\/app/)).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "关闭运行设置" }));

    await user.type(screen.getByRole("textbox", { name: "消息" }), "生成一个简单项目并打包。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    await waitFor(() => expect(requests.find((request) => request.path === "/api/v1/runs")).toBeTruthy());
    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "生成一个简单项目并打包。",
        project_id: "mofang-agent",
        project_label: "魔方 Agent",
        sandbox_profile: "workspace_write",
        execution_backend: "docker",
        requested_permissions: ["workspace.read", "workspace.write", "command.run"],
      },
    });
    const request = requests.find((item) => item.path === "/api/v1/runs");
    expect((request?.body as { workspace_session_id?: string }).workspace_session_id).toBe("app");
    expect(
      requests.some((item) => item.path === "/api/v1/workspaces/projects/mofang-agent/sessions/app/files"),
    ).toBe(true);
  });

  it("keeps step generated downloads inside the producing agent drawer", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      artifacts: [
        {
          id: "artifact-final-docx",
          kind: "tool_result",
          title: "交付文档",
          text: null,
          filename: "delivery-plan.docx",
          mime_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          size_bytes: 4096,
          sha256: "a".repeat(64),
          download_url: `/api/v1/admin/runs/${runId}/artifacts/artifact-final-docx/download`,
          presentation: "step_detail",
        },
      ],
      events: [
        ...runDetail.events,
        {
          sequence: 5,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:03Z",
          actor: "copywriter",
          participants: [],
          tool_name: "document.generate_docx",
          step_id: "write-script",
          artifact: {
            id: "artifact-final-docx",
            kind: "tool_result",
            title: "交付文档",
            text: null,
            filename: "delivery-plan.docx",
            mime_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            size_bytes: 4096,
            sha256: "a".repeat(64),
            download_url: `/api/v1/admin/runs/${runId}/artifacts/artifact-final-docx/download`,
            presentation: "step_detail",
          },
          payload: {
            artifact_id: "artifact-final-docx",
            summary: "生成交付文档",
          },
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });

    expect(within(stream).queryByRole("status", { name: /任务态势/ })).toBeNull();
    expect(within(stream).queryByRole("button", { name: /下载 delivery-plan\.docx/ })).toBeNull();
    expect(within(stream).queryByText("附件：delivery-plan.docx")).toBeNull();
    expect(within(stream).queryByRole("link", { name: "查看运行详情" })).toBeNull();

    await user.click(await openWorkbenchProcessButton(user, stream, /文案生成 输出：生成交付文档/));
    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).getByRole("button", { name: /下载 delivery-plan\.docx/ })).not.toBeNull();
  });

  it("shows final generated downloads as chat attachments", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      artifacts: [
        {
          id: "artifact-final-docx",
          kind: "tool_result",
          title: "交付文档",
          text: null,
          filename: "delivery-plan.docx",
          mime_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          size_bytes: 4096,
          sha256: "a".repeat(64),
          download_url: `/api/v1/admin/runs/${runId}/artifacts/artifact-final-docx/download`,
          presentation: "final_attachment",
        },
      ],
      events: runDetail.events,
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });

    const chatDownload = within(stream).getByRole("button", { name: /下载 delivery-plan\.docx/ });
    expect(chatDownload).not.toBeNull();
  });

  it("deduplicates reused final generated downloads in chat attachments", async () => {
    const downloadUrl = `/api/v1/admin/runs/${runId}/artifacts/artifact-final-docx/download`;
    visibleRunDetail = {
      ...runDetail,
      artifacts: [
        {
          id: "artifact-final-docx",
          kind: "tool_result",
          title: "交付文档",
          text: null,
          filename: "delivery-plan.docx",
          mime_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          size_bytes: 4096,
          sha256: "a".repeat(64),
          download_url: downloadUrl,
          presentation: "final_attachment",
        },
        {
          id: "artifact-final-docx-wrapper-2",
          kind: "tool_result",
          title: "交付文档",
          text: null,
          filename: "delivery-plan.docx",
          mime_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          size_bytes: 4096,
          sha256: "a".repeat(64),
          download_url: downloadUrl,
          presentation: "final_attachment",
        },
      ],
      events: runDetail.events,
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });

    expect(within(stream).getAllByRole("button", { name: /下载 delivery-plan\.docx/ })).toHaveLength(1);
  });

  it("shows deliverable workspace files in the conversation result without reopening the conversation", async () => {
    visibleWorkspaceFiles = {
      items: [
        {
          path: "src/app.py",
          filename: "app.py",
          mime_type: "text/x-python",
          size_bytes: 21,
          sha256: "2d543015627a771436b30ea79fd0ecda8df8bcd77b3d55661caf5a0d6e809886",
          download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/files/download?path=src%2Fapp.py",
        },
      ],
      bundle_download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/bundle/download",
    };

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const files = await screen.findByRole("region", { name: "交付文件" });

    expect(within(files).getByRole("heading", { name: "交付文件" })).not.toBeNull();
    expect(within(files).getByRole("button", { name: "下载 workspace.zip" })).not.toBeNull();
    expect(within(files).getByRole("button", { name: "下载 app.py" })).not.toBeNull();
  });

  it("embeds deliverable file links in the main agent result message", async () => {
    visibleRunDetail = {
      ...runDetail,
      artifacts: [
        ...runDetail.artifacts,
        {
          id: "artifact-final-zip",
          kind: "zip",
          title: "final_synthesizer",
          text: null,
          filename: "project.zip",
          mime_type: "application/zip",
          size_bytes: 4096,
          sha256: "3".repeat(64),
          download_url: "/api/v1/runs/22222222-2222-4222-8222-222222222222/artifacts/artifact-final-zip/download",
          presentation: "final_attachment",
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];
    visibleWorkspaceFiles = {
      items: [
        {
          path: "plan.md",
          filename: "plan.md",
          mime_type: "text/markdown",
          size_bytes: 2048,
          sha256: "1".repeat(64),
          download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/files/download?path=plan.md",
        },
        {
          path: "src/app.py",
          filename: "app.py",
          mime_type: "text/x-python",
          size_bytes: 21,
          sha256: "2d543015627a771436b30ea79fd0ecda8df8bcd77b3d55661caf5a0d6e809886",
          download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/files/download?path=src%2Fapp.py",
        },
      ],
      bundle_download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/bundle/download",
    };

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const assistantReply = await within(stream).findByText(/这是最终回复正文/);
    const replyCard = assistantReply.closest("article");

    expect(replyCard).not.toBeNull();
    const files = within(replyCard as HTMLElement).getByRole("region", { name: "交付文件" });
    expect(within(files).getByRole("heading", { name: "交付文件" })).not.toBeNull();
    expect(within(files).getByRole("button", { name: "下载 workspace.zip" })).not.toBeNull();
    expect(within(files).getByRole("button", { name: "下载 plan.md" })).not.toBeNull();
    expect(within(files).getByRole("button", { name: "下载 app.py" })).not.toBeNull();
    expect(within(replyCard as HTMLElement).queryByRole("button", { name: "下载 project.zip" })).toBeNull();
  });

  it("shows workspace files inside the agent workbench file window with text preview", async () => {
    const user = userEvent.setup();
    visibleWorkspaceFiles = {
      items: [
        {
          path: "src/app.py",
          filename: "app.py",
          mime_type: "text/x-python",
          size_bytes: 21,
          sha256: "2d543015627a771436b30ea79fd0ecda8df8bcd77b3d55661caf5a0d6e809886",
          download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/files/download?path=src%2Fapp.py",
        },
      ],
      bundle_download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/bundle/download",
    };

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);

    await openWorkbenchView(user, workbench, "真实调度记录");
    const fileWindow = within(workbench).getByRole("region", { name: "文件窗口" });
    expect(within(fileWindow).getAllByText("创建文件").length).toBeGreaterThan(0);
    await user.click(within(fileWindow).getByRole("button", { name: /src\/app\.py/ }));
    const filePreview = within(workbench).getByRole("region", { name: "关联文件预览" });
    expect((await within(filePreview).findByLabelText("python完整内容")).textContent).toBe("print('hello from workspace')\n");
    expect(within(filePreview).getByRole("button", { name: "下载 app.py" })).not.toBeNull();
  });

  it("opens a workspace file preview from the producing agent action row", async () => {
    const user = userEvent.setup();
    const fileRunDetail: RunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "tool.completed",
          message: "tool.completed",
          summary: "implementer 创建文件 src/app.py",
          created_at: conversationCreatedAt,
          actor: "implementer",
          participants: [],
          tool_name: "workspace.write_file",
          tool_call_id: "call-write-app",
          step_id: "write-app",
          payload: {
            operation_kind: "file_create",
            workspace_files: [
              {
                path: "src/app.py",
                filename: "app.py",
                operation_kind: "file_create",
                mime_type: "text/x-python",
                size_bytes: 21,
                sha256: "2d543015627a771436b30ea79fd0ecda8df8bcd77b3d55661caf5a0d6e809886",
                download_url:
                  "/api/v1/workspaces/projects/default/sessions/conv-previous/files/download?path=src%2Fapp.py",
              },
            ],
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = fileRunDetail;
    visibleConversationRuns = [fileRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");

    const workbenchActions = within(workbench).getByLabelText("过程轨迹");
    expect(within(workbenchActions).getByRole("button", { name: /implementer 创建文件 src\/app\.py/ })).not.toBeNull();
    await user.click(within(workbenchActions).getByRole("button", { name: "预览文件 src/app.py" }));

    const actionWorkspace = within(workbench).getByRole("tabpanel", { name: "真实调度记录" });
    const filePreview = within(actionWorkspace).getByRole("region", { name: "关联文件预览" });
    expect(within(workbench).getByRole("tab", { name: "真实调度记录" }).getAttribute("aria-selected")).toBe("true");
    expect(within(filePreview).getByLabelText("app.py预览")).not.toBeNull();
    expect((await within(filePreview).findByLabelText("python完整内容")).textContent).toBe("print('hello from workspace')\n");
  });

  it("shows safe command and workspace path summaries for action rows without downloadable files", async () => {
    const user = userEvent.setup();
    const actionOnlyRunDetail: RunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "tool.completed",
          message: "tool.completed",
          summary: null,
          created_at: conversationCreatedAt,
          actor: "implementer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call-test",
          step_id: "verify",
          action: null,
          decision: null,
          payload: {
            operation_kind: "terminal",
            status: "completed",
            command: "npm test -- --run",
            exit_code: 0,
          },
        },
        {
          sequence: 2,
          kind: "tool.completed",
          message: "tool.completed",
          summary: null,
          created_at: conversationCreatedAt,
          actor: "implementer",
          participants: [],
          tool_name: "workspace.edit_file",
          tool_call_id: "call-edit",
          step_id: "edit-upload",
          action: null,
          decision: null,
          payload: {
            operation_kind: "file_edit",
            status: "completed",
            workspace_files: [
              {
                path: "src/routes/upload.ts",
                filename: "upload.ts",
                operation_kind: "file_edit",
              },
            ],
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = actionOnlyRunDetail;
    visibleConversationRuns = [actionOnlyRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");

    const actionWindow = within(workbench).getByRole("region", { name: "过程轨迹" });
    expect(within(actionWindow).getByText(/npm test -- --run/)).not.toBeNull();
    expect(within(actionWindow).getByText(/src\/routes\/upload\.ts/)).not.toBeNull();
    expect(actionWindow.textContent).toContain("运行终端");
    expect(actionWindow.textContent).toContain("编辑文件");
    expect(actionWindow.textContent).not.toContain("stdout");
  });

  it("places current conversation workspace files inside the main agent result message", async () => {
    visibleWorkspaceFiles = {
      items: [
        {
          path: "src/app.py",
          filename: "app.py",
          mime_type: "text/x-python",
          size_bytes: 21,
          sha256: "2d543015627a771436b30ea79fd0ecda8df8bcd77b3d55661caf5a0d6e809886",
          download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/files/download?path=src%2Fapp.py",
        },
      ],
      bundle_download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/bundle/download",
    };

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const assistantReply = await within(stream).findByText(/这是最终回复正文/);
    const replyCard = assistantReply.closest("article");
    const files = await within(replyCard as HTMLElement).findByRole("region", { name: "交付文件" });

    expect(Boolean(assistantReply.compareDocumentPosition(files) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
  });

  it("keeps live adjustment and temporary-agent switches out of workflow configuration", async () => {
    render(<TestApp initialPath="/workflows" />);

    expect(await screen.findByRole("heading", { name: "工作流配置" })).not.toBeNull();
    expect(screen.queryByText(/临场调整/)).toBeNull();
    expect(screen.queryByText(/临时子 Agent/)).toBeNull();
    expect(screen.queryByLabelText("临时 Agent 补位规则")).toBeNull();
  });

  it("filters and sorts saved workflows like an operational table", async () => {
    const user = userEvent.setup();
    visibleWorkflows = [
      ...workflows,
      {
        ...workflows[0],
        id: "research-hybrid",
        name: "学术研究混合流程",
        enabled: false,
        mode: "hybrid",
        task_type: "学术研究",
        agent_ids: ["researcher", "critic"],
        objective: "发现论文创新点并输出评审意见",
      },
    ];

    render(<TestApp initialPath="/workflows" />);

    expect(await screen.findByRole("table", { name: "已保存工作流列表" })).not.toBeNull();
    expect(screen.getByRole("searchbox", { name: "快速搜索工作流" })).not.toBeNull();
    expect(screen.getByLabelText("按工作流状态筛选")).not.toBeNull();
    expect(screen.getByLabelText("按工作流默认模式筛选")).not.toBeNull();
    expect(screen.getByText("显示 2 / 2")).not.toBeNull();

    await user.type(screen.getByRole("searchbox", { name: "快速搜索工作流" }), "学术");
    expect(screen.getByText("学术研究混合流程")).not.toBeNull();
    expect(screen.queryByText("短视频派单")).toBeNull();

    await user.click(screen.getByRole("button", { name: "清空工作流筛选" }));
    expect(await screen.findByText("短视频派单")).not.toBeNull();

    await user.selectOptions(screen.getByLabelText("按工作流默认模式筛选"), "hybrid");
    expect(screen.getByText("学术研究混合流程")).not.toBeNull();
    expect(screen.queryByText("短视频派单")).toBeNull();

    await user.selectOptions(screen.getByLabelText("按工作流默认模式筛选"), "all");
    await user.selectOptions(screen.getByLabelText("按工作流状态筛选"), "enabled");
    expect(screen.getByText("短视频派单")).not.toBeNull();
    expect(screen.queryByText("学术研究混合流程")).toBeNull();

    await user.click(screen.getByRole("button", { name: "工作流排序" }));
    expect(screen.getByRole("button", { name: "工作流排序" }).textContent).toContain("↓");
  });
  it("loads an existing workflow into the form for editing", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/workflows" />);

    expect(await screen.findByRole("heading", { name: "工作流配置" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "编辑工作流" }));

    expect(screen.getByRole("status").textContent).toContain("已载入 短视频派单");
    expect((screen.getByLabelText("工作流 ID") as HTMLInputElement).value).toBe("short-video-dispatch");
    expect((screen.getByLabelText("执行步骤（每行一个）") as HTMLTextAreaElement).value).toBe(
      "拆解需求\n角色分工\n汇总产物",
    );

    await user.clear(screen.getByLabelText("工作流目标"));
    await user.type(screen.getByLabelText("工作流目标"), "更新后的短视频脚本方案");
    await user.click(screen.getByRole("button", { name: "保存工作流配置" }));

    expect(
      requests.find((request) => request.path === "/api/v1/admin/workflows" && request.method === "POST"),
    ).toMatchObject({
      body: {
        id: "short-video-dispatch",
        name: "短视频派单",
        objective: "更新后的短视频脚本方案",
        agent_ids: ["director", "copywriter", "editor"],
      },
    });
  });

  it("routes direct-style requests through the main agent without manual mode controls", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(screen.queryByRole("button", { name: "直连" })).toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "直接帮我写一段口播。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    await screen.findByText(/这是最终回复正文/);
    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "直接帮我写一段口播。",
        mode: "auto",
        allow_workflow_adjustment: false,
        direct_model: null,
        agent_ids: [],
      },
    });
  });

  it("does not require a direct model before an ordinary auto-routed message", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "直接回答这句话。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "直接回答这句话。",
        mode: "auto",
        direct_model: null,
        agent_ids: [],
      },
    });
  });

  it("keeps auto-routed chat available when no models are listed in the selector resource", async () => {
    const user = userEvent.setup();
    visibleRunListItems = [];
    visibleModels = [];
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "请直接分析一下这个问题。");
    expect((screen.getByRole("button", { name: "发送" }) as HTMLButtonElement).disabled).toBe(false);
    await user.click(screen.getByRole("button", { name: "发送" }));
    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({ body: { mode: "auto" } });
  });

  it("renders text artifacts as assistant chat replies instead of artifact-only cards", async () => {
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getAllByText(/这是最终回复正文/).length).toBeGreaterThan(0);
    expect(within(stream).queryByText("产物：短视频脚本")).toBeNull();
  });

  it("renders markdown tables inside assistant chat replies as real tables", async () => {
    visibleRunDetail = {
      ...runDetail,
      artifacts: [
        {
          id: "artifact-table-reply",
          kind: "markdown",
          title: "回复",
          text: "对比如下：\n\n| 类型 | 能做 | 不能做 |\n| -- | -- | -- |\n| 个股 | 深度分析 | 主动推荐 |\n| 大类资产 | 趋势分析 | 实时下单 |\n\n请按这个边界使用。",
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const table = within(stream).getByRole("table", { name: "回复表格 1" });
    expect(within(table).getByRole("columnheader", { name: "类型" })).not.toBeNull();
    expect(within(table).getByRole("cell", { name: "深度分析" })).not.toBeNull();
    expect(within(table).getByRole("cell", { name: "实时下单" })).not.toBeNull();
    expect(within(stream).getByText("请按这个边界使用。")).not.toBeNull();
  });

  it("renders shared mixed tables and exact copyable code through the real conversation output", async () => {
    const user = userEvent.setup();
    const copy = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue();
    const code = "  const raw = '<script>inert</script>';\\n  ";
    visibleRunDetail = { ...runDetail, artifacts: [{ id: "mixed-output", kind: "markdown", title: "回复",
      text: `开始\n\n| | 说明 |\n|---|---|\n| a\\|b | first<br>second |\n\n~~~typescript\n${code}\n~~~\n\n结束`,
    }] };
    visibleConversationRuns = [visibleRunDetail];
    render(<TestApp initialPath="/" />);
    await screen.findByRole("form", { name: "发送消息" });
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getByRole("cell", { name: "a|b" })).toBeTruthy();
    expect(within(stream).getByRole("cell", { name: "first second" }).querySelector("br")).toBeTruthy();
    expect(within(stream).getByLabelText("typescript完整内容").textContent).toBe(code);
    await user.click(within(stream).getByRole("button", { name: "复制 typescript 代码" }));
    await waitFor(() => expect(copy).toHaveBeenCalledWith(code));
    expect(stream.querySelectorAll("script,img,iframe")).toHaveLength(0);
    expect(within(stream).getByText("开始")).toBeTruthy();
    expect(within(stream).getByText("结束")).toBeTruthy();
  });
  it("does not show internal decision-review artifacts as the final assistant reply", async () => {
    visibleRunDetail = {
      ...runDetail,
      artifacts: [
        {
          id: "artifact-internal-review",
          kind: "markdown",
          title: "decision_recorder",
          text: "Result: 未满足用户目标。Evidence: 这是内部裁决记录，不应该直接展示成最终回复。",
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const assistantReplies = within(stream).getAllByRole("article").filter((article) =>
      article.className.includes("assistant"),
    );
    expect(
      assistantReplies.some((article) => article.textContent?.includes("Result: 未满足用户目标")),
    ).toBe(false);
    expect(within(stream).getByText(/这轮只生成了内部审查或裁决内容/)).not.toBeNull();
  });

  it("does not keep the conversation loading skeleton when selected run detail is already visible", async () => {
    const user = userEvent.setup();
    holdActiveConversationRequest = true;
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(await screen.findByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(await within(stream).findByText("给我做一个短视频脚本方案。", { selector: ".chat-message.user p" })).not.toBeNull();
    expect(within(stream).queryByText("正在读取当前会话...")).toBeNull();
  });
  it("keeps older conversation messages when a later run is appended", async () => {
    visibleConversationRuns = [
      runDetail,
      {
        ...runDetail,
        id: secondRunId,
        request: "再给我一个更强的开头。",
        artifacts: [
          {
            id: "artifact-2",
            kind: "markdown",
            title: "短视频脚本二稿",
            text: "这是第二轮回复正文：已经把开头改得更强。",
          },
        ],
      },
    ];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getByText("给我做一个短视频脚本方案。", { selector: ".chat-message.user p" })).not.toBeNull();
    expect(within(stream).getAllByText(/这是最终回复正文/).length).toBeGreaterThan(0);
    expect(await within(stream).findByText("再给我一个更强的开头。", { selector: ".chat-message.user p" })).not.toBeNull();
    expect((await within(stream).findAllByText(/这是第二轮回复正文/)).length).toBeGreaterThan(0);
  });

  it("renders conversation messages by run creation time when the API returns runs out of order", async () => {
    visibleConversationRuns = [
      {
        ...runDetail,
        id: secondRunId,
        created_at: "2026-08-07T00:02:00Z",
        request: "第二轮：生成压缩包。",
        artifacts: [
          {
            id: "artifact-2",
            kind: "markdown",
            title: "第二轮产物",
            text: "第二轮回复：压缩包已经生成。",
          },
        ],
      },
      {
        ...runDetail,
        created_at: "2026-08-07T00:01:00Z",
        request: "第一轮：先生成代码。",
        artifacts: [
          {
            id: "artifact-1",
            kind: "markdown",
            title: "第一轮产物",
            text: "第一轮回复：代码已经生成。",
          },
        ],
      },
    ];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    await within(stream).findByText("第一轮：先生成代码。", { selector: ".chat-message.user p" });
    const userMessages = Array.from(stream.querySelectorAll(".chat-message.user p")).map((element) => element.textContent ?? "");
    expect(userMessages).toEqual(["第一轮：先生成代码。", "第二轮：生成压缩包。"]);
    const text = stream.textContent ?? "";
    expect(text.indexOf("第一轮回复：代码已经生成。")).toBeLessThan(text.indexOf("第二轮回复：压缩包已经生成。"));
  });

  it("restores historical conversation messages after starting a new chat", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(await within(stream).findByText("给我做一个短视频脚本方案。", { selector: ".chat-message.user p" })).not.toBeNull();
    expect(within(stream).getAllByText(/这是最终回复正文/).length).toBeGreaterThan(0);

    await openNewConversationDialog(user);
    await user.click(within(screen.getByRole("dialog", { name: "新建会话" })).getByRole("button", { name: "创建会话" }));
    expect(within(stream).queryByText("给我做一个短视频脚本方案。", { selector: ".chat-message.user p" })).toBeNull();
    expect(screen.getByText(/会话已创建/)).not.toBeNull();

    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    expect(await within(stream).findByText("给我做一个短视频脚本方案。", { selector: ".chat-message.user p" })).not.toBeNull();
    expect(within(stream).getAllByText(/这是最终回复正文/).length).toBeGreaterThan(0);
    expect(screen.getByText(/会话：短视频脚本方案/)).not.toBeNull();
  });

  it("opens a historical conversation and continues inside the same conversation id", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    await screen.findByText(/会话：短视频脚本方案/);
    await user.type(screen.getByRole("textbox", { name: "消息" }), "继续优化这个脚本。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(requests.slice().reverse().find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "继续优化这个脚本。",
        conversation_id: "conv-previous",
      },
    });
  });

  it("does not expose Vibe Coding in the composer or send it for ordinary messages", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Vibe Coding" })).toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "审查这个代码附件。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    const request = requests.slice().reverse().find((item) => item.path === "/api/v1/runs");
    expect(request).toMatchObject({ method: "POST", body: { message: "审查这个代码附件。" } });
    expect(request?.body).not.toHaveProperty("vibe_coding", true);
  });

  it("keeps ordinary reminder-like chat as a normal interaction without schedule approval", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    const input = screen.getByRole("textbox", { name: "消息" });
    for (const message of [
      "每天9点提醒我填写日报",
      "设置提醒：每天9点提醒我填写日报",
      "帮我设计计划任务创建规则：每天9点提醒我填写日报",
    ]) {
      await user.clear(input);
      await user.type(input, message);
      await user.click(screen.getByRole("button", { name: "发送" }));
      await waitFor(() => expect(screen.queryByRole("status", { name: "计划任务确认" })).toBeNull());
    }
    expect(requests.find((request) => request.path === "/api/v1/admin/schedules" && request.method === "POST")).toBeUndefined();
  });

  it("creates a schedule from an explicit chat plan only after guarded confirmation", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "创建计划任务：每天9点提醒我填写日报");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("status", { name: "计划任务确认" })).not.toBeNull();
    expect((screen.getByRole("button", { name: "确认加入计划" }) as HTMLButtonElement).disabled).toBe(true);
    await user.click(screen.getByLabelText("我确认这是计划任务，不作为普通对话继续"));
    await user.click(screen.getByRole("button", { name: "确认加入计划" }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/schedules" && request.method === "POST")).toMatchObject({
        body: {
          name: "chat-daily-schedule",
          message: "创建计划任务：每天9点提醒我填写日报",
          mode: "dispatch",
          workflow_id: "scheduled_task",
          kind: "cron",
          cron: "0 9 * * *",
          timezone: "Asia/Shanghai",
        },
      }),
    );
    expect(await screen.findByText(/已加入计划/)).not.toBeNull();
  });
  it("can cancel a chat-detected schedule proposal before creating it", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "创建计划任务：每天9点提醒我填写日报");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("status", { name: "计划任务确认" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "取消计划" }));

    await waitFor(() => expect(screen.queryByRole("status", { name: "计划任务确认" })).toBeNull());
    expect(requests.find((request) => request.path === "/api/v1/admin/schedules" && request.method === "POST")).toBeUndefined();
    expect(await screen.findByText("已取消计划任务创建，后续消息会继续作为普通对话处理。")).not.toBeNull();
  });
  it("creates an evolution run from a chat-detected evolution plan after user confirmation", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "请进化 darwin-skill，做多轮迭代");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("status", { name: "进化任务确认" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "加入进化" }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/evolution-runs" && request.method === "POST")).toMatchObject({
        body: {
          kind: "skill_optimization",
          title: "Skill 进化任务",
          objective: "请进化 darwin-skill，做多轮迭代",
          mode: "hybrid",
          source_skill_ids: ["darwin-skill"],
          target_artifact_type: "skill",
          baseline_agent_id: "main-agent",
          evaluator_agent_id: "evaluator-agent",
          approval_policy: "ask",
          iteration_policy: "score_gated",
          memory_policy: "summarize_between_rounds",
        },
      }),
    );
    expect(await screen.findByText(/已加入进化/)).not.toBeNull();
  });
  it("can cancel a chat-detected evolution proposal before creating it", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "请进化 darwin-skill，做多轮迭代");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("status", { name: "进化任务确认" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "取消进化" }));

    await waitFor(() => expect(screen.queryByRole("status", { name: "进化任务确认" })).toBeNull());
    expect(requests.find((request) => request.path === "/api/v1/admin/evolution-runs" && request.method === "POST")).toBeUndefined();
    await waitFor(() =>
      expect(
        requests.filter((request) => request.path === "/api/v1/runs" && request.method === "POST"),
      ).toHaveLength(2),
    );
    expect(requests.filter((request) => request.path === "/api/v1/runs" && request.method === "POST")[1]).toMatchObject({
      body: {
        message: "请进化 darwin-skill，做多轮迭代",
        mode: "auto",
        skip_evolution_proposal: true,
      },
    });
    expect(await screen.findByText("已取消进化任务创建，已按普通对话继续执行原消息。")).not.toBeNull();
  });
  it("shows an OpenClaw operation proposal from chat and links to OpenClaw control", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "Use OpenClaw to execute date on the Linux server after approval.");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("status", { name: "OpenClaw 操作确认" })).not.toBeNull();
    expect(screen.getByText("linux-server")).not.toBeNull();
    expect(screen.getAllByText(/execute date/).length).toBeGreaterThan(0);

    expect(screen.getByRole("link", { name: "打开 OpenClaw" }).getAttribute("href")).toBe("/openclaw");
  });
  it("creates an OpenClaw operation from a chat proposal after user confirmation", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "Use OpenClaw to execute date on the Linux server after approval.");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("status", { name: "OpenClaw 操作确认" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "创建待审批操作" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) => request.path === `/api/v1/admin/openclaw/operations/from-run/${runId}` && request.method === "POST",
        ),
      ).toMatchObject({ body: null }),
    );
    expect(await screen.findByText(/已创建 OpenClaw 待审批操作/)).not.toBeNull();
    expect(screen.getByRole("link", { name: "打开 OpenClaw" }).getAttribute("href")).toBe("/openclaw");
  });
  it("shows a self-repair confirmation card for failed repair proposals", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "trigger self repair");
    await user.click(screen.getByRole("button", { name: "发送" }));

    const card = await screen.findByRole("status", { name: "自修复确认" });
    expect(within(card).getByText("受控自修复建议")).not.toBeNull();
    expect(within(card).getByText(/运行阶段失败/)).not.toBeNull();
    expect(within(card).getByText(/生成受控修复提案/)).not.toBeNull();
    expect(within(card).getByText(/第 1\/1 次/)).not.toBeNull();
    expect(within(card).getByText(/只执行一次受控修复/)).not.toBeNull();
    expect(within(card).getByText(/切换到有容量的同类模型/)).not.toBeNull();
    expect(within(card).getByText(/重规划被阻塞的角色交接链路/)).not.toBeNull();
    expect(within(card).getByText(/不会自动执行/)).not.toBeNull();
  });
  it("accepts a self-repair proposal with the run decision token", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "trigger self repair");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("status", { name: "自修复确认" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "修复并继续" }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === `/api/v1/runs/${runId}/accept-repair`)).toMatchObject({
        method: "POST",
        body: {
          decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
          version: 4,
        },
      }),
    );
    expect(await screen.findByText("已接受受控自修复，这次运行已重新排队。")).not.toBeNull();
  });
  it("can dismiss a self-repair proposal without retrying the failed run", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "trigger self repair");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("status", { name: "自修复确认" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "取消修复" }));

    expect(screen.queryByRole("status", { name: "自修复确认" })).toBeNull();
    expect(screen.getByText("已取消本次受控自修复建议。")).not.toBeNull();
    expect(requests.some((request) => request.path === `/api/v1/runs/${runId}/accept-repair`)).toBe(false);
  });
  it("does not carry a pending self-repair proposal into a new conversation", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "trigger self repair");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("status", { name: "自修复确认" })).not.toBeNull();
    await openNewConversationDialog(user);
    await user.click(within(screen.getByRole("dialog", { name: "新建会话" })).getByRole("button", { name: "创建会话" }));

    expect(screen.queryByRole("status", { name: "自修复确认" })).toBeNull();
    expect(screen.queryByText("受控自修复建议")).toBeNull();
    expect(screen.getByText("会话已创建，后续运行由主 Agent 自动判断模式和角色。")).not.toBeNull();
  });
  it("allows a pending sandbox capability from its separate approval card", async () => {
    const user = userEvent.setup();
    visibleRunListItem = { ...runListItem, status: "waiting_approval", version: 5 };
    visibleRunDetail = {
      ...runDetail,
      status: "waiting_approval",
      version: 5,
      explicit_details: {
        ...runDetail.explicit_details,
        approval_kind: "capability_tool",
        approval_id: "capability_approval_1",
        version: "5",
      },
      failure_diagnostics: [
        {
          category: "runtime",
          stage: "capability",
          reason: "project.generate_zip 需要一次性沙箱写入权限。",
          recommendation: "确认后将按同一工具调用指纹继续执行。",
          sequence: 4,
          approval_id: "capability_approval_1",
          retryable: true,
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];
    visibleRunListItems = [visibleRunListItem];
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(await screen.findByRole("button", { name: conversationOpenButtonName }));

    const card = await screen.findByRole("status", { name: "沙箱权限确认" });
    expect(within(card).getByText("待确认操作")).not.toBeNull();
    expect(card.closest("form")).toBeNull();
    expect(within(card).getByText("project.generate_zip 需要一次性沙箱写入权限。")).not.toBeNull();
    await user.click(within(card).getByRole("button", { name: "批准" }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === `/api/v1/runs/${runId}/approve-capability`)).toMatchObject({
        method: "POST",
        body: {
          approval_id: "capability_approval_1",
          version: 5,
        },
      }),
    );
    await waitFor(() => expect(screen.queryByRole("status", { name: "沙箱权限确认" })).toBeNull());
    expect(within(screen.getByRole("form", { name: "发送消息" }))
      .queryByText("已允许本次沙箱工具调用，当前任务已重新排队继续执行。")).toBeNull();
  });
  it("clears failed attachment upload state and allows retrying the same file", async () => {
    failNextAttachmentUpload = true;
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    const input = screen.getByLabelText("上传文件或 Skill 压缩包") as HTMLInputElement;
    const file = new File(["image-bytes"], "截图.png", { type: "image/png" });

    await user.upload(input, file);
    expect(await screen.findByText(/附件上传失败: network request failed/)).not.toBeNull();
    expect(input.value).toBe("");

    await user.upload(input, file);
    expect(await screen.findByText("图片已上传。提交任务后会作为附件引用进入运行上下文。")).not.toBeNull();
    expect(screen.queryByText(/附件上传失败/)).toBeNull();

    const uploads = requests.filter((request) => request.path === "/api/v1/runs/attachments/upload");
    expect(uploads).toHaveLength(2);
    expect(uploads[1].headers["x-agent-hub-filename"]).toBe(encodeURIComponent("截图.png"));
  });
  it("separates composer tools, status, and send controls so actions do not crowd each other", async () => {
    const view = render(<TestApp initialPath="/" />);

    await waitFor(() => expect(view.container.querySelector(".chat-composer")).not.toBeNull());
    const composer = view.container.querySelector(".chat-composer") as HTMLFormElement;

    expect(composer.querySelector(".composer-tool-row")).not.toBeNull();
    expect(composer.querySelector(".composer-status-line")).toBeNull();
    expect(within(composer).getByRole("button", { name: "模式：自动" })).not.toBeNull();
    expect(composer.querySelector(".composer-send-row")).not.toBeNull();
  });

  it("submits branch reference context without Vibe Coding", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationBranchButtonName }));
    expect(await screen.findByText(/创建后会引用原会话/)).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "创建会话" }));
    await screen.findByText(/分支会话已创建/);
    await user.type(screen.getByRole("textbox", { name: "消息" }), "沿用上一轮方向。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(requests.slice().reverse().find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "沿用上一轮方向。",
        reference_conversation_id: "conv-previous",
      },
    });
  });

  it("can cancel branch reference before sending a message", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationBranchButtonName }));
    await user.click(await screen.findByRole("button", { name: "创建会话" }));
    await screen.findByText(/分支会话已创建/);
    expect(screen.queryByRole("button", { name: "按照原思路" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "取消引用会话" }));
    await user.type(screen.getByRole("textbox", { name: "消息" }), "不引用上一轮。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    const request = requests.slice().reverse().find((item) => item.path === "/api/v1/runs");
    expect(request).toMatchObject({
      method: "POST",
      body: {
        message: "不引用上一轮。",
        reference_conversation_id: null,
      },
    });
  });

  it("keeps multiple follow-up messages in the active conversation until the user starts a new chat", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    await screen.findByText(/会话：短视频脚本方案/);

    await user.type(screen.getByRole("textbox", { name: "消息" }), "继续优化这个脚本。");
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => {
      const postRequests = requests.filter((request) => request.path === "/api/v1/runs");
      expect(postRequests.at(-1)).toMatchObject({
        body: { message: "继续优化这个脚本。", conversation_id: "conv-previous" },
      });
    });

    await user.type(screen.getByRole("textbox", { name: "消息" }), "再给我一个更强的开头。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    const postRequests = requests.filter((request) => request.path === "/api/v1/runs");
    expect(postRequests.slice(-2)).toMatchObject([
      { body: { message: "继续优化这个脚本。", conversation_id: "conv-previous" } },
      { body: { message: "再给我一个更强的开头。", conversation_id: "conv-previous" } },
    ]);
  });

  it("keeps cached conversation history when a fresh conversation fetch is temporarily incomplete", async () => {
    const user = userEvent.setup();
    const secondRunDetail = {
      ...runDetail,
      id: secondRunId,
      status: "completed" as const,
      request: "再给我一个更强的开头。",
      artifacts: [
        {
          id: "artifact-2",
          kind: "markdown",
          title: "短视频脚本二稿",
          text: "这是第二轮回复正文：已经把开头改得更强。",
        },
      ],
    };
    visibleConversationRuns = [runDetail, secondRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(await within(stream).findByText("给我做一个短视频脚本方案。", { selector: ".chat-message.user p" })).not.toBeNull();
    expect((await within(stream).findAllByText(/这是第二轮回复正文/)).length).toBeGreaterThan(0);

    visibleConversationRuns = [secondRunDetail];
    await user.type(screen.getByRole("textbox", { name: "消息" }), "继续。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await within(stream).findByText("给我做一个短视频脚本方案。", { selector: ".chat-message.user p" })).not.toBeNull();
    expect((await within(stream).findAllByText(/这是第二轮回复正文/)).length).toBeGreaterThan(0);
  });

  it("starts a continuation branch when context is too long", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationBranchButtonName }));
    await user.click(await screen.findByRole("button", { name: "创建会话" }));
    await screen.findByText(/分支会话已创建/);
    expect(screen.queryByRole("button", { name: "自动" })).toBeNull();
    expect(screen.queryByRole("button", { name: "直连" })).toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "接着前面的方向继续。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    const request = requests.slice().reverse().find((item) => item.path === "/api/v1/runs");
    expect(request).toMatchObject({
      method: "POST",
      body: {
        message: "接着前面的方向继续。",
        reference_conversation_id: "conv-previous",
      },
    });
    expect((request?.body as { conversation_id?: string }).conversation_id).not.toBe("conv-previous");
  });

  it("keeps partial assistant output visible when a run fails after producing artifacts", async () => {
    visibleRunListItem = { ...runListItem, status: "failed", mode: "hybrid" };
    visibleRunListItems = [visibleRunListItem];
    visibleRunDetail = {
      ...runDetail,
      ...visibleRunListItem,
      events: [
        ...runDetail.events,
        {
          sequence: 4,
          kind: "runtime.failed",
          message: "hybrid discuss failed: model gateway failed: model transport failed",
          created_at: "2026-08-07T00:00:03Z",
          participants: [],
          payload: {},
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getAllByText(/这是最终回复正文/).length).toBeGreaterThan(0);
    expect(within(stream).getByText("运行中断")).not.toBeNull();
    expect(within(stream).getByText(/中断前输出已保留/)).not.toBeNull();
    expect(within(stream).getByText(/model transport failed/)).not.toBeNull();
  });

  it("summarizes empty model response failures without exposing the hybrid error chain in chat", async () => {
    visibleRunListItem = { ...runListItem, status: "failed", mode: "hybrid" };
    visibleRunListItems = [visibleRunListItem];
    visibleRunDetail = {
      ...runDetail,
      ...visibleRunListItem,
      events: [
        {
          sequence: 1,
          kind: "runtime.failed",
          message: "hybrid dispatch failed: model response text is empty",
          created_at: "2026-08-07T00:00:03Z",
          participants: [],
          payload: {},
        },
      ],
      artifacts: [],
      failure_diagnostics: [
        {
          category: "model",
          stage: "runtime.failed",
          reason: "hybrid dispatch failed: model response text is empty",
          recommendation:
            "模型返回了空内容；先压缩输入和历史上下文，必要时拆分提示、标记模型 fallback 或切换备用模型后重试。",
          sequence: 1,
          actor: null,
          step_id: null,
          error_stage: "model_response",
          error_category: "empty_response",
          error_code: "model.empty_response",
          retryable: true,
        },
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getByText("运行失败")).not.toBeNull();
    expect(within(stream).getByText(/原因：模型返回了空内容/)).not.toBeNull();
    expect(within(stream).getByText(/错误码：模型空响应/)).not.toBeNull();
    expect(stream.textContent).not.toContain("model.empty_response");
    expect(within(stream).getByText(/位置：model_response/)).not.toBeNull();
    expect(within(stream).getByText(/可重试：是/)).not.toBeNull();
    expect(within(stream).getByText(/压缩输入和历史上下文/)).not.toBeNull();
    expect(within(stream).queryByText(/hybrid dispatch failed: model response text is empty/)).toBeNull();
  });

  it("shows Codex-style chat replies with Kimi-style inline cluster actions", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getAllByText(/这是最终回复正文/).length).toBeGreaterThan(0);
    expect(within(stream).queryByText("Run accepted and queued.")).toBeNull();
    expect(within(stream).queryByText(/模式与角色/)).toBeNull();
    expect(within(stream).queryByText(/运行模式：/)).toBeNull();
    expect(within(stream).queryByText("model.started")).toBeNull();

    expect(within(stream).queryByText("正在实时刷新运行状态")).toBeNull();
    expect(within(stream).queryByRole("button", { name: /已记录 3 个关键步骤/ })).toBeNull();
    expect(within(stream).queryByRole("status", { name: /Agent 集群/ })).toBeNull();
    expect(within(stream).queryByRole("button", { name: /生成了结果/ })).toBeNull();
    expect(within(stream).queryByRole("button", { name: /文案生成 调用模型：qwen-max/ })).toBeNull();
    expect(within(stream).queryByRole("button", { name: /文案生成 输出：得到一版可拍摄脚本文案/ })).toBeNull();
    expect(within(stream).queryByRole("button", { name: /讨论纪要：共识 采用可拍摄性最高的方案/ })).toBeNull();
    await user.click(within(stream).getByRole("button", { name: /Agent 工作席/ }));
    const workbenchDrawer = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
    expect(within(workbenchDrawer).getByRole("region", { name: "进展摘要" })).not.toBeNull();
    expect(within(workbenchDrawer).getByText("未生成会议纪要")).not.toBeNull();
    await openWorkbenchView(user, workbenchDrawer, "摘要");
    await user.click(within(workbenchDrawer).getByRole("button", { name: /打开费曼 · 文案工作调度/ }));
    await openWorkbenchView(user, workbenchDrawer, "真实调度记录");
    await user.click(within(workbenchDrawer).getByRole("button", { name: /文案生成 输出：得到一版可拍摄脚本文案/ }));
    expect(within(stream).queryByText("任务已进入队列，等待 Worker 调度执行。")).toBeNull();
    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).queryByText("任务已进入队列，等待 Worker 调度执行。")).toBeNull();
    expect(within(drawer).queryByText("model.started")).toBeNull();
    expect(within(drawer).queryByText("模型请求已开始。")).toBeNull();
    expect(within(drawer).getByRole("heading", { name: "产物" })).not.toBeNull();
    expect(within(drawer).getByRole("heading", { name: "证据" })).not.toBeNull();
    expect(within(drawer).getByText("调用模型")).not.toBeNull();
    const conclusionDetail = await openProcessDetailGroup(user, drawer, "结论");
    expect(within(conclusionDetail).getByText("得到一版可拍摄脚本文案")).not.toBeNull();
    expect(conclusionDetail.isConnected).toBe(true);
    const productDetail = await openProcessDetailGroup(user, drawer, "产物");
    expect(within(productDetail).getByText("短视频脚本")).not.toBeNull();
    expect(productDetail.isConnected).toBe(true);
    const evidenceDetail = await openProcessDetailGroup(user, drawer, "证据");
    expect(within(evidenceDetail).getByText("调用模型")).not.toBeNull();
    expect(within(evidenceDetail).getByText("qwen-max")).not.toBeNull();
  });

  it("shows recruited subagents from the main agent plan", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "step.started",
          message: "step.started",
          created_at: conversationCreatedAt,
          actor: "main_agent",
          participants: [],
          step_id: "main_agent_plan",
          payload: {
            mode: "dispatch",
            roles: [
              {
                id: "copywriter",
                role: "Copywriter",
                purpose: "execute",
                logical_model: "qwen-max",
                summary: "负责输出可拍摄脚本文案。",
                tools: ["workspace.read"],
              },
              {
                id: "reviewer",
                role: "Reviewer",
                purpose: "review",
                logical_model: "deepseek-chat",
                summary: "负责审查产物是否符合请求。",
                tools: [],
              },
              {
                id: "final_synthesizer",
                role: "Final Synthesizer",
                purpose: "synthesize",
                logical_model: "main",
                tools: [],
              },
            ],
            steps: [
              {
                id: "copywriter_step",
                agent: "copywriter",
                depends_on: [],
                final_synthesizer: false,
                tools: ["workspace.read"],
              },
              {
                id: "reviewer_step",
                agent: "reviewer",
                depends_on: ["copywriter_step"],
                final_synthesizer: false,
                tools: [],
              },
            ],
          },
        },
        {
          sequence: 2,
          kind: "step.started",
          message: "step.started",
          created_at: conversationCreatedAt,
          actor: "copywriter",
          participants: [],
          step_id: "copywriter_step",
          payload: { task: "撰写脚本" },
        },
        {
          sequence: 3,
          kind: "step.completed",
          message: "step.completed",
          created_at: conversationCreatedAt,
          actor: "reviewer",
          participants: [],
          step_id: "reviewer_step",
          payload: { result: "审查通过" },
        },
        ...runDetail.events.map((event) => ({ ...event, sequence: event.sequence + 3 })),
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbenchCard = within(stream).getByRole("button", { name: /Agent 工作席 2 个 Agent/ });
    expect(workbenchCard).not.toBeNull();
    expect(within(workbenchCard).getByText("2 个 Agent · 1 工作中 · 1 已完成")).not.toBeNull();
    expect(within(stream).queryByRole("region", { name: "Agent 工作席详情" })).toBeNull();
    const copywriterChip = within(stream).getByRole("button", { name: /打开 费曼 · 文案 调度详情/ });
    expect(within(copywriterChip).getByText("负责输出可拍摄脚本文案。")).not.toBeNull();

    await user.click(workbenchCard);

    const panel = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
    expect(document.querySelector(".process-drawer-backdrop")?.parentElement).toBe(document.body);
    expect(within(stream).queryByRole("dialog", { name: "Agent 工作席详情" })).toBeNull();
    expect(within(stream).queryByRole("region", { name: "调度与讨论" })).toBeNull();
    expect(within(stream).queryByRole("region", { name: "过程轨迹" })).toBeNull();
    expect(within(panel).getAllByText("费曼 · 文案").length).toBeGreaterThan(0);
    expect(within(panel).getByText("配置模型：qwen-max")).not.toBeNull();
    expect(within(panel).getByText("负责输出可拍摄脚本文案。")).not.toBeNull();
    expect(within(panel).getByText("职责 执行")).not.toBeNull();
    expect(within(panel).getByText("任务 步骤 copywriter_step")).not.toBeNull();
    expect(within(panel).getByText("工具 workspace.read")).not.toBeNull();
    expect(within(panel).getByText("工作中")).not.toBeNull();
    expect(within(panel).getAllByText("苏澈 · 审查").length).toBeGreaterThan(0);
    expect(within(panel).getByText("配置模型：deepseek-chat")).not.toBeNull();
    expect(within(panel).getByText("负责审查产物是否符合请求。")).not.toBeNull();
    expect(within(panel).getByText("职责 审核")).not.toBeNull();
    expect(within(panel).getByText("依赖 copywriter_step")).not.toBeNull();
    expect(within(panel).getAllByText("已完成").length).toBeGreaterThan(0);
    expect(within(panel).getAllByText(/条，点击查看/).length).toBe(2);
    expect(within(panel).queryByText("Final Synthesizer")).toBeNull();
  });

  it("keeps unassigned process evidence behind the workbench trigger", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      explicit_details: {
        ...runDetail.explicit_details,
        selected_agent_ids: "",
      },
      events: [
        {
          sequence: 1,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: conversationCreatedAt,
          actor: null,
          participants: [],
          tool_name: "artifact_writer",
          step_id: null,
          action: null,
          decision: null,
          payload: {
            summary: "生成项目结构",
            result: "得到一个可运行项目",
          },
        },
      ],
      artifacts: [],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getByRole("button", { name: /Agent 工作席 2 条证据/ })).not.toBeNull();
    expect(within(stream).queryByRole("button", { name: /生成项目结构/ })).toBeNull();

    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    expect(within(workbench).getByRole("region", { name: "过程轨迹" })).not.toBeNull();
    expect(within(workbench).getByRole("button", { name: /得到一个可运行项目/ })).not.toBeNull();
  });

  it("shows checkpoint recovery as an actual workbench action without exposing checkpoint internals", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      runtime_recovery_summary: {
        recovery_count: 1,
        last_completed_steps: 2,
        last_total_steps: 5,
        model_status_counts: { failed: 1, succeeded: 2 },
        tool_status_counts: { running: 1 },
        review_artifacts: 1,
      },
      explicit_details: {
        ...runDetail.explicit_details,
        selected_agent_ids: "",
      },
      events: [
        {
          sequence: 1,
          kind: "runtime.recovered",
          message: "runtime recovered from checkpoint",
          created_at: conversationCreatedAt,
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: "runtime-recovery",
          action: null,
          decision: null,
          payload: {
            recovery_count: 1,
            completed_steps: 2,
            total_steps: 5,
            model_status_counts: { failed: 1, succeeded: 2 },
            tool_status_counts: { running: 1 },
            review_artifacts: 1,
            checkpoint_id: "checkpoint-00000000-0000-4000-8000-000000000001",
            checkpoint_state: { private: "hidden-state" },
          },
        },
      ],
      artifacts: [],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const recoveryAction = within(workbench).getByRole("button", { name: /恢复完成：2\/5 步/ });

    expect(recoveryAction.textContent).toContain("断点续跑");
    expect(recoveryAction.textContent).toContain("模型状态：异常 1，已完成 2");
    expect(recoveryAction.textContent).not.toContain("checkpoint-00000000-0000-4000-8000-000000000001");

    await user.click(recoveryAction);

    const detail = await findExpandedProcessRecord();
    expect(detail.textContent).toContain("断点续跑");
    expect(detail.textContent).toContain("恢复完成：2/5 步");
    expect(detail.textContent).toContain("模型状态：异常 1，已完成 2");
    expect(detail.textContent).toContain("工具状态：进行中 1");
    expect(detail.textContent).toContain("审查产物 1");
    expect(detail.textContent).not.toContain("checkpoint-00000000-0000-4000-8000-000000000001");
    expect(detail.textContent).not.toContain("hidden-state");
  });

  it("keeps recruited subagent statuses isolated when planned steps are shared", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "step.started",
          message: "step.started",
          created_at: conversationCreatedAt,
          actor: "main_agent",
          participants: [],
          step_id: "main_agent_plan",
          payload: {
            mode: "discuss",
            roles: [
              { id: "alpha", role: "Architect", purpose: "discuss", logical_model: "qwen-plus", tools: [] },
              { id: "beta", role: "Verifier", purpose: "discuss", logical_model: "deepseek-chat", tools: [] },
              { id: "gamma", role: "Repair", purpose: "discuss", logical_model: "kimi-k2", tools: [] },
              { id: "summary_writer", role: "Summary Writer", purpose: "synthesize", logical_model: "main", tools: [] },
            ],
            steps: [
              { id: "discussion", agent: "alpha", depends_on: [], final_synthesizer: false, tools: [] },
              { id: "discussion", agent: "beta", depends_on: [], final_synthesizer: false, tools: [] },
              { id: "discussion", agent: "gamma", depends_on: [], final_synthesizer: false, tools: [] },
            ],
          },
        },
        {
          sequence: 2,
          kind: "step.started",
          message: "step.started",
          created_at: conversationCreatedAt,
          actor: "alpha",
          participants: [],
          step_id: "discussion",
          payload: { task: "设计方案" },
        },
        {
          sequence: 3,
          kind: "step.failed",
          message: "step.failed",
          created_at: conversationCreatedAt,
          actor: "gamma",
          participants: [],
          step_id: "discussion",
          payload: { error: "测试失败" },
        },
        ...runDetail.events.map((event) => ({ ...event, sequence: event.sequence + 3 })),
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbenchCard = within(stream).getByRole("button", { name: /Agent 工作席 3 个 Agent/ });
    expect(within(workbenchCard).getByText("3 个 Agent · 1 异常 · 1 工作中 · 1 已安排")).not.toBeNull();
    const betaChip = within(stream).getByRole("button", { name: /打开 夏衡 · 验证 调度详情/ });
    expect(within(betaChip).getByText(/已安排/)).not.toBeNull();
    expect(within(betaChip).getByText("验证功能与结果")).not.toBeNull();
    expect(stream.querySelectorAll(".agent-workbench-agent-card")).toHaveLength(0);
    await user.click(workbenchCard);

    const panel = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
    const backdrop = document.querySelector(".process-drawer-backdrop");
    expect(backdrop?.parentElement).toBe(document.body);

    const alphaCard = within(panel).getByRole("button", { name: /打开韩序 · 规划工作调度/ });
    const betaCard = within(panel).getByRole("button", { name: /打开夏衡 · 验证工作调度/ });
    const gammaCard = within(panel).getByRole("button", { name: /打开谢安 · 修复工作调度/ });
    expect(within(alphaCard).getByText("工作中")).not.toBeNull();
    expect(within(betaCard).getByText("已安排")).not.toBeNull();
    expect(within(gammaCard).getByText("异常")).not.toBeNull();
    expect(within(panel).queryByText("Summary Writer")).toBeNull();
  });

  it("surfaces harness execution profile in the routing process details", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      explicit_details: {
        ...runDetail.explicit_details,
        vibe_coding: "enabled",
        capability: "vibe_coding",
        harness_provider: "deepseek",
        harness_model: "deepseek-chat",
        harness_logical_model: "main",
        harness_requires_approval: "false",
        harness_capabilities:
          "supports_reasoning_delta, supports_streamed_tool_call_delta, supports_parallel_tool_calls",
      },
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const drawer = await openAgentWorkbench(user, stream);
    await user.click(within(drawer).getByText("计划与配置"));
    expect(within(drawer).getByRole("heading", { name: "证据" })).not.toBeNull();
    expect(within(drawer).getByText("Harness 服务商")).not.toBeNull();
    const evidenceDetail = await openProcessDetailGroup(user, drawer, "证据");
    expect(within(evidenceDetail).getByText("Harness 服务商")).not.toBeNull();
    expect(within(evidenceDetail).getAllByText("deepseek").length).toBeGreaterThan(0);
    expect(within(evidenceDetail).getByText("Harness 模型")).not.toBeNull();
    expect(within(evidenceDetail).getAllByText("deepseek-chat").length).toBeGreaterThan(0);
    expect(within(evidenceDetail).getByText("工程能力")).not.toBeNull();
    expect(within(evidenceDetail).getByText(/supports_streamed_tool_call_delta/)).not.toBeNull();
  });

  it("renders harness lifecycle events as explicit process cards", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "harness.started",
          message: "harness.started",
          created_at: conversationCreatedAt,
          participants: [],
          payload: {
            schema_version: 1,
            phase: "started",
            mode: "dispatch",
            provider: "openai",
            model: "gpt-5.6-sol",
            logical_model: "vibe_engineer",
            requires_approval: false,
            capabilities: ["supports_reasoning_delta", "supports_parallel_tool_calls"],
            policy: ["policy_allows_restricted_sandbox"],
            context: ["context_window_fits"],
            fallbacks: ["deepseek"],
          },
        },
        ...runDetail.events.map((event) => ({ ...event, sequence: event.sequence + 1 })),
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const harnessCard = await openWorkbenchProcessButton(user, stream, /Harness 启动：vibe_engineer \/ openai/);
    expect(harnessCard).not.toBeNull();
    await user.click(harnessCard);

    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).getByText("Harness 已启动")).not.toBeNull();
    expect(within(drawer).getByRole("heading", { name: "证据" })).not.toBeNull();
    const evidenceDetail = await openProcessDetailGroup(user, drawer, "证据");
    expect(within(evidenceDetail).getByText("工程能力")).not.toBeNull();
    expect(within(evidenceDetail).getByText(/supports_parallel_tool_calls/)).not.toBeNull();
  });

  it("renders tool requested events from argument summaries without argument values", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "tool.requested",
          message: "tool.requested",
          created_at: conversationCreatedAt,
          participants: [],
          payload: {
            id: "call_1",
            name: "workspace_read",
            argument_keys: ["path"],
            argument_key_count: 1,
            redacted_argument_key_count: 0,
            argument_bytes: 20,
          },
        },
        ...runDetail.events.map((event) => ({ ...event, sequence: event.sequence + 1 })),
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const toolCard = await openWorkbenchProcessButton(user, stream, /工具请求：读取文件/);
    expect(toolCard).not.toBeNull();
    expect(within(stream).queryByText("README.md")).toBeNull();
    await user.click(toolCard);

    const drawer = await findExpandedProcessRecord();
    const evidenceDetail = await openProcessDetailGroup(user, drawer, "证据");
    expect(within(evidenceDetail).getByText("参数字段")).not.toBeNull();
    expect(within(evidenceDetail).getByText("path")).not.toBeNull();
    expect(within(evidenceDetail).getByText("参数字节数")).not.toBeNull();
    expect(within(evidenceDetail).getByText("20")).not.toBeNull();
    expect(within(drawer).queryByText("README.md")).toBeNull();
  });

  it("does not render legacy raw arguments for tool requested events", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "tool.requested",
          message: "tool.requested",
          created_at: conversationCreatedAt,
          participants: [],
          payload: {
            id: "call_1",
            name: "workspace_read",
            arguments: {
              path: "README.md",
              api_key: "sk-secret123",
            },
            argument_keys: ["path"],
            argument_key_count: 2,
            redacted_argument_key_count: 1,
            argument_bytes: 43,
            arguments_sha256: "b".repeat(64),
          },
        },
        ...runDetail.events.map((event) => ({ ...event, sequence: event.sequence + 1 })),
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const toolCard = await openWorkbenchProcessButton(user, stream, /工具请求：读取文件/);
    await user.click(toolCard);

    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).getByText("工具请求已记录")).not.toBeNull();
    const evidenceDetail = await openProcessDetailGroup(user, drawer, "证据");
    expect(within(evidenceDetail).getByText("已隐藏字段数")).not.toBeNull();
    expect(within(evidenceDetail).getByText("1")).not.toBeNull();
    expect(within(drawer).queryByText("README.md")).toBeNull();
    expect(within(drawer).queryByText("sk-secret123")).toBeNull();
    expect(within(drawer).queryByText("api_key")).toBeNull();
    expect(within(drawer).queryByText("b".repeat(64))).toBeNull();
    expect(evidenceDetail.textContent).not.toContain("README.md");
    expect(evidenceDetail.textContent).not.toContain("sk-secret123");
    expect(evidenceDetail.textContent).not.toContain("api_key");
    expect(evidenceDetail.textContent).not.toContain("b".repeat(64));
  });

  it("renders model stream progress without exposing legacy raw delta text", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "model.reasoning_delta",
          message: "hidden chain of thought",
          created_at: conversationCreatedAt,
          actor: "main_agent",
          participants: [],
          payload: {
            schema_version: 1,
            delta_kind: "reasoning",
            text_bytes: 23,
            chunk_index: 2,
            phase: "analysis",
            text: "hidden chain of thought",
          },
        },
        {
          sequence: 2,
          kind: "model.text_delta",
          message: "partial answer with private context",
          created_at: conversationCreatedAt,
          actor: "main_agent",
          participants: [],
          payload: {
            schema_version: 1,
            delta_kind: "visible_text",
            text_bytes: 35,
            chunk_index: 4,
            phase: "draft",
            text: "partial answer with private context",
          },
        },
        ...runDetail.events.map((event) => ({ ...event, sequence: event.sequence + 2 })),
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const reasoningCard = await openWorkbenchProcessButton(user, stream, /模型流元数据：推理流计数已记录/);
    expect(within(stream).queryByText("hidden chain of thought")).toBeNull();
    expect(within(stream).queryByText("partial answer with private context")).toBeNull();

    await user.click(reasoningCard);
    const reasoningDrawer = await findExpandedProcessRecord();
    expect(reasoningDrawer.textContent).toContain("模型流元数据");
    expect(within(reasoningDrawer).getByRole("heading", { name: "证据" })).not.toBeNull();
    expect(within(reasoningDrawer).queryByText("hidden chain of thought")).toBeNull();
    const reasoningEvidence = await openProcessDetailGroup(user, reasoningDrawer, "证据");
    expect(within(reasoningEvidence).getByText("Delta 类型")).not.toBeNull();
    expect(within(reasoningEvidence).getByText("reasoning")).not.toBeNull();
    expect(within(reasoningEvidence).getByText("内容字节数")).not.toBeNull();
    expect(within(reasoningEvidence).getByText("23")).not.toBeNull();
    expect(reasoningEvidence.textContent).not.toContain("hidden chain of thought");
    expect(reasoningEvidence.isConnected).toBe(true);
    await collapseProcessRecord(user, reasoningDrawer);

    await user.click(await openWorkbenchProcessButton(user, stream, /输出进度：模型正在生成/));
    const textDrawer = await findExpandedProcessRecord();
    expect(textDrawer.textContent).toContain("输出进度：模型正在生成");
    const textEvidence = await openProcessDetailGroup(user, textDrawer, "证据");
    expect(within(textEvidence).getByText("visible_text")).not.toBeNull();
    expect(within(textEvidence).getByText("35")).not.toBeNull();
    expect(within(textDrawer).queryByText("partial answer with private context")).toBeNull();
    expect(textEvidence.textContent).not.toContain("partial answer with private context");
  });

  it("renders tool progress rows from safe metadata without raw command or output text", async () => {
    const user = userEvent.setup();
    visibleRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "tool.started",
          message: "cat secret-token.txt",
          created_at: conversationCreatedAt,
          actor: "copywriter",
          participants: [],
          tool_call_id: "call_terminal",
          tool_name: "run_safe_command",
          step_id: "compile-check",
          action: null,
          decision: null,
          payload: {
            status: "running",
            command: "cat secret-token.txt",
            command_bytes: 20,
          },
        },
        {
          sequence: 2,
          kind: "tool.completed",
          message: "terminal output contained sk-secret123",
          created_at: conversationCreatedAt,
          actor: "copywriter",
          participants: [],
          tool_call_id: "call_terminal",
          tool_name: "run_safe_command",
          step_id: "compile-check",
          action: null,
          decision: null,
          payload: {
            status: "succeeded",
            exit_code: 0,
            output: "terminal output contained sk-secret123",
            result: { text: "private terminal output" },
            output_bytes: 41,
            artifact_id: "artifact-tool-result",
          },
        },
        {
          sequence: 3,
          kind: "tool.failed",
          message: "secret file content should stay hidden",
          created_at: conversationCreatedAt,
          actor: "copywriter",
          participants: [],
          tool_call_id: "call_edit",
          tool_name: "edit_file",
          step_id: "patch-client",
          action: null,
          decision: null,
          payload: {
            status: "failed",
            failure_kind: "invalid_request",
            path: "client.py",
            content: "secret file content should stay hidden",
            content_bytes: 38,
          },
        },
        ...runDetail.events.map((event) => ({ ...event, sequence: event.sequence + 3 })),
      ],
    };
    visibleConversationRuns = [visibleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    expect(within(workbench).getAllByText(/请求参数无效/).length).toBeGreaterThan(0);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const completedCard = within(workbench).getByRole("button", { name: /文案生成 运行终端完成/ });
    expect(stream.textContent).not.toContain("invalid_request");
    expect(within(stream).queryByText("cat secret-token.txt")).toBeNull();
    expect(within(stream).queryByText("terminal output contained sk-secret123")).toBeNull();
    expect(within(stream).queryByText("private terminal output")).toBeNull();
    expect(within(stream).queryByText("secret file content should stay hidden")).toBeNull();

    await user.click(completedCard);
    const completedDrawer = await findExpandedProcessRecord();
    const completedEvidence = await openProcessDetailGroup(user, completedDrawer, "证据");
    expect(within(completedEvidence).getByText("状态流")).not.toBeNull();
    expect(within(completedEvidence).getAllByText("开始，完成").length).toBeGreaterThan(0);
    expect(within(completedEvidence).getByText("完成")).not.toBeNull();
    expect(within(completedEvidence).getByText("命令字节数")).not.toBeNull();
    expect(within(completedEvidence).getAllByText("20").length).toBeGreaterThan(0);
    expect(within(completedEvidence).getByText("输出字节数")).not.toBeNull();
    expect(within(completedEvidence).getByText("41")).not.toBeNull();
    expect(within(completedDrawer).queryByText("cat secret-token.txt")).toBeNull();
    expect(within(completedDrawer).queryByText("terminal output contained sk-secret123")).toBeNull();
    expect(within(completedDrawer).queryByText("private terminal output")).toBeNull();
    expect(completedEvidence.textContent).not.toContain("cat secret-token.txt");
    expect(completedEvidence.textContent).not.toContain("terminal output contained sk-secret123");
    expect(completedEvidence.textContent).not.toContain("private terminal output");
    expect(completedEvidence.isConnected).toBe(true);
    await collapseProcessRecord(user, completedDrawer);

    await user.click(await openWorkbenchProcessButton(user, stream, /文案生成 编辑文件失败/));
    const failedDrawer = await findExpandedProcessRecord();
    const failedBlocker = await openProcessDetailGroup(user, failedDrawer, "阻塞");
    expect(within(failedBlocker).getAllByText("失败").length).toBeGreaterThan(0);
    expect(failedBlocker.isConnected).toBe(true);
    const failedEvidence = await openProcessDetailGroup(user, failedDrawer, "证据");
    expect(within(failedEvidence).getByText("内容字节数")).not.toBeNull();
    expect(within(failedEvidence).getByText("38")).not.toBeNull();
    expect(within(failedDrawer).queryByText("secret file content should stay hidden")).toBeNull();
    expect(failedBlocker.textContent).not.toContain("secret file content should stay hidden");
    expect(failedEvidence.textContent).not.toContain("secret file content should stay hidden");
  });

  it("marks intermediate process outputs in labeled boxes while keeping the final reply merged", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getAllByText(/这是最终回复正文/).length).toBeGreaterThan(0);

    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const processCards = Array.from(workbench.querySelectorAll(".process-intermediate-card"));
    const outputCard = processCards.find((card) => card.textContent?.includes("文案生成 输出"));
    expect(outputCard).not.toBeNull();
    expect(within(outputCard as HTMLElement).getByText("中间产物")).not.toBeNull();
    expect(outputCard?.textContent).toContain("得到一版可拍摄脚本文案");
  });

  it("renders agent process steps as an ordered timeline with concrete per-step details", async () => {
    const user = userEvent.setup();
    const timelineRunDetail = {
      ...runDetail,
      mode: "hybrid",
      events: [
        {
          sequence: 1,
          kind: "step.started",
          message: "step.started",
          created_at: conversationCreatedAt,
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: "main_agent_plan",
          action: null,
          decision: null,
          payload: {
            mode: "hybrid",
            main_agent_model: "main",
            logical_model: "main",
            task: "选择运行模式、角色和模型。",
            roles: [
              { id: "copywriter", role: "文案生成", purpose: "execute", logical_model: "qwen-max", tools: [] },
              { id: "director", role: "导演", purpose: "expertise", logical_model: "deepseek-v4-flash", tools: [] },
            ],
            steps: [
              { id: "copywriting_step", agent: "copywriter", depends_on: [], final_synthesizer: false, tools: [] },
              { id: "discussion", agent: "director", depends_on: [], final_synthesizer: false, tools: [] },
            ],
          },
        },
        {
          sequence: 2,
          kind: "dispatch.started",
          message: "主 Agent 已拆解任务并派单。",
          created_at: conversationCreatedAt,
          actor: "main",
          participants: ["copywriter", "director"],
          tool_name: null,
          step_id: null,
          action: "dispatch",
          decision: null,
          payload: {
            instruction: "把中秋活动方案拆给文案生成和导演；文案负责活动文案，导演负责流程审查。",
          },
        },
        {
          sequence: 3,
          kind: "step.started",
          message: "文案生成开始处理活动文案。",
          created_at: "2026-08-07T00:00:01Z",
          actor: "copywriter",
          participants: [],
          tool_name: null,
          step_id: "copywriting_step",
          action: null,
          decision: null,
          payload: {
            task: "输出中秋节活动主题、流程和宣传文案。",
          },
        },
        {
          sequence: 4,
          kind: "model.started",
          message: "model.started",
          created_at: "2026-08-07T00:00:02Z",
          actor: "copywriter",
          participants: [],
          tool_name: null,
          step_id: "copywriting_step",
          action: null,
          decision: null,
          payload: {
            model: "qwen-max",
            provider: "qwen",
          },
        },
        {
          sequence: 5,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:03Z",
          actor: "copywriter",
          participants: [],
          tool_name: null,
          step_id: "copywriting_step",
          action: null,
          decision: null,
          payload: {},
          artifact: {
            id: "artifact-copywriter",
            kind: "markdown",
            title: "copywriter",
            text: "文案生成输出：中秋灯谜游园会，包含主题、流程、预算和宣传文案。",
          },
        },
        {
          sequence: 6,
          kind: "step.started",
          message: "导演开始审查流程。",
          created_at: "2026-08-07T00:00:04Z",
          actor: "director",
          participants: [],
          tool_name: null,
          step_id: "director_review_step",
          action: null,
          decision: null,
          payload: {
            task: "审查活动动线、安全和现场节奏。",
          },
        },
        {
          sequence: 7,
          kind: "discussion.completed",
          message: "文案生成和导演完成讨论。",
          created_at: "2026-08-07T00:00:05Z",
          actor: "director",
          participants: ["copywriter", "director"],
          tool_name: null,
          step_id: null,
          action: null,
          decision: "adopt",
          payload: {
            copywriter_opinion: "文案建议主打灯谜游园会。",
            director_opinion: "导演建议压缩签到环节，避免排队。",
            disagreement: "是否保留嘉宾签到环节存在分歧。",
            main_agent_judgement: "主 Agent 采纳灯谜游园会方案，并保留导演对动线的调整。",
            result: "采用灯谜游园会，压缩签到流程。",
          },
        },
      ],
      artifacts: [
        ...runDetail.artifacts,
        {
          id: "artifact-copywriter",
          kind: "markdown",
          title: "copywriter",
          text: "文案生成输出：中秋灯谜游园会，包含主题、流程、预算和宣传文案。",
        },
      ],
    };
    visibleRunListItem = { ...runListItem, mode: "hybrid" };
    visibleRunDetail = timelineRunDetail;
    visibleConversationRuns = [timelineRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(within(stream).getByRole("button", { name: /Agent 工作席/ }));
    const workbenchDrawer = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
    expect(within(workbenchDrawer).getByRole("region", { name: "进展摘要" })).not.toBeNull();
    expect(within(workbenchDrawer).getByText("未生成会议纪要")).not.toBeNull();
    await openWorkbenchView(user, workbenchDrawer, "真实调度记录");
    const actions = getWorkbenchActions(workbenchDrawer);
    const mainPlan = within(actions).getByRole("button", { name: /主 Agent 接收任务：选择运行模式、角色和模型/ });
    const dispatch = within(actions).getByRole("button", { name: /主 Agent 派单给文案生成、导演/ });
    const minutes = within(actions).getByRole("button", { name: /讨论结束：记录摘录 采用灯谜游园会/ });
    [mainPlan, dispatch, minutes].reduce((previous, current) => {
      expect(previous.compareDocumentPosition(current) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      return current;
    });
    expect(within(stream).queryByRole("button", { name: /生成了结果|给出讨论意见|主 Agent 裁决/ })).toBeNull();
    await user.click(mainPlan);
    const planRecord = await findExpandedProcessRecord();
    expect(planRecord.textContent).toMatch(/hybrid|混合/);
    expect(planRecord.textContent).toMatch(/导演|文案生成|剪辑师/);
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    await collapseProcessRecord(user, planRecord);

    expect(within(actions).getByRole("button", { name: /文案生成 调用模型：qwen-max/ })).not.toBeNull();
    expect(within(actions).getByRole("button", { name: /文案生成 输出：文案生成输出：中秋灯谜游园会/ })).not.toBeNull();
    await openWorkbenchView(user, workbenchDrawer, "摘要");
    await user.click(within(workbenchDrawer).getByRole("button", { name: /打开费曼 · 文案工作调度/ }));
    expect(within(within(workbenchDrawer).getByRole("tabpanel")).getByText("费曼 · 文案工作调度")).not.toBeNull();
    expect(within(workbenchDrawer).getAllByRole("tab")).toHaveLength(2);
    await openWorkbenchView(user, workbenchDrawer, "真实调度记录");
    await user.click(within(workbenchDrawer).getByRole("button", { name: /文案生成 输出：文案生成输出：中秋灯谜游园会/ }));
    const outputRecord = await findExpandedProcessRecord();
    const outputEvidence = await openProcessDetailGroup(user, outputRecord, "证据");
    expect(within(outputEvidence).getByText("执行者")).not.toBeNull();
    expect(within(outputEvidence).getAllByText("文案生成").length).toBeGreaterThan(0);
    expect(within(outputEvidence).getByText("调用模型")).not.toBeNull();
    expect(within(outputEvidence).getByText("qwen-max")).not.toBeNull();
    const outputProduct = await openProcessDetailGroup(user, outputRecord, "产物");
    expect(within(outputProduct).getByText("输出内容")).not.toBeNull();
    expect(outputProduct.textContent).toContain("中秋灯谜游园会");
    await collapseProcessRecord(user, outputRecord);

    await user.click(within(workbenchDrawer).getByRole("button", { name: "返回调度总览" }));
    await user.click(within(workbenchDrawer).getByRole("button", { name: /讨论结束：记录摘录 采用灯谜游园会/ }));
    const minutesRecord = await findExpandedProcessRecord();
    expect(within(minutesRecord).getByText("讨论记录摘录")).not.toBeNull();
    expect(minutesRecord.textContent).toContain("采用灯谜游园会，压缩签到流程。");
    expect(minutesRecord.textContent).toContain("事件报告的分歧");
    expect(minutesRecord.textContent).toContain("是否保留嘉宾签到环节存在分歧。");
    expect(minutesRecord.textContent).toContain("附带记录（来源未核实）· 文案生成");
    expect(minutesRecord.textContent).toContain("文案建议主打灯谜游园会。");
    expect(minutesRecord.textContent).toContain("附带记录（来源未核实）· 导演");
    expect(minutesRecord.textContent).toContain("导演建议压缩签到环节，避免排队。");
    expect(minutesRecord.textContent).toContain("事件报告的决策");
    expect(minutesRecord.textContent).toContain("主 Agent 采纳灯谜游园会方案，并保留导演对动线的调整。");
    expect(minutesRecord.textContent).not.toContain("计划记录 ·");
    expect(minutesRecord.textContent).not.toContain("会议纪要");
    expect(minutesRecord.textContent).not.toContain("共识：");
    await collapseProcessRecord(user, minutesRecord);
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
  });

  it("compresses long agent workbench traces until the operator expands them", async () => {
    const user = userEvent.setup();
    const longTraceEvents = [
      {
        sequence: 1,
        kind: "step.started",
        message: "step.started",
        created_at: conversationCreatedAt,
        actor: "main_agent",
        participants: [],
        tool_name: null,
        step_id: "main_agent_plan",
        action: null,
        decision: null,
        payload: {
          mode: "dispatch",
          main_agent_model: "main",
          logical_model: "main",
          roles: [{ id: "writer", role: "写手", purpose: "execute", logical_model: "qwen-max", tools: [] }],
          steps: Array.from({ length: 16 }, (_, index) => ({
            id: `writer-step-${String(index + 1).padStart(2, "0")}`,
            agent: "writer",
            depends_on: [],
            final_synthesizer: index === 15,
            tools: [],
          })),
        },
      },
      ...Array.from({ length: 16 }, (_, index) => ({
        sequence: index + 2,
        kind: "step.completed",
        message: `阶段 ${String(index + 1).padStart(2, "0")} 完成`,
        created_at: `2026-08-07T00:00:${String(index + 1).padStart(2, "0")}Z`,
        actor: "writer",
        participants: [],
        tool_name: null,
        step_id: `writer-step-${String(index + 1).padStart(2, "0")}`,
        action: null,
        decision: null,
        payload: {
          result: `阶段 ${String(index + 1).padStart(2, "0")} 完成`,
        },
      })),
    ];
    const longTraceRunDetail = {
      ...runDetail,
      mode: "dispatch",
      events: longTraceEvents,
      artifacts: [],
    };
    visibleRunListItem = { ...runListItem, mode: "dispatch" };
    visibleRunDetail = longTraceRunDetail;
    visibleConversationRuns = [longTraceRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(within(stream).getByRole("button", { name: /Agent 工作席/ }));
    const workbenchDrawer = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
    expect(within(workbenchDrawer).queryByRole("region", { name: "重点摘要" })).toBeNull();
    const writerCard = within(workbenchDrawer).getByRole("button", { name: /打开顾准 · 文案工作调度/ });
    // The main agent's plan is not an execution record from the writer.
    expect(within(writerCard).getByText(/16 条，点击查看/)).not.toBeNull();
    expect(within(writerCard).queryByText(/阶段 01 完成/)).toBeNull();

    await user.click(writerCard);
    expect(within(workbenchDrawer).getAllByRole("tab")).toHaveLength(2);
    await openWorkbenchView(user, workbenchDrawer, "真实调度记录");
    const actions = getWorkbenchActions(workbenchDrawer);
    expect(within(actions).getByText(/已折叠 \d+ 个较早动作/)).not.toBeNull();
    expect(within(actions).queryByText(/阶段 01 完成/)).toBeNull();
    expect(within(actions).getByText(/阶段 16 完成/)).not.toBeNull();

    await user.click(within(actions).getByRole("button", { name: /显示全部动作/ }));
    expect(within(actions).getByText(/阶段 01 完成/)).not.toBeNull();
  });

  it("uses backend safe timeline summaries instead of raw event payload text", async () => {
    const user = userEvent.setup();
    const summarizedRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "review.completed",
          message: "redacted",
          summary: "reviewer completed review",
          created_at: "2026-08-07T00:00:01Z",
          actor: "reviewer",
          participants: [],
          tool_name: null,
          step_id: "review_step",
          action: null,
          decision: null,
          payload: {
            output: "private output should not be visible either",
            result: "private output should not be visible",
            traceback: "Traceback includes private-token",
            summary: "safe review summary",
            logical_model: "qwen-max",
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = summarizedRunDetail;
    visibleConversationRuns = [summarizedRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const reviewCard = await openWorkbenchProcessButton(user, stream, /reviewer completed review/);

    expect(stream.textContent).not.toContain("reviewer completed review");
    expect(stream.textContent).not.toContain("private-token");
    expect(stream.textContent).not.toContain("private output");

    await user.click(reviewCard);
    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).getAllByText("reviewer completed review").length).toBeGreaterThan(0);
    expect(drawer.textContent).not.toContain("private-token");
    expect(drawer.textContent).not.toContain("private output");
    const conclusionDetail = await openProcessDetailGroup(user, drawer, "结论");
    expect(within(conclusionDetail).getByText("执行摘要")).not.toBeNull();
    expect(conclusionDetail.textContent).toContain("safe review summary");
    expect(conclusionDetail.textContent).not.toContain("private-token");
    expect(conclusionDetail.textContent).not.toContain("private output");
  });

  it("aggregates model delta chunks in the conversation process summary", async () => {
    const user = userEvent.setup();
    const deltaRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "model.reasoning_delta",
          message: "private hidden reasoning one",
          summary: "reasoning chunk",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { delta_kind: "reasoning", text_bytes: 64, chunk_index: 1, phase: "implementation", text: "private reasoning" },
        },
        {
          sequence: 2,
          kind: "model.reasoning_delta",
          message: "private hidden reasoning two",
          summary: "reasoning chunk",
          created_at: "2026-08-07T00:00:02Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { delta_kind: "reasoning", text_bytes: 96, chunk_index: 2, phase: "implementation", text: "private reasoning" },
        },
        {
          sequence: 3,
          kind: "model.text_delta",
          message: "private output one",
          summary: "text chunk",
          created_at: "2026-08-07T00:00:03Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { delta_kind: "visible_text", text_bytes: 32, chunk_index: 1, phase: "implementation", text: "private answer" },
        },
        {
          sequence: 4,
          kind: "model.text_delta",
          message: "private output two",
          summary: "text chunk",
          created_at: "2026-08-07T00:00:04Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { delta_kind: "visible_text", text_bytes: 64, chunk_index: 2, phase: "implementation", text: "private answer" },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = deltaRunDetail;
    visibleConversationRuns = [deltaRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });

    const reasoningCard = await openWorkbenchProcessButton(user, stream, /模型流元数据：推理流计数已记录/);
    const workbench = await openAgentWorkbench(user, stream);
    const textCard = within(workbench).getByRole("button", { name: /输出进度：模型正在生成/ });
    expect(reasoningCard.textContent).not.toContain("160 bytes");
    expect(textCard.textContent).not.toContain("96 bytes");
    expect(within(stream).queryAllByRole("button", { name: /个分片/ })).toHaveLength(0);
    expect(stream.textContent).not.toContain("private hidden reasoning");
    expect(stream.textContent).not.toContain("private output");

    await user.click(reasoningCard);
    const drawer = await findExpandedProcessRecord();
    const evidenceDetail = await openProcessDetailGroup(user, drawer, "证据");
    expect(within(evidenceDetail).getByText("分片数")).not.toBeNull();
    expect(within(evidenceDetail).getAllByText("2").length).toBeGreaterThan(0);
    expect(within(evidenceDetail).getByText("内容字节数")).not.toBeNull();
    expect(within(evidenceDetail).getAllByText("160").length).toBeGreaterThan(0);
  });

  it("shows planned task chain status from safe run events", async () => {
    const user = userEvent.setup();
    const taskChainRunDetail = {
      ...runDetail,
      status: "waiting_approval",
      mode: "hybrid",
      events: [
        {
          sequence: 1,
          kind: "step.started",
          message: "step.started",
          created_at: conversationCreatedAt,
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: "main_agent_plan",
          action: null,
          decision: null,
          payload: {
            roles: [
              { id: "engineer", role: "工程师", purpose: "execute", logical_model: "deepseek-chat", tools: ["run_safe_command"] },
              { id: "reviewer", role: "审查员", purpose: "review", logical_model: "qwen-max", tools: [] },
              { id: "final_synthesizer", role: "汇总", purpose: "synthesize", logical_model: "main", tools: [] },
            ],
            steps: [
              { id: "engineer_step", agent: "engineer", depends_on: [], final_synthesizer: false, tools: ["run_safe_command"] },
              { id: "review_step", agent: "reviewer", depends_on: ["engineer_step"], final_synthesizer: false, tools: [] },
              { id: "final_step", agent: "final_synthesizer", depends_on: ["review_step"], final_synthesizer: true, tools: [] },
            ],
          },
        },
        {
          sequence: 2,
          kind: "step.started",
          summary: "engineer started terminal check",
          message: "step.started",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            task: "运行自测，不要显示 cat private-token.txt",
          },
        },
        {
          sequence: 3,
          kind: "tool.completed",
          summary: "engineer completed compile check",
          message: "tool.completed",
          created_at: "2026-08-07T00:00:02Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_compile",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            status: "completed",
            operation_kind: "terminal",
            command: "cat private-token.txt",
            stdout: "private output",
          },
        },
        {
          sequence: 4,
          kind: "step.completed",
          summary: "engineer finished implementation pass",
          message: "step.completed",
          created_at: "2026-08-07T00:00:03Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            summary: "implementation pass complete",
          },
        },
        {
          sequence: 5,
          kind: "step.started",
          summary: "reviewer started acceptance review",
          message: "step.started",
          created_at: "2026-08-07T00:00:04Z",
          actor: "reviewer",
          participants: [],
          tool_name: null,
          step_id: "review_step",
          action: null,
          decision: null,
          payload: {
            task: "验收实现结果",
          },
        },
        {
          sequence: 6,
          kind: "tool.failed",
          summary: "reviewer found failing browser probe",
          message: "tool.failed",
          created_at: "2026-08-07T00:00:05Z",
          actor: "reviewer",
          participants: [],
          tool_name: "browser_probe",
          tool_call_id: "call_probe",
          step_id: "review_step",
          action: null,
          decision: null,
          payload: {
            status: "failed",
            operation_kind: "browser",
            failure_kind: "selector_missing",
            output: "private output",
          },
        },
        {
          sequence: 7,
          kind: "approval.requested",
          summary: "approval requested: rerun_browser_probe",
          message: "approval.requested",
          created_at: "2026-08-07T00:00:06Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          approval_id: "approval_probe",
          step_id: "review_step",
          action: "rerun_browser_probe",
          decision: null,
          payload: {
            requires_approval: true,
            task: "rerun probe with private-token",
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = taskChainRunDetail;
    visibleConversationRuns = [taskChainRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(within(stream).getByRole("button", { name: /Agent 工作席/ }));
    const workbenchDrawer = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
    const chain = within(workbenchDrawer).getByRole("region", { name: "执行计划" });

    expect(within(chain).getByText("执行计划")).not.toBeNull();
    expect(within(chain).getByText("3 个步骤")).not.toBeNull();
    expect(within(chain).getByText("许砚 · 实现")).not.toBeNull();
    expect(within(chain).getByText("已完成")).not.toBeNull();
    expect(within(chain).getByText(/engineer finished implementation p/)).not.toBeNull();
    expect(within(chain).getByText("苏澈 · 审查")).not.toBeNull();
    expect(within(chain).getByText("等待确认")).not.toBeNull();
    expect(within(chain).getByText(/reviewer found failing browser pro/)).not.toBeNull();
    expect(within(chain).getByText("谢安 · 汇总")).not.toBeNull();
    expect(within(chain).getByText("等待上游")).not.toBeNull();
    expect(chain.textContent).not.toContain("engineer_step");
    expect(chain.textContent).not.toContain("review_step");
    expect(chain.textContent).not.toContain("依赖");
    expect(chain.textContent).not.toContain("private-token");
    expect(chain.textContent).not.toContain("private output");
  });

  it("summarizes Vibe engineer run posture from real process events", async () => {
    const user = userEvent.setup();
    const postureRunDetail = {
      ...runDetail,
      status: "waiting_approval",
      events: [
        {
          sequence: 1,
          kind: "step.started",
          message: "step.started",
          created_at: conversationCreatedAt,
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: "main_agent_plan",
          action: null,
          decision: null,
          payload: {
            roles: [
              { id: "engineer", role: "工程师", purpose: "execute", logical_model: "deepseek-chat", tools: ["run_safe_command"] },
              { id: "reviewer", role: "审查员", purpose: "review", logical_model: "qwen-max", tools: [] },
            ],
            steps: [
              { id: "engineer_step", agent: "engineer", depends_on: [], final_synthesizer: false, tools: ["run_safe_command"] },
              { id: "reviewer_step", agent: "reviewer", depends_on: ["engineer_step"], final_synthesizer: false, tools: [] },
            ],
          },
        },
        {
          sequence: 2,
          kind: "model.reasoning_delta",
          message: "model.reasoning_delta",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { delta_kind: "reasoning", text_bytes: 128, chunk_index: 1 },
        },
        {
          sequence: 3,
          kind: "tool.started",
          message: "tool.started",
          created_at: "2026-08-07T00:00:02Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { schema_version: 1, status: "running", operation_kind: "terminal", argument_key_count: 1 },
        },
        {
          sequence: 4,
          kind: "tool.failed",
          message: "tool.failed",
          created_at: "2026-08-07T00:00:03Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { schema_version: 1, status: "failed", operation_kind: "terminal", failure_kind: "capability_failed" },
        },
        {
          sequence: 5,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:04Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {},
          artifact: {
            id: "artifact-engineer-log",
            kind: "markdown",
            title: "工程执行日志",
            text: "已记录失败命令的安全摘要。",
          },
        },
        {
          sequence: 6,
          kind: "approval.requested",
          message: "approval.requested",
          created_at: "2026-08-07T00:00:05Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: null,
          action: "retry_terminal",
          decision: null,
          payload: { task: "是否允许重试终端命令" },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = postureRunDetail;
    visibleConversationRuns = [postureRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).queryByRole("status", { name: /任务态势/ })).toBeNull();
    expect(within(stream).queryByRole("status", { name: /Agent 集群/ })).toBeNull();
    expect(within(stream).getByRole("button", { name: /Agent 工作席/ })).not.toBeNull();
    expect(within(stream).queryByRole("region", { name: "故障诊断" })).toBeNull();
    expect(within(stream).queryByRole("region", { name: "执行意图" })).toBeNull();
    await user.click(within(stream).getByRole("button", { name: /Agent 工作席/ }));
    const workbenchDrawer = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
    await openWorkbenchView(user, workbenchDrawer, "真实调度记录");
    expect(within(workbenchDrawer).getByRole("region", { name: "故障诊断" })).not.toBeNull();
    expect(within(workbenchDrawer).getByRole("region", { name: "执行意图" })).not.toBeNull();
  });

  it("surfaces execution intent rows for approvals, retries, and replay safety", async () => {
    const user = userEvent.setup();
    const intentRunDetail = {
      ...runDetail,
      status: "waiting_approval",
      events: [
        {
          sequence: 1,
          kind: "tool.started",
          message: "tool.started",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            status: "running",
            operation_kind: "terminal",
            replay_safe: false,
            command: "cat private-token.txt",
          },
        },
        {
          sequence: 2,
          kind: "tool.failed",
          message: "cat private-token.txt failed with private output",
          created_at: "2026-08-07T00:00:02Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            status: "failed",
            operation_kind: "terminal",
            replay_safe: false,
            failure_kind: "capability_failed",
            stdout: "private output",
          },
        },
        {
          sequence: 3,
          kind: "step.retrying",
          message: "step.retrying",
          created_at: "2026-08-07T00:00:03Z",
          actor: "main_agent",
          participants: ["engineer"],
          tool_name: null,
          step_id: "engineer_step",
          action: "retry_terminal",
          decision: null,
          payload: {
            attempt: 2,
            reason: "fallback_model",
            replay_safe: false,
            feedback: "private output should stay hidden",
          },
        },
        {
          sequence: 4,
          kind: "approval.requested",
          message: "approval.requested",
          created_at: "2026-08-07T00:00:04Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: null,
          approval_id: "approval_retry_terminal",
          action: "retry_terminal",
          decision: null,
          payload: {
            requires_approval: true,
            replay_safe: false,
            task: "是否允许重试终端命令",
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = intentRunDetail;
    visibleConversationRuns = [intentRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const intentRegion = within(workbench).getByRole("region", { name: "执行意图" });

    expect(within(intentRegion).getByText("审批意图")).not.toBeNull();
    expect(within(intentRegion).getByText("重试意图")).not.toBeNull();
    expect(within(intentRegion).getByText("回放意图")).not.toBeNull();
    expect(within(intentRegion).getAllByText("重试终端步骤").length).toBeGreaterThan(0);
    expect(within(intentRegion).queryByText("retry_terminal")).toBeNull();
    expect(within(intentRegion).getAllByText("不可回放").length).toBeGreaterThan(0);
    expect(stream.textContent).not.toContain("private-token");
    expect(stream.textContent).not.toContain("private output");

    expect(within(intentRegion).getAllByText("需要确认").length).toBeGreaterThan(0);
    expect(intentRegion.textContent).not.toContain("private-token");
    expect(intentRegion.textContent).not.toContain("private output");
  });

  it("keeps future repair proposals in intent rows without raw payload leakage", async () => {
    const user = userEvent.setup();
    const repairRunDetail = {
      ...runDetail,
      status: "running",
      events: [
        {
          sequence: 1,
          kind: "self_repair.proposed",
          message: "self_repair.proposed",
          created_at: "2026-08-07T00:00:01Z",
          actor: "main_agent",
          participants: ["engineer"],
          tool_name: null,
          step_id: "engineer_step",
          action: "retry_with_fallback",
          decision: null,
          payload: {
            repair_action: "switch_model",
            failure_kind: "model_timeout",
            requires_approval: true,
            command: "cat private-token.txt",
            output: "private output",
          },
        },
        {
          sequence: 2,
          kind: "repair.started",
          message: "repair.started",
          created_at: "2026-08-07T00:00:02Z",
          actor: null,
          participants: [],
          tool_name: null,
          step_id: null,
          action: null,
          decision: null,
          payload: {
            repair_action: "draft_repair_proposal",
            failure_kind: "runtime_failure",
            status: "running",
            attempt: 1,
            max_attempts: 1,
            requires_approval: true,
            automatic_execution: false,
            command: "cat private-token.txt",
            stdout: "private output",
          },
        },
        {
          sequence: 3,
          kind: "repair.completed",
          message: "repair.completed",
          created_at: "2026-08-07T00:00:03Z",
          actor: null,
          participants: [],
          tool_name: null,
          step_id: null,
          action: null,
          decision: null,
          payload: {
            repair_action: "draft_repair_proposal",
            failure_kind: "runtime_failure",
            status: "completed",
            attempt: 1,
            max_attempts: 1,
            requires_approval: true,
            automatic_execution: false,
            output: "private output",
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = repairRunDetail;
    visibleConversationRuns = [repairRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const intentRegion = within(workbench).getByRole("region", { name: "执行意图" });

    expect(within(intentRegion).getAllByText("修复意图").length).toBeGreaterThanOrEqual(3);
    expect(within(intentRegion).getByText("切换模型后重试")).not.toBeNull();
    expect(within(intentRegion).getAllByText("需要确认").length).toBeGreaterThan(0);
    expect(within(intentRegion).getAllByText("第 1/1 次").length).toBeGreaterThan(0);
    expect(within(intentRegion).getByText("修复已开始")).not.toBeNull();
    expect(within(intentRegion).getByText("修复已完成")).not.toBeNull();
    expect(stream.textContent).not.toContain("switch_model");
    expect(stream.textContent).not.toContain("model_timeout");
    expect(stream.textContent).not.toContain("private-token");
    expect(stream.textContent).not.toContain("private output");

    expect(intentRegion.textContent).not.toContain("switch_model");
    expect(intentRegion.textContent).not.toContain("model_timeout");
    expect(intentRegion.textContent).not.toContain("private-token");
    expect(intentRegion.textContent).not.toContain("private output");
  });

  it("redacts free-text intent reasons and honors false approval flags", async () => {
    const user = userEvent.setup();
    const reasonRunDetail = {
      ...runDetail,
      status: "running",
      events: [
        {
          sequence: 1,
          kind: "step.retrying",
          message: "retry failed: cat private-token.txt printed private output",
          created_at: "2026-08-07T00:00:01Z",
          actor: "main_agent",
          participants: ["engineer"],
          tool_name: null,
          step_id: "engineer_step",
          action: "retry_terminal",
          decision: null,
          payload: {
            attempt: 2,
            reason: "cat private-token.txt printed private output",
            replay_safe: false,
            requires_approval: false,
          },
        },
        {
          sequence: 2,
          kind: "review.completed",
          message: "review.completed",
          created_at: "2026-08-07T00:00:02Z",
          actor: "reviewer",
          participants: [],
          tool_name: null,
          step_id: "review_step",
          action: null,
          decision: null,
          payload: {
            self_repair: false,
            summary: "正常审查完成，不应被归为修复意图。",
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = reasonRunDetail;
    visibleConversationRuns = [reasonRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const intentRegion = within(workbench).getByRole("region", { name: "执行意图" });

    expect(within(intentRegion).getByText("重试意图")).not.toBeNull();
    expect(within(intentRegion).getByText("重试终端步骤")).not.toBeNull();
    expect(within(intentRegion).queryByText("retry_terminal")).toBeNull();
    expect(within(intentRegion).queryByText("需要确认")).toBeNull();
    expect(within(intentRegion).queryByText("修复意图")).toBeNull();
    expect(stream.textContent).not.toContain("private-token");
    expect(stream.textContent).not.toContain("private output");

    await openWorkbenchView(user, workbench, "真实调度记录");
    await user.click(within(workbench).getByRole("button", { name: /reviewer 输出/ }));
    const drawer = await findExpandedProcessRecord();
    expect(drawer.textContent).not.toContain("private-token");
    expect(drawer.textContent).not.toContain("private output");
  });

  it("groups tool lifecycle events by call id with clear failure details", async () => {
    const user = userEvent.setup();
    const lifecycleRunDetail = {
      ...runDetail,
      status: "failed",
      events: [
        {
          sequence: 1,
          kind: "tool.started",
          message: "tool.started",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            schema_version: 1,
            status: "running",
            operation_kind: "terminal",
            argument_key_count: 1,
            argument_bytes: 32,
            command: "cat private-token.txt",
          },
        },
        {
          sequence: 2,
          kind: "tool.failed",
          message: "cat private-token.txt failed with private output",
          created_at: "2026-08-07T00:00:04Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            schema_version: 1,
            status: "failed",
            operation_kind: "terminal",
            failure_kind: "capability_failed",
            exit_code: 1,
            output_bytes: 128,
            stdout: "private output",
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = lifecycleRunDetail;
    visibleConversationRuns = [lifecycleRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const toolCards = within(workbench).getAllByRole("button", { name: /运行终端失败/ });

    expect(toolCards).toHaveLength(1);
    expect(toolCards[0].textContent).toContain("运行终端失败");
    expect(stream.textContent).toContain("能力调用失败");
    expect(stream.textContent).not.toContain("run_safe_command");
    expect(stream.textContent).not.toContain("capability_failed");
    expect(stream.textContent).not.toContain("private-token");
    expect(stream.textContent).not.toContain("private output");

    await user.click(toolCards[0]);
    const drawer = await findExpandedProcessRecord();
    const blockerDetail = await openProcessDetailGroup(user, drawer, "阻塞");
    expect(within(blockerDetail).getByText("状态流")).not.toBeNull();
    expect(within(blockerDetail).getAllByText("开始，失败").length).toBeGreaterThan(0);
    expect(within(blockerDetail).getByText("失败类型")).not.toBeNull();
    expect(within(blockerDetail).getAllByText("能力调用失败").length).toBeGreaterThan(0);
    expect(blockerDetail.textContent).not.toContain("capability_failed");
    expect(within(blockerDetail).getByText("退出码")).not.toBeNull();
    expect(within(blockerDetail).getAllByText("1").length).toBeGreaterThan(0);
    expect(drawer.textContent).not.toContain("private-token");
    expect(drawer.textContent).not.toContain("private output");
    expect(blockerDetail.textContent).not.toContain("private-token");
    expect(blockerDetail.textContent).not.toContain("private output");
  });

  it("keeps wrapped runtime tool failures out of the chat failure summary", async () => {
    const user = userEvent.setup();
    const wrappedFailureRunDetail = {
      ...runDetail,
      status: "failed",
      events: [
        {
          sequence: 1,
          kind: "tool.failed",
          message: "tool.failed",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            status: "failed",
            operation_kind: "terminal",
            failure_kind: "capability_failed",
            exit_code: 1,
            output_bytes: 128,
            stdout: "private output",
          },
        },
        {
          sequence: 2,
          kind: "runtime.failed",
          message: "runtime wrapped: cat private-token.txt failed with private output",
          created_at: "2026-08-07T00:00:02Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: null,
          action: null,
          decision: null,
          payload: {},
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = wrappedFailureRunDetail;
    visibleConversationRuns = [wrappedFailureRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });

    expect(within(stream).getAllByText(/运行终端失败/).length).toBeGreaterThan(0);
    expect(stream.textContent).not.toContain("run_safe_command");
    expect(within(stream).getAllByText(/原始命令和输出已隐藏/).length).toBeGreaterThan(0);
    expect(stream.textContent).not.toContain("private-token");
    expect(stream.textContent).not.toContain("private output");
  });

  it("keeps tool posture counts aligned with payload id lifecycle grouping", async () => {
    const user = userEvent.setup();
    const payloadIdRunDetail = {
      ...runDetail,
      status: "running",
      events: [
        {
          sequence: 1,
          kind: "tool.started",
          message: "tool.started",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { id: "call_payload_only", status: "running", argument_key_count: 1 },
        },
        {
          sequence: 2,
          kind: "tool.completed",
          message: "tool.completed",
          created_at: "2026-08-07T00:00:03Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { id: "call_payload_only", status: "succeeded", exit_code: 0, output_bytes: 64 },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = payloadIdRunDetail;
    visibleConversationRuns = [payloadIdRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");

    expect(within(workbench).getAllByRole("button", { name: /运行终端/ })).toHaveLength(1);
    expect(stream.textContent).not.toContain("run_safe_command");
    expect(within(stream).queryByRole("status", { name: /任务态势/ })).toBeNull();
  });

  it("does not double-count artifacts already attached to process events", async () => {
    const user = userEvent.setup();
    const artifactCountRunDetail = {
      ...runDetail,
      status: "completed",
      events: [
        {
          sequence: 1,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {},
        },
      ],
      artifacts: [
        {
          id: "artifact-engineer-log",
          kind: "markdown",
          title: "工程执行日志",
          text: "工程执行日志正文",
        },
      ],
    };
    visibleRunDetail = artifactCountRunDetail;
    visibleConversationRuns = [artifactCountRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });

    expect(within(stream).queryByRole("status", { name: /任务态势/ })).toBeNull();
    expect(within(stream).getAllByText(/工程执行日志正文/).length).toBeGreaterThan(0);
  });

  it("shows queued run posture even before process actions arrive", async () => {
    const user = userEvent.setup();
    const queuedRunDetail = {
      ...runDetail,
      status: "queued",
      events: [],
      artifacts: [],
    };
    visibleRunDetail = queuedRunDetail;
    visibleConversationRuns = [queuedRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });

    expect(within(stream).queryByRole("status", { name: /任务态势/ })).toBeNull();
    expect(within(stream).getByText("给我做一个短视频脚本方案。", { selector: ".chat-message.user p" })).not.toBeNull();
  });

  it("keeps later independent runtime failures separate from tool failure wrappers", async () => {
    const user = userEvent.setup();
    const independentFailureRunDetail = {
      ...runDetail,
      status: "failed",
      events: [
        {
          sequence: 1,
          kind: "tool.failed",
          message: "tool.failed",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: { status: "failed", failure_kind: "capability_failed", exit_code: 1, output_bytes: 128 },
        },
        {
          sequence: 2,
          kind: "step.started",
          message: "step.started",
          created_at: "2026-08-07T00:00:02Z",
          actor: "reviewer",
          participants: [],
          tool_name: null,
          step_id: "review_step",
          action: null,
          decision: null,
          payload: { task: "复查上一轮结果" },
        },
        {
          sequence: 3,
          kind: "runtime.failed",
          message: "model gateway failed: independent review model transport failed",
          created_at: "2026-08-07T00:00:04Z",
          actor: "reviewer",
          participants: [],
          tool_name: null,
          step_id: "review_step",
          action: null,
          decision: null,
          payload: {},
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = independentFailureRunDetail;
    visibleConversationRuns = [independentFailureRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });

    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    expect(within(workbench).getByRole("button", { name: /reviewer 失败：model gateway failed/ })).not.toBeNull();
    await openWorkbenchView(user, workbench, "真实调度记录");
    expect(within(workbench).getByRole("region", { name: "故障诊断" })).not.toBeNull();
    expect(within(workbench).getByText("模型链路失败")).not.toBeNull();
    expect(within(stream).queryByRole("status", { name: /任务态势/ })).toBeNull();
  });

  it("separates mixed failure causes into actionable diagnostics", async () => {
    const user = userEvent.setup();
    const diagnosticRunDetail = {
      ...runDetail,
      status: "failed",
      events: [
        {
          sequence: 1,
          kind: "model.started",
          message: "model.started",
          created_at: "2026-08-07T00:00:00Z",
          actor: "reviewer",
          participants: [],
          tool_name: null,
          step_id: "review_step",
          action: null,
          decision: null,
          payload: { logical_model: "qwen-max", provider: "litellm" },
        },
        {
          sequence: 2,
          kind: "tool.failed",
          message: "cat private-token.txt failed with private output",
          created_at: "2026-08-07T00:00:01Z",
          actor: "engineer",
          participants: [],
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {
            operation_kind: "terminal",
            failure_kind: "capability_failed",
            exit_code: 127,
            output_bytes: 256,
            command: "cat private-token.txt",
            stdout: "private output",
          },
        },
        {
          sequence: 3,
          kind: "step.failed",
          message: "terminal command failed with private-token details",
          created_at: "2026-08-07T00:00:02Z",
          actor: "engineer",
          participants: [],
          tool_name: null,
          step_id: "engineer_step",
          action: null,
          decision: null,
          payload: {},
        },
        {
          sequence: 4,
          kind: "runtime.failed",
          message: "model gateway failed: model transport failed (status=401)",
          created_at: "2026-08-07T00:00:03Z",
          actor: "reviewer",
          participants: [],
          tool_name: null,
          step_id: "review_step",
          action: null,
          decision: null,
          payload: { logical_model: "qwen-max", provider: "litellm" },
        },
        {
          sequence: 5,
          kind: "approval.requested",
          message: "approval.requested",
          created_at: "2026-08-07T00:00:04Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: null,
          approval_id: "approval_retry_terminal",
          action: "retry_terminal",
          decision: null,
          payload: { requires_approval: true, replay_safe: false },
        },
      ],
      artifacts: [],
      failure_diagnostics: [
        {
          category: "tool",
          stage: "tool.failed",
          reason: "backend structured tool failure",
          recommendation: "backend tool hint",
          sequence: 2,
          actor: "engineer",
          step_id: "engineer_step",
          tool_name: "run_safe_command",
          tool_call_id: "call_terminal",
          failure_kind: "network_timeout",
          status_code: null,
          logical_model: null,
          approval_id: null,
          action: null,
          wrapped_by: 3,
        },
        {
          category: "model",
          stage: "runtime.failed",
          reason: "backend structured model failure",
          recommendation: "backend model hint",
          sequence: 4,
          actor: "reviewer",
          step_id: "review_step",
          tool_name: null,
          tool_call_id: null,
          failure_kind: null,
          status_code: "401",
          logical_model: "qwen-max",
          approval_id: null,
          action: null,
          wrapped_by: null,
        },
        {
          category: "approval",
          stage: "approval.requested",
          reason: "retry_terminal",
          recommendation: "backend approval hint",
          sequence: 5,
          actor: "main_agent",
          step_id: null,
          tool_name: null,
          tool_call_id: null,
          failure_kind: null,
          status_code: null,
          logical_model: null,
          approval_id: "approval_retry_terminal",
          action: "retry_terminal",
          wrapped_by: null,
        },
      ],
    };
    visibleRunDetail = diagnosticRunDetail;
    visibleConversationRuns = [diagnosticRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const diagnostics = within(workbench).getByRole("region", { name: "故障诊断" });

    expect(within(diagnostics).getByText("工具执行失败")).not.toBeNull();
    expect(within(diagnostics).getByText("模型链路失败")).not.toBeNull();
    expect(within(diagnostics).getByText("等待人工确认")).not.toBeNull();
    expect(within(diagnostics).getByText(/网络超时/)).not.toBeNull();
    expect(diagnostics.textContent).not.toContain("network_timeout");
    expect(within(diagnostics).getByText(/status=401/)).not.toBeNull();
    expect(within(diagnostics).getByText(/检查工具权限、参数和运行环境/)).not.toBeNull();
    expect(within(diagnostics).getByText(/检查模型配置、API Key、上游状态码和限流/)).not.toBeNull();
    expect(stream.textContent).not.toContain("private-token");
    expect(stream.textContent).not.toContain("private output");
  });

  it("keeps later pending approval requests when fallback events reuse an approval id", async () => {
    const user = userEvent.setup();
    const fallbackApprovalRunDetail = {
      ...runDetail,
      status: "waiting_approval",
      events: [
        {
          sequence: 1,
          kind: "approval.requested",
          message: "approval.requested",
          created_at: "2026-08-07T00:00:01Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: null,
          approval_id: "approval_retry",
          action: "retry_terminal",
          decision: null,
          payload: { replay_safe: false },
        },
        {
          sequence: 2,
          kind: "approval.resolved",
          message: "approval.resolved",
          created_at: "2026-08-07T00:00:02Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: null,
          approval_id: "approval_retry",
          action: null,
          decision: "approved",
          payload: {},
        },
        {
          sequence: 3,
          kind: "approval.requested",
          message: "approval.requested",
          created_at: "2026-08-07T00:00:03Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: null,
          approval_id: "approval_retry",
          action: "retry_terminal",
          decision: null,
          payload: { replay_safe: false },
        },
      ],
      artifacts: [],
      failure_diagnostics: [],
    };
    visibleRunDetail = fallbackApprovalRunDetail;
    visibleConversationRuns = [fallbackApprovalRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const diagnostics = within(workbench).getByRole("region", { name: "故障诊断" });

    expect(within(diagnostics).getByText("等待人工确认")).not.toBeNull();
    expect(within(diagnostics).getByText(/审批 approval_retry/)).not.toBeNull();
  });

  it("does not keep resolved approvals in the pending intent state", async () => {
    const user = userEvent.setup();
    const resolvedApprovalRunDetail = {
      ...runDetail,
      status: "running",
      events: [
        {
          sequence: 1,
          kind: "approval.requested",
          message: "approval.requested",
          created_at: "2026-08-07T00:00:01Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: null,
          approval_id: "approval_retry",
          action: "retry_terminal",
          decision: null,
          payload: { replay_safe: false, requires_approval: true },
        },
        {
          sequence: 2,
          kind: "approval.resolved",
          message: "approval.resolved",
          created_at: "2026-08-07T00:00:02Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: null,
          approval_id: "approval_retry",
          action: null,
          decision: "approved",
          payload: {},
        },
      ],
      artifacts: [],
      failure_diagnostics: [],
    };
    visibleRunDetail = resolvedApprovalRunDetail;
    visibleConversationRuns = [resolvedApprovalRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const intentRegion = within(workbench).getByRole("region", { name: "执行意图" });

    expect(within(stream).queryByRole("status", { name: /任务态势/ })).toBeNull();
    expect(within(intentRegion).queryByText("等待确认")).toBeNull();
    expect(within(intentRegion).getByText("确认已处理")).not.toBeNull();
    expect(within(stream).queryByRole("region", { name: "故障诊断" })).toBeNull();
  });

  it("uses ordered artifacts for process rows instead of vague generated-result summaries", async () => {
    const user = userEvent.setup();
    const processRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "model.started",
          message: "model.started",
          created_at: "2026-08-07T00:00:01Z",
          actor: "copywriter",
          participants: [],
          tool_name: null,
          step_id: "copywriting_step",
          action: null,
          decision: null,
          payload: { model: "qwen-max" },
        },
        {
          sequence: 2,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:02Z",
          actor: "copywriter",
          participants: [],
          tool_name: null,
          step_id: "copywriting_step",
          action: null,
          decision: null,
          payload: {},
        },
        {
          sequence: 3,
          kind: "model.started",
          message: "model.started",
          created_at: "2026-08-07T00:00:03Z",
          actor: "director",
          participants: [],
          tool_name: null,
          step_id: "director_step",
          action: null,
          decision: null,
          payload: { model: "deepseek-v4-flash" },
        },
        {
          sequence: 4,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:04Z",
          actor: "director",
          participants: [],
          tool_name: null,
          step_id: "director_step",
          action: null,
          decision: null,
          payload: {},
        },
      ],
      artifacts: [
        {
          id: "artifact-copy",
          kind: "markdown",
          title: "script-draft",
          text: "文案生成输出：中秋活动脚本包含开场、互动和收尾。",
        },
        {
          id: "artifact-director",
          kind: "markdown",
          title: "director-review",
          text: "导演输出：压缩主持人串场，保留抽奖互动。",
        },
      ],
    };
    visibleRunDetail = processRunDetail;
    visibleConversationRuns = [processRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);
    await openWorkbenchView(user, workbench, "真实调度记录");
    const copywriterOutput = within(workbench).getByRole("button", {
      name: /文案生成 输出：文案生成输出：中秋活动脚本包含开场、互动和收尾/,
    });
    const directorOutput = within(workbench).getByRole("button", {
      name: /导演 输出：导演输出：压缩主持人串场，保留抽奖互动/,
    });
    expect(within(stream).queryByRole("button", { name: /完成阶段输出|生成了结果/ })).toBeNull();
    expect(copywriterOutput.compareDocumentPosition(directorOutput) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    await user.click(directorOutput);
    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).getByRole("heading", { name: "证据" })).not.toBeNull();
    expect(within(drawer).getByRole("heading", { name: "产物" })).not.toBeNull();
    const evidenceDetail = await openProcessDetailGroup(user, drawer, "证据");
    expect(within(evidenceDetail).getByText("执行者")).not.toBeNull();
    expect(within(evidenceDetail).getAllByText("导演").length).toBeGreaterThan(0);
    expect(within(evidenceDetail).getByText("调用模型")).not.toBeNull();
    expect(within(evidenceDetail).getByText("deepseek-v4-flash")).not.toBeNull();
    expect(evidenceDetail.isConnected).toBe(true);
    const productDetail = await openProcessDetailGroup(user, drawer, "产物");
    expect(within(productDetail).getByText("输出内容")).not.toBeNull();
    expect(within(productDetail).getByText("导演输出：压缩主持人串场，保留抽奖互动。")).not.toBeNull();
  });

  it("falls back to concrete artifact titles when upstream artifact text is generic", async () => {
    const user = userEvent.setup();
    const processRunDetail = {
      ...runDetail,
      events: [
        {
          sequence: 1,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:02Z",
          actor: "copywriter",
          participants: [],
          tool_name: null,
          step_id: "copywriting_step",
          action: null,
          decision: null,
          payload: {},
          artifact: {
            id: "artifact-generic-copy",
            kind: "markdown",
            title: "中秋活动文案初稿",
            text: "已生成一个可查看的结果或中间产物。",
          },
        },
      ],
      artifacts: [
        {
          id: "artifact-generic-copy",
          kind: "markdown",
          title: "中秋活动文案初稿",
          text: "已生成一个可查看的结果或中间产物。",
        },
      ],
    };
    visibleRunDetail = processRunDetail;
    visibleConversationRuns = [processRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    const outputRow = await openWorkbenchProcessButton(user, stream, /文案生成 输出：中秋活动文案初稿/);
    expect(within(stream).queryByText(/已生成一个可查看的结果或中间产物/)).toBeNull();

    await user.click(outputRow);
    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).getByRole("heading", { name: "产物" })).not.toBeNull();
    expect(within(drawer).getByText("产物标题")).not.toBeNull();
    expect(within(drawer).queryByText(/已生成一个可查看的结果或中间产物/)).toBeNull();
    expect(screen.queryByRole("dialog", { name: "产物详情" })).toBeNull();
    expect(within(drawer).getByRole("region", { name: "产物详情内容" })).not.toBeNull();
    expect(screen.getByText("产物标题")).not.toBeNull();
    expect(screen.getAllByText("中秋活动文案初稿").length).toBeGreaterThan(0);
  });

  it("locks page scrolling while the process drawer is open and closes from the backdrop", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(
      await openWorkbenchProcessButton(user, stream, /文案生成 输出：得到一版可拍摄脚本文案/),
    );

    const drawer = await findExpandedProcessRecord();
    expect(document.body.style.overflow).toBe("hidden");
    expect(document.body.style.touchAction).not.toBe("none");
    expect(document.documentElement.style.overflow).toBe("hidden");

    const backdrop = drawerBackdrop(screen.getByRole("dialog", { name: "Agent 工作席详情" }));
    expect(backdrop.parentElement).toBe(document.body);
    await collapseProcessRecord(user, drawer);
    expect(screen.queryByRole("dialog", { name: "运行过程详情" })).toBeNull();
    const workbench = screen.getByRole("dialog", { name: "Agent 工作席详情" });
    expect(drawerBackdrop(workbench)).toBe(backdrop);
    expect(workbench).not.toBeNull();
    expect(document.body.style.overflow).toBe("hidden");
    expect(document.body.style.touchAction).not.toBe("none");
    expect(document.documentElement.style.overflow).toBe("hidden");

    await user.click(backdrop);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Agent 工作席详情" })).toBeNull());
    expect(document.body.style.overflow).toBe("");
    expect(document.body.style.touchAction).toBe("");
    expect(document.documentElement.style.overflow).toBe("");
  });

  it("closes the single workbench with Escape while a process record is expanded", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(
      await openWorkbenchProcessButton(user, stream, /文案生成 输出：得到一版可拍摄脚本文案/),
    );

    const record = await findExpandedProcessRecord();
    expect(record).not.toBeNull();
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    const workbench = screen.getByRole("dialog", { name: "Agent 工作席详情" });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Agent 工作席详情" })).toBeNull());
    expect(document.body.style.overflow).toBe("");
    expect(document.body.style.touchAction).toBe("");
    expect(document.documentElement.style.overflow).toBe("");
  });

  it("restores existing page scroll styles after closing the process drawer", async () => {
    const user = userEvent.setup();
    document.body.style.overflow = "auto";
    document.body.style.touchAction = "pan-y";
    document.documentElement.style.overflow = "scroll";
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(
      await openWorkbenchProcessButton(user, stream, /文案生成 输出：得到一版可拍摄脚本文案/),
    );

    const drawer = await findExpandedProcessRecord();
    expect(document.body.style.overflow).toBe("hidden");
    expect(document.body.style.touchAction).toBe("pan-y");
    expect(document.documentElement.style.overflow).toBe("hidden");

    await collapseProcessRecord(user, drawer);
    expect(screen.queryByRole("dialog", { name: "运行过程详情" })).toBeNull();
    const workbench = screen.getByRole("dialog", { name: "Agent 工作席详情" });
    expect(workbench).not.toBeNull();
    expect(document.body.style.overflow).toBe("hidden");
    expect(document.body.style.touchAction).toBe("pan-y");
    expect(document.documentElement.style.overflow).toBe("hidden");

    await user.click(within(workbench).getByRole("button", { name: "关闭" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Agent 工作席详情" })).toBeNull());
    expect(document.body.style.overflow).toBe("auto");
    expect(document.body.style.touchAction).toBe("pan-y");
    expect(document.documentElement.style.overflow).toBe("scroll");
  });

  it("keeps detail groups inline and collapses them without another backdrop", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(
      await openWorkbenchProcessButton(user, stream, /文案生成 输出：得到一版可拍摄脚本文案/),
    );

    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).getByText("产物标题")).not.toBeNull();

    const productDetail = await openProcessDetailGroup(user, drawer, "产物");
    expect(within(productDetail).getByText("产物标题")).not.toBeNull();

    expect(document.querySelector(".process-detail-modal-backdrop")).toBeNull();
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    await collapseProcessRecord(user, drawer);
    expect(within(drawer).queryByText("产物标题")).toBeNull();
    expect(screen.getByRole("dialog", { name: "Agent 工作席详情" })).not.toBeNull();
  });

  it("locks page scrolling while the conversation history drawer is open", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "打开项目与会话" }));

    expect(document.body.style.overflow).toBe("hidden");
    expect(document.body.style.touchAction).not.toBe("none");
    expect(document.documentElement.style.overflow).toBe("hidden");

    const backdrop = document.querySelector(".conversation-drawer-backdrop");
    expect(backdrop).not.toBeNull();
    await user.click(backdrop as HTMLElement);

    await waitFor(() => expect(document.body.style.overflow).toBe(""));
    expect(document.body.style.touchAction).toBe("");
    expect(document.documentElement.style.overflow).toBe("");
  });

  it("refreshes expanded inline process content while viewing a terminal run", async () => {
    const user = userEvent.setup();
    const completedRunDetail: RunDetail = {
      ...runDetail,
      status: "completed",
      events: [
        {
          sequence: 1,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:02Z",
          actor: "copywriter",
          participants: [],
          tool_name: null,
          step_id: "copywriting_step",
          action: null,
          decision: null,
          payload: { result: "第一版摘要" },
          artifact: {
            id: "artifact-refresh-copy",
            kind: "markdown",
            title: "刷新测试文案",
            text: "第一版摘要。",
          },
        },
      ],
      artifacts: [
        {
          id: "artifact-refresh-copy",
          kind: "markdown",
          title: "刷新测试文案",
          text: "第一版摘要。",
        },
      ],
    };
    visibleRunDetail = completedRunDetail;
    visibleConversationRuns = [completedRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(await openWorkbenchProcessButton(user, stream, /文案生成 输出：第一版摘要/));
    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).getByRole("heading", { name: "产物" })).not.toBeNull();
    expect(within(drawer).getAllByText("第一版摘要。").length).toBeGreaterThan(0);

    const refreshedRunDetail: RunDetail = {
      ...completedRunDetail,
      events: [
        {
          ...completedRunDetail.events[0],
          payload: { result: "第二版摘要，后台已刷新" },
          artifact: {
            id: "artifact-refresh-copy",
            kind: "markdown",
            title: "刷新测试文案",
            text: "第二版摘要，后台已刷新。",
          },
        },
      ],
      artifacts: [
        {
          id: "artifact-refresh-copy",
          kind: "markdown",
          title: "刷新测试文案",
          text: "第二版摘要，后台已刷新。",
        },
      ],
    };
    visibleRunDetail = refreshedRunDetail;
    visibleConversationRuns = [refreshedRunDetail];

    await waitFor(
      () => expect(within(drawer).getAllByText(/第二版摘要，后台已刷新/)[0]).not.toBeNull(),
      { timeout: 2500 },
    );
  });

  it("keeps the agent workbench open when collapsing an inline process record", async () => {
    const user = userEvent.setup();
    const initialRunDetail: RunDetail = {
      ...runDetail,
      status: "running",
      events: [
        {
          sequence: 1,
          kind: "step.started",
          message: "main_agent_plan",
          created_at: "2026-08-07T00:00:01Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: "main_agent_plan",
          action: null,
          decision: null,
          payload: {
            roles: [
              {
                id: "copywriter",
                role: "文案生成",
                logical_model: "qwen-max",
                summary: "负责活动主题与宣传文案。",
              },
            ],
            steps: [
              {
                id: "copywriting_step",
                agent: "copywriter",
                task: "输出活动文案。",
              },
            ],
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = initialRunDetail;
    visibleConversationRuns = [initialRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(within(stream).getByRole("button", { name: /Agent 工作席 1 个 Agent/ }));
    const workbenchDrawer = await screen.findByRole("dialog", { name: "Agent 工作席详情" });

    await openWorkbenchView(user, workbenchDrawer, "真实调度记录");
    await user.click(within(workbenchDrawer).getByRole("button", { name: /调度判断 主 Agent|主 Agent 接收任务：main_agent_plan/ }));
    const processDrawer = await findExpandedProcessRecord();

    await collapseProcessRecord(user, processDrawer);

    await waitFor(() => expect(screen.queryByRole("dialog", { name: "运行过程详情" })).toBeNull());
    expect(screen.getByRole("dialog", { name: "Agent 工作席详情" })).not.toBeNull();
    await user.click(within(workbenchDrawer).getByRole("button", { name: "关闭" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Agent 工作席详情" })).toBeNull());
  });

  it("refreshes newly recruited agents without a manual page reload", async () => {
    const user = userEvent.setup();
    const initialRunDetail: RunDetail = {
      ...runDetail,
      status: "running",
      events: [
        {
          sequence: 1,
          kind: "step.started",
          message: "main_agent_plan",
          created_at: "2026-08-07T00:00:01Z",
          actor: "main_agent",
          participants: [],
          tool_name: null,
          step_id: "main_agent_plan",
          action: null,
          decision: null,
          payload: {
            roles: [
              {
                id: "copywriter",
                role: "文案生成",
                logical_model: "qwen-max",
                summary: "负责活动主题与宣传文案。",
              },
            ],
            steps: [
              {
                id: "copywriting_step",
                agent: "copywriter",
                task: "输出活动文案。",
              },
            ],
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = initialRunDetail;
    visibleConversationRuns = [initialRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(within(stream).getByRole("button", { name: /Agent 工作席 1 个 Agent/ }));
    const workbenchDrawer = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
    await waitFor(() => expect(within(workbenchDrawer).getAllByText("费曼 · 文案").length).toBeGreaterThan(0));
    expect(within(workbenchDrawer).queryByText("黎初 · 导演")).toBeNull();

    await openWorkbenchView(user, workbenchDrawer, "真实调度记录");
    await user.click(within(workbenchDrawer).getByRole("button", { name: /调度判断 主 Agent|主 Agent 接收任务：main_agent_plan/ }));
    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).queryByText("导演")).toBeNull();

    const refreshedRunDetail: RunDetail = {
      ...initialRunDetail,
      events: [
        ...initialRunDetail.events,
        {
          ...initialRunDetail.events[0],
          sequence: 2,
          created_at: "2026-08-07T00:00:02Z",
          payload: {
            roles: [
              ...(initialRunDetail.events[0].payload.roles as Array<Record<string, string>>),
              {
                id: "director",
                role: "导演",
                logical_model: "deepseek-v4-flash",
                summary: "负责审查活动动线与现场节奏。",
              },
            ],
            steps: [
              ...(initialRunDetail.events[0].payload.steps as Array<Record<string, string>>),
              {
                id: "director_review",
                agent: "director",
                task: "审查活动动线。",
              },
            ],
          },
        },
      ],
    };
    visibleRunDetail = refreshedRunDetail;
    visibleConversationRuns = [refreshedRunDetail];

    await waitFor(() => expect(within(workbenchDrawer).getAllByRole("button", {
      name: /主 Agent 接收任务：main_agent_plan/,
    })).toHaveLength(2), { timeout: 2500 });
    expect(within(drawer).queryByText("黎初 · 导演")).toBeNull();
    await collapseProcessRecord(user, drawer);
    await openWorkbenchView(user, workbenchDrawer, "摘要");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "运行过程详情" })).toBeNull());
    await waitFor(() => expect(screen.getByRole("button", { name: /Agent 工作席 2 个 Agent/ })).not.toBeNull());
    const refreshedWorkbenchDrawer = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
    await waitFor(() => expect(within(refreshedWorkbenchDrawer).getAllByText("黎初 · 导演").length).toBeGreaterThan(0), {
      timeout: 2500,
    });
    const directorCard = await waitFor(() => {
      const card = Array.from(refreshedWorkbenchDrawer.querySelectorAll(".agent-workbench-agent-card")).find((candidate) =>
        candidate.textContent?.includes("负责审查活动动线"),
      );
      expect(card).not.toBeUndefined();
      return card;
    });
    expect(directorCard?.textContent).toContain("deepseek-v4-flash");
    expect(directorCard?.textContent).toContain("负责审查活动动线");
  });

  it("keeps saved agents out of the run configuration because the main agent owns role selection", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await openRunConfig(user);
    expect(screen.queryByText("测试工程师（qa-engineer）")).toBeNull();
    expect(screen.queryByRole("group", { name: "角色池" })).toBeNull();
  });

  it("refreshes new process cards while a different process detail drawer stays open", async () => {
    const user = userEvent.setup();
    const initialRunDetail: RunDetail = {
      ...runDetail,
      status: "running",
      events: [
        {
          sequence: 1,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:01Z",
          actor: "copywriter",
          participants: [],
          tool_name: "artifact_writer",
          step_id: "write-script",
          action: null,
          decision: null,
          payload: { result: "第一张过程卡" },
          artifact: {
            id: "artifact-card-one",
            kind: "markdown",
            title: "第一张过程卡",
            text: "第一张过程卡正文。",
          },
        },
      ],
      artifacts: [],
    };
    visibleRunDetail = initialRunDetail;
    visibleConversationRuns = [initialRunDetail];

    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(await openWorkbenchProcessButton(user, stream, /文案生成 输出：第一张过程卡/));
    const drawer = await findExpandedProcessRecord();
    expect(within(drawer).getAllByText("第一张过程卡").length).toBeGreaterThan(0);
    expect(within(stream).queryByRole("button", { name: /导演 输出：第二张过程卡/ })).toBeNull();

    const refreshedRunDetail: RunDetail = {
      ...initialRunDetail,
      events: [
        ...initialRunDetail.events,
        {
          sequence: 2,
          kind: "artifact.created",
          message: "artifact.created",
          created_at: "2026-08-07T00:00:02Z",
          actor: "director",
          participants: [],
          tool_name: "artifact_writer",
          step_id: "director-review",
          action: null,
          decision: null,
          payload: { result: "第二张过程卡" },
          artifact: {
            id: "artifact-card-two",
            kind: "markdown",
            title: "第二张过程卡",
            text: "第二张过程卡正文。",
          },
        },
      ],
    };
    visibleRunDetail = refreshedRunDetail;
    visibleConversationRuns = [refreshedRunDetail];

    await waitFor(async () => {
      await user.click(within(stream).getByRole("button", { name: /Agent 工作席/ }));
      const refreshedWorkbench = await screen.findByRole("dialog", { name: "Agent 工作席详情" });
      await openWorkbenchView(user, refreshedWorkbench, "真实调度记录");
      expect(within(refreshedWorkbench).getByRole("button", { name: /导演 输出：第二张过程卡/ })).not.toBeNull();
    }, { timeout: 2500 });
    expect(within(drawer).getByText("文案生成 输出：第一张过程卡")).not.toBeNull();
    expect(within(drawer).queryByText("导演 输出：第二张过程卡")).toBeNull();
  });

  it("shows localized process summaries with participating roles instead of raw event codes", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    await user.click(await openWorkbenchProcessButton(user, stream, /讨论结束：记录摘录/));
    const drawer = await findExpandedProcessRecord();

    expect(within(drawer).getByRole("heading", { name: "证据" })).not.toBeNull();
    expect(within(drawer).getByText("讨论记录摘录")).not.toBeNull();
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    expect(within(drawer).queryByText(/生成了结果/)).toBeNull();
    expect(within(drawer).getAllByText(/多角色完成讨论/).length).toBeGreaterThan(0);
    expect(within(drawer).getByText("讨论记录摘录")).not.toBeNull();
    expect(within(drawer).getAllByText(/采用可拍摄性最高的方案/).length).toBeGreaterThan(0);
    const conclusionDetail = drawer;
    expect(conclusionDetail.isConnected).toBe(true);
    const activityDetail = drawer;
    expect(within(activityDetail).getByText("附带记录（来源未核实）· 导演")).not.toBeNull();
    expect(within(activityDetail).getAllByText("导演认为要优先可拍摄性。").length).toBeGreaterThan(0);
    expect(within(activityDetail).getAllByText("文案建议强化开头钩子。").length).toBeGreaterThan(0);
    expect(within(activityDetail).getAllByText("剪辑师建议三段式节奏。").length).toBeGreaterThan(0);
    expect(activityDetail.isConnected).toBe(true);
    const decisionDetail = await openProcessDetailGroup(user, drawer, "决策");
    expect(within(decisionDetail).getAllByText("主 Agent 选择可拍摄性最高且风险最低的方案。").length).toBeGreaterThan(0);
    expect(decisionDetail.isConnected).toBe(true);
    const evidenceDetail = await openProcessDetailGroup(user, drawer, "证据");
    expect(within(evidenceDetail).getAllByText("执行者").length).toBeGreaterThan(0);
    expect(within(evidenceDetail).getByText("参与者")).not.toBeNull();
    expect(within(evidenceDetail).getByText("导演、文案生成、剪辑师")).not.toBeNull();
    expect(within(drawer).queryByText("artifact.created")).toBeNull();
  });

  it("keeps progress in summary and ordered actual events in genuine records", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));

    const stream = screen.getByRole("region", { name: "主对话内容" });
    const workbench = await openAgentWorkbench(user, stream);

    expect(within(workbench).getAllByRole("tab")).toHaveLength(2);
    expect(within(workbench).getByRole("tab", { name: "摘要" }).getAttribute("aria-selected")).toBe("true");
    expect(within(workbench).getByRole("region", { name: "进展摘要" })).not.toBeNull();
    expect(within(workbench).getByText("未生成会议纪要")).not.toBeNull();
    expect(within(workbench).queryByRole("button", { name: /文案生成 输出/ })).toBeNull();

    await openWorkbenchView(user, workbench, "真实调度记录");
    expect(within(workbench).getByRole("button", { name: /文案生成 输出/ })).not.toBeNull();
    expect(within(workbench).getByRole("button", { name: /讨论结束：记录摘录/ })).not.toBeNull();
    expect(within(workbench).queryByRole("region", { name: "进展摘要" })).toBeNull();
  });


  it("opens project and conversation management as a right drawer", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    const shell = document.querySelector(".app-shell");
    const chatConsole = document.querySelector(".chat-console");

    await user.click(screen.getByRole("button", { name: "打开导航栏" }));
    expect(shell?.className).toContain("mobile-nav-open");

    const historyTrigger = screen.getByRole("button", { name: "打开项目与会话" });
    expect(historyTrigger.className).toContain("mobile-nav-trigger");
    expect(historyTrigger.className).toContain("conversation-drawer-trigger");

    await user.click(historyTrigger);
    expect(shell?.className).not.toContain("mobile-nav-open");
    expect(chatConsole?.className).toContain("history-drawer-open");
    expect(screen.getByRole("navigation", { name: "项目与会话管理" })).not.toBeNull();
    expect(screen.getByRole("heading", { name: "项目与会话" })).not.toBeNull();
    expect(screen.getByRole("button", { name: "创建项目" })).not.toBeNull();
    expect(screen.getByRole("button", { name: "在默认项目中新建会话" })).not.toBeNull();
    expect(screen.getByRole("button", { name: "进入项目 默认项目" })).not.toBeNull();
    expect(screen.queryByRole("button", { name: conversationOpenButtonName })).toBeNull();
    expect(screen.queryByText("全选当前结果")).toBeNull();
    expect(screen.queryByText("22222222")).toBeNull();
    expect(screen.getAllByRole("button", { name: "关闭项目与会话" }).length).toBeGreaterThan(0);

    await user.click(screen.getByRole("button", { name: "打开导航栏" }));
    expect(chatConsole?.className).not.toContain("history-drawer-open");
  });

  it("opens a project detail level before showing that project's conversations", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "打开项目与会话" }));
    const manager = screen.getByRole("navigation", { name: "项目与会话管理" });

    expect(within(manager).queryByRole("button", { name: conversationOpenButtonName })).toBeNull();
    await user.click(within(manager).getByRole("button", { name: "进入项目 默认项目" }));

    const projectDetail = within(manager).getByRole("region", { name: "项目详情 默认项目" });
    expect(within(projectDetail).getByText("default")).not.toBeNull();
    expect(within(projectDetail).getByRole("button", { name: "返回项目列表" })).not.toBeNull();
    expect(within(manager).getByRole("button", { name: conversationOpenButtonName })).not.toBeNull();
    expect(within(manager).queryByRole("button", { name: "进入项目 默认项目" })).toBeNull();

    await user.click(within(projectDetail).getByRole("button", { name: "返回项目列表" }));
    expect(within(manager).getByRole("button", { name: "进入项目 默认项目" })).not.toBeNull();
    expect(within(manager).queryByRole("button", { name: conversationOpenButtonName })).toBeNull();
  });

  it("opens a project's conversation content from the project detail level", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "打开项目与会话" }));
    const manager = screen.getByRole("navigation", { name: "项目与会话管理" });
    await user.click(within(manager).getByRole("button", { name: "进入项目 默认项目" }));
    await user.click(within(manager).getByRole("button", { name: conversationOpenButtonName }));

    expect(screen.getByRole("button", { name: "打开项目与会话" })).not.toBeNull();
    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(
      await within(stream).findByText("给我做一个短视频脚本方案。", {
        selector: ".chat-message.user p",
      }),
    ).not.toBeNull();
  });

  it("keeps the project plus button scoped to new conversation creation", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "打开项目与会话" }));
    const manager = screen.getByRole("navigation", { name: "项目与会话管理" });
    await user.click(within(manager).getByRole("button", { name: "在默认项目中新建会话" }));

    const dialog = await screen.findByRole("dialog", { name: "新建会话" });
    await user.click(within(dialog).getByRole("button", { name: "关闭新建会话" }));
    await user.click(screen.getByRole("button", { name: "打开项目与会话" }));
    expect(within(manager).getByRole("button", { name: "进入项目 默认项目" })).not.toBeNull();
    expect(within(manager).queryByRole("region", { name: "项目详情 默认项目" })).toBeNull();
  });

  it("starts on a neutral new conversation instead of restoring the latest conversation", async () => {
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(screen.getByText("会话：新会话")).not.toBeNull();
    expect(screen.queryByText("会话：短视频脚本方案")).toBeNull();
  });

  it("prompts for a new conversation when only archived history remains", async () => {
    visibleConversationMetadata = {
      ...visibleConversationMetadata,
      archived_at: "2026-09-26T08:00:00Z",
    };
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("dialog", { name: "新建会话" })).not.toBeNull();
    expect(screen.getByText("会话：新会话")).not.toBeNull();
  });

  it("chooses a project workspace from a platform-aware server directory dialog", async () => {
    const user = userEvent.setup();
    visibleWorkspaceDirectories = {
      project_id: "browser-tools",
      platform: "windows",
      separator: "\\",
      configured_root: "D:\\AgentHub\\workspaces",
      logical_root: "33333333-3333-4333-8333-333333333333\\projects\\browser-tools\\sessions",
      directories: ["main", "plugin"],
      native_picker_available: true,
      unavailable_reason: null,
    };
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "打开项目与会话" }));
    await user.click(screen.getByRole("button", { name: "创建项目" }));
    const projectDialog = screen.getByRole("dialog", { name: "新建项目工作区" });
    await user.type(within(projectDialog).getByLabelText("项目名称"), "浏览器工具");
    await user.type(within(projectDialog).getByLabelText("项目 ID"), "browser-tools");
    await user.click(within(projectDialog).getByRole("button", { name: "选择项目工作目录" }));

    const directoryDialog = await screen.findByRole("dialog", { name: "选择项目工作目录" });
    expect(within(directoryDialog).getByText("Windows 本机")).not.toBeNull();
    expect(within(directoryDialog).getByText(/D:\\AgentHub\\workspaces/)).not.toBeNull();
    await user.click(within(directoryDialog).getByRole("button", { name: "打开 Explorer 选择目录" }));
    await waitFor(() =>
      expect(requests.some((request) => request.path.endsWith("/directories/select-native") && request.method === "POST")).toBe(true),
    );
    expect((within(projectDialog).getByLabelText("共享工作区名称") as HTMLInputElement).value).toBe("plugin");
  });

  it("uses a temporary server workspace selected in run settings", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await openRunConfig(user);
    await expandRunConfigDetails(user);
    const settingsDialog = screen.getByRole("dialog", { name: "本次运行设置" });
    expect((within(settingsDialog).getByLabelText("执行环境") as HTMLSelectElement).value).toBe("systemd");
    await user.click(within(settingsDialog).getByRole("button", { name: "选择本次工作目录" }));
    const directoryDialog = await screen.findByRole("dialog", { name: "选择本次工作目录" });
    expect(within(directoryDialog).getByText("Linux 服务器")).not.toBeNull();
    await user.click(within(directoryDialog).getByRole("button", { name: "选择目录 scratch" }));
    await user.click(within(settingsDialog).getByRole("button", { name: "关闭运行设置" }));

    await user.type(screen.getByRole("textbox", { name: "消息" }), "使用临时目录执行");
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(requests.find((request) => request.path === "/api/v1/runs")).toBeTruthy());
    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      body: { workspace_session_id: "scratch", execution_backend: "systemd" },
    });

    await user.type(screen.getByRole("textbox", { name: "消息" }), "第二次恢复默认目录");
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(requests.filter((request) => request.path === "/api/v1/runs")).toHaveLength(2));
    expect(requests.filter((request) => request.path === "/api/v1/runs").at(-1)).toMatchObject({
      body: { workspace_session_id: "conv-previous", execution_backend: "systemd" },
    });
  });

  describe("explicit managed workspace input", () => {
    async function configureInput(user: ReturnType<typeof userEvent.setup>, paths?: string) {
      await openRunConfig(user);
      await expandRunConfigDetails(user);
      await user.click(screen.getByRole("button", { name: "当前工作区" }));
      const input = screen.getByLabelText("允许修改路径（每行一项）");
      expect((input as HTMLTextAreaElement).value).toBe("");
      if (paths) await user.type(input, paths);
    }

    async function closeAndSend(user: ReturnType<typeof userEvent.setup>, busy = false) {
      await user.click(screen.getByRole("button", { name: "关闭运行设置" }));
      await user.type(screen.getByRole("textbox", { name: "消息" }), "修改已有项目");
      await user.click(screen.getByRole("button", { name: busy ? "排队" : "发送" }));
    }

    const submittedRequests = () => requests.filter((request) => request.method === "POST" &&
      (request.path === "/api/v1/runs" || request.path.endsWith("/queue")));

    it("keeps the managed path textarea readable like other run settings inputs", async () => {
      const stylesheet = document.createElement("style");
      stylesheet.textContent = readFileSync("src/styles.css", "utf8");
      document.head.append(stylesheet);
      try {
        const user = userEvent.setup();
        render(<TestApp initialPath="/?conversation=conv-previous" />);
        await screen.findByText("会话：短视频脚本方案");
        await configureInput(user);
        const textarea = screen.getByLabelText("允许修改路径（每行一项）");
        const reference = getComputedStyle(screen.getByLabelText("参考方案"));
        const expectReadable = () => {
          const style = getComputedStyle(textarea);
          expect(style.backgroundColor).toBe(reference.backgroundColor);
          expect(style.color).toBe(reference.color);
        };
        expectReadable();
        await user.type(textarea, "web/components/Widget.tsx");
        expectReadable();
        await user.tab();
        expectReadable();
      } finally {
        stylesheet.remove();
      }
    });

    it.each([false, true])("blocks a mismatched managed workspace without changing legacy overrides (busy=%s)", async (busy) => {
      if (busy) {
        visibleRunListItems = [runListItem];
        visibleConversationRuns = [runDetail];
        visibleRunDetail = runDetail;
      }
      const user = userEvent.setup();
      const view = render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      await openRunConfig(user);
      await expandRunConfigDetails(user);
      await user.click(screen.getByRole("button", { name: "选择本次工作目录" }));
      const picker = await screen.findByRole("dialog", { name: "选择本次工作目录" });
      await user.click(within(picker).getByRole("button", { name: "选择目录 scratch" }));
      await user.click(screen.getByRole("button", { name: "当前工作区" }));
      await user.type(screen.getByLabelText("允许修改路径（每行一项）"), "web/components/Widget.tsx");
      expect(screen.getByRole("alert").textContent).toBe("当前工作区输入必须使用当前会话工作区。");
      await user.click(screen.getByRole("button", { name: "关闭运行设置" }));
      await user.type(screen.getByRole("textbox", { name: "消息" }), "只修改已选工作区");
      expect((screen.getByRole("button", { name: busy ? "排队" : "发送" }) as HTMLButtonElement).disabled).toBe(true);
      fireEvent.submit(view.container.querySelector(".chat-composer") as HTMLFormElement);
      expect(submittedRequests()).toHaveLength(0);

      await openRunConfig(user);
      await expandRunConfigDetails(user);
      await user.click(screen.getByRole("button", { name: "新建" }));
      await user.click(screen.getByRole("button", { name: "关闭运行设置" }));
      await user.click(screen.getByRole("button", { name: busy ? "排队" : "发送" }));
      await waitFor(() => expect(submittedRequests()).toHaveLength(1));
      expect(submittedRequests()[0].body).toMatchObject({ workspace_session_id: "scratch" });
      expect(submittedRequests()[0].body).not.toHaveProperty("project_input");
    });

    it.each([false, true])("sends only explicitly entered paths through the real request (busy=%s)", async (busy) => {
      if (busy) {
        visibleRunListItems = [runListItem];
        visibleConversationRuns = [runDetail];
        visibleRunDetail = runDetail;
      }
      const user = userEvent.setup();
      render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      await configureInput(user, "web/components\nlib/feature.ts");
      await closeAndSend(user, busy);

      await waitFor(() => expect(submittedRequests()).toHaveLength(1));
      expect(submittedRequests()[0]).toMatchObject({
        path: busy ? "/api/v1/admin/conversations/conv-previous/queue" : "/api/v1/runs",
        body: {
          project_id: "default", workspace_session_id: "conv-previous",
          sandbox_profile: "workspace_write", execution_backend: "systemd",
          project_input: { schema_version: 1, kind: "managed_workspace", editable_paths: ["web/components", "lib/feature.ts"] },
        },
      });
    });

    it.each([false, true])("omits project_input for legacy requests even when the prompt asks for source edits (busy=%s)", async (busy) => {
      if (busy) {
        visibleRunListItems = [runListItem];
        visibleConversationRuns = [runDetail];
        visibleRunDetail = runDetail;
      }
      const user = userEvent.setup();
      render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      await user.type(screen.getByRole("textbox", { name: "消息" }), "修改当前工作区 src 的所有文件");
      await user.click(screen.getByRole("button", { name: busy ? "排队" : "发送" }));
      await waitFor(() => expect(submittedRequests()).toHaveLength(1));
      expect(submittedRequests()[0].body).not.toHaveProperty("project_input");
    });

    it.each(["empty", "docker", "read_only", "unavailable", "missing_project", "missing_session"].flatMap((invalid) =>
      [false, true].map((busy) => [invalid, busy] as const),
    ))("blocks managed workspace submission with %s (busy=%s)", async (invalid, busy) => {
      if (busy) {
        visibleRunListItems = [runListItem];
        visibleConversationRuns = [runDetail];
        visibleRunDetail = runDetail;
      }
      if (invalid === "unavailable") visibleExecutionBackends = executionBackends.map((item) => ({ ...item, available: false }));
      if (invalid === "missing_project") visibleConversationMetadata = { ...visibleConversationMetadata, project_id: "" };
      if (invalid === "missing_session") visibleConversationMetadata = { ...visibleConversationMetadata, workspace_path: "" };
      if (invalid === "read_only") visibleSettings = { ...settings, supported_permission_modes: ["default", "read_only"] };
      const user = userEvent.setup();
      const view = render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      await configureInput(user, invalid === "empty" ? "   \n  " : "web/components");
      if (invalid === "docker") await user.selectOptions(screen.getByLabelText("执行环境"), "docker");
      await user.click(screen.getByRole("button", { name: "关闭运行设置" }));
      if (invalid === "read_only") {
        await user.click(screen.getByRole("button", { name: /沙箱权限/ }));
        await user.click(within(screen.getByRole("menu", { name: "沙箱权限" })).getByRole("menuitemradio", { name: /^只读/ }));
      }
      await user.type(screen.getByRole("textbox", { name: "消息" }), "修改项目");
      expect((screen.getByRole("button", { name: busy ? "排队" : "发送" }) as HTMLButtonElement).disabled).toBe(true);
      fireEvent.submit(view.container.querySelector(".chat-composer") as HTMLFormElement);
      expect(submittedRequests()).toHaveLength(0);
    });

    it("clears paths when switching back to new input and preserves legacy behavior", async () => {
      const user = userEvent.setup();
      render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      await configureInput(user, "web/components");
      await user.click(screen.getByRole("button", { name: "新建" }));
      await user.click(screen.getByRole("button", { name: "当前工作区" }));
      expect((screen.getByLabelText("允许修改路径（每行一项）") as HTMLTextAreaElement).value).toBe("");
      await user.click(screen.getByRole("button", { name: "新建" }));
      await closeAndSend(user);
      await waitFor(() => expect(submittedRequests()).toHaveLength(1));
      expect(submittedRequests()[0].body).not.toHaveProperty("project_input");
    });

    it("resets authorization when selecting another workspace and does not restore it on return", async () => {
      const user = userEvent.setup();
      render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      await configureInput(user, "web/components");
      for (const directory of ["scratch", "conv-previous"]) {
        await user.click(screen.getByRole("button", { name: "选择本次工作目录" }));
        const picker = await screen.findByRole("dialog", { name: "选择本次工作目录" });
        await user.click(within(picker).getByRole("button", { name: `选择目录 ${directory}` }));
        expect(screen.getByRole("button", { name: "新建" }).getAttribute("aria-pressed")).toBe("true");
        expect(screen.queryByLabelText("允许修改路径（每行一项）")).toBeNull();
      }
      await closeAndSend(user);
      await waitFor(() => expect(submittedRequests()).toHaveLength(1));
      expect(submittedRequests()[0].body).not.toHaveProperty("project_input");
    });

    it.each(["session", "project"])("resets authorization when switching %s through the real setup UI", async (scope) => {
      const user = userEvent.setup();
      render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      await configureInput(user, "web/components");
      await user.click(screen.getByRole("button", { name: "关闭运行设置" }));
      if (scope === "project") {
        const project = await openNewProjectDialog(user);
        await user.type(within(project).getByLabelText("项目 ID"), "another-project");
        await user.type(within(project).getByLabelText("项目名称"), "另一个项目");
        await user.click(within(project).getByRole("button", { name: "创建项目" }));
      } else {
        await openNewConversationDialog(user);
      }
      const conversation = await screen.findByRole("dialog", { name: "新建会话" });
      await user.click(within(conversation).getByRole("button", { name: "创建会话" }));
      await openRunConfig(user);
      await expandRunConfigDetails(user);
      expect(screen.getByRole("button", { name: "新建" }).getAttribute("aria-pressed")).toBe("true");
      expect(screen.queryByLabelText("允许修改路径（每行一项）")).toBeNull();
      await closeAndSend(user);
      await waitFor(() => expect(submittedRequests()).toHaveLength(1));
      expect(submittedRequests()[0].body).not.toHaveProperty("project_input");
    });

    it.each(["retry", "cancel"])("does not broaden explicitly entered paths after %s", async (action) => {
      if (action === "cancel") {
        visibleRunListItems = [runListItem];
        visibleConversationRuns = [runDetail];
        visibleRunDetail = runDetail;
      }
      const user = userEvent.setup();
      render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      await configureInput(user, "web/components/Widget.tsx");
      await user.click(screen.getByRole("button", { name: "关闭运行设置" }));
      if (action === "cancel") {
        await user.click(screen.getByRole("button", { name: "停止生成" }));
        await waitFor(() => expect(screen.queryByRole("button", { name: "停止生成" })).toBeNull());
      }
      await user.type(screen.getByRole("textbox", { name: "消息" }), action === "retry" ? "/retry" : "继续修改");
      await user.click(screen.getByRole("button", { name: "发送" }));
      await waitFor(() => expect(submittedRequests()).toHaveLength(1));
      expect(submittedRequests()[0].body).toMatchObject({
        project_input: { editable_paths: ["web/components/Widget.tsx"] },
      });
    });

    it("does not replay a rejected queue request with a different workspace authorization", async () => {
      visibleRunListItems = [runListItem];
      visibleConversationRuns = [runDetail];
      visibleRunDetail = runDetail;
      let resolveQueue!: (response: Response) => void;
      const pending = new Promise<Response>((resolve) => { resolveQueue = resolve; });
      const originalFetch = vi.mocked(fetch).getMockImplementation()!;
      vi.mocked(fetch).mockImplementation((input, init) => {
        if (String(input).endsWith("/conv-previous/queue") && init?.method === "POST") return pending;
        return originalFetch(input, init);
      });
      const user = userEvent.setup();
      render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      await configureInput(user, "web/components/Widget.tsx");
      await closeAndSend(user, true);
      await openRunConfig(user);
      await expandRunConfigDetails(user);
      await user.click(screen.getByRole("button", { name: "新建" }));
      resolveQueue(jsonResponse({ error: { code: "conversation_not_active", message: "not active" } }, { status: 409 }));
      await screen.findByText("工作区授权已变更，请重新发送消息。");
      expect(requests.some((request) => request.path === "/api/v1/runs" && request.method === "POST")).toBe(false);
    });
  });

  it("keeps one new-conversation entry and collects project metadata before creating", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(screen.queryByRole("button", { name: "新建对话" })).toBeNull();
    await openProjectConversationManager(user);
    expect(screen.getAllByRole("button", { name: /在.+中新建会话/ })).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: "创建项目" }));
    const projectDialog = screen.getByRole("dialog", { name: "新建项目工作区" });
    expect(within(projectDialog).queryByLabelText("会话标题")).toBeNull();
    await user.type(within(projectDialog).getByLabelText("项目名称"), "浏览器工具");
    await user.type(within(projectDialog).getByLabelText("项目 ID"), "browser-tools");
    await user.clear(within(projectDialog).getByLabelText("共享工作区名称"));
    await user.type(within(projectDialog).getByLabelText("共享工作区名称"), "plugin");
    await user.click(within(projectDialog).getByRole("button", { name: "创建项目" }));
    const dialog = screen.getByRole("dialog", { name: "新建会话" });
    expect(within(dialog).queryByLabelText("共享工作区名称")).toBeNull();
    await user.type(within(dialog).getByLabelText("会话标题"), "浏览器插件开发");
    expect((within(dialog).getByLabelText("所属项目") as HTMLSelectElement).value).toBe("browser-tools");
    await user.click(within(dialog).getByRole("button", { name: "创建会话" }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/conversations" && request.method === "POST")).toMatchObject({
        body: {
          title: "浏览器插件开发",
          project_id: "browser-tools",
          project_label: "浏览器工具",
          workspace_path: "plugin",
        },
      }),
    );
    expect(screen.queryByRole("dialog", { name: "新建会话" })).toBeNull();
    expect(screen.getByText("会话：浏览器插件开发")).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "打开项目与会话" }));
    await user.click(screen.getByRole("button", { name: "进入项目 浏览器工具" }));
    expect(screen.getByRole("button", { name: "进入会话 浏览器插件开发" })).not.toBeNull();
  });

  it.each(["workspaces", "archive"])("keeps the newly created project when the initial %s list arrives late", async (list) => {
    visibleRunListItems = [];
    visibleConversationRuns = [];
    hideVisibleConversationMetadata = true;
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const queryKey = list === "workspaces" ? ["project-workspaces"] : ["conversations", true];
    const stale = jsonResponse(list === "workspaces" ? visibleProjectWorkspaces : []);
    let release!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { release = resolve; });
    const originalFetch = vi.mocked(fetch).getMockImplementation()!;
    let first = true;
    vi.mocked(fetch).mockImplementation((input, init) => {
      const url = new URL(String(input), "https://agent-hub.test");
      const matches = list === "workspaces" ? url.pathname === "/api/v1/admin/project-workspaces"
        : url.pathname === "/api/v1/admin/conversations" && url.searchParams.get("archived") === "true";
      if (first && matches && (init?.method ?? "GET") === "GET") {
        first = false;
        return pending;
      }
      return originalFetch(input, init);
    });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/"]}>
          <AuthProvider><AppRoutes /></AuthProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findByRole("button", { name: "打开项目与会话" }, { timeout: 5000 });
    const project = await openNewProjectDialog(user);
    await user.type(within(project).getByLabelText("项目名称"), "采购工具");
    await user.type(within(project).getByLabelText("项目 ID"), "new-ledger");
    expect(client.isFetching({ queryKey })).toBe(1);
    await user.click(within(project).getByRole("button", { name: "创建项目" }));
    const dialog = await screen.findByRole("dialog", { name: "新建会话" });
    await user.type(within(dialog).getByLabelText("会话标题"), "采购清单");
    release(stale);
    await waitFor(() => expect(client.isFetching({ queryKey })).toBe(0));
    await user.click(within(dialog).getByLabelText("所属项目"));
    expect((within(dialog).getByLabelText("会话标题") as HTMLInputElement).value).toBe("采购清单");
    expect((within(dialog).getByLabelText("所属项目") as HTMLSelectElement).options.length).toBe(visibleProjectWorkspaces.length);
    expect((within(dialog).getByLabelText("所属项目") as HTMLSelectElement).value).toBe("new-ledger");
    expect(within(dialog).getByText("projects/new-ledger/sessions/main")).not.toBeNull();
  });

  it("starts an empty tenant with project setup before conversation setup", async () => {
    visibleProjectWorkspaces = [];
    visibleRunListItems = [];
    visibleConversationRuns = [];
    hideVisibleConversationMetadata = true;
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("dialog", { name: "新建项目工作区" })).not.toBeNull();
    expect(screen.queryByRole("dialog", { name: "新建会话" })).toBeNull();
    expect(screen.getByText("请先创建项目工作区，再创建第一条会话。")).not.toBeNull();
  });

  it("starts a tenant with an existing project and no conversations at conversation setup", async () => {
    visibleProjectWorkspaces = [
      {
        project_id: "browser-tools",
        label: "浏览器工具",
        workspace_path: "shared-main",
        created_at: "2026-09-27T00:00:00Z",
        updated_at: "2026-09-27T00:00:00Z",
      },
    ];
    visibleRunListItems = [];
    visibleConversationRuns = [];
    hideVisibleConversationMetadata = true;
    render(<TestApp initialPath="/" />);

    const dialog = await screen.findByRole("dialog", { name: "新建会话" });
    expect((within(dialog).getByLabelText("所属项目") as HTMLSelectElement).value).toBe("browser-tools");
    expect(screen.queryByRole("dialog", { name: "新建项目工作区" })).toBeNull();
    expect(screen.getByText("请选择项目并创建第一条会话。")).not.toBeNull();
  });

  it("closes project and run settings dialogs from the backdrop or Escape without closing from dialog content", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await openProjectConversationManager(user);
    const projectTrigger = screen.getByRole("button", { name: "创建项目" });
    await user.click(projectTrigger);
    const projectDialog = screen.getByRole("dialog", { name: "新建项目工作区" });
    expect(document.body.style.overflow).toBe("hidden");
    await user.type(within(projectDialog).getByLabelText("项目 ID"), "escape-project");
    await user.click(within(projectDialog).getByRole("button", { name: "选择项目工作目录" }));
    expect(await screen.findByRole("dialog", { name: "选择项目工作目录" })).not.toBeNull();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "选择项目工作目录" })).toBeNull();
    expect(screen.getByRole("dialog", { name: "新建项目工作区" })).not.toBeNull();
    await user.click(within(projectDialog).getByText("项目名称"));
    expect(screen.getByRole("dialog", { name: "新建项目工作区" })).not.toBeNull();
    await user.click(document.querySelector(".conversation-dialog-backdrop") as HTMLElement);
    expect(screen.queryByRole("dialog", { name: "新建项目工作区" })).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(projectTrigger));

    await openRunConfig(user);
    const settingsDialog = screen.getByRole("dialog", { name: "本次运行设置" });
    expect(document.body.style.overflow).toBe("hidden");
    const workspaceButton = within(settingsDialog).getByRole("button", { name: "选择本次工作目录" });
    expect(workspaceButton).not.toBeNull();
    expect(workspaceButton.closest("details")).toBeNull();
    await user.click(within(settingsDialog).getByText("详细设置"));
    await user.click(within(settingsDialog).getByRole("button", { name: "选择本次工作目录" }));
    expect(await screen.findByRole("dialog", { name: "选择本次工作目录" })).not.toBeNull();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "选择本次工作目录" })).toBeNull();
    expect(screen.getByRole("dialog", { name: "本次运行设置" })).not.toBeNull();
    await user.click(within(settingsDialog).getByText("本次运行设置"));
    expect(screen.getByRole("dialog", { name: "本次运行设置" })).not.toBeNull();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "本次运行设置" })).toBeNull();
    expect(document.body.style.overflow).toBe("");
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "更多消息工具" })));
  });

  it("reopens project setup instead of submitting when no project workspace exists", async () => {
    visibleProjectWorkspaces = [];
    hideVisibleConversationMetadata = true;
    visibleRunListItems = [];
    visibleConversationRuns = [];
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    const initialDialog = await screen.findByRole("dialog", { name: "新建项目工作区" });
    await user.click(within(initialDialog).getByRole("button", { name: "关闭新建项目工作区" }));
    await user.type(screen.getByRole("textbox", { name: "消息" }), "第一次消息");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(await screen.findByRole("dialog", { name: "新建项目工作区" })).not.toBeNull();
    expect(screen.getByText("请先创建项目工作区，再创建第一条会话。")).not.toBeNull();
    expect(requests.some((item) => item.path === "/api/v1/admin/conversations" && item.method === "POST")).toBe(false);
    expect(requests.some((item) => item.path === "/api/v1/runs")).toBe(false);
  });

  it("reopens conversation setup instead of submitting when a project has no conversation", async () => {
    visibleProjectWorkspaces = [
      {
        project_id: "browser-tools",
        label: "浏览器工具",
        workspace_path: "shared-main",
        created_at: "2026-09-27T00:00:00Z",
        updated_at: "2026-09-27T00:00:00Z",
      },
    ];
    hideVisibleConversationMetadata = true;
    visibleRunListItems = [];
    visibleConversationRuns = [];
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    const initialDialog = await screen.findByRole("dialog", { name: "新建会话" });
    await user.click(within(initialDialog).getByRole("button", { name: "关闭新建会话" }));
    await user.type(screen.getByRole("textbox", { name: "消息" }), "第一次消息");
    await user.click(screen.getByRole("button", { name: "发送" }));

    const reopenedDialog = await screen.findByRole("dialog", { name: "新建会话" });
    expect((within(reopenedDialog).getByLabelText("所属项目") as HTMLSelectElement).value).toBe("browser-tools");
    expect(screen.getByText("请先创建会话，再发送消息。")).not.toBeNull();
    expect(requests.some((item) => item.path === "/api/v1/admin/conversations" && item.method === "POST")).toBe(false);
    expect(requests.some((item) => item.path === "/api/v1/runs")).toBe(false);
  });

  it("rejects absolute or traversing workspace paths in the new-project form", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    const dialog = await openNewProjectDialog(user);
    await user.type(within(dialog).getByLabelText("项目 ID"), "safe-project");
    const workspace = within(dialog).getByLabelText("共享工作区名称");

    await user.clear(workspace);
    await user.type(workspace, "../outside");
    expect(within(dialog).getByRole("alert").textContent).toContain("工作区目录名只能包含");
    expect((within(dialog).getByRole("button", { name: "创建项目" }) as HTMLButtonElement).disabled).toBe(true);

    await user.clear(workspace);
    await user.type(workspace, "C:\\temp\\outside");
    expect((within(dialog).getByRole("button", { name: "创建项目" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("renames and archives the active conversation from its title menu", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationOpenButtonName }));
    expect(await screen.findByText("会话：短视频脚本方案")).not.toBeNull();

    await user.click(screen.getByRole("button", { name: "会话操作" }));
    await user.click(screen.getByRole("menuitem", { name: "重命名" }));
    const renameDialog = screen.getByRole("dialog", { name: "重命名会话" });
    const titleInput = within(renameDialog).getByLabelText("会话标题");
    await user.clear(titleInput);
    await user.type(titleInput, "短视频脚本第二版");
    await user.click(within(renameDialog).getByRole("button", { name: "保存名称" }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/conversations/conv-previous" && request.method === "PATCH")).toMatchObject({
        body: { title: "短视频脚本第二版" },
      }),
    );
    expect(await screen.findByText("会话：短视频脚本第二版")).not.toBeNull();

    await user.click(screen.getByRole("button", { name: "会话操作" }));
    await user.click(screen.getByRole("menuitem", { name: "归档" }));
    await waitFor(() =>
      expect([...requests].reverse().find((request) => request.path === "/api/v1/admin/conversations/conv-previous" && request.method === "PATCH")).toMatchObject({
        body: { archived: true },
      }),
    );
    expect((await screen.findAllByText("已归档")).length).toBeGreaterThan(0);
    await user.type(screen.getByRole("textbox", { name: "消息" }), "归档后不应继续发送");
    expect((screen.getByRole("button", { name: "发送" }) as HTMLButtonElement).disabled).toBe(true);

    await user.click(screen.getByRole("button", { name: "会话操作" }));
    await user.click(screen.getByRole("menuitem", { name: "恢复" }));
    await waitFor(() =>
      expect([...requests].reverse().find((request) => request.path === "/api/v1/admin/conversations/conv-previous" && request.method === "PATCH")).toMatchObject({
        body: { archived: false },
      }),
    );
    await waitFor(() =>
      expect(document.querySelector(".conversation-archived-badge")).toBeNull(),
    );
    expect((screen.getByRole("button", { name: "发送" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("keeps quick mode under main-agent auto routing without forcing direct", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "你好，直接回复我。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "你好，直接回复我。",
        mode: "auto",
      },
    });
    expect(screen.queryByRole("dialog", { name: "运行模式确认" })).toBeNull();
  });

  it("offers explicit mode buttons when auto routing needs confirmation", async () => {
    const user = userEvent.setup();
    const view = render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    const composer = view.container.querySelector(".chat-composer") as HTMLFormElement;
    await user.type(composer.querySelector("textarea") as HTMLTextAreaElement, "这个请求需要二次确认");
    await user.click(composer.querySelector('button[type="submit"]') as HTMLButtonElement);

    const prompt = await screen.findByRole("article", { name: "运行模式确认" });
    expect(within(prompt).getByRole("button", { name: /^直连/ })).not.toBeNull();
    expect(within(prompt).getByRole("button", { name: /^派单/ })).not.toBeNull();
    expect(within(prompt).getByRole("button", { name: /^讨论/ })).not.toBeNull();
    expect(within(prompt).getByRole("button", { name: /^混合/ })).not.toBeNull();
    expect(within(composer).getByRole("button", { name: "确认" })).not.toBeNull();

    await user.click(within(prompt).getByRole("button", { name: /^混合/ }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === `/api/v1/runs/${runId}/choose-mode`)).toMatchObject({
        method: "POST",
        body: {
          mode: "hybrid",
          decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
          version: 1,
        },
      }),
    );
  });

  it("does not expose manual mode controls for ordinary conversations", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(screen.queryByRole("button", { name: "讨论" })).toBeNull();
    expect(screen.queryByLabelText("模式")).toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "请让多个角色评审这个方案。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    await waitFor(() => expect(requests.find((request) => request.path === "/api/v1/runs")).toBeTruthy());
    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "请让多个角色评审这个方案。",
        mode: "auto",
      },
    });
  });

  it("treats leading mode words as ordinary prompt text", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "讨论 请让多个角色评审这个方案。");
    await user.click(screen.getByRole("button", { name: "发送" }));

    await waitFor(() => expect(requests.find((request) => request.path === "/api/v1/runs")).toBeTruthy());
    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "讨论 请让多个角色评审这个方案。",
        mode: "auto",
      },
    });
  });

  it("uploads an archive as a normal attachment first and installs it as a skill only after explicit action", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    const file = new File(["PK\x03\x04"], "uploaded-skill.zip", { type: "application/zip" });
    await user.upload(screen.getByLabelText("上传文件或 Skill 压缩包"), file);

    expect(await screen.findByText("压缩包附件")).not.toBeNull();
    expect(screen.getByText("uploaded-skill.zip")).not.toBeNull();
    expect(requests.find((request) => request.path === "/api/v1/runs/attachments/upload")).toMatchObject({
      method: "POST",
    });
    expect(requests.find((request) => request.path === "/api/v1/admin/skills/upload")).toBeUndefined();

    await user.click(screen.getByRole("button", { name: "作为 Skill 安装" }));

    expect(await screen.findByText("Skill 压缩包已扫描，等待确认")).not.toBeNull();
    expect(screen.getByText("uploaded_skill")).not.toBeNull();
    expect(screen.getByText(/tool:filesystem\.read/)).not.toBeNull();
    expect(requests.find((request) => request.path === "/api/v1/admin/skills/upload")).toMatchObject({
      method: "POST",
    });

    await user.click(screen.getByRole("button", { name: "确认安装 Skill" }));
    expect(await screen.findByText("Skill 已安装并启用")).not.toBeNull();
    expect(requests.find((request) => request.path === "/api/v1/admin/skills/skill-uploaded-from-chat/approve")).toMatchObject({
      method: "POST",
    });
  });

  it("binds a normal user's ZIP to the open conversation and imports only on confirmation", async () => {
    currentPrincipalRole = "operator";
    const user = userEvent.setup();
    render(<TestApp initialPath="/?conversation=conv-previous" />);
    await screen.findByText("会话：短视频脚本方案");
    const zip = Uint8Array.from(readFileSync("e2e/fixtures/safe-skill.zip"));
    const file = new File([zip], "source.zip", { type: "application/zip" });
    await user.upload(screen.getByLabelText("上传文件或 Skill 压缩包"), file);

    expect(vi.mocked(fetch).mock.calls.some(([input, init]) =>
      String(input) === "/api/v1/runs/attachments/upload?conversation_id=conv-previous" &&
      init?.method === "POST",
    )).toBe(true);
    const importPath = "/api/v1/admin/conversations/conv-previous/workspace/import";
    await user.click(await screen.findByRole("button", { name: "导入 ZIP 到工作区" }));
    const dialog = screen.getByRole("dialog", { name: "导入 ZIP 到工作区" });
    expect(requests.some((request) => request.path === importPath && request.method === "POST")).toBe(false);
    const zipChoice = within(dialog).getByRole<HTMLSelectElement>("combobox", { name: "ZIP 文件" });
    expect(zipChoice.value).toBe("att_0123456789abcdef0123456789abcdef");
    await user.click(within(dialog).getByRole("button", { name: "确认导入" }));

    expect(await screen.findByText("已导入 2 个文件")).not.toBeNull();
    expect(requests.filter((request) => request.path === importPath && request.method === "POST")).toMatchObject([{
      method: "POST",
      headers: { "idempotency-key": "zip-att_0123456789abcdef0123456789abcdef" },
      body: {
        project_id: "default",
        workspace_session_id: "conv-previous",
        source: { kind: "upload", attachment_id: "att_0123456789abcdef0123456789abcdef", sha256: "a".repeat(64) },
      },
    }]);
  });

  function populateZipWorkspace() {
    visibleWorkspaceFiles = {
      ...visibleWorkspaceFiles,
      items: [{
        path: "src/main.js",
        filename: "main.js",
        mime_type: "text/javascript",
        size_bytes: 20,
        sha256: "b".repeat(64),
        download_url: "/api/v1/workspaces/projects/default/sessions/conv-previous/files/download?path=src%2Fmain.js",
      }],
    };
  }

  it("resumes a server-held ZIP receipt from a fresh tab with a populated workspace", async () => {
    currentPrincipalRole = "operator";
    pendingZipOnServer = serverZipRecovery;
    populateZipWorkspace();
    const user = userEvent.setup();
    expect(zipRecoveryStorageKeys()).toHaveLength(0);
    render(<TestApp initialPath="/?conversation=conv-previous" />);

    await user.click(await screen.findByRole("button", { name: "导入 ZIP 到工作区" }));
    expect(requests.find(({ path, method }) => path === zipImportPath && method === "GET")).toMatchObject({
      headers: { authorization: "Bearer owner-token" },
    });
    const dialog = screen.getByRole("dialog", { name: "导入 ZIP 到工作区" });
    const options = within(dialog).getAllByRole("option");
    expect(options.map((option) => option.textContent)).toEqual(["上次提交的 ZIP"]);
    expect(within(dialog).queryByRole("link")).toBeNull();
    expect(dialog.innerHTML).not.toContain("owner-token");
    expect(dialog.innerHTML).not.toContain("server-reserved-zip:42");
    expect(requests.filter(({ path, method }) => path === zipImportPath && method === "POST")).toHaveLength(0);
    await user.click(within(dialog).getByRole("button", { name: "确认导入" }));

    expect(await screen.findByText("已导入 2 个文件")).not.toBeNull();
    expect(requests.filter(({ path, method }) => path === zipImportPath && method === "POST")).toMatchObject([{
      headers: { "idempotency-key": "server-reserved-zip:42" },
      body: {
        project_id: "default",
        workspace_session_id: "conv-previous",
        source: { kind: "upload", attachment_id: "att_fedcba9876543210fedcba9876543210", sha256: "f".repeat(64) },
      },
    }]);
    expect(requests.some(({ path }) => path === "/api/v1/runs/attachments/upload")).toBe(false);
    expect(zipRecoveryStorageKeys()).toHaveLength(0);
    expect(screen.queryByRole("button", { name: "导入 ZIP 到工作区" })).toBeNull();
  });

  it("withholds a cached server ZIP receipt while refreshing the conversation scope", async () => {
    currentPrincipalRole = "operator";
    pendingZipOnServer = serverZipRecovery;
    populateZipWorkspace();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function mountConversation() {
      return render(
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/?conversation=conv-previous"]}>
            <AuthProvider><AppRoutes /></AuthProvider>
          </MemoryRouter>
        </QueryClientProvider>,
      );
    }
    const first = mountConversation();
    await screen.findByRole("button", { name: "导入 ZIP 到工作区" });
    first.unmount();
    pendingZipOnServer = null;
    let releasePendingRead!: () => void;
    pendingZipReadGate = new Promise<void>((resolve) => { releasePendingRead = resolve; });

    mountConversation();
    try {
      await waitFor(() => expect(requests.filter(({ path, method }) => path === zipImportPath && method === "GET")).toHaveLength(2));
      expect(screen.queryByRole("button", { name: "导入 ZIP 到工作区" })).toBeNull();
    } finally {
      releasePendingRead();
    }
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.queryByRole("button", { name: "导入 ZIP 到工作区" })).toBeNull();
  });

  it("keeps a ZIP as an attachment when the current workspace contains files", async () => {
    currentPrincipalRole = "operator";
    populateZipWorkspace();
    const user = userEvent.setup();
    render(<TestApp initialPath="/?conversation=conv-previous" />);
    await screen.findByText("会话：短视频脚本方案");
    await user.upload(screen.getByLabelText("上传文件或 Skill 压缩包"),
      new File(["source-zip-test-bytes"], "source.zip", { type: "application/zip" }));
    await screen.findByText("source.zip");
    expect(screen.queryByRole("button", { name: "导入 ZIP 到工作区" })).toBeNull();
  });

  async function submitZipAndLoseResponse(user: ReturnType<typeof userEvent.setup>) {
    currentPrincipalRole = "operator";
    loseWorkspaceImportResponse = true;
    const page = render(<TestApp initialPath="/?conversation=conv-previous" />);
    await screen.findByText("会话：短视频脚本方案");
    const file = new File(["source-zip-test-bytes"], "source.zip", { type: "application/zip" });
    await user.upload(screen.getByLabelText("上传文件或 Skill 压缩包"), file);
    await user.click(await screen.findByRole("button", { name: "导入 ZIP 到工作区" }));
    const dialog = screen.getByRole("dialog", { name: "导入 ZIP 到工作区" });
    await user.click(within(dialog).getByRole("button", { name: "确认导入" }));
    await within(dialog).findByRole("alert");
    return page;
  }

  function zipRecoveryStorageKeys() {
    return Object.keys(window.sessionStorage).filter((key) => key.startsWith("agent_hub_workspace_zip_import_v1:"));
  }

  it("retries the exact uploaded ZIP import after reload past upload expiry and clears it after success", async () => {
    const user = userEvent.setup();
    const { unmount } = await submitZipAndLoseResponse(user);
    const keys = zipRecoveryStorageKeys();
    expect(keys).toHaveLength(1);
    expect(JSON.parse(window.sessionStorage.getItem(keys[0])!)).toEqual({
      projectId: "default",
      sessionId: "conv-previous",
      source: { kind: "upload", attachment_id: "att_0123456789abcdef0123456789abcdef", sha256: "a".repeat(64) },
    });
    unmount();

    populateZipWorkspace();
    const afterExpiry = Math.max(Date.now(), Date.parse("2026-08-17T00:00:00Z")) + 2 * 24 * 60 * 60 * 1000;
    const clock = vi.spyOn(Date, "now").mockReturnValue(afterExpiry);
    const page = render(<TestApp initialPath="/?conversation=conv-previous" />);
    const attempts = () => requests.filter(({ path, method }) => path === zipImportPath && method === "POST");
    try {
      await user.click(await screen.findByRole("button", { name: "导入 ZIP 到工作区" }));
      const dialog = screen.getByRole("dialog", { name: "导入 ZIP 到工作区" });
      expect(attempts()).toHaveLength(1);
      await user.click(within(dialog).getByRole("button", { name: "确认导入" }));
      expect(await screen.findByText("已导入 2 个文件")).not.toBeNull();
    } finally {
      clock.mockRestore();
    }
    expect(attempts()).toHaveLength(2);
    expect(attempts()[1]).toMatchObject({
      method: "POST",
      headers: { "idempotency-key": "zip-att_0123456789abcdef0123456789abcdef" },
      body: {
        project_id: "default",
        workspace_session_id: "conv-previous",
        source: { kind: "upload", attachment_id: "att_0123456789abcdef0123456789abcdef", sha256: "a".repeat(64) },
      },
    });
    expect(requests.filter((request) => request.path === "/api/v1/runs/attachments/upload")).toHaveLength(1);
    expect(zipRecoveryStorageKeys()).toHaveLength(0);
    page.unmount();

    render(<TestApp initialPath="/?conversation=conv-previous" />);
    await screen.findByText("会话：短视频脚本方案");
    expect(screen.queryByRole("button", { name: "导入 ZIP 到工作区" })).toBeNull();
  });

  it("retries a generated ZIP by its original artifact after reload", async () => {
    currentPrincipalRole = "operator";
    loseWorkspaceImportResponse = true;
    const artifactId = "55555555-5555-4555-8555-555555555555";
    visibleRunDetail = {
      ...visibleRunDetail,
      explicit_details: { ...visibleRunDetail.explicit_details, project_id: "default", workspace_session_id: "conv-previous" },
      artifacts: [{
        id: artifactId, kind: "tool_result", title: "源码交付", filename: "generated.zip",
        mime_type: "application/zip", size_bytes: 24, sha256: "d".repeat(64),
        download_url: `/api/v1/admin/runs/${runId}/artifacts/${artifactId}/download`, presentation: "final_attachment",
      }],
    };
    visibleConversationRuns = [visibleRunDetail];
    const user = userEvent.setup();
    const first = render(<TestApp initialPath="/?conversation=conv-previous" />);
    await user.click(await screen.findByRole("button", { name: "导入 ZIP 到工作区" }));
    let dialog = screen.getByRole("dialog", { name: "导入 ZIP 到工作区" });
    await user.click(within(dialog).getByRole("button", { name: "确认导入" }));
    await within(dialog).findByRole("alert");
    first.unmount();
    populateZipWorkspace();

    render(<TestApp initialPath="/?conversation=conv-previous" />);
    await user.click(await screen.findByRole("button", { name: "导入 ZIP 到工作区" }));
    dialog = screen.getByRole("dialog", { name: "导入 ZIP 到工作区" });
    await user.click(within(dialog).getByRole("button", { name: "确认导入" }));
    expect(await screen.findByText("已导入 2 个文件")).not.toBeNull();
    const attempts = requests.filter(({ path, method }) => path === zipImportPath && method === "POST");
    expect(attempts).toHaveLength(2);
    expect(attempts.map(({ headers, body }) => ({
      key: headers?.["idempotency-key"], body,
    }))).toEqual(Array.from({ length: 2 }, () => ({
      key: `zip-${runId}-${artifactId}`,
      body: { project_id: "default", workspace_session_id: "conv-previous", source: {
        kind: "generated", run_id: runId, artifact_id: artifactId, sha256: "d".repeat(64),
      } },
    })));
  });

  it("clears uploaded ZIP recovery after the server rejects the missing source", async () => {
    const user = userEvent.setup();
    const { unmount } = await submitZipAndLoseResponse(user);
    expect(zipRecoveryStorageKeys()).toHaveLength(1);
    unmount();

    workspaceImportSourceMissing = true;
    render(<TestApp initialPath="/?conversation=conv-previous" />);
    await user.click(await screen.findByRole("button", { name: "导入 ZIP 到工作区" }));
    const dialog = screen.getByRole("dialog", { name: "导入 ZIP 到工作区" });
    await user.click(within(dialog).getByRole("button", { name: "确认导入" }));
    expect(await within(dialog).findByRole("alert")).not.toBeNull();
    expect(zipRecoveryStorageKeys()).toHaveLength(0);
  });

  it.each(["account", "tenant", "project", "workspace", "archived"] as const)(
    "does not recover an uploaded ZIP after a change in %s",
    async (scope) => {
      const user = userEvent.setup();
      const { unmount } = await submitZipAndLoseResponse(user);
      unmount();
      if (scope === "account") currentPrincipalUserId = "55555555-5555-4555-8555-555555555555";
      if (scope === "tenant") currentPrincipalTenantId = "66666666-6666-4666-8666-666666666666";
      if (scope === "project") visibleConversationMetadata = { ...visibleConversationMetadata, project_id: "other" };
      if (scope === "workspace") visibleConversationMetadata = { ...visibleConversationMetadata, workspace_path: "other" };
      if (scope === "archived") visibleConversationMetadata = { ...visibleConversationMetadata, archived_at: "2026-09-26T08:00:00Z" };

      render(<TestApp initialPath="/?conversation=conv-previous" />);
      await screen.findByText("会话：短视频脚本方案");
      expect(screen.queryByRole("button", { name: "导入 ZIP 到工作区" })).toBeNull();
      expect(zipRecoveryStorageKeys()).toHaveLength(1);
      expect(requests.filter(({ path, method }) => path === zipImportPath && method === "POST")).toHaveLength(1);
    },
  );

  it("uploads an image attachment from chat and submits its attachment id with the run", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    const file = new File(["image-bytes"], "screen.png", { type: "image/png" });
    await user.upload(screen.getByLabelText("上传文件或 Skill 压缩包"), file);
    expect(await screen.findByText("图片附件")).not.toBeNull();
    expect(screen.getByText("screen.png")).not.toBeNull();

    await user.type(screen.getByRole("textbox", { name: "消息" }), "请根据图片说明问题");
    await user.click(screen.getByRole("button", { name: "发送" }));

    await waitFor(() => expect(requests.find((request) => request.path === "/api/v1/runs")).toBeTruthy());
    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      method: "POST",
      body: {
        message: "请根据图片说明问题",
        attachment_ids: ["att_0123456789abcdef0123456789abcdef"],
      },
    });
  });
  it("encodes non-ascii attachment filenames before sending upload headers", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    const fileName = "截图 方案.png";
    const file = new File(["image-bytes"], fileName, { type: "image/png" });
    await user.upload(screen.getByLabelText("上传文件或 Skill 压缩包"), file);

    expect(await screen.findByText("图片附件")).not.toBeNull();
    expect(screen.getByText(fileName)).not.toBeNull();
    const uploadRequest = requests.find((request) => request.path === "/api/v1/runs/attachments/upload");
    expect(uploadRequest?.headers["x-agent-hub-filename-encoding"]).toBe("percent");
    expect(uploadRequest?.headers["x-agent-hub-filename"]).toBe(encodeURIComponent(fileName));
    expect(/^[\x00-\x7F]*$/.test(uploadRequest?.headers["x-agent-hub-filename"] ?? "")).toBe(true);
  });

  it("allows common archive and document attachments from chat", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    const uploadInput = screen.getByLabelText("上传文件或 Skill 压缩包");
    const accept = uploadInput.getAttribute("accept") ?? "";
    expect(accept).toContain(".rar");
    expect(accept).toContain(".7z");
    expect(accept).toContain(".tar.gz");

    const file = new File(["archive-bytes"], "project-source.rar", { type: "application/vnd.rar" });
    await user.upload(uploadInput, file);

    expect(await screen.findByText("压缩包附件")).not.toBeNull();
    expect(screen.getByText("project-source.rar")).not.toBeNull();
    expect(requests.find((request) => request.path === "/api/v1/runs/attachments/upload")).toMatchObject({
      method: "POST",
    });
  });

  it("deletes a finished conversation from the conversation list", async () => {
    const user = userEvent.setup();
    visibleRunListItem = { ...runListItem, status: "cancelled" };
    visibleRunListItems = [visibleRunListItem];
    visibleRunDetail = { ...runDetail, status: "cancelled" };
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("button", { name: conversationDeleteButtonName })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: conversationDeleteButtonName }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === `/api/v1/admin/runs/${runId}` && request.method === "DELETE"))
        .toBeTruthy(),
    );
    await waitFor(() => expect(screen.queryByRole("button", { name: conversationDeleteButtonName })).toBeNull());
  });

  it("bulk selects finished conversations and deletes them through one batch API call", async () => {
    const user = userEvent.setup();
    visibleRunListItems = [
      { ...runListItem, status: "cancelled" },
      secondRunListItem,
    ];
    visibleRunListItem = visibleRunListItems[0];
    visibleRunDetail = { ...runDetail, status: "cancelled" };
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("checkbox", { name: "Select all deletable conversations" })).not.toBeNull();
    await user.click(screen.getByRole("checkbox", { name: "Select all deletable conversations" }));
    await user.click(screen.getByRole("button", { name: /批量删除已选会话/ }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/runs/bulk-delete")).toMatchObject({
        method: "POST",
        body: { ids: [runId, secondRunId] },
      }),
    );
  });

  it("shows temporary agent approval above the composer and lets the user revise it", async () => {
    const user = userEvent.setup();
    const view = render(<TestApp initialPath="/" />);

    await waitFor(() => expect(view.container.querySelector(".chat-composer")).not.toBeNull());
    await openRunConfig(user);
    await expandRunConfigDetails(user);
    await user.selectOptions(screen.getByLabelText("参考方案"), "short-video-dispatch");
    const composer = view.container.querySelector(".chat-composer") as HTMLFormElement;
    await user.type(composer.querySelector("textarea") as HTMLTextAreaElement, "make this into a web page");
    await user.click(composer.querySelector('button[type="submit"]') as HTMLButtonElement);

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getByText("Temporary Web Engineer")).not.toBeNull();
    expect(within(stream).getByText(/补齐 software_engineering 能力/)).not.toBeNull();
    expect(within(stream).queryByText(/temp-web-engineer/)).toBeNull();
    expect(within(stream).queryByText(/把方案落成网页并说明验证步骤/)).toBeNull();
    expect(within(stream).queryByText(/当前角色池缺少 software_engineering 能力/)).toBeNull();
    await user.click(within(stream).getByRole("button", { name: "展开临时 Agent 详情" }));
    expect(within(stream).getByText(/temp-web-engineer/)).not.toBeNull();
    expect(within(stream).getByText(/把方案落成网页并说明验证步骤/)).not.toBeNull();
    expect(within(stream).getByText(/当前角色池缺少 software_engineering 能力/)).not.toBeNull();
    expect(screen.queryByRole("dialog", { name: "临时 Agent 确认提醒" })).toBeNull();
    await user.clear(composer.querySelector("textarea") as HTMLTextAreaElement);
    await user.type(composer.querySelector("textarea") as HTMLTextAreaElement, "3 do not add an engineer yet");
    await user.click(composer.querySelector('button[type="submit"]') as HTMLButtonElement);

    await waitFor(() =>
      expect(requests.find((request) => request.path === `/api/v1/runs/${runId}/revise-temporary-agent`)).toMatchObject({
        method: "POST",
        body: {
          decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
          version: 1,
          feedback: "do not add an engineer yet",
        },
      }),
    );
  });

  it("accepts a temporary agent and can persist it as a normal agent", async () => {
    const user = userEvent.setup();
    const view = render(<TestApp initialPath="/" />);

    await waitFor(() => expect(view.container.querySelector(".chat-composer")).not.toBeNull());
    await openRunConfig(user);
    await expandRunConfigDetails(user);
    await user.selectOptions(screen.getByLabelText("参考方案"), "short-video-dispatch");
    const composer = view.container.querySelector(".chat-composer") as HTMLFormElement;
    await user.type(composer.querySelector("textarea") as HTMLTextAreaElement, "make this into a web page");
    await user.click(composer.querySelector('button[type="submit"]') as HTMLButtonElement);

    const stream = screen.getByRole("region", { name: "主对话内容" });
    expect(within(stream).getByText(/补齐 software_engineering 能力/)).not.toBeNull();
    expect(within(stream).getByText(/模型：主 Agent 自动选择/)).not.toBeNull();
    expect(within(stream).queryByLabelText("运行模型")).toBeNull();
    expect(within(stream).queryByText(/建议模型\/API：coder/)).toBeNull();
    await user.clear(composer.querySelector("textarea") as HTMLTextAreaElement);
    await user.type(composer.querySelector("textarea") as HTMLTextAreaElement, "1");
    await user.click(composer.querySelector('button[type="submit"]') as HTMLButtonElement);
    await waitFor(() =>
      expect(requests.find((request) => request.path === `/api/v1/runs/${runId}/approve-temporary-agent`)).toMatchObject({
        body: {
          decision_token: "safe-decision-token-abcdefghijklmnopqrstuvwxyz1234",
          version: 1,
        },
      }),
    );
    await user.clear(composer.querySelector("textarea") as HTMLTextAreaElement);
    await user.type(composer.querySelector("textarea") as HTMLTextAreaElement, "保存");
    await user.click(composer.querySelector('button[type="submit"]') as HTMLButtonElement);

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/agents" && request.method === "POST")).toMatchObject({
        body: {
          id: "temp-web-engineer",
          name: "Temporary Web Engineer",
          role: "Web Engineer",
          prompt: "把方案落成网页并说明验证步骤。",
          model: "main",
          skills: ["frontend"],
        },
      }),
    );
  });

  it("keeps a clear mobile hierarchy for chat sessions, content, and run settings", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(screen.getByRole("navigation", { name: "项目与会话管理" })).not.toBeNull();
    expect(screen.getByRole("region", { name: "主对话内容" })).not.toBeNull();
    expect(screen.getByRole("button", { name: "更多消息工具" })).not.toBeNull();
    await openRunConfig(user);
    expect(screen.getByRole("dialog", { name: "本次运行设置" })).not.toBeNull();
    expect(screen.getByRole("group", { name: "本次运行设置" })).not.toBeNull();
    expect(screen.getByText("详细设置")).not.toBeNull();
  });

  it("keeps the new chat controls compact while exposing pre-run sandbox settings", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(screen.queryByText("先选一个运行方式，也可以保持自动直接发送。")).toBeNull();
    expect(screen.queryByRole("button", { name: "直连" })).toBeNull();

    const composer = screen.getByRole("form", { name: "发送消息" });
    expect(within(composer).getByRole("button", { name: "模式：自动" }).textContent).toBe("模式");
    const permissionSelector = within(composer).getByRole("button", { name: /沙箱权限/ });
    await user.click(permissionSelector);
    const permissionMenu = screen.getByRole("menu", { name: "沙箱权限" });
    expect(within(permissionMenu).getByRole("menuitemradio", { name: /^默认权限/ }).getAttribute("aria-checked")).toBe("true");
    expect(within(permissionMenu).getByRole("menuitemradio", { name: /^只读/ })).not.toBeNull();
    expect(screen.queryByRole("dialog", { name: "本次运行设置" })).toBeNull();
    await user.click(within(permissionMenu).getByRole("menuitemradio", { name: /^默认权限/ }));

    await openRunConfig(user);
    expect(screen.getByRole("dialog", { name: "本次运行设置" })).not.toBeNull();
    const config = screen.getByRole("region", { name: "本次运行更多设置" });
    expect(within(config).getByLabelText("本次运行设置概览")).not.toBeNull();
    expect(within(config).getByText("详细设置")).not.toBeNull();
    await expandRunConfigDetails(user);
    expect(within(config).queryByRole("group", { name: "选择本次运行沙箱权限" })).toBeNull();
    expect(within(config).getByText("主 Agent 自动")).not.toBeNull();
    expect(within(config).queryByText("角色池 · 自动")).toBeNull();
    await user.click(within(screen.getByRole("dialog", { name: "本次运行设置" })).getByRole("button", { name: "关闭运行设置" }));
    expect(screen.queryByRole("dialog", { name: "本次运行设置" })).toBeNull();
    expect(within(composer).getByRole("button", { name: /沙箱权限.*默认权限/ })).not.toBeNull();
    expect(screen.getByRole("region", { name: "主对话内容" })).not.toBeNull();
  });

  it("keeps a preparing default backend selected without granting it availability", async () => {
    const user = userEvent.setup();
    visibleExecutionBackends = [
      { ...executionBackends[0], available: false, reason: "systemd_probe_pending" },
      executionBackends[1],
    ];
    render(<TestApp initialPath="/" />);
    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await openRunConfig(user);
    await expandRunConfigDetails(user);
    const selector = screen.getByLabelText("执行环境") as HTMLSelectElement;
    await waitFor(() => expect(selector.value).toBe("systemd"));
    expect((within(selector).getByRole("option", { name: "本机 systemd 隔离（准备中）" }) as HTMLOptionElement).disabled).toBe(true);
    expect(screen.queryByText(/默认执行环境不可用，已自动切换/)).toBeNull();
    visibleExecutionBackends = executionBackends;
    await waitFor(() => expect((within(selector).getByRole("option", { name: "本机 systemd 隔离" }) as HTMLOptionElement).disabled).toBe(false), { timeout: 4000 });
    expect(selector.value).toBe("systemd");
    expect(requests.some((request) => request.path === "/api/v1/runs")).toBe(false);
  });

  it("falls back to the first available execution backend when the configured default is unavailable", async () => {
    const user = userEvent.setup();
    visibleSettings = { ...settings, default_execution_backend: "docker" };
    visibleExecutionBackends = [
      { ...executionBackends[1], available: false, reason: "docker_daemon_unavailable" },
      executionBackends[0],
    ];
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(await screen.findByText("默认执行环境不可用，已自动切换到本机 systemd 隔离。")).not.toBeNull();
    await openRunConfig(user);
    await expandRunConfigDetails(user);

    const selector = screen.getByLabelText("执行环境") as HTMLSelectElement;
    await waitFor(() => expect(selector.value).toBe("systemd"));
    expect(selector.disabled).toBe(false);
    expect((within(selector).getByRole("option", { name: "Docker 容器隔离（不可用）" }) as HTMLOptionElement).disabled).toBe(true);

    await user.type(screen.getByRole("textbox", { name: "消息" }), "使用可用执行环境继续");
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(requests.find((request) => request.path === "/api/v1/runs")).toBeTruthy());
    expect(requests.find((request) => request.path === "/api/v1/runs")).toMatchObject({
      body: { execution_backend: "systemd" },
    });
  });

  it("warns without blocking ordinary chat when execution backend discovery fails", async () => {
    const user = userEvent.setup();
    failExecutionBackendProbe = true;
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(await screen.findByText("执行环境状态读取失败。本次仍可普通对话，但不会执行 Skill。")).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "继续普通对话");
    expect((screen.getByRole("button", { name: "发送" }) as HTMLButtonElement).disabled).toBe(false);

    await openRunConfig(user);
    await expandRunConfigDetails(user);
    expect((screen.getByLabelText("执行环境") as HTMLSelectElement).disabled).toBe(true);
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(requests.find((request) => request.path === "/api/v1/runs")).toBeTruthy());
    expect(requests.find((request) => request.path === "/api/v1/runs")?.body).not.toHaveProperty("execution_backend");
  });

  it("warns without blocking ordinary chat when no execution backend is available", async () => {
    const user = userEvent.setup();
    visibleExecutionBackends = executionBackends.map((backend) => ({
      ...backend,
      available: false,
      reason: backend.id === "systemd" ? "systemd_manager_unavailable" : "docker_daemon_unavailable",
    }));
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    expect(await screen.findByText(/服务器暂时无法安全运行 Skill/)).not.toBeNull();
    expect(screen.getByText(/本次仍可普通对话，但不会执行 Skill/)).not.toBeNull();
    expect(screen.getByRole("button", { name: "查看执行环境" })).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "消息" }), "继续普通对话");
    expect((screen.getByRole("button", { name: "发送" }) as HTMLButtonElement).disabled).toBe(false);

    await openRunConfig(user);
    await expandRunConfigDetails(user);
    const selector = screen.getByLabelText("执行环境") as HTMLSelectElement;
    expect(selector.disabled).toBe(true);
    expect(within(selector).getAllByRole("option").every((option) => (option as HTMLOptionElement).disabled)).toBe(true);
    await user.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(requests.find((request) => request.path === "/api/v1/runs")).toBeTruthy());
    expect(requests.find((request) => request.path === "/api/v1/runs")?.body).not.toHaveProperty("execution_backend");
  });


  it("loads a referenced conversation by id from the chat page", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/" />);

    expect(await screen.findByRole("form", { name: "发送消息" })).not.toBeNull();
    await openRunConfig(user);
    await expandRunConfigDetails(user);
    await user.type(screen.getByLabelText("参考会话 ID"), "conv-previous");
    await user.click(screen.getByRole("button", { name: "读取参考会话" }));

    expect(await screen.findByText("conv-previous")).not.toBeNull();
    expect(screen.getByText(/已读取 1 条运行/)).not.toBeNull();
    expect(screen.getAllByText(runDetail.request).length).toBeGreaterThan(0);
  });



  it("shows evolution records in the evolution module and creates a new run", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/evolution" />);

    expect(await screen.findByRole("heading", { name: "进化" })).not.toBeNull();
    expect(screen.getByText(/普通问答、方案规划和对话上下文压缩属于对话框架/)).not.toBeNull();
    const dashboard = screen.getByRole("region", { name: "进化执行看板" });
    expect(dashboard).not.toBeNull();
    await waitFor(() => expect(within(dashboard).getByText("总任务").closest("div")?.textContent).toContain("1"));
    expect(within(dashboard).getByText("运行中").closest("div")?.textContent).toContain("1");
    expect(within(dashboard).getByText("待审批").closest("div")?.textContent).toContain("0");
    expect(within(dashboard).getByText("待执行").closest("div")?.textContent).toContain("1");
    const records = await screen.findByRole("region", { name: "进化任务" });
    expect(await within(records).findByText("Darwin Skill 迭代")).not.toBeNull();
    expect(within(records).getByText("agent-main-m3")).not.toBeNull();
    expect(within(records).getByText("run_next_round")).not.toBeNull();
    expect(within(records).getByText(/第 1 轮/)).not.toBeNull();

    await user.type(screen.getByRole("searchbox", { name: "搜索进化任务" }), "不存在的任务");
    expect(within(records).queryByText("Darwin Skill 迭代")).toBeNull();
    expect(screen.getByText("没有符合筛选条件的进化任务。")).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "清空进化筛选" }));
    expect(await within(records).findByText("Darwin Skill 迭代")).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("按进化状态筛选"), "pending_approval");
    expect(within(records).queryByText("Darwin Skill 迭代")).toBeNull();
    await user.selectOptions(screen.getByLabelText("按进化状态筛选"), "needs_action");
    expect(await within(records).findByText("Darwin Skill 迭代")).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("按进化状态筛选"), "all");

    await user.clear(screen.getByLabelText("任务名称"));
    await user.type(screen.getByLabelText("任务名称"), "学术研究进化");
    await user.clear(screen.getByLabelText("目标"));
    await user.type(screen.getByLabelText("目标"), "迭代发现论文创新点。");
    await user.click(screen.getByRole("button", { name: "创建任务" }));

    await waitFor(() => expect(createdEvolutionRun?.title).toBe("学术研究进化"));
    expect(requests.find((request) => request.path === "/api/v1/admin/evolution-runs" && request.method === "POST")).toMatchObject({
      body: {
        title: "学术研究进化",
        objective: "迭代发现论文创新点。",
        kind: "skill_optimization",
        baseline_agent_id: "agent-main-m3",
        evaluator_agent_id: "agent-evaluator",
        approval_policy: "ask",
        iteration_policy: "score_gated",
        memory_policy: "summarize_between_rounds",
      },
    });

    await user.clear(screen.getByLabelText(/审批基准 agent/));
    await user.type(screen.getByLabelText(/审批基准 agent/), "agent-main-strong");
    await user.clear(screen.getByLabelText(/审批评测 agent/));
    await user.type(screen.getByLabelText(/审批评测 agent/), "agent-evaluator-strong");
    await user.clear(screen.getByLabelText(/审批备注/));
    await user.type(screen.getByLabelText(/审批备注/), "更换基准后再进入首轮。");
    await user.click(await screen.findByRole("button", { name: "审批通过" }));
    await waitFor(() => expect(createdEvolutionRun?.status).toBe("running"));
    expect(requests.find((request) => request.path.endsWith(`/evolution-runs/${createdEvolutionRun?.id}/approve`))).toMatchObject({
      body: {
        approved: true,
        baseline_agent_id: "agent-main-strong",
        evaluator_agent_id: "agent-evaluator-strong",
        note: "更换基准后再进入首轮。",
      },
    });

    const createdRunCard = screen.getByRole("heading", { name: "学术研究进化" }).closest("article");
    expect(createdRunCard).not.toBeNull();
    await user.click(within(createdRunCard as HTMLElement).getByRole("button", { name: "生成执行包" }));
    await waitFor(() => expect(screen.getByText("学术研究进化 / round 1")).not.toBeNull());
    expect(screen.getByText(/固定评测集比较基准和候选/)).not.toBeNull();
    expect(screen.getByText(/score_before/)).not.toBeNull();
    expect(requests.find((request) => request.path.endsWith(`/evolution-runs/${createdEvolutionRun?.id}/next-round-plan`))).toMatchObject({
      method: "GET",
    });

    await user.click(within(createdRunCard as HTMLElement).getByRole("button", { name: "启动执行" }));
    await waitFor(() => expect(screen.getByText(/已启动第 1 轮执行/)).not.toBeNull());
    expect(screen.getByText(/44444444-4444-4444-8444-444444444444/)).not.toBeNull();
    expect(screen.getByRole("link", { name: "打开执行运行" }).getAttribute("href")).toBe(
      "/runs/44444444-4444-4444-8444-444444444444",
    );
    expect(requests.find((request) => request.path.endsWith(`/evolution-runs/${createdEvolutionRun?.id}/execute-next-round`))).toMatchObject({
      method: "POST",
    });

    await user.click(screen.getByRole("button", { name: "导入执行结果" }));
    await waitFor(() => expect(createdEvolutionRun?.rounds[0]?.candidate_summary).toBe("执行运行产物已导入。"));
    expect(screen.getByText(/第 1 轮：执行结果导入/)).not.toBeNull();
    expect(requests.find((request) => request.path.endsWith(`/evolution-runs/${createdEvolutionRun?.id}/execution-runs/44444444-4444-4444-8444-444444444444/ingest`))).toMatchObject({
      method: "POST",
    });
    await user.clear(screen.getByLabelText("改动维度"));
    await user.type(screen.getByLabelText("改动维度"), "反例覆盖");
    await user.clear(screen.getByLabelText("候选摘要"));
    await user.type(screen.getByLabelText("候选摘要"), "扩展失败样例并压缩提示词。");
    await user.clear(screen.getByLabelText("前分数"));
    await user.type(screen.getByLabelText("前分数"), "76");
    await user.clear(screen.getByLabelText("后分数"));
    await user.type(screen.getByLabelText("后分数"), "74");
    await user.click(screen.getByLabelText("发现回归"));
    await user.selectOptions(screen.getByLabelText("候选接收"), "reject");
    await user.clear(screen.getByLabelText("评审说明"));
    await user.type(screen.getByLabelText("评审说明"), "反例集失败，要求回滚候选版本。");
    await user.clear(screen.getByLabelText("产物引用"));
    await user.type(screen.getByLabelText("产物引用"), "artifact://eval/report-1\nartifact://candidate/patch-1");
    await user.clear(screen.getByLabelText("Token 消耗"));
    await user.type(screen.getByLabelText("Token 消耗"), "4096");
    await user.clear(screen.getByLabelText("耗时秒"));
    await user.type(screen.getByLabelText("耗时秒"), "180");
    await user.click(screen.getByRole("button", { name: "登记轮次" }));

    await waitFor(() => expect(createdEvolutionRun?.next_action).toBe("rollback_candidate"));
    expect(requests.find((request) => request.path.endsWith(`/evolution-runs/${createdEvolutionRun?.id}/rounds`))).toMatchObject({
      body: {
        changed_dimension: "反例覆盖",
        candidate_summary: "扩展失败样例并压缩提示词。",
        score_before: 76,
        score_after: 74,
        tests_passed: true,
        regression_detected: true,
        accepted: false,
        judge_summary: "反例集失败，要求回滚候选版本。",
        artifact_refs: ["artifact://eval/report-1", "artifact://candidate/patch-1"],
        tokens_used: 4096,
        elapsed_seconds: 180,
      },
    });
  }, 10_000);
  it("distinguishes server environment channel values from cleared page settings", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/channels" />);

    expect(await screen.findByRole("heading", { name: "通道连接" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: /飞书/ }));

    expect(screen.getByText("当前来源：服务器环境")).not.toBeNull();
    expect(screen.getByText(/服务器环境已配置，页面清空不会删除/)).not.toBeNull();
  });
  it("lets configured channel settings be edited and cleared", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/channels" />);

    expect(await screen.findByRole("heading", { name: "通道连接" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: /自定义 Webhook/ }));

    await user.type(screen.getByLabelText(/Webhook Token/), "saved-token");
    await user.click(screen.getByRole("button", { name: "保存通道配置" }));
    await waitFor(() => expect(screen.getByText("通道配置已保存，可继续修改或清空。面板已刷新最新状态。")));
    expect(screen.getAllByText("已接通").length).toBeGreaterThan(0);
    expect(requests.find((request) => request.path === "/api/v1/admin/channels/custom_webhook/config" && request.method === "POST")).toMatchObject({
      body: { values: { CUSTOM_WEBHOOK_TOKEN: "saved-token" } },
    });

    await user.click(screen.getByRole("button", { name: "清空当前通道配置" }));
    await waitFor(() => expect(screen.getByText("通道配置已清空。需要重新填写后才会接通。")));
    expect(screen.getByText(/还缺少配置：CUSTOM_WEBHOOK_TOKEN/)).not.toBeNull();
    expect(requests.find((request) => request.path === "/api/v1/admin/channels/custom_webhook/config" && request.method === "DELETE")).toBeTruthy();
  });

  it("keeps MCP configuration usable when the capability manifest cannot load", async () => {
    failCapabilityManifest = true;

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByText("Filesystem MCP")).not.toBeNull();
    expect(screen.getByText("healthy")).not.toBeNull();
    expect((await screen.findByRole("alert")).textContent).toContain("运行时能力加载失败");
  });

  it("does not request the capability manifest when plugin read permission is missing", async () => {
    currentPrincipalRole = "mcp_viewer";

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByText("Filesystem MCP")).not.toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(requests.some((request) => request.path === "/api/v1/admin/capabilities/manifest")).toBe(false);
  });

  it("does not reveal a cached capability manifest after plugin read permission is lost", async () => {
    currentPrincipalRole = "mcp_viewer";
    const testClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    testClient.setQueryData(["capability-manifest"], capabilityManifest);

    render(
      <QueryClientProvider client={testClient}>
        <MemoryRouter initialEntries={["/mcp"]}>
          <AuthProvider>
            <AppRoutes />
          </AuthProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Filesystem MCP")).not.toBeNull();
    expect(screen.getByText("当前账号无权查看运行时能力。")).not.toBeNull();
    expect(screen.queryByRole("table", { name: "运行时能力注册表" })).toBeNull();
    expect(screen.queryByText("calculator.evaluate")).toBeNull();
    expect(requests.some((request) => request.path === "/api/v1/admin/capabilities/manifest")).toBe(false);
  });

  it("shows an empty state when the runtime exposes no capabilities", async () => {
    visibleCapabilityManifest = { schema_version: 1, capabilities: [] };

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByText("Filesystem MCP")).not.toBeNull();
    expect(screen.getByText("还没有运行时能力")).not.toBeNull();
    expect(screen.queryByRole("table", { name: "运行时能力注册表" })).toBeNull();
  });

  it("manages HTTP JSON plugin resources from the MCP page", async () => {
    const user = userEvent.setup();

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "已配置插件" })).not.toBeNull();
    expect(screen.getByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    const adapterCatalog = screen.getByRole("region", { name: "插件适配器目录" });
    const httpJsonAdapterCard = within(adapterCatalog).getByRole("heading", {
      name: "HTTP JSON",
    }).closest("article");
    expect(httpJsonAdapterCard).not.toBeNull();
    expect(within(httpJsonAdapterCard as HTMLElement).getByText("失败码：")).not.toBeNull();
    expect(within(httpJsonAdapterCard as HTMLElement).getByText("插件执行超时")).not.toBeNull();
    expect(within(httpJsonAdapterCard as HTMLElement).getByText("插件端点不可用")).not.toBeNull();
    expect(within(httpJsonAdapterCard as HTMLElement).queryByText("plugin.timeout")).toBeNull();
    expect(within(httpJsonAdapterCard as HTMLElement).queryByText("plugin.endpoint_unavailable")).toBeNull();
    expect(screen.getByText("endpoint_url, domain_allowlist")).not.toBeNull();
    expect(screen.getAllByText("input_schema").length).toBeGreaterThan(0);
    expect(screen.getByText("Calendar HTTP")).not.toBeNull();
    expect(screen.getByText("https://plugins.example/invoke")).not.toBeNull();
    expect(screen.getByText("plugins.example")).not.toBeNull();
    expect(screen.getAllByText("calendar.create_event").length).toBeGreaterThan(0);
    expect(screen.getByText("calendar.create_event:需要审批")).not.toBeNull();
    expect(screen.getByText("secret://calendar")).not.toBeNull();
    expect(screen.getByText("来源归档：")).not.toBeNull();
    expect(screen.getByText("calendar-plugin.zip")).not.toBeNull();
    expect(screen.getByText("内容 SHA-256：")).not.toBeNull();
    expect(screen.getByText("abc123")).not.toBeNull();
    expect(screen.getByText("包类型：")).not.toBeNull();
    expect(screen.getByText("adapter_package")).not.toBeNull();
    expect(screen.getByText("适配器 ID：")).not.toBeNull();
    expect(screen.getByText("calendar_python")).not.toBeNull();
    expect(screen.getByText("SDK API：")).not.toBeNull();
    expect(screen.getByText("1.0")).not.toBeNull();
    expect(screen.getByText("包版本：")).not.toBeNull();
    expect(screen.getByText("1.2.3")).not.toBeNull();
    expect(screen.getByText("包来源：")).not.toBeNull();
    expect(screen.getByText("marketplace / calendar/plugin")).not.toBeNull();
    expect(screen.getByText("来源 URL：")).not.toBeNull();
    expect(screen.getByText("https://plugins.example/marketplace/calendar")).not.toBeNull();
    expect(screen.getByText("发布者：")).not.toBeNull();
    expect(screen.getByText("Calendar Labs")).not.toBeNull();
    expect(screen.getByText("来源说明：")).not.toBeNull();
    expect(screen.getByText("Trusted calendar adapter listing")).not.toBeNull();
    expect(screen.getByText("签名：")).not.toBeNull();
    expect(screen.getByText("ed25519 / calendar-prod / not_verified")).not.toBeNull();
    expect(screen.getByText("签名信任过期：")).not.toBeNull();
    expect(screen.getByText("2026-10-09T04:00:00Z")).not.toBeNull();
    expect(screen.getByText("包审批：")).not.toBeNull();
    expect(screen.getByText("pending")).not.toBeNull();
    expect(screen.getByText("审批原因：")).not.toBeNull();
    expect(screen.getByText("adapter package requires plugin approval before activation")).not.toBeNull();
    expect(screen.getByText("激活状态：")).not.toBeNull();
    expect(screen.getByText("blocked_unverified_signature")).not.toBeNull();
    expect(screen.getByText("package signature has not been verified by the server")).not.toBeNull();
    expect(screen.getByText("包运行时：")).not.toBeNull();
    expect(screen.getByText("python / local_process")).not.toBeNull();
    expect(screen.getByText("包入口：")).not.toBeNull();
    expect(screen.getByText("adapter/main.py")).not.toBeNull();
    expect(screen.getByText("安装模式：")).not.toBeNull();
    expect(screen.getByText("scan_only")).not.toBeNull();
    expect(screen.getByText("声明依赖：")).not.toBeNull();
    expect(screen.getByText("未声明；运行时不会自动安装依赖")).not.toBeNull();

    await user.upload(
      screen.getByLabelText("插件归档"),
      new File(["plugin-bytes"], "calendar-plugin.zip", { type: "application/zip" }),
    );
    await user.click(screen.getByRole("button", { name: "安装插件归档" }));
    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins/install" &&
            request.method === "POST",
        ),
      ).toBeTruthy(),
    );

    await user.click(screen.getByRole("button", { name: "重载插件 Calendar HTTP" }));
    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins/calendar/reload" &&
            request.method === "POST",
        ),
      ).toBeTruthy(),
    );

    await user.click(screen.getByRole("button", { name: "停用插件 Calendar HTTP" }));
    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins/calendar/disable" &&
            request.method === "POST",
        ),
      ).toBeTruthy(),
    );

    await user.click(screen.getByRole("button", { name: "启用插件 Calendar HTTP" }));
    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins/calendar/enable" &&
            request.method === "POST",
        ),
      ).toBeTruthy(),
    );

    await user.clear(screen.getByLabelText("插件 ID"));
    await user.type(screen.getByLabelText("插件 ID"), "search");
    await user.clear(screen.getByLabelText("插件名称"));
    await user.type(screen.getByLabelText("插件名称"), "Search HTTP");
    await user.clear(screen.getByLabelText("HTTP Endpoint"));
    await user.type(screen.getByLabelText("HTTP Endpoint"), "https://search.example/invoke");
    await user.clear(screen.getByLabelText("允许域名，英文逗号分隔"));
    await user.type(screen.getByLabelText("允许域名，英文逗号分隔"), "search.example");
    await user.clear(screen.getByLabelText("Credential Ref"));
    await user.type(screen.getByLabelText("Credential Ref"), "secret://search");
    await user.clear(screen.getByLabelText("能力 ID 1"));
    await user.type(screen.getByLabelText("能力 ID 1"), "search.query");
    await user.clear(screen.getByLabelText("权限类 1"));
    await user.type(screen.getByLabelText("权限类 1"), "search.read");
    await user.selectOptions(screen.getByLabelText("权限策略 1"), "require_approval");
    await user.clear(screen.getByLabelText("能力别名 1，英文逗号分隔"));
    await user.type(screen.getByLabelText("能力别名 1，英文逗号分隔"), "web_search");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "search",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "search",
      )?.body,
    ).toMatchObject({
      id: "search",
      name: "Search HTTP",
      enabled: true,
      endpoint_url: "https://search.example/invoke",
      domain_allowlist: ["search.example"],
      credential_ref: "secret://search",
      credential_header: "X-Plugin-Credential",
      credential_scheme: "Bearer",
      capabilities: [
        {
          id: "search.query",
          adapter: "http_json",
          permission_class: "search.read",
          sandbox_profile: "remote_connector",
          policy_effect: "require_approval",
          replay_safe: false,
          aliases: ["web_search"],
          input_schema: null,
          output_schema: null,
        },
      ],
    });
    expect(await screen.findByText("插件配置已保存。运行时能力注册表会重新加载。")).not.toBeNull();
  });

  it("manages trusted plugin signing keys from the MCP page", async () => {
    const user = userEvent.setup();

    render(<TestApp initialPath="/mcp" />);

    const region = await screen.findByRole("region", { name: "可信插件签名 Key" });
    expect(within(region).getByText("calendar-prod")).not.toBeNull();
    expect(within(region).getByText("ed25519")).not.toBeNull();
    expect(within(region).getByText("trusted")).not.toBeNull();
    expect(within(region).getByText("2026-09-08T00:00:00Z")).not.toBeNull();
    expect(within(region).getByText("2026-10-08T00:00:00Z")).not.toBeNull();

    await user.click(screen.getByRole("button", { name: "删除签名 Key calendar-prod" }));
    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins/signing-keys/calendar-prod" &&
            request.method === "DELETE",
        ),
      ).toBeTruthy(),
    );
    expect(await screen.findByText("签名 Key 已删除。")).not.toBeNull();
    expect(await screen.findByText("blocked_untrusted_key")).not.toBeNull();

    await user.clear(screen.getByLabelText("签名 Key ID"));
    await user.type(screen.getByLabelText("签名 Key ID"), "calendar-next");
    await user.clear(screen.getByLabelText("Ed25519 Public Key"));
    await user.type(screen.getByLabelText("Ed25519 Public Key"), "B".repeat(43));
    await user.type(screen.getByLabelText("Not Before"), "2026-11-08T00:00:00Z");
    await user.type(screen.getByLabelText("Not After"), "2026-12-08T00:00:00Z");
    const pluginGetCountBeforeSave = requests.filter(
      (request) => request.path === "/api/v1/admin/plugins" && request.method === "GET",
    ).length;
    const manifestGetCountBeforeSave = requests.filter(
      (request) => request.path === "/api/v1/admin/capabilities/manifest",
    ).length;
    await user.click(screen.getByRole("button", { name: "保存签名 Key" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins/signing-keys" &&
            request.method === "POST",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins/signing-keys" &&
          request.method === "POST",
      )?.body,
    ).toEqual({
      key_id: "calendar-next",
      algorithm: "ed25519",
      public_key: "B".repeat(43),
      not_before: "2026-11-08T00:00:00Z",
      not_after: "2026-12-08T00:00:00Z",
    });
    expect(await screen.findByText("签名 Key 已保存。")).not.toBeNull();
    await waitFor(() =>
      expect(
        requests.filter(
          (request) => request.path === "/api/v1/admin/plugins" && request.method === "GET",
        ).length,
      ).toBeGreaterThan(pluginGetCountBeforeSave),
    );
    await waitFor(() =>
      expect(
        requests.filter((request) => request.path === "/api/v1/admin/capabilities/manifest")
          .length,
      ).toBeGreaterThan(manifestGetCountBeforeSave),
    );
  });

  it("uses adapter descriptors to choose capability adapter defaults", async () => {
    const user = userEvent.setup();

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "workflow");

    expect((screen.getByLabelText("权限类 1") as HTMLInputElement).value).toBe("workflow.run");
    expect((screen.getByLabelText("沙箱 Profile 1") as HTMLInputElement).value).toBe("workflow_sandbox");
    expect((screen.getByLabelText("权限策略 1") as HTMLSelectElement).value).toBe("require_approval");
    expect((screen.getByLabelText("可安全重放 1") as HTMLInputElement).checked).toBe(true);
    await user.type(screen.getByLabelText("资源字段 workflow_id"), "daily_report");

    await user.clear(screen.getByLabelText("插件 ID"));
    await user.type(screen.getByLabelText("插件 ID"), "daily-workflow");
    await user.clear(screen.getByLabelText("插件名称"));
    await user.type(screen.getByLabelText("插件名称"), "Daily Workflow");
    await user.clear(screen.getByLabelText("能力 ID 1"));
    await user.type(screen.getByLabelText("能力 ID 1"), "workflow.daily");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "daily-workflow",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "daily-workflow",
      )?.body,
    ).toMatchObject({
      resource_config: { workflow_id: "daily_report" },
      capabilities: [
        {
          id: "workflow.daily",
          adapter: "workflow",
          permission_class: "workflow.run",
          sandbox_profile: "workflow_sandbox",
          policy_effect: "require_approval",
          replay_safe: true,
        },
      ],
    });
  });

  it("renders simple descriptor resource fields and saves them as plugin resource config", async () => {
    const user = userEvent.setup();

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "workflow");

    const workflowField = screen.getByLabelText("资源字段 workflow_id");
    expect(workflowField.hasAttribute("required")).toBe(true);
    await user.clear(workflowField);
    await user.type(workflowField, "nightly_check");
    await user.clear(screen.getByLabelText("插件 ID"));
    await user.type(screen.getByLabelText("插件 ID"), "workflow-plugin");
    await user.clear(screen.getByLabelText("插件名称"));
    await user.type(screen.getByLabelText("插件名称"), "Workflow Plugin");
    await user.clear(screen.getByLabelText("能力 ID 1"));
    await user.type(screen.getByLabelText("能力 ID 1"), "workflow.daily");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "workflow-plugin",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "workflow-plugin",
      )?.body,
    ).toMatchObject({
      resource_config: { workflow_id: "nightly_check" },
      capabilities: [
        {
          id: "workflow.daily",
          adapter: "workflow",
        },
      ],
    });
  });

  it("does not leak descriptor resource fields after switching plugin adapters", async () => {
    const user = userEvent.setup();

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "workflow");
    await user.type(screen.getByLabelText("资源字段 workflow_id"), "nightly_check");
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "http_json");

    expect(screen.queryByLabelText("资源字段 workflow_id")).toBeNull();
    await user.clear(screen.getByLabelText("插件 ID"));
    await user.type(screen.getByLabelText("插件 ID"), "http-plugin");
    await user.clear(screen.getByLabelText("插件名称"));
    await user.type(screen.getByLabelText("插件名称"), "HTTP Plugin");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "http-plugin",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "http-plugin",
      )?.body,
    ).toMatchObject({
      resource_config: {},
      capabilities: [
        {
          adapter: "http_json",
        },
      ],
    });
  });

  it("uses the union of capability adapter resource fields", async () => {
    const user = userEvent.setup();

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "添加能力" }));
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "http_json");
    await user.selectOptions(screen.getByLabelText("能力适配器 2"), "workflow");

    await user.type(screen.getByLabelText("资源字段 workflow_id"), "nightly_check");
    await user.clear(screen.getByLabelText("插件 ID"));
    await user.type(screen.getByLabelText("插件 ID"), "mixed-plugin");
    await user.clear(screen.getByLabelText("插件名称"));
    await user.type(screen.getByLabelText("插件名称"), "Mixed Plugin");
    await user.clear(screen.getByLabelText("能力 ID 1"));
    await user.type(screen.getByLabelText("能力 ID 1"), "search.query");
    await user.type(screen.getByLabelText("能力 ID 2"), "workflow.daily");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "mixed-plugin",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "mixed-plugin",
      )?.body,
    ).toMatchObject({
      resource_config: { workflow_id: "nightly_check" },
      capabilities: [
        { adapter: "http_json" },
        { adapter: "workflow" },
      ],
    });
  });

  it("blocks invalid descriptor number fields before saving a plugin", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [
      {
        ...pluginAdapterDescriptors[1],
        resource_schema: {
          type: "object",
          required: ["workflow_id", "retry_limit"],
          properties: {
            workflow_id: { type: "string" },
            retry_limit: { type: "integer", minimum: 1, maximum: 5 },
          },
        },
      },
      pluginAdapterDescriptors[0],
    ];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "workflow");
    await user.type(screen.getByLabelText("资源字段 workflow_id"), "nightly_check");
    await user.type(screen.getByLabelText("资源字段 retry_limit"), "abc");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("资源字段 retry_limit 必须是数字");
    expect(
      requests.find(
        (request) => request.path === "/api/v1/admin/plugins" && request.method === "POST",
      ),
    ).toBeUndefined();
  });

  it("blocks unsupported required descriptor resource fields before saving a plugin", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [
      {
        ...pluginAdapterDescriptors[1],
        resource_schema: {
          type: "object",
          required: ["workflow_options"],
          properties: {
            workflow_options: { type: "object" },
          },
        },
      },
      pluginAdapterDescriptors[0],
    ];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "workflow");
    expect(screen.queryByLabelText("资源字段 workflow_options")).toBeNull();
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("资源字段 workflow_options 暂不支持在表单中配置");
    expect(
      requests.find(
        (request) => request.path === "/api/v1/admin/plugins" && request.method === "POST",
      ),
    ).toBeUndefined();
  });

  it("preserves optional unsupported descriptor resource config when editing a plugin", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [
      {
        ...pluginAdapterDescriptors[1],
        resource_schema: {
          type: "object",
          required: ["workflow_id"],
          properties: {
            workflow_id: { type: "string" },
            workflow_options: { type: "object" },
          },
        },
      },
      pluginAdapterDescriptors[0],
    ];
    visiblePlugins = [
      {
        ...calendarPlugin,
        id: "workflow-resource-options-plugin",
        name: "Workflow Resource Options Plugin",
        resource_config: {
          workflow_id: "daily-workflow",
          workflow_options: { retries: 2, notify: true },
        },
        capabilities: [
          {
            ...calendarPlugin.capabilities[0],
            id: "workflow.resource.options",
            adapter: "workflow",
          },
        ],
      },
    ];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    const pluginCard = screen
      .getByRole("heading", { name: "Workflow Resource Options Plugin" })
      .closest("article");
    expect(pluginCard).not.toBeNull();
    await user.click(within(pluginCard as HTMLElement).getByRole("button", { name: "编辑" }));
    await user.clear(screen.getByLabelText("资源字段 workflow_id"));
    await user.type(screen.getByLabelText("资源字段 workflow_id"), "weekly-workflow");
    expect(screen.queryByLabelText("资源字段 workflow_options")).toBeNull();
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "workflow-resource-options-plugin",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "workflow-resource-options-plugin",
      )?.body,
    ).toMatchObject({
      resource_config: {
        workflow_id: "weekly-workflow",
        workflow_options: { retries: 2, notify: true },
      },
    });
  });

  it("clears optional unsupported descriptor resource config after switching plugin adapters", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [
      {
        ...pluginAdapterDescriptors[1],
        resource_schema: {
          type: "object",
          required: ["workflow_id"],
          properties: {
            workflow_id: { type: "string" },
            workflow_options: { type: "object" },
          },
        },
      },
      pluginAdapterDescriptors[0],
    ];
    visiblePlugins = [
      {
        ...calendarPlugin,
        id: "workflow-resource-options-plugin",
        name: "Workflow Resource Options Plugin",
        resource_config: {
          workflow_id: "daily-workflow",
          workflow_options: { retries: 2, notify: true },
        },
        capabilities: [
          {
            ...calendarPlugin.capabilities[0],
            id: "workflow.resource.options",
            adapter: "workflow",
          },
        ],
      },
    ];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    const pluginCard = screen
      .getByRole("heading", { name: "Workflow Resource Options Plugin" })
      .closest("article");
    expect(pluginCard).not.toBeNull();
    await user.click(within(pluginCard as HTMLElement).getByRole("button", { name: "编辑" }));
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "http_json");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "workflow-resource-options-plugin",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "workflow-resource-options-plugin",
      )?.body,
    ).toMatchObject({
      resource_config: {},
      capabilities: [{ adapter: "http_json" }],
    });
  });

  it("preserves unsupported descriptor resource config for remaining adapters after switching another capability", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [
      {
        ...pluginAdapterDescriptors[1],
        resource_schema: {
          type: "object",
          required: ["workflow_id"],
          properties: {
            workflow_id: { type: "string" },
            workflow_options: { type: "object" },
          },
        },
      },
      pluginAdapterDescriptors[0],
    ];
    visiblePlugins = [
      {
        ...calendarPlugin,
        id: "mixed-resource-options-plugin",
        name: "Mixed Resource Options Plugin",
        resource_config: {
          workflow_id: "daily-workflow",
          workflow_options: { retries: 2, notify: true },
        },
        capabilities: [
          {
            ...calendarPlugin.capabilities[0],
            id: "workflow.resource.options",
            adapter: "workflow",
          },
          {
            ...calendarPlugin.capabilities[0],
            id: "search.query",
            adapter: "http_json",
          },
        ],
      },
    ];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    const pluginCard = screen
      .getByRole("heading", { name: "Mixed Resource Options Plugin" })
      .closest("article");
    expect(pluginCard).not.toBeNull();
    await user.click(within(pluginCard as HTMLElement).getByRole("button", { name: "编辑" }));
    await user.selectOptions(screen.getByLabelText("能力适配器 2"), "workflow");
    await user.clear(screen.getByLabelText("资源字段 workflow_id"));
    await user.type(screen.getByLabelText("资源字段 workflow_id"), "weekly-workflow");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "mixed-resource-options-plugin",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "mixed-resource-options-plugin",
      )?.body,
    ).toMatchObject({
      resource_config: {
        workflow_id: "weekly-workflow",
        workflow_options: { retries: 2, notify: true },
      },
      capabilities: [{ adapter: "workflow" }, { adapter: "workflow" }],
    });
  });

  it("uses the first adapter descriptor defaults when adding plugin capabilities", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [pluginAdapterDescriptors[1], pluginAdapterDescriptors[0]];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "添加能力" }));

    expect((screen.getByLabelText("能力适配器 2") as HTMLSelectElement).value).toBe("workflow");
    expect((screen.getByLabelText("权限类 2") as HTMLInputElement).value).toBe("workflow.run");
    expect((screen.getByLabelText("沙箱 Profile 2") as HTMLInputElement).value).toBe("workflow_sandbox");
    expect((screen.getByLabelText("权限策略 2") as HTMLSelectElement).value).toBe("require_approval");
    expect((screen.getByLabelText("可安全重放 2") as HTMLInputElement).checked).toBe(true);
  });

  it("renders descriptor capability fields and saves them per capability", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [
      {
        ...pluginAdapterDescriptors[1],
        capability_schema: {
          type: "object",
          required: ["id", "workflow_stage", "parallelism"],
          properties: {
            id: { type: "string" },
            workflow_stage: { type: "string" },
            parallelism: { type: "integer", minimum: 1, maximum: 4 },
          },
        },
      },
      pluginAdapterDescriptors[0],
    ];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "workflow");
    await user.type(screen.getByLabelText("资源字段 workflow_id"), "daily-workflow");
    await user.type(screen.getByLabelText("能力字段 workflow_stage 1"), "daily");
    await user.type(screen.getByLabelText("能力字段 parallelism 1"), "2");
    await user.clear(screen.getByLabelText("插件 ID"));
    await user.type(screen.getByLabelText("插件 ID"), "workflow-capability-plugin");
    await user.clear(screen.getByLabelText("插件名称"));
    await user.type(screen.getByLabelText("插件名称"), "Workflow Capability Plugin");
    await user.clear(screen.getByLabelText("能力 ID 1"));
    await user.type(screen.getByLabelText("能力 ID 1"), "workflow.daily");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "workflow-capability-plugin",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "workflow-capability-plugin",
      )?.body,
    ).toMatchObject({
      capabilities: [
        {
          id: "workflow.daily",
          adapter: "workflow",
          capability_config: { workflow_stage: "daily", parallelism: 2 },
        },
      ],
    });
  });

  it("blocks unsupported required descriptor capability fields before saving a plugin", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [
      {
        ...pluginAdapterDescriptors[1],
        capability_schema: {
          type: "object",
          required: ["id", "workflow_options"],
          properties: {
            id: { type: "string" },
            workflow_options: { type: "object" },
          },
        },
      },
      pluginAdapterDescriptors[0],
    ];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "workflow");
    await user.type(screen.getByLabelText("资源字段 workflow_id"), "daily-workflow");
    expect(screen.queryByLabelText("能力字段 workflow_options 1")).toBeNull();
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("能力字段 workflow_options 1 暂不支持在表单中配置");
    expect(
      requests.find(
        (request) => request.path === "/api/v1/admin/plugins" && request.method === "POST",
      ),
    ).toBeUndefined();
  });

  it("does not reuse descriptor capability fields after switching plugin capability adapters", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [
      {
        ...pluginAdapterDescriptors[1],
        capability_schema: {
          type: "object",
          required: ["id"],
          properties: {
            id: { type: "string" },
            stage: { type: "string", default: "workflow-default" },
          },
        },
      },
      {
        ...pluginAdapterDescriptors[0],
        capability_schema: {
          type: "object",
          required: ["id"],
          properties: {
            id: { type: "string" },
            stage: { type: "string", default: "http-default" },
          },
        },
      },
    ];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "workflow");
    await user.type(screen.getByLabelText("资源字段 workflow_id"), "daily-workflow");
    await user.clear(screen.getByLabelText("能力字段 stage 1"));
    await user.type(screen.getByLabelText("能力字段 stage 1"), "workflow-live");
    await user.selectOptions(screen.getByLabelText("能力适配器 1"), "http_json");
    expect((screen.getByLabelText("能力字段 stage 1") as HTMLInputElement).value).toBe(
      "http-default",
    );

    await user.clear(screen.getByLabelText("插件 ID"));
    await user.type(screen.getByLabelText("插件 ID"), "switched-capability-plugin");
    await user.clear(screen.getByLabelText("插件名称"));
    await user.type(screen.getByLabelText("插件名称"), "Switched Capability Plugin");
    await user.clear(screen.getByLabelText("能力 ID 1"));
    await user.type(screen.getByLabelText("能力 ID 1"), "http.stage");
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "switched-capability-plugin",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "switched-capability-plugin",
      )?.body,
    ).toMatchObject({
      capabilities: [
        {
          adapter: "http_json",
          capability_config: { stage: "http-default" },
        },
      ],
    });
  });

  it("preserves optional unsupported descriptor capability config when editing a plugin", async () => {
    const user = userEvent.setup();
    visiblePluginAdapterDescriptors = [
      {
        ...pluginAdapterDescriptors[1],
        capability_schema: {
          type: "object",
          required: ["id"],
          properties: {
            id: { type: "string" },
            workflow_stage: { type: "string" },
            workflow_options: { type: "object" },
          },
        },
      },
      pluginAdapterDescriptors[0],
    ];
    visiblePlugins = [
      {
        ...calendarPlugin,
        id: "workflow-options-plugin",
        name: "Workflow Options Plugin",
        resource_config: { workflow_id: "daily-workflow" },
        capabilities: [
          {
            ...calendarPlugin.capabilities[0],
            id: "workflow.options",
            adapter: "workflow",
            capability_config: {
              workflow_stage: "daily",
              workflow_options: { retries: 2, notify: true },
            },
          },
        ],
      },
    ];

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "插件适配器目录" })).not.toBeNull();
    const pluginCard = screen
      .getByRole("heading", { name: "Workflow Options Plugin" })
      .closest("article");
    expect(pluginCard).not.toBeNull();
    await user.click(within(pluginCard as HTMLElement).getByRole("button", { name: "编辑" }));
    await user.clear(screen.getByLabelText("能力字段 workflow_stage 1"));
    await user.type(screen.getByLabelText("能力字段 workflow_stage 1"), "weekly");
    expect(screen.queryByLabelText("能力字段 workflow_options 1")).toBeNull();
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "workflow-options-plugin",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "workflow-options-plugin",
      )?.body,
    ).toMatchObject({
      capabilities: [
        {
          adapter: "workflow",
          capability_config: {
            workflow_stage: "weekly",
            workflow_options: { retries: 2, notify: true },
          },
        },
      ],
    });
  });

  it("saves multiple plugin capabilities with JSON schemas from the MCP page", async () => {
    const user = userEvent.setup();

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByRole("heading", { name: "已配置插件" })).not.toBeNull();
    await user.clear(screen.getByLabelText("插件 ID"));
    await user.type(screen.getByLabelText("插件 ID"), "search");
    await user.clear(screen.getByLabelText("插件名称"));
    await user.type(screen.getByLabelText("插件名称"), "Search HTTP");
    await user.clear(screen.getByLabelText("HTTP Endpoint"));
    await user.type(screen.getByLabelText("HTTP Endpoint"), "https://search.example/invoke");
    await user.clear(screen.getByLabelText("允许域名，英文逗号分隔"));
    await user.type(screen.getByLabelText("允许域名，英文逗号分隔"), "search.example");
    await user.clear(screen.getByLabelText("能力 ID 1"));
    await user.type(screen.getByLabelText("能力 ID 1"), "search.query");
    await user.clear(screen.getByLabelText("权限类 1"));
    await user.type(screen.getByLabelText("权限类 1"), "search.read");
    fireEvent.change(screen.getByLabelText("Input Schema 1"), {
      target: {
        value: JSON.stringify({ type: "object", required: ["query"], properties: { query: { type: "string" } } }),
      },
    });

    await user.click(screen.getByRole("button", { name: "添加能力" }));
    await user.type(screen.getByLabelText("能力 ID 2"), "search.summarize");
    await user.clear(screen.getByLabelText("权限类 2"));
    await user.type(screen.getByLabelText("权限类 2"), "search.write");
    fireEvent.change(screen.getByLabelText("Input Schema 2"), {
      target: {
        value: JSON.stringify({ type: "object", required: ["url"], properties: { url: { type: "string" } } }),
      },
    });
    fireEvent.change(screen.getByLabelText("Output Schema 2"), {
      target: {
        value: JSON.stringify({ type: "object", properties: { summary: { type: "string" } } }),
      },
    });

    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "search",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "search",
      )?.body,
    ).toMatchObject({
      capabilities: [
        {
          id: "search.query",
          input_schema: {
            type: "object",
            required: ["query"],
            properties: { query: { type: "string" } },
          },
          output_schema: null,
        },
        {
          id: "search.summarize",
          permission_class: "search.write",
          input_schema: {
            type: "object",
            required: ["url"],
            properties: { url: { type: "string" } },
          },
          output_schema: {
            type: "object",
            properties: { summary: { type: "string" } },
          },
        },
      ],
    });
  });

  it("loads existing plugin capability schemas into editable JSON fields", async () => {
    const user = userEvent.setup();

    render(<TestApp initialPath="/mcp" />);

    expect(await screen.findByText("Calendar HTTP")).not.toBeNull();
    const pluginSection = screen.getByRole("region", { name: "已配置插件" });
    await user.click(within(pluginSection).getByRole("button", { name: "编辑" }));

    expect((screen.getByLabelText("Input Schema 1") as HTMLTextAreaElement).value).toBe(
      JSON.stringify(calendarPlugin.capabilities[0].input_schema, null, 2),
    );
    expect((screen.getByLabelText("权限策略 1") as HTMLSelectElement).value).toBe("require_approval");
    await user.clear(screen.getByLabelText("Output Schema 1"));
    fireEvent.change(screen.getByLabelText("Output Schema 1"), {
      target: {
        value: JSON.stringify({ type: "object", properties: { event_id: { type: "string" } } }),
      },
    });
    await user.click(screen.getByRole("button", { name: "保存插件" }));

    await waitFor(() =>
      expect(
        requests.find(
          (request) =>
            request.path === "/api/v1/admin/plugins" &&
            request.method === "POST" &&
            (request.body as { id?: string }).id === "calendar",
        ),
      ).toBeTruthy(),
    );
    expect(
      requests.find(
        (request) =>
          request.path === "/api/v1/admin/plugins" &&
          request.method === "POST" &&
          (request.body as { id?: string }).id === "calendar",
      )?.body,
    ).toMatchObject({
      capabilities: [
        {
          id: "calendar.create_event",
          input_schema: calendarPlugin.capabilities[0].input_schema,
          policy_effect: "require_approval",
          output_schema: {
            type: "object",
            properties: { event_id: { type: "string" } },
          },
        },
      ],
    });
  });

  it("shows MCP, memory, and modular log pages", async () => {
    const user = userEvent.setup();

    render(<TestApp initialPath="/mcp" />);
    expect(await screen.findByText("Filesystem MCP")).not.toBeNull();
    expect(screen.getByText("healthy")).not.toBeNull();
    const capabilityTable = screen.getByRole("table", { name: "运行时能力注册表" });
    expect(within(capabilityTable).getAllByText("calculator.evaluate").length).toBeGreaterThan(0);
    expect(within(capabilityTable).getByText("summarizer")).not.toBeNull();
    expect(within(capabilityTable).getByText("workspace_root_not_configured")).not.toBeNull();
    expect(within(capabilityTable).getByText("需要审批")).not.toBeNull();
    expect(within(capabilityTable).getAllByText("无需审批").length).toBeGreaterThan(0);
    expect(within(capabilityTable).getAllByText("运行时策略").length).toBeGreaterThan(0);
    expect(requests.find((request) => request.path === "/api/v1/admin/capabilities/manifest")).toMatchObject({
      method: "GET",
    });

    cleanup();
    render(<TestApp initialPath="/memory" />);
    expect(await screen.findByText("project-policy")).not.toBeNull();
    expect(screen.getByText("tenant")).not.toBeNull();
    expect(await screen.findByText("热度 0.82")).not.toBeNull();
    expect(screen.getByText("已锁定")).not.toBeNull();
    expect(screen.getByText("项目 cube-agent")).not.toBeNull();
    expect(screen.getByText("摘要 week")).not.toBeNull();
    expect(screen.getByText("召回 3 次")).not.toBeNull();

    cleanup();
    const logsView = render(<TestApp initialPath="/logs" />);
    expect(await screen.findByRole("heading", { name: "日志" })).not.toBeNull();
    const logsMain = within(logsView.container.querySelector("main") as HTMLElement);
    expect(logsMain.getByRole("link", { name: /审计日志/ })).not.toBeNull();
    expect(logsMain.getByRole("link", { name: /模型配置与调用错误/ })).not.toBeNull();
    expect(logsMain.getByRole("link", { name: /模式运行错误/ })).not.toBeNull();

    cleanup();
    render(<TestApp initialPath="/logs/model" />);
    expect(await screen.findByRole("heading", { name: "模型配置与调用错误", level: 2 })).not.toBeNull();
    expect(await screen.findByText("provider returned status=401")).not.toBeNull();
    expect(screen.getByText("anthropic preflight latency is high")).not.toBeNull();
    expect(screen.getByRole("checkbox", { name: "Select all logs in current module" })).not.toBeNull();
    expect(screen.getByRole("checkbox", { name: "Select log model-error-1" })).not.toBeNull();
    expect(screen.queryByText("dispatch runtime failed")).toBeNull();

    await user.type(screen.getByRole("searchbox", { name: "搜索日志" }), "anthropic");
    expect(screen.queryByText("provider returned status=401")).toBeNull();
    expect(screen.getByText("anthropic preflight latency is high")).not.toBeNull();

    await user.clear(screen.getByRole("searchbox", { name: "搜索日志" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "日志级别" }), "error");
    expect(screen.getByText("provider returned status=401")).not.toBeNull();
    expect(screen.queryByText("anthropic preflight latency is high")).toBeNull();

    await user.selectOptions(screen.getByRole("combobox", { name: "日志级别" }), "all");
    await user.type(screen.getByRole("textbox", { name: "按日志来源筛选" }), "models.probe");
    const logTable = screen.getByRole("table", { name: "模型配置与调用错误列表" });
    expect(within(logTable).getByText("anthropic preflight latency is high")).not.toBeNull();
    expect(within(logTable).queryByText("provider returned status=401")).toBeNull();

    cleanup();
    render(<TestApp initialPath="/logs/audit" />);
    expect(await screen.findByRole("heading", { name: "审计日志", level: 2 })).not.toBeNull();
    expect(screen.getByText("对话提交")).not.toBeNull();
    expect(screen.getByText(/用户 11111111-1111-4111-8111-111111111111 \/ 对话 conv-audit-user-1/)).not.toBeNull();
    await user.type(screen.getByRole("textbox", { name: "按日志详情筛选" }), "conv-audit-user-1");
    const auditTable = screen.getByRole("table", { name: "审计日志列表" });
    expect(within(auditTable).getByText("对话提交")).not.toBeNull();
    expect(within(auditTable).queryByText("config.publish")).toBeNull();
    cleanup();
    render(<TestApp initialPath="/logs/audit?details=auth.login" />);
    const loginAuditTable = await screen.findByRole("table", { name: "审计日志列表" });
    expect(within(loginAuditTable).getAllByText("auth.login").length).toBeGreaterThan(0);
    expect(within(loginAuditTable).queryByText("对话提交")).toBeNull();

    cleanup();
    render(<TestApp initialPath="/logs/audit?details=run.submit" />);
    const conversationAuditTable = await screen.findByRole("table", { name: "审计日志列表" });
    expect(within(conversationAuditTable).getByText("对话提交")).not.toBeNull();
    expect(within(conversationAuditTable).queryByText("auth.login")).toBeNull();
  });

  it("shows Hermes learning by time and conversation id with detail confirmation", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/hermes" />);

    expect(await screen.findByRole("table", { name: /Hermes/ })).not.toBeNull();
    expect(screen.queryByText("请求 Hermes 推荐")).toBeNull();
    expect(screen.queryByText("推荐结果")).toBeNull();
    expect(screen.getByText("conv-architecture-1")).not.toBeNull();
    expect(screen.getAllByText("2026-08-07T00:04:00Z").length).toBeGreaterThan(0);
    await user.click(
      screen.getByRole("link", { name: "查看 conv-architecture-1 的 Hermes 学习详情" }),
    );

    expect(await screen.findByText(hermesInsight.user_summary)).not.toBeNull();
    expect(screen.getByText(hermesInsight.lesson)).not.toBeNull();
    expect(screen.getByText(hermesInsight.summary)).not.toBeNull();
    await user.click(screen.getByRole("button", { name: /确认/ }));

    await waitFor(() => expect(screen.getByText("2026-08-07T00:05:00Z")).not.toBeNull());
  });

  it("separates Hermes conversation memory from scheduler observations", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/hermes?category=scheduler" />);

    const table = await screen.findByRole("table", { name: /Hermes/ });
    expect(within(table).getByRole("cell", { name: "调度观察" })).not.toBeNull();
    expect(within(table).getByText("conv-workflow-2")).not.toBeNull();
    expect(within(table).queryByText("conv-architecture-1")).toBeNull();

    await user.click(screen.getByRole("checkbox", { name: "Select all visible Hermes learning records" }));
    await user.click(screen.getByRole("button", { name: /批量确认待确认学习/ }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/hermes/bulk-confirm")).toMatchObject({
        method: "POST",
        body: { ids: ["hermes_run_22222222222222222222222222222222"] },
      }),
    );
  });

  it("explains when Hermes filters hide scheduler learning records", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/hermes" />);

    expect(await screen.findByRole("table", { name: /Hermes/ })).not.toBeNull();
    await user.selectOptions(screen.getByRole("combobox", { name: "按 Hermes 分类筛选" }), "conversation");
    await user.type(screen.getByRole("searchbox", { name: "快速搜索 Hermes 学习" }), "conv-workflow-2");

    expect(await screen.findByText("当前筛选隐藏了调度观察记录")).not.toBeNull();
    expect(screen.getByText(/自动运行学习通常归类在“调度观察”/)).not.toBeNull();
  });

  it("bulk selects Hermes learning records and confirms them through one batch API call", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/hermes" />);

    expect(await screen.findByRole("checkbox", { name: "Select all visible Hermes learning records" })).not.toBeNull();
    await user.click(screen.getByRole("checkbox", { name: "Select all visible Hermes learning records" }));
    await user.click(screen.getByRole("button", { name: /批量确认待确认学习/ }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/hermes/bulk-confirm")).toMatchObject({
        method: "POST",
        body: { ids: ["hermes_run_22222222222222222222222222222222", "hermes_run_11111111111111111111111111111111"] },
      }),
    );
  });

  it("confirms a Hermes learning record directly from the table", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/hermes" />);

    expect(await screen.findByRole("table", { name: /Hermes/ })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "确认 Hermes 学习 hermes_run_11111111111111111111111111111111" }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/hermes/hermes_run_11111111111111111111111111111111/confirm")).toMatchObject({
        method: "POST",
      }),
    );
  });

  it("clears Hermes bulk selection when select all is clicked again", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/hermes" />);

    const selectAll = await screen.findByRole("checkbox", { name: "Select all visible Hermes learning records" });
    const confirmButton = screen.getByRole("button", { name: /批量确认待确认学习/ }) as HTMLButtonElement;
    const deleteButton = screen.getByRole("button", { name: /批量删除已选学习/ }) as HTMLButtonElement;

    expect(confirmButton.disabled).toBe(true);
    expect(deleteButton.disabled).toBe(true);
    await user.click(selectAll);
    expect(screen.getByText("当前结果已选 2")).not.toBeNull();
    expect(confirmButton.disabled).toBe(false);
    expect(deleteButton.disabled).toBe(false);
    await user.click(selectAll);

    expect(screen.getByText("当前结果已选 0")).not.toBeNull();
    expect(confirmButton.disabled).toBe(true);
    expect(deleteButton.disabled).toBe(true);
  });

  it("bulk deletes selected Hermes learning records through one batch API call", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/hermes" />);

    expect(await screen.findByRole("checkbox", { name: "Select all visible Hermes learning records" })).not.toBeNull();
    await user.click(screen.getByRole("checkbox", { name: "Select all visible Hermes learning records" }));
    await user.click(screen.getByRole("button", { name: /批量删除已选学习/ }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/hermes/bulk-delete")).toMatchObject({
        method: "POST",
        body: { ids: ["hermes_run_22222222222222222222222222222222", "hermes_run_11111111111111111111111111111111"] },
      }),
    );
    await waitFor(() => expect(screen.queryByText("conv-architecture-1")).toBeNull());
    expect(screen.queryByText("conv-workflow-2")).toBeNull();
  });

  it("deletes a Hermes learning record from the table", async () => {
    const user = userEvent.setup();
    render(<TestApp initialPath="/hermes" />);

    expect(await screen.findByRole("table", { name: /Hermes/ })).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "删除 Hermes 学习 hermes_run_11111111111111111111111111111111" }));

    await waitFor(() =>
      expect(requests.find((request) => request.path === "/api/v1/admin/hermes/hermes_run_11111111111111111111111111111111")).toMatchObject({
        method: "DELETE",
      }),
    );
    await waitFor(() => expect(screen.queryByText("conv-architecture-1")).toBeNull());
    expect(screen.getByText("conv-workflow-2")).not.toBeNull();
  });

  it("shows detailed API errors on run list loading failures", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = new URL(String(input), "https://agent-hub.test").pathname;
        if (path === "/api/v1/auth/me") {
          return jsonResponse({
            user_id: "11111111-1111-4111-8111-111111111111",
            tenant_id: "33333333-3333-4333-8333-333333333333",
            role: "super_admin",
          });
        }
        if (path === "/api/v1/admin/runs") {
          return jsonResponse(
            { error: { code: "service_unavailable", message: "database is not ready" } },
            { status: 503, headers: { "X-Error-ID": "err_123" } },
          );
        }
        if (path === "/api/v1/admin/settings") return jsonResponse(settings);
        if (path === "/api/v1/admin/agents") return jsonResponse(agents);
        if (path === "/api/v1/admin/workflows") return jsonResponse(workflows);
        return jsonResponse({ error: { code: "not_found", message: "not found" } }, { status: 404 });
      }),
    );

    render(<TestApp initialPath="/" />);

    expect((await screen.findByRole("alert")).textContent).toBe(
      "会话列表加载失败: database is not ready (服务暂不可用, HTTP 503, error err_123)",
    );
  });
});
