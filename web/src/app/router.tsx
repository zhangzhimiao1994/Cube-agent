import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { lazy, Suspense } from "react";
import { BrowserRouter, MemoryRouter, Navigate, Route, Routes } from "react-router-dom";

import { AppShell } from "./AppShell";
import { AuthProvider, RequireAuth } from "../auth/AuthProvider";
import { LoginPage } from "../pages/LoginPage";
import { MODULE_GROUPS } from "./navigation";

const AgentsPage = lazy(() => import("../pages/AgentsPage").then((module) => ({ default: module.AgentsPage })));
const AttachmentsPage = lazy(() => import("../pages/AttachmentsPage").then((module) => ({ default: module.AttachmentsPage })));
const ChannelsPage = lazy(() => import("../pages/ChannelsPage").then((module) => ({ default: module.ChannelsPage })));
const ConfigPage = lazy(() => import("../pages/ConfigPage").then((module) => ({ default: module.ConfigPage })));
const EvolutionPage = lazy(() => import("../pages/EvolutionPage").then((module) => ({ default: module.EvolutionPage })));
const ExecutionEnvironmentsPage = lazy(() => import("../pages/ExecutionEnvironmentsPage").then((module) => ({ default: module.ExecutionEnvironmentsPage })));
const HermesPage = lazy(() => import("../pages/HermesPage").then((module) => ({ default: module.HermesPage })));
const LogsPage = lazy(() => import("../pages/LogsPage").then((module) => ({ default: module.LogsPage })));
const MainAgentPage = lazy(() => import("../pages/MainAgentPage").then((module) => ({ default: module.MainAgentPage })));
const McpPage = lazy(() => import("../pages/McpPage").then((module) => ({ default: module.McpPage })));
const ModelsPage = lazy(() => import("../pages/ModelsPage").then((module) => ({ default: module.ModelsPage })));
const OpenClawPage = lazy(() => import("../pages/OpenClawPage").then((module) => ({ default: module.OpenClawPage })));
const ModuleHubPage = lazy(() => import("../pages/ModuleHubPage").then((module) => ({ default: module.ModuleHubPage })));
const RunDetailPage = lazy(() => import("../pages/RunDetailPage").then((module) => ({ default: module.RunDetailPage })));
const RunsPage = lazy(() => import("../pages/RunsPage").then((module) => ({ default: module.RunsPage })));
const SchedulesPage = lazy(() => import("../pages/SchedulesPage").then((module) => ({ default: module.SchedulesPage })));
const SetupPage = lazy(() => import("../pages/SetupPage").then((module) => ({ default: module.SetupPage })));
const SkillsPage = lazy(() => import("../pages/SkillsPage").then((module) => ({ default: module.SkillsPage })));
const UsersPage = lazy(() => import("../pages/UsersPage").then((module) => ({ default: module.UsersPage })));
const WorkflowsPage = lazy(() => import("../pages/WorkflowsPage").then((module) => ({ default: module.WorkflowsPage })));
const WebsitePreviewPage = lazy(() => import("../pages/WebsitePreviewPage").then((module) => ({ default: module.WebsitePreviewPage })));

const queryClient = new QueryClient({
  defaultOptions: {
    queries: { retry: false },
    mutations: { retry: false },
  },
});

export function AppRoutes() {
  const routes = (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/setup" element={<SetupPage />} />
      <Route path="/website-preview/:previewId" element={<RequireAuth><WebsitePreviewPage /></RequireAuth>} />
      <Route
        path="/"
        element={
          <RequireAuth>
            <AppShell />
          </RequireAuth>
        }
      >
        <Route index element={<RunsPage />} />
        {MODULE_GROUPS.map((group) => (
          <Route key={group.id} path={group.to.slice(1)} element={<ModuleHubPage group={group} />} />
        ))}
        <Route path="runs/:runId" element={<RunDetailPage />} />
        <Route path="evolution" element={<EvolutionPage />} />
        <Route path="execution-environments" element={<ExecutionEnvironmentsPage />} />
        <Route path="config" element={<ConfigPage />} />
        <Route path="main-agent" element={<MainAgentPage />} />
        <Route path="models" element={<ModelsPage />} />
        <Route path="openclaw" element={<OpenClawPage />} />
        <Route path="multimedia" element={<Navigate to="/models" replace />} />
        <Route path="attachments" element={<AttachmentsPage />} />
        <Route path="agents" element={<AgentsPage />} />
        <Route path="workflows" element={<WorkflowsPage />} />
        <Route path="schedules" element={<SchedulesPage />} />
        <Route path="skills" element={<SkillsPage />} />
        <Route path="mcp" element={<McpPage />} />
        <Route path="channels" element={<ChannelsPage />} />
        <Route path="memory" element={<Navigate to="/hermes?view=memory" replace />} />
        <Route path="hermes" element={<HermesPage />} />
        <Route path="hermes/:insightId" element={<HermesPage />} />
        <Route path="users" element={<UsersPage />} />
        <Route path="logs" element={<LogsPage />} />
        <Route path="logs/:module" element={<LogsPage />} />
        <Route path="audit" element={<Navigate to="/logs/audit" replace />} />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );

  return <Suspense fallback={<p role="status">正在加载页面…</p>}>{routes}</Suspense>;
}

export function AppRouter() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <AuthProvider>
          <AppRoutes />
        </AuthProvider>
      </BrowserRouter>
    </QueryClientProvider>
  );
}

export function TestApp({ initialPath = "/" }: { initialPath?: string }) {
  const testClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return (
    <QueryClientProvider client={testClient}>
      <MemoryRouter initialEntries={[initialPath]}>
        <AuthProvider>
          <AppRoutes />
        </AuthProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}
