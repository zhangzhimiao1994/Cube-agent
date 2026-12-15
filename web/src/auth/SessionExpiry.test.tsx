import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

import { api } from "../api/client";
import { LoginPage } from "../pages/LoginPage";
import { RunsPage } from "../pages/RunsPage";
import { AuthProvider, RequireAuth, useAuth } from "./AuthProvider";

const actor = { tenant_id: "t", user_id: "a", role: "operator" };
const detail = "/api/v1/admin/conversations/real";
const tokenKey = "agent_hub_access_token";
const tenantKey = "agent_hub_tenant_id";

afterEach(async () => {
  cleanup();
  await api.logout();
  vi.unstubAllGlobals();
});

function Logout() {
  const auth = useAuth();
  return <button onClick={() => void auth.logout()}>退出</button>;
}

async function open(next = actor, initial = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  sessionStorage.setItem(tokenKey, "token");
  sessionStorage.setItem(tenantKey, actor.tenant_id);
  const calls: string[] = [];
  let signedInAgain = false;
  const fetcher = vi.fn(async (input: string, init: RequestInit) => {
    const path = input.split("?")[0];
    calls.push((init.method ?? "GET") + " " + path);
    if (path === "/api/v1/auth/me") return Response.json(actor);
    if (path === "/api/v1/auth/login") {
      signedInAgain = true;
      return Response.json({ access_token: "token", token_type: "bearer", principal: next });
    }
    if (input.includes("/conversations?archived=false") && !signedInAgain) {
      return Response.json([{ conversation_id: "real", title: "History", project_id: "p", project_label: "Project" }]);
    }
    if (path === detail) return Response.json({
      conversation_id: "real", title: signedInAgain ? "FRESH_DETAIL" : "OLD_DETAIL", runs: [],
    });
    if (path.endsWith("/pause")) return Response.json({}, { status: 401 });
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[initial]}>
    <AuthProvider><Routes>
      <Route path="/" element={<RequireAuth><Logout /><RunsPage /></RequireAuth>} />
      <Route path="/login" element={<LoginPage />} />
    </Routes></AuthProvider>
  </MemoryRouter></QueryClientProvider>);
  await screen.findByRole("button", { name: "退出" });
  if (initial === "/") {
    fireEvent.click(await screen.findByRole("button", { name: "打开项目与会话" }));
    fireEvent.click(await screen.findByRole("button", { name: "进入项目 Project" }));
    fireEvent.click(await screen.findByRole("button", { name: "进入会话 History" }));
    await screen.findByText("会话：OLD_DETAIL");
  }
  return { client, calls, fetcher };
}

async function expire() {
  await act(async () => {
    await expect(api.pauseRun("once")).rejects.toMatchObject({ status: 401 });
  });
  expect(screen.queryByText(/登录已过期/)).not.toBeNull();
}

async function submitLogin() {
  fireEvent.change(await screen.findByLabelText("Username"), { target: { value: "a" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "test-only" } });
  fireEvent.click(screen.getByRole("button", { name: "进入工作台" }));
}

async function login() {
  await submitLogin();
  await screen.findByRole("button", { name: "退出" });
}

it("retires the expired identity and reads only the confirmed conversation again without replay", async () => {
  const { client, calls, fetcher } = await open();
  let finish!: (response: Response) => void;
  fetcher.mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve; }));
  const late = api.users();
  await expire();
  expect(calls.at(-1)).toBe("POST /api/v1/admin/runs/once/pause");
  expect(client.getQueryCache().getAll()).toHaveLength(0);
  expect(sessionStorage.getItem(tokenKey)).toBeNull();
  expect(sessionStorage.getItem(tenantKey)).toBeNull();
  expect(document.body.textContent).not.toContain("OLD_DETAIL");
  await login();
  await screen.findByText("会话：FRESH_DETAIL");
  expect(calls.filter(c => !c.startsWith("GET "))).toEqual([
    "POST /api/v1/admin/runs/once/pause", "POST /api/v1/auth/login",
  ]);
  // A new login may even receive identical token bytes.
  await act(async () => {
    finish(Response.json({}, { status: 401 }));
    await expect(late).rejects.toMatchObject({ status: 401 });
  });
  expect(sessionStorage.getItem(tokenKey)).toBe("token");
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(JSON.stringify([sessionStorage, localStorage])).not.toMatch(/test-only|OLD_DETAIL|real/);
});

it.each([{ user_id: "b" }, { tenant_id: "other" }, { role: "viewer" }])(
  "drops the return target when the principal changes %j", async change => {
    const { calls } = await open({ ...actor, ...change });
    await expire();
    await login();
    expect(calls.slice(calls.indexOf("POST /api/v1/auth/login"))).not.toContain("GET " + detail);
  },
);

it("does not carry a conversation across explicit logout", async () => {
  const { calls } = await open();
  fireEvent.click(screen.getByRole("button", { name: "退出" }));
  await login();
  expect(calls.slice(calls.indexOf("POST /api/v1/auth/login"))).not.toContain("GET " + detail);
});

it("keeps the target through bad credentials but never saves a password", async () => {
  const { fetcher } = await open();
  await expire();
  fetcher.mockResolvedValueOnce(Response.json({
    error: { code: "invalid_credentials", message: "invalid" },
  }, { status: 401 }));
  await submitLogin();
  expect((await screen.findByRole("alert")).textContent).toContain("账号或密码不对");
  expect(screen.getByLabelText<HTMLInputElement>("Password").value).toBe("");
  await login();
  await screen.findByText("会话：FRESH_DETAIL");
});

it("can sign in while startup is pending and ignores its late 401", async () => {
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path.startsWith("/api/v1/auth/me")) return pending;
    return Response.json({ access_token: "fresh", token_type: "bearer", principal: actor });
  }));
  render(<MemoryRouter initialEntries={["/login"]}><AuthProvider><Routes>
    <Route path="/login" element={<LoginPage />} />
    <Route path="/" element={<RequireAuth><Logout /></RequireAuth>} />
  </Routes></AuthProvider></MemoryRouter>);
  await login();
  await act(async () => finish(Response.json({}, { status: 401 })));
  expect(sessionStorage.getItem(tokenKey)).toBe("fresh");
  expect(screen.queryByLabelText("Password")).toBeNull();
});

it("recovers after a polling 401 on the active conversation itself", async () => {
  const { client, fetcher } = await open();
  fetcher.mockResolvedValueOnce(Response.json({}, { status: 401 }));
  await act(() => client.refetchQueries({ queryKey: ["conversation", "real"] }));
  await screen.findByText(/登录已过期/);
  await login();
  await screen.findByText("会话：FRESH_DETAIL");
});

it("does not reopen an unconfirmed URL", async () => {
  const { calls } = await open(actor, "/?conversation=unconfirmed");
  await screen.findByText(/当前会话读取失败/);
  await expire();
  await login();
  expect(calls.filter(c => c.endsWith("/unconfirmed"))).toHaveLength(1);
});

it("leaves a forbidden read local and does not retain its revoked target", async () => {
  const { client, fetcher, calls } = await open();
  fetcher.mockResolvedValueOnce(Response.json({}, { status: 403 }));
  await act(() => client.refetchQueries({ queryKey: ["conversation", "real"] }));
  await screen.findByText("会话：会话不可用");
  expect(sessionStorage.getItem(tokenKey)).toBe("token");
  await expire();
  await login();
  expect(calls.slice(calls.indexOf("POST /api/v1/auth/login"))).not.toContain("GET " + detail);
});

it.each([
  ["read", () => api.users()],
  ["delete", () => api.deleteUser("fixture")],
  ["upload", () => api.uploadAttachment(new File(["data"], "file.txt"))],
  ["download", () => api.downloadGeneratedArtifact("/api/v1/runs/a/artifacts/b/download")],
] as const)("handles %s 401 for a session authenticated by me alone", async (_, request) => {
  const { fetcher } = await open();
  sessionStorage.removeItem(tokenKey);
  fetcher.mockResolvedValueOnce(Response.json({}, { status: 401 }));
  await act(async () => { await expect(request()).rejects.toMatchObject({ status: 401 }); });
  expect(screen.queryByText(/登录已过期/)).not.toBeNull();
  expect(sessionStorage.getItem(tenantKey)).toBeNull();
});
