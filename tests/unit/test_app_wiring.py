import asyncio
import base64
import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, Self, cast
from uuid import UUID, uuid4

import pytest
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_hub import app as app_module
from agent_hub.api.routers.admin import (
    InMemoryAdminResourceService,
    MainAgentConfigResponse,
    MainAgentModelConfig,
    ModelDeploymentResponse,
    SystemSettingsResponse,
)
from agent_hub.app import (
    _ConfigBackedMultimediaGenerationExecutor,
    _infer_main_agent_context_window_tokens,
    _MainAgentContextWindowGetter,
    _MainAgentModeRouter,
    _web_ui_response,
    create_app,
)
from agent_hub.auth.models import AuthenticatedPrincipal, InvalidCredentials, Role
from agent_hub.channels.feishu.media import FeishuMediaService
from agent_hub.channels.feishu.media_factory import build_feishu_media_service_factory
from agent_hub.channels.feishu.settings import FeishuSettings
from agent_hub.channels.feishu.websocket import FeishuWebSocketClient
from agent_hub.config.repository import ConfigRevision, ConfigStatus
from agent_hub.domain.runs import TaskMode
from agent_hub.harness.types import HarnessPolicy, HarnessTaskRequirements
from agent_hub.models.capacity import CapacityLease
from agent_hub.models.gateway import CapacityController
from agent_hub.models.registry import NoCapableDeployment
from agent_hub.models.types import (
    Deployment,
    ModelCapability,
    ModelRequest,
    ModelResponse,
    TokenUsage,
)
from agent_hub.multimodal.generation import MultimediaGenerationKind
from agent_hub.multimodal.minimax import MiniMaxGeneratedVideo
from agent_hub.multimodal.video_providers import TextToVideoProviderRouter
from agent_hub.routing.types import RiskLevel
from agent_hub.runs.artifacts import PostgresArtifactRepository
from agent_hub.runtime.contracts import RunEvent, RuntimeCheckpoint, TaskContext
from agent_hub.runtime.registry import RuntimeRegistry
from agent_hub.settings import Settings
from tests.api.test_foundation_api import (
    unwritable_default_workspace,  # noqa: F401 -- pytest fixture
)
from tests.unit.app_wiring_stack_fixture import capture_stacks

TENANT_ID = UUID("00000000-0000-4000-8000-000000000001")
OTHER_TENANT_ID = UUID("00000000-0000-4000-8000-000000000002")


class StubAuthService:
    def __init__(self) -> None:
        self.principal = AuthenticatedPrincipal(uuid4(), TENANT_ID, Role.SUPER_ADMIN)

    def authenticate_token(self, token: str) -> AuthenticatedPrincipal:
        if token != "valid-token":
            raise InvalidCredentials("bad token")
        return self.principal

    async def validate_principal(self, principal: AuthenticatedPrincipal) -> AuthenticatedPrincipal:
        if principal != self.principal:
            raise InvalidCredentials("principal is not current")
        return self.principal


class StubRateLimiter:
    pass


class StubProjectInputPreparer:
    async def __call__(self, context: TaskContext) -> TaskContext:
        raise AssertionError("lifespan wiring must not execute project preparation")


class StubConfigService:
    async def get_current(self, tenant_id: UUID) -> None:
        assert tenant_id == TENANT_ID


class PublishedConfigService:
    def __init__(self, document: dict[str, object]) -> None:
        self.document = document

    async def get_current(self, tenant_id: UUID) -> ConfigRevision | None:
        assert tenant_id == TENANT_ID
        return ConfigRevision(
            id=uuid4(),
            tenant_id=tenant_id,
            version=1,
            status=ConfigStatus.PUBLISHED,
            document=self.document,
            created_by=tenant_id,
            created_at=datetime.now(UTC),
        )


class NoopDirectRuntime:
    mode = TaskMode.DIRECT

    async def run(self, context: TaskContext) -> AsyncIterator[RunEvent]:
        del context
        if False:
            yield RunEvent(
                kind="runtime.completed",
                sequence=1,
                run_id=TENANT_ID,
                payload={},
            )

    async def save_checkpoint(self) -> RuntimeCheckpoint:
        raise AssertionError("not used")

    async def restore_checkpoint(self, checkpoint: RuntimeCheckpoint) -> None:
        del checkpoint

    async def cancel(self) -> None:
        return None


class FakeSession:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeDatabase:
    def __init__(self) -> None:
        self.session_factory = FakeSession

    async def dispose(self) -> None:
        return None


class FakeRedis:
    async def aclose(self) -> None:
        return None

    async def ping(self, **kwargs: object) -> bool:
        del kwargs
        return True


class BlockingFeishuClient:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.cancelled = threading.Event()

    async def events(self) -> Any:
        self.started.set()
        try:
            await asyncio.Event().wait()
            yield {}
        finally:
            self.cancelled.set()


def valid_settings(attachment_store_dir: Path | None = None, **overrides: object) -> Settings:
    key = base64.urlsafe_b64encode(b"x" * 32).decode("ascii").rstrip("=")
    values: dict[str, object] = {
        "jwt_signing_key": "base64url:" + key,
        "scheduler_enabled": False,
    }
    if attachment_store_dir is not None:
        values["attachment_store_dir"] = attachment_store_dir
    values.update(overrides)
    return Settings.model_validate(values)


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_starts_and_cleanly_stops_scheduler_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    started = threading.Event()
    stopped = threading.Event()
    observed_interval: list[float] = []

    async def scheduler_loop(
        tick_once: object,
        *,
        interval_seconds: float,
        sleep: object = asyncio.sleep,
    ) -> None:
        del sleep
        assert callable(tick_once)
        observed_interval.append(interval_seconds)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(app_module, "_run_scheduler_tick_loop", scheduler_loop)
    application = create_app(
        settings=valid_settings(
            project_workspace_dir=tmp_path / "workspaces",
            scheduler_enabled=True,
            scheduler_tick_interval_seconds=1.25,
        ),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=object(),
        rate_limiter=object(),
        config_service=object(),
        admin_resource_service=InMemoryAdminResourceService(),
        user_admin_service=object(),
        run_service=object(),
    )

    with TestClient(application):
        assert started.wait(timeout=1)
        assert application.state.scheduler_task is not None

    assert stopped.wait(timeout=1)
    assert application.state.scheduler_task is None
    assert observed_interval == [1.25]


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_does_not_start_scheduler_loop_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    started = threading.Event()

    async def scheduler_loop(*args: object, **kwargs: object) -> None:
        del args, kwargs
        started.set()

    monkeypatch.setattr(app_module, "_run_scheduler_tick_loop", scheduler_loop)
    application = create_app(
        settings=valid_settings(scheduler_enabled=False, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=object(),
        rate_limiter=object(),
        config_service=object(),
        admin_resource_service=InMemoryAdminResourceService(),
        user_admin_service=object(),
        run_service=object(),
    )

    with TestClient(application):
        assert application.state.scheduler_task is None

    assert not started.is_set()


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_initializes_trusted_capability_environment_manager(
    tmp_path: Path,
) -> None:
    environment_root = tmp_path / "capability-environments"
    application = create_app(
        settings=valid_settings(
            project_workspace_dir=tmp_path / "workspaces",
            capability_environment_root_dir=environment_root,
            capability_environment_disk_quota_bytes=8 * 1024 * 1024,
        ),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=object(),
        rate_limiter=object(),
        config_service=object(),
        admin_resource_service=InMemoryAdminResourceService(),
        user_admin_service=object(),
        run_service=object(),
    )

    with TestClient(application):
        assert application.state.capability_installer_service is not None
        assert (environment_root / ".staging").is_dir()
        assert (environment_root / ".locks").is_dir()


def test_web_ui_rejects_sibling_path_with_shared_prefix(tmp_path: Path) -> None:
    web_root = tmp_path / "web"
    web_root.mkdir()
    (web_root / "index.html").write_text("index", encoding="utf-8")
    sibling = tmp_path / "web-evil"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("secret", encoding="utf-8")

    response = _web_ui_response(web_root, "../web-evil/secret.txt")

    assert isinstance(response, FileResponse)
    assert Path(response.path) == web_root / "index.html"


def test_public_ui_compresses_only_asset_transfers(tmp_path: Path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    source = b"const counter = 0;\n" * 100
    (assets / "index-test.js").write_bytes(source)
    (tmp_path / "index.html").write_bytes(b"<p>Login</p>" * 100)
    client = TestClient(create_app(settings=Settings(web_dir=tmp_path)))

    gzip_asset = client.get("/assets/index-test.js", headers={"Accept-Encoding": "gzip"})
    assert gzip_asset.headers["content-encoding"] == "gzip"
    assert "accept-encoding" in gzip_asset.headers["vary"].lower()
    assert gzip_asset.content == source

    identity = client.get("/assets/index-test.js", headers={"Accept-Encoding": "gzip;q=0, identity"})
    assert "content-encoding" not in identity.headers
    assert "accept-encoding" in identity.headers["vary"].lower()

    range_request = client.get(
        "/assets/index-test.js", headers={"Accept-Encoding": "gzip", "Range": "bytes=0-14"}
    )
    assert range_request.status_code == 206
    assert "content-encoding" not in range_request.headers
    assert range_request.content == source[:15]
    assert "content-encoding" not in client.get("/login", headers={"Accept-Encoding": "gzip"}).headers


def test_create_app_mounts_feishu_webhook_on_main_api() -> None:
    application = create_app(
        auth_service=object(),
        rate_limiter=object(),
        config_service=object(),
        run_service=object(),
    )

    paths = {getattr(route, "path", "") for route in application.routes}

    assert "/channels/feishu/events" in paths
    assert application.state.channel_runtime_config is None


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_wires_production_feishu_media_service_factory(tmp_path: Path) -> None:
    application = create_app(
        settings=valid_settings(tmp_path, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=StubConfigService(),
        admin_resource_service=InMemoryAdminResourceService(),
        user_admin_service=object(),
        run_service=object(),
    )

    with TestClient(application):
        factory = getattr(application.state, "feishu_media_service_factory", None)
        assert callable(factory)
        service = factory(
            FeishuSettings.model_validate(
                {
                    "app_id": "cli_runtime",
                    "app_secret": "secret",
                    "verification_token": "token",
                    "encrypt_key": "encrypt-key",
                    "transport": "webhook",
                }
            )
        )

    assert isinstance(service, FeishuMediaService)



@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_starts_feishu_websocket_when_runtime_config_enables_it(
    tmp_path: Path,
) -> None:
    client = BlockingFeishuClient()
    created_settings: list[FeishuSettings] = []

    async def client_factory(settings: FeishuSettings) -> FeishuWebSocketClient:
        created_settings.append(settings)
        return client

    admin_service = InMemoryAdminResourceService()
    admin_service.channel_config["feishu"] = {
        "FEISHU_APP_ID": "cli_runtime",
        "FEISHU_APP_SECRET": "secret",
        "FEISHU_TRANSPORT": "websocket",
    }
    application = create_app(
        settings=valid_settings(tmp_path, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=StubConfigService(),
        admin_resource_service=admin_service,
        user_admin_service=object(),
        run_service=object(),
        feishu_websocket_client_factory=client_factory,
    )

    with TestClient(application):
        assert client.started.wait(timeout=1)
        connector = getattr(application.state, "feishu_websocket_connector", None)
        task = getattr(application.state, "feishu_websocket_task", None)
        assert connector is not None
        assert task is not None
        assert created_settings[0].app_id == "cli_runtime"

    assert task.done()
    assert client.cancelled.wait(timeout=1)

@pytest.mark.usefixtures("unwritable_default_workspace")
def test_channel_status_exposes_feishu_websocket_runtime_diagnostics(
    tmp_path: Path,
) -> None:
    client = BlockingFeishuClient()

    async def client_factory(settings: FeishuSettings) -> FeishuWebSocketClient:
        return client

    admin_service = InMemoryAdminResourceService()
    admin_service.channel_config["feishu"] = {
        "FEISHU_APP_ID": "cli_runtime",
        "FEISHU_APP_SECRET": "secret",
        "FEISHU_TRANSPORT": "websocket",
    }
    application = create_app(
        settings=valid_settings(tmp_path, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=StubConfigService(),
        admin_resource_service=admin_service,
        user_admin_service=object(),
        run_service=object(),
        feishu_websocket_client_factory=client_factory,
    )

    with TestClient(application) as api:
        assert client.started.wait(timeout=1)
        response = api.get(
            "/api/v1/admin/channels",
            headers={"Authorization": "Bearer valid-token"},
        )

    assert response.status_code == 200
    feishu = next(item for item in response.json() if item["id"] == "feishu")
    assert feishu["runtime"] == {
        "status": "running",
        "ready": True,
        "connection_attempts": 1,
        "reconnects": 0,
        "received_events": 0,
        "submitted_messages": 0,
        "ignored_events": 0,
        "failures": 0,
        "last_error_type": None,
        "last_error_message": None,
    }

@pytest.mark.usefixtures("unwritable_default_workspace")
def test_feishu_websocket_restarts_when_channel_config_changes(
    tmp_path: Path,
) -> None:
    first_client = BlockingFeishuClient()
    second_client = BlockingFeishuClient()
    clients = [first_client, second_client]
    created_settings: list[FeishuSettings] = []

    async def client_factory(settings: FeishuSettings) -> FeishuWebSocketClient:
        created_settings.append(settings)
        return clients.pop(0)

    admin_service = InMemoryAdminResourceService()
    application = create_app(
        settings=valid_settings(tmp_path, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=StubConfigService(),
        admin_resource_service=admin_service,
        user_admin_service=object(),
        run_service=object(),
        feishu_websocket_client_factory=client_factory,
    )

    with TestClient(application) as api:
        assert getattr(application.state, "feishu_websocket_connector", None) is None

        saved = api.post(
            "/api/v1/admin/channels/feishu/config",
            headers={"Authorization": "Bearer valid-token"},
            json={
                "values": {
                    "FEISHU_TRANSPORT": "websocket",
                    "FEISHU_APP_ID": "cli_runtime",
                    "FEISHU_APP_SECRET": "secret",
                }
            },
        )

        assert saved.status_code == 200
        assert first_client.started.wait(timeout=1)
        assert created_settings[-1].app_id == "cli_runtime"
        assert getattr(application.state, "feishu_websocket_connector", None) is not None

        updated = api.post(
            "/api/v1/admin/channels/feishu/config",
            headers={"Authorization": "Bearer valid-token"},
            json={
                "values": {
                    "FEISHU_APP_ID": "cli_runtime_2",
                    "FEISHU_APP_SECRET": "secret-2",
                }
            },
        )

        assert updated.status_code == 200
        assert first_client.cancelled.wait(timeout=1)
        assert second_client.started.wait(timeout=1)
        assert created_settings[-1].app_id == "cli_runtime_2"

        cleared = api.delete(
            "/api/v1/admin/channels/feishu/config",
            headers={"Authorization": "Bearer valid-token"},
        )

        assert cleared.status_code == 200
        assert second_client.cancelled.wait(timeout=1)
        assert getattr(application.state, "feishu_websocket_connector", None) is None


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_wires_production_multimedia_generation_executor(tmp_path: Path) -> None:
    application = create_app(
        settings=valid_settings(tmp_path, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=StubConfigService(),
        admin_resource_service=InMemoryAdminResourceService(),
        user_admin_service=object(),
        run_service=object(),
    )

    with TestClient(application):
        executor = getattr(application.state, "multimedia_generation_executor", None)

    assert isinstance(executor, _ConfigBackedMultimediaGenerationExecutor)


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_wires_harness_scheduler_from_published_config(tmp_path: Path) -> None:
    config_service = PublishedConfigService(
        {
            "models": {
                "main": {
                    "deployments": [
                        {
                            "provider": "deepseek",
                            "model": "deepseek-chat",
                            "credential_ref": "secret://deepseek",
                            "quota_scope_id": "deepseek-account",
                            "max_concurrency": 4,
                            "capabilities": ["text", "tool_calling"],
                        }
                    ]
                }
            },
            "agents": [
                {
                    "id": "main-agent",
                    "role": "Main Agent",
                    "prompt": "Help with coding work.",
                    "model": "main",
                }
            ],
        }
    )
    application = create_app(
        settings=valid_settings(tmp_path, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=config_service,
        admin_resource_service=InMemoryAdminResourceService(),
        user_admin_service=object(),
        runtime_registry=RuntimeRegistry((NoopDirectRuntime(),)),
    )

    with TestClient(application):
        service = application.state.run_service
        scheduler = service._harness_scheduler

    assert scheduler is not None
    assert scheduler.select(
        tenant_id=TENANT_ID,
        mode=TaskMode.DIRECT,
        requirements=HarnessTaskRequirements(
            required_capabilities=frozenset({"text", "tool_calling"})
        ),
        policy=HarnessPolicy(),
        hermes_hint=None,
    ).selected_provider == "deepseek"


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_wires_runtime_mcp_and_plugin_manifest_sources(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}

    class Source:
        def __init__(self, capability_id: str, kind: str) -> None:
            self.capability_id = capability_id
            self.kind = kind

        def manifests_for_tenant(self, tenant_id: UUID) -> dict[str, object]:
            assert tenant_id == TENANT_ID
            return {
                "schema_version": 1,
                "capabilities": (
                    {
                        "id": self.capability_id,
                        "kind": self.kind,
                        "adapter": f"{self.kind}_runtime",
                    },
                ),
            }

    mcp_source = Source("search.web_search", "mcp")
    plugin_source = Source("calendar.create_event", "plugin")

    class FakeMcpService:
        async def reload(self, tenant_id: UUID | None = None) -> None:
            captured["reload_tenant_id"] = tenant_id

        def capability_manifest_source(self) -> object:
            return mcp_source

    class FakePluginService:
        async def reload(self, tenant_id: UUID | None = None) -> None:
            captured["plugin_reload_tenant_id"] = tenant_id

        def capability_manifest_source(self) -> object:
            return plugin_source


    class FakePostgresArtifactRepository(PostgresArtifactRepository):
        def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
            super().__init__(session_factory)
            captured["artifact_session_factory"] = session_factory

    async def fake_build_runtime_mcp_service(**kwargs: object) -> FakeMcpService:
        captured["mcp_service_kwargs"] = kwargs
        return FakeMcpService()

    async def fake_build_runtime_plugin_service(**kwargs: object) -> FakePluginService:
        captured["plugin_service_kwargs"] = kwargs
        return FakePluginService()


    def fake_configured_runtime_registry(**kwargs: object) -> object:
        captured["runtime_registry_kwargs"] = kwargs
        return object()

    monkeypatch.setattr(
        app_module,
        "build_runtime_mcp_service",
        fake_build_runtime_mcp_service,
    )
    monkeypatch.setattr(
        app_module,
        "build_runtime_plugin_service",
        fake_build_runtime_plugin_service,
    )
    wired = capture_stacks(monkeypatch, app_module, captured, 'runtime_stack_kwargs')
    monkeypatch.setattr(app_module, "PostgresArtifactRepository", FakePostgresArtifactRepository, raising=False)
    monkeypatch.setattr(app_module, "configured_runtime_registry", fake_configured_runtime_registry)

    application = create_app(
        settings=valid_settings(tmp_path, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=StubConfigService(),
        admin_resource_service=InMemoryAdminResourceService(),
        user_admin_service=object(),
    )

    with TestClient(application):
        assert application.state.project_input_preparer is wired.last.project_input_preparer
        assert application.state.run_service._project_input_preparer is wired.last.project_input_preparer

    runtime_kwargs = captured["runtime_stack_kwargs"]
    assert isinstance(runtime_kwargs, dict)
    tool_registry = runtime_kwargs["tool_registry"]
    manifest = tool_registry.manifests_for_tenant(TENANT_ID)
    assert manifest["capabilities"] == (
        {
            "id": "search.web_search",
            "kind": "mcp",
            "adapter": "mcp_runtime",
        },
        {
            "id": "calendar.create_event",
            "kind": "plugin",
            "adapter": "plugin_runtime",
        },
    )
    assert runtime_kwargs["mcp_backend"] is application.state.mcp_service
    assert runtime_kwargs["plugin_backend"] is application.state.plugin_service
    assert getattr(application.state, "mcp_service", None) is not None
    assert getattr(application.state, "plugin_service", None) is not None
    assert callable(getattr(application.state, "reload_mcp_runtime_config", None))
    assert callable(getattr(application.state, "reload_plugin_runtime_config", None))
    registry_kwargs = cast(dict[str, object], captured["runtime_registry_kwargs"])
    assert captured["artifact_session_factory"] is FakeSession
    assert isinstance(registry_kwargs["artifact_repository"], FakePostgresArtifactRepository)


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_registers_enabled_plugin_package_subprocess_adapters(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}

    class FakeRuntimeService:
        async def reload(self, tenant_id: UUID | None = None) -> None:
            del tenant_id

        def capability_manifest_source(self) -> object:
            return object()


    async def fake_build_runtime_mcp_service(**kwargs: object) -> FakeRuntimeService:
        del kwargs
        return FakeRuntimeService()

    async def fake_build_runtime_plugin_service(**kwargs: object) -> FakeRuntimeService:
        captured["plugin_service_kwargs"] = kwargs
        return FakeRuntimeService()

    def fake_build_plugin_package_subprocess_adapters(**kwargs: object) -> dict[str, object]:
        captured["plugin_package_adapter_kwargs"] = kwargs
        return {"calendar_python": object()}

    monkeypatch.setattr(app_module, "build_runtime_mcp_service", fake_build_runtime_mcp_service)
    monkeypatch.setattr(
        app_module,
        "build_runtime_plugin_service",
        fake_build_runtime_plugin_service,
    )
    monkeypatch.setattr(
        app_module,
        "build_plugin_package_subprocess_adapters",
        fake_build_plugin_package_subprocess_adapters,
    )
    wired = capture_stacks(monkeypatch, app_module, captured, 'runtime_stack_kwargs')
    monkeypatch.setattr(app_module, "configured_runtime_registry", lambda **kwargs: object())

    application = create_app(
        settings=valid_settings(
            tmp_path,
            project_workspace_dir=tmp_path / "workspaces",
            plugin_package_store_dir=tmp_path / "packages",
            plugin_package_subprocess_runner_enabled=True,
            plugin_package_subprocess_adapter_ids=["calendar_python"],
            plugin_package_subprocess_isolation_backend="bubblewrap",
            plugin_package_subprocess_bubblewrap_executable=tmp_path / "bwrap",
            plugin_package_subprocess_timeout_seconds=1,
            plugin_package_subprocess_max_stdin_bytes=2048,
            plugin_package_subprocess_max_stdout_bytes=1024,
            plugin_package_dependency_install_policy="offline_cache",
            plugin_package_dependency_allowlist=["python:pypi:requests==2.32.0"],
            plugin_package_dependency_cache_dir=tmp_path / "dependency-cache",
            skill_store_dir=tmp_path / "skills",
            generated_artifact_dir=tmp_path / "generated",
            capability_environment_root_dir=tmp_path / "environments",
        ),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=StubConfigService(),
        admin_resource_service=InMemoryAdminResourceService(),
        user_admin_service=object(),
    )

    with TestClient(application):
        assert application.state.project_input_preparer is wired.last.project_input_preparer
        assert application.state.run_service._project_input_preparer is wired.last.project_input_preparer

    plugin_kwargs = cast(dict[str, object], captured["plugin_service_kwargs"])
    adapters = cast(dict[str, Any], plugin_kwargs["adapters"])
    dependency_policy = cast(Any, plugin_kwargs["dependency_policy"])
    adapter_kwargs = cast(dict[str, object], captured["plugin_package_adapter_kwargs"])

    assert tuple(adapters) == ("calendar_python",)
    assert dependency_policy.install_policy == "offline_cache"
    assert dependency_policy.allowlist == frozenset({"python:pypi:requests==2.32.0"})
    assert dependency_policy.cache_dir == tmp_path / "dependency-cache"
    assert adapter_kwargs["enabled"] is True
    assert adapter_kwargs["adapter_ids"] == ("calendar_python",)
    assert adapter_kwargs["isolation_backend"] == "bubblewrap"
    assert adapter_kwargs["bubblewrap_executable"] == tmp_path / "bwrap"
    assert adapter_kwargs["timeout_seconds"] == 1
    assert adapter_kwargs["max_stdin_bytes"] == 2048
    assert adapter_kwargs["max_stdout_bytes"] == 1024
    assert adapter_kwargs["dependency_policy"] is dependency_policy
    assert set(cast(tuple[Path, ...], adapter_kwargs["protected_paths"])) >= {
        tmp_path,
        tmp_path / "workspaces",
        tmp_path / "dependency-cache",
        tmp_path / "skills",
        tmp_path / "generated",
        tmp_path / "environments",
        Path(app_module.__file__).resolve().parent,
    }
    assert (
        application.state.plugin_package_subprocess_registration_status
        == "launcher_not_found"
    )


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_publishes_runtime_invalidation_after_admin_reload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {
        "mcp_reloads": [],
        "plugin_reloads": [],
        "plugin_strict_reloads": [],
    }

    class VersionedConfigService:
        async def get_current(self, tenant_id: UUID) -> ConfigRevision | None:
            return ConfigRevision(
                id=uuid4(),
                tenant_id=tenant_id,
                version=3,
                status=ConfigStatus.PUBLISHED,
                document={
                    "models": {
                        "main": {
                            "deployments": [
                                {
                                    "provider": "deepseek",
                                    "model": "deepseek-chat",
                                    "credential_ref": "secret://deepseek",
                                    "capabilities": ["text"],
                                }
                            ]
                        }
                    },
                    "agents": [
                        {
                            "id": "main-agent",
                            "role": "Main Agent",
                            "prompt": "Help with coding work.",
                            "model": "main",
                        }
                    ],
                },
                created_by=tenant_id,
                created_at=datetime.now(UTC),
            )

    class FakeInvalidationBus:
        instances: ClassVar[list["FakeInvalidationBus"]] = []

        def __init__(self, redis_client: object) -> None:
            self.redis_client = redis_client
            self.published: list[tuple[UUID, str, int | None]] = []
            self.listen_kwargs: dict[str, object] | None = None
            self.fail_publish = False
            FakeInvalidationBus.instances.append(self)

        async def publish(
            self,
            tenant_id: UUID,
            target: object,
            *,
            config_version: int | None = None,
        ) -> None:
            if self.fail_publish:
                raise RuntimeError("invalidation publish failed")
            self.published.append((tenant_id, str(target), config_version))

        async def listen(self, **kwargs: object) -> None:
            self.listen_kwargs = dict(kwargs)
            await asyncio.Event().wait()

    class FakeMcpService:
        async def reload(self, tenant_id: UUID | None = None) -> None:
            cast(list[UUID | None], captured["mcp_reloads"]).append(tenant_id)

        def capability_manifest_source(self) -> object:
            return object()

    class FakePluginService:
        async def reload(self, tenant_id: UUID | None = None) -> None:
            cast(list[UUID | None], captured["plugin_reloads"]).append(tenant_id)

        async def reload_strict(self, tenant_id: UUID | None = None) -> None:
            cast(list[UUID | None], captured["plugin_strict_reloads"]).append(tenant_id)

        def capability_manifest_source(self) -> object:
            return object()


    async def fake_build_runtime_mcp_service(**kwargs: object) -> FakeMcpService:
        del kwargs
        return FakeMcpService()

    async def fake_build_runtime_plugin_service(**kwargs: object) -> FakePluginService:
        del kwargs
        return FakePluginService()

    monkeypatch.setattr(app_module, "RuntimeConfigInvalidationBus", FakeInvalidationBus)
    monkeypatch.setattr(
        app_module,
        "build_runtime_mcp_service",
        fake_build_runtime_mcp_service,
    )
    monkeypatch.setattr(
        app_module,
        "build_runtime_plugin_service",
        fake_build_runtime_plugin_service,
    )
    wired = capture_stacks(monkeypatch, app_module, captured, 'runtime_stack_kwargs')
    monkeypatch.setattr(app_module, "configured_runtime_registry", lambda **kwargs: object())

    application = create_app(
        settings=valid_settings(tmp_path, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=VersionedConfigService(),
        admin_resource_service=InMemoryAdminResourceService(),
        user_admin_service=object(),
    )

    with TestClient(application):
        assert application.state.project_input_preparer is wired.last.project_input_preparer
        assert application.state.run_service._project_input_preparer is wired.last.project_input_preparer
        asyncio.run(application.state.reload_mcp_runtime_config(OTHER_TENANT_ID))
        asyncio.run(application.state.reload_plugin_runtime_config(OTHER_TENANT_ID))
        asyncio.run(application.state.reload_plugin_runtime_config_strict(OTHER_TENANT_ID))

        bus = FakeInvalidationBus.instances[0]
        assert bus.listen_kwargs is not None
        listener_plugin_runtime = cast(Any, bus.listen_kwargs["plugin_runtime"])
        asyncio.run(listener_plugin_runtime.reload(OTHER_TENANT_ID))
        bus.fail_publish = True
        with pytest.raises(RuntimeError, match="invalidation publish failed"):
            asyncio.run(application.state.reload_plugin_runtime_config_strict(OTHER_TENANT_ID))

    bus = FakeInvalidationBus.instances[0]
    assert captured["mcp_reloads"] == [OTHER_TENANT_ID]
    assert captured["plugin_reloads"] == [OTHER_TENANT_ID]
    assert captured["plugin_strict_reloads"] == [
        OTHER_TENANT_ID,
        OTHER_TENANT_ID,
        OTHER_TENANT_ID,
    ]
    assert bus.published == [
        (OTHER_TENANT_ID, "mcp", 3),
        (OTHER_TENANT_ID, "plugin", 3),
        (OTHER_TENANT_ID, "plugin", 3),
    ]
    assert bus.listen_kwargs is not None
    assert bus.listen_kwargs["mcp_runtime"] is application.state.mcp_service
    assert bus.listen_kwargs["plugin_runtime"] is not application.state.plugin_service
    assert str(bus.listen_kwargs["stream_consumer_group"]).startswith("api-")
    assert str(bus.listen_kwargs["stream_consumer_name"]).startswith("api-")
    assert bus.listen_kwargs["reload_on_empty_stream_replay"] is True
    assert set(bus.listen_kwargs) == {
        "mcp_runtime",
        "plugin_runtime",
        "stream_consumer_group",
        "stream_consumer_name",
        "reload_on_empty_stream_replay",
    }


def test_runtime_config_invalidation_listener_restarts_after_listen_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FlakyBus:
        def __init__(self) -> None:
            self.calls = 0
            self.kwargs: list[dict[str, object]] = []

        async def listen(self, **kwargs: object) -> None:
            self.calls += 1
            self.kwargs.append(dict(kwargs))
            if self.calls == 1:
                raise RuntimeError("lost connection")
            raise asyncio.CancelledError

    sleep_delays: list[float] = []

    async def immediate_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr("agent_hub.app.asyncio.sleep", immediate_sleep)

    bus = FlakyBus()
    mcp_runtime = object()
    plugin_runtime = object()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            app_module._run_runtime_config_invalidation_listener(
                cast(Any, bus),
                mcp_runtime=mcp_runtime,
                plugin_runtime=plugin_runtime,
                retry_delay_seconds=0.0,
            )
        )

    assert bus.calls == 2
    assert len(bus.kwargs) == 2
    first_kwargs, second_kwargs = bus.kwargs
    assert first_kwargs == second_kwargs
    assert first_kwargs["mcp_runtime"] is mcp_runtime
    assert first_kwargs["plugin_runtime"] is not plugin_runtime
    assert str(first_kwargs["stream_consumer_group"]).startswith("api-")
    assert str(first_kwargs["stream_consumer_name"]).startswith("api-")
    assert sleep_delays == [0.0]


@pytest.mark.usefixtures("unwritable_default_workspace")
def test_create_app_reads_tool_approval_settings_for_target_tenant(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}

    class TenantScopedSettingsService(InMemoryAdminResourceService):
        def __init__(self, tenant_id: UUID) -> None:
            super().__init__()
            self.tenant_id = tenant_id
            self.scope_calls: list[tuple[UUID, UUID]] = []

        def for_principal(
            self, tenant_id: UUID, actor_id: UUID
        ) -> "TenantScopedSettingsService":
            self.scope_calls.append((tenant_id, actor_id))
            return TenantScopedSettingsService(tenant_id)

        async def get_settings(self) -> SystemSettingsResponse:
            return SystemSettingsResponse(
                require_approval_for_tools=self.tenant_id == OTHER_TENANT_ID,
                tool_approval_mode="auto_review"
                if self.tenant_id == OTHER_TENANT_ID
                else "ask",
            )

    class FakeRuntimeService:
        async def reload(self, tenant_id: UUID | None = None) -> None:
            del tenant_id

        def capability_manifest_source(self) -> object:
            return object()


    async def fake_build_runtime_mcp_service(**kwargs: object) -> FakeRuntimeService:
        return FakeRuntimeService()

    async def fake_build_runtime_plugin_service(**kwargs: object) -> FakeRuntimeService:
        return FakeRuntimeService()


    monkeypatch.setattr(app_module, "build_runtime_mcp_service", fake_build_runtime_mcp_service)
    monkeypatch.setattr(
        app_module,
        "build_runtime_plugin_service",
        fake_build_runtime_plugin_service,
    )
    wired = capture_stacks(monkeypatch, app_module, captured, 'runtime_stack_kwargs')
    monkeypatch.setattr(app_module, "configured_runtime_registry", lambda **kwargs: object())

    admin_service = TenantScopedSettingsService(TENANT_ID)
    application = create_app(
        settings=valid_settings(tmp_path, project_workspace_dir=tmp_path / "workspaces"),
        database=FakeDatabase(),
        redis_client=FakeRedis(),
        auth_service=StubAuthService(),
        rate_limiter=StubRateLimiter(),
        config_service=StubConfigService(),
        admin_resource_service=admin_service,
        user_admin_service=object(),
    )

    with TestClient(application):
        assert application.state.project_input_preparer is wired.last.project_input_preparer
        assert application.state.run_service._project_input_preparer is wired.last.project_input_preparer

    runtime_kwargs = cast(dict[str, object], captured["runtime_stack_kwargs"])
    require_approval = cast(Any, runtime_kwargs["require_approval_for_tools"])
    approval_mode = cast(Any, runtime_kwargs["tool_approval_mode"])

    assert asyncio.run(require_approval(OTHER_TENANT_ID)) is True
    assert asyncio.run(approval_mode(OTHER_TENANT_ID)) == "auto_review"
    assert admin_service.scope_calls == [
        (OTHER_TENANT_ID, OTHER_TENANT_ID),
        (OTHER_TENANT_ID, OTHER_TENANT_ID),
    ]


def test_feishu_media_factory_uses_memory_store_in_development(tmp_path: Path) -> None:
    factory = build_feishu_media_service_factory(
        config_service=StubConfigService(),
        secret_service=FakeSecretService(),
        redis_client=FakeRedis(),
        tenant_id=TENANT_ID,
        attachment_store_dir=tmp_path,
        environment="development",
    )

    assert factory.object_store.store_id == "memory-image-store"


@pytest.mark.asyncio
async def test_multimedia_executor_rejects_video_without_capacity_or_secret_lookup() -> None:
    capacity_calls = 0

    async def list_models() -> tuple[ModelDeploymentResponse, ...]:
        return (
            ModelDeploymentResponse(
                provider="deepseek",
                api_base="https://api.deepseek.com/v1",
                api_protocol="openai_compatible",
                upstream_model="deepseek-v4-flash",
                logical_model="video_primary",
                capabilities=[ModelCapability.TEXT],
                credential_ref="secret://video-primary",
                quota_scope="deepseek-account",
                max_concurrency=1,
                target_utilization=0.8,
                reserved_capacity=0,
                id=uuid4(),
                effective_slots=1,
                saturation_policy="queue_first_then_fallback",
            ),
        )

    async def capacity_factory(
        _deployments: tuple[Deployment, ...],
    ) -> CapacityController:
        nonlocal capacity_calls
        capacity_calls += 1
        return ImmediateCapacity()

    executor = _ConfigBackedMultimediaGenerationExecutor(
        list_models=list_models,
        secret_service=FakeSecretService(),  # type: ignore[arg-type]
        tenant_id=TENANT_ID,
        redis_client=object(),
        capacity_factory=capacity_factory,
    )

    with pytest.raises(NoCapableDeployment, match="video_generation"):
        await executor.generate(
            kind=MultimediaGenerationKind.VIDEO,
            logical_model="video_primary",
            prompt="make a short launch video",
        )

    assert capacity_calls == 0


@pytest.mark.asyncio
async def test_multimedia_executor_rejects_unknown_video_model_even_if_declared() -> None:
    capacity_calls = 0

    async def list_models() -> tuple[ModelDeploymentResponse, ...]:
        return (
            ModelDeploymentResponse(
                provider="minimax",
                api_base="https://api.minimax.chat/v1",
                api_protocol="openai_compatible",
                upstream_model="MiniMax-M3",
                logical_model="video_primary",
                capabilities=[ModelCapability.TEXT, ModelCapability.VIDEO_GENERATION],
                credential_ref="secret://video-primary",
                quota_scope="minimax-account",
                max_concurrency=1,
                target_utilization=0.8,
                reserved_capacity=0,
                id=uuid4(),
                effective_slots=1,
                saturation_policy="queue_first_then_fallback",
            ),
        )

    async def capacity_factory(
        _deployments: tuple[Deployment, ...],
    ) -> CapacityController:
        nonlocal capacity_calls
        capacity_calls += 1
        return ImmediateCapacity()

    executor = _ConfigBackedMultimediaGenerationExecutor(
        list_models=list_models,
        secret_service=FakeSecretService(),  # type: ignore[arg-type]
        tenant_id=TENANT_ID,
        redis_client=object(),
        capacity_factory=capacity_factory,
    )

    with pytest.raises(NoCapableDeployment, match="supported video generation"):
        await executor.generate(
            kind=MultimediaGenerationKind.VIDEO,
            logical_model="video_primary",
            prompt="make a short launch video",
        )

    assert capacity_calls == 0


@pytest.mark.asyncio
async def test_multimedia_executor_limits_minimax_video_to_three_daily_requests(tmp_path: Path) -> None:
    transport = FakeTransport()
    video_provider = FakeTextToVideoProvider(tmp_path / "limited-output.mp4")

    async def list_models() -> tuple[ModelDeploymentResponse, ...]:
        return (
            ModelDeploymentResponse(
                provider="minimax",
                api_base="https://api.minimax.chat/v1",
                api_protocol="openai_compatible",
                upstream_model="MiniMax-Hailuo-02",
                logical_model="video_primary",
                capabilities=[ModelCapability.TEXT, ModelCapability.VIDEO_GENERATION],
                credential_ref="secret://main-agent",
                quota_scope="minimax-account",
                max_concurrency=1,
                target_utilization=0.8,
                reserved_capacity=0,
                id=uuid4(),
                effective_slots=1,
                saturation_policy="queue_first_then_fallback",
            ),
        )

    async def capacity_factory(_deployments: tuple[Deployment, ...]) -> CapacityController:
        return ImmediateCapacity()

    executor = _ConfigBackedMultimediaGenerationExecutor(
        list_models=list_models,
        secret_service=FakeSecretService(),  # type: ignore[arg-type]
        tenant_id=TENANT_ID,
        redis_client=object(),
        transport=transport,
        capacity_factory=capacity_factory,
        media_store_dir=tmp_path / "media",
        video_provider_router=TextToVideoProviderRouter((("minimax", video_provider),)),
    )

    for index in range(3):
        await executor.generate(
            kind=MultimediaGenerationKind.VIDEO,
            logical_model="video_primary",
            prompt=f"make minimax video {index}",
        )

    with pytest.raises(RuntimeError, match="daily multimedia generation limit"):
        await executor.generate(
            kind=MultimediaGenerationKind.VIDEO,
            logical_model="video_primary",
            prompt="make minimax video 4",
        )

    assert len(video_provider.calls) == 3
    assert transport.requests == []


@pytest.mark.asyncio
async def test_multimedia_executor_uses_minimax_video_client_for_hailuo_files(tmp_path: Path) -> None:
    transport = FakeTransport()
    video_provider = FakeTextToVideoProvider(tmp_path / "provider-output.mp4")

    async def list_models() -> tuple[ModelDeploymentResponse, ...]:
        return (
            ModelDeploymentResponse(
                provider="minimax",
                api_base="https://api.minimax.io/v1",
                api_protocol="openai_compatible",
                upstream_model="MiniMax-Hailuo-02",
                logical_model="video_primary",
                capabilities=[ModelCapability.VIDEO_GENERATION],
                credential_ref="secret://main-agent",
                quota_scope="minimax-account",
                max_concurrency=1,
                target_utilization=0.8,
                reserved_capacity=0,
                id=uuid4(),
                effective_slots=1,
                saturation_policy="queue_first_then_fallback",
            ),
        )

    async def capacity_factory(_deployments: tuple[Deployment, ...]) -> CapacityController:
        return ImmediateCapacity()

    executor = _ConfigBackedMultimediaGenerationExecutor(
        list_models=list_models,
        secret_service=FakeSecretService(),  # type: ignore[arg-type]
        tenant_id=TENANT_ID,
        redis_client=object(),
        transport=transport,
        capacity_factory=capacity_factory,
        media_store_dir=tmp_path / "media",
        video_provider_router=TextToVideoProviderRouter((("minimax", video_provider),)),
    )

    result = await executor.generate(
        kind=MultimediaGenerationKind.VIDEO,
        logical_model="video_primary",
        prompt="make a real minimax video",
    )

    assert result.deployment_id
    assert result.text is not None
    assert result.text.startswith("file://")
    assert (tmp_path / "media" / str(TENANT_ID) / "provider-output.mp4").read_bytes() == b"video"
    assert video_provider.calls == [
        {
            "api_key": "sk-live",
            "api_base": "https://api.minimax.io/v1",
            "model": "MiniMax-Hailuo-02",
            "prompt": "make a real minimax video",
            "output_dir": tmp_path / "media" / str(TENANT_ID),
            "duration": 6,
            "resolution": "768P",
        }
    ]
    assert transport.requests == []


@pytest.mark.asyncio
async def test_multimedia_executor_for_tenant_uses_scoped_models_and_secrets(
    tmp_path: Path,
) -> None:
    class RecordingAdminService:
        def __init__(
            self,
            tenant_id: UUID = TENANT_ID,
            *,
            root: "RecordingAdminService | None" = None,
        ) -> None:
            self.tenant_id = tenant_id
            self.root = root or self
            if root is None:
                self.calls: list[tuple[str, UUID, UUID | None]] = []
                self.scopes: dict[UUID, RecordingAdminService] = {tenant_id: self}

        def for_principal(self, tenant_id: UUID, actor_id: UUID) -> "RecordingAdminService":
            self.root.calls.append(("for_principal", tenant_id, actor_id))
            if tenant_id not in self.root.scopes:
                self.root.scopes[tenant_id] = RecordingAdminService(tenant_id, root=self.root)
            return self.root.scopes[tenant_id]

        async def list_models(self) -> tuple[ModelDeploymentResponse, ...]:
            self.root.calls.append(("list_models", self.tenant_id, None))
            return (
                ModelDeploymentResponse(
                    provider="minimax",
                    api_base="https://api.minimax.io/v1",
                    api_protocol="openai_compatible",
                    upstream_model="MiniMax-Hailuo-02",
                    logical_model="video_primary",
                    capabilities=[ModelCapability.VIDEO_GENERATION],
                    credential_ref=f"secret://{self.tenant_id}",
                    quota_scope=f"minimax-{self.tenant_id}",
                    max_concurrency=1,
                    target_utilization=0.8,
                    reserved_capacity=0,
                    id=uuid4(),
                    effective_slots=1,
                    saturation_policy="queue_first_then_fallback",
                ),
            )

    class RecordingSecretService:
        def __init__(self) -> None:
            self.calls: list[tuple[UUID, object]] = []

        async def resolve(self, tenant_id: UUID, reference: object) -> str:
            self.calls.append((tenant_id, reference))
            return "sk-live"

    admin_service = RecordingAdminService()
    secret_service = RecordingSecretService()
    video_provider = FakeTextToVideoProvider(tmp_path / "provider-output.mp4")
    executor = _ConfigBackedMultimediaGenerationExecutor(
        admin_service=cast(Any, admin_service),
        secret_service=cast(Any, secret_service),
        tenant_id=TENANT_ID,
        redis_client=object(),
        media_store_dir=tmp_path / "media",
        video_provider_router=TextToVideoProviderRouter((("minimax", video_provider),)),
    )

    tenant_executor = executor.for_tenant(OTHER_TENANT_ID)
    result = await tenant_executor.generate(
        kind=MultimediaGenerationKind.VIDEO,
        logical_model="video_primary",
        prompt="make tenant scoped video",
    )

    assert result.deployment_id
    assert secret_service.calls == [(OTHER_TENANT_ID, f"secret://{OTHER_TENANT_ID}")]
    assert admin_service.calls == [
        ("for_principal", OTHER_TENANT_ID, OTHER_TENANT_ID),
        ("list_models", OTHER_TENANT_ID, None),
    ]
    assert video_provider.calls[0]["output_dir"] == tmp_path / "media" / str(OTHER_TENANT_ID)


@pytest.mark.asyncio
async def test_multimedia_executor_does_not_send_other_video_models_to_minimax(tmp_path: Path) -> None:
    transport = FakeTransport()
    video_provider = FakeTextToVideoProvider(tmp_path / "provider-output.mp4")

    async def list_models() -> tuple[ModelDeploymentResponse, ...]:
        return (
            ModelDeploymentResponse(
                provider="runway",
                api_base="https://api.runwayml.com/v1",
                api_protocol="openai_compatible",
                upstream_model="gen4-turbo",
                logical_model="video_primary",
                capabilities=[ModelCapability.VIDEO_GENERATION],
                credential_ref="secret://main-agent",
                quota_scope="runway-account",
                max_concurrency=1,
                target_utilization=0.8,
                reserved_capacity=0,
                id=uuid4(),
                effective_slots=1,
                saturation_policy="queue_first_then_fallback",
            ),
        )

    async def capacity_factory(_deployments: tuple[Deployment, ...]) -> CapacityController:
        return ImmediateCapacity()

    executor = _ConfigBackedMultimediaGenerationExecutor(
        list_models=list_models,
        secret_service=FakeSecretService(),  # type: ignore[arg-type]
        tenant_id=TENANT_ID,
        redis_client=object(),
        transport=transport,
        capacity_factory=capacity_factory,
        media_store_dir=tmp_path / "media",
        video_provider_router=TextToVideoProviderRouter((("minimax", video_provider),)),
    )

    with pytest.raises(NoCapableDeployment, match="supported video generation"):
        await executor.generate(
            kind=MultimediaGenerationKind.VIDEO,
            logical_model="video_primary",
            prompt="make a runway video",
        )

    assert video_provider.calls == []
    assert transport.requests == []


class FakeSecretService:
    async def resolve(self, tenant_id: UUID, reference: object) -> str:
        assert tenant_id == TENANT_ID
        assert reference == "secret://main-agent"
        return "sk-live"

    async def fingerprint(self, tenant_id: UUID, reference: object) -> str:
        assert tenant_id == TENANT_ID
        assert reference == "secret://main-agent"
        return "a" * 64


class ImmediateCapacity:
    async def initialize(self) -> None:
        return None

    def validate_configuration(self, deployments: Sequence[Deployment]) -> None:
        assert len(deployments) == 1

    async def acquire(
        self,
        candidates: Sequence[Deployment],
        wait_timeout: float,
        *,
        estimated_tokens: int | Mapping[str, int],
    ) -> CapacityLease:
        assert candidates
        assert wait_timeout > 0
        if isinstance(estimated_tokens, Mapping):
            assert all(value > 0 for value in estimated_tokens.values())
        else:
            assert estimated_tokens > 0
        return CapacityLease(
            id=str(uuid4()),
            deployment_id=candidates[0].id,
            quota_scope_id=candidates[0].quota_scope_id,
            expires_at=datetime.now(UTC) + timedelta(seconds=30),
            renew_after_seconds=30,
        )

    async def renew(self, lease: CapacityLease) -> CapacityLease | None:
        return lease

    async def release(self, lease: CapacityLease) -> bool:
        del lease
        return True

    async def record_outcome(
        self,
        quota_scope_id: str,
        *,
        status_code: int | None,
        latency_seconds: float,
        succeeded: bool,
    ) -> None:
        del quota_scope_id, status_code, latency_seconds, succeeded


class FakeTransport:
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def complete(
        self,
        deployment: Deployment,
        request: ModelRequest,
        api_key: str,
    ) -> ModelResponse:
        del deployment, api_key
        self.requests.append(request)
        return ModelResponse(
            text=(
                '{"mode":"dispatch","confidence":0.92,"reason":"task can be split",'
                '"roles":["writer","reviewer"],"estimated_seconds":30,'
                '"estimated_cost_usd":"0.01","risk":"low"}'
            ),
            usage=TokenUsage(prompt_tokens=10, completion_tokens=6, total_tokens=16),
        )


class FakeTextToVideoProvider:
    def __init__(self, output_path: Path) -> None:
        self.output_path = output_path
        self.deployment_id = "video-deployment"
        self.calls: list[dict[str, object]] = []

    async def generate_text_to_video(
        self,
        *,
        api_key: str,
        api_base: str,
        model: str,
        prompt: str,
        output_dir: Path,
        duration: int,
        resolution: str,
    ) -> MiniMaxGeneratedVideo:
        self.calls.append(
            {
                "api_key": api_key,
                "api_base": api_base,
                "model": model,
                "prompt": prompt,
                "output_dir": output_dir,
                "duration": duration,
                "resolution": resolution,
            }
        )
        output_dir.mkdir(parents=True, exist_ok=True)
        stored = output_dir / self.output_path.name
        stored.write_bytes(b"video")
        return MiniMaxGeneratedVideo(
            path=stored,
            uri=stored.as_uri(),
            provider="minimax",
            model=model,
            task_id="task-1",
            file_id="file-1",
            mime_type="video/mp4",
        )


@pytest.mark.asyncio
async def test_main_agent_mode_router_uses_configured_main_agent_model() -> None:
    transport = FakeTransport()

    async def get_main_agent_config() -> MainAgentConfigResponse:
        return MainAgentConfigResponse(
            model=MainAgentModelConfig(
                provider="deepseek",
                api_base="https://api.deepseek.com/v1",
                api_protocol="openai_compatible",
                upstream_model="deepseek-v4-flash",
                credential_ref="secret://main-agent",
                capabilities=["text", "structured_output"],
            )
        )

    async def capacity_factory(_deployments: tuple[Deployment, ...]) -> CapacityController:
        return ImmediateCapacity()

    router = _MainAgentModeRouter(
        get_config=get_main_agent_config,
        secret_service=FakeSecretService(),  # type: ignore[arg-type]
        tenant_id=TENANT_ID,
        redis_client=object(),
        transport=transport,
        capacity_factory=capacity_factory,
    )

    decision = await router.route("写一个活动策划，需要分工。")

    assert decision.status == "ready"
    assert decision.mode is not None
    assert decision.mode.value == "dispatch"
    assert decision.risk is RiskLevel.LOW
    assert len(transport.requests) == 1
    assert {request.logical_model for request in transport.requests} == {"main_agent"}


@pytest.mark.asyncio
async def test_main_agent_mode_router_inherits_registered_model_capabilities() -> None:
    transport = FakeTransport()

    async def get_main_agent_config() -> MainAgentConfigResponse:
        return MainAgentConfigResponse(
            model=MainAgentModelConfig(
                provider="minimax",
                api_base="https://api.minimax.chat/v1",
                api_protocol="openai_compatible",
                upstream_model="MiniMax-M3",
                credential_ref="secret://main-agent",
                capabilities=[ModelCapability.TEXT],
            )
        )

    async def list_models() -> tuple[ModelDeploymentResponse, ...]:
        return (
            ModelDeploymentResponse(
                provider="minimax",
                api_base="https://api.minimax.chat/v1",
                api_protocol="openai_compatible",
                upstream_model="MiniMax-M3",
                logical_model="minimax",
                capabilities=[ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT, ModelCapability.TOOL_CALLING],
                credential_ref="secret://main-agent",
                quota_scope="minimax-account",
                max_concurrency=1,
                target_utilization=0.8,
                reserved_capacity=0,
                id=uuid4(),
                effective_slots=1,
                saturation_policy="queue_first_then_fallback",
            ),
        )

    async def capacity_factory(_deployments: tuple[Deployment, ...]) -> CapacityController:
        assert _deployments[0].quota_scope_id == "minimax-account"
        assert _deployments[0].max_concurrency == 1
        return ImmediateCapacity()

    router = _MainAgentModeRouter(
        get_config=get_main_agent_config,
        list_models=list_models,
        secret_service=FakeSecretService(),  # type: ignore[arg-type]
        tenant_id=TENANT_ID,
        redis_client=object(),
        transport=transport,
        capacity_factory=capacity_factory,
    )

    decision = await router.route("写一份活动方案，需要策划和审核。")

    assert decision.status == "ready"
    assert decision.mode is not None
    assert decision.mode.value == "dispatch"
    assert len(transport.requests) == 1


def test_main_agent_context_window_is_inferred_from_model_family() -> None:
    assert _infer_main_agent_context_window_tokens("deepseek", "deepseek-v4-flash") == 128_000
    assert _infer_main_agent_context_window_tokens("anthropic", "claude-sonnet-4") == 200_000
    assert _infer_main_agent_context_window_tokens("openai", "gpt-5") == 400_000
    assert _infer_main_agent_context_window_tokens("custom", "unknown-small") == 32_768


@pytest.mark.asyncio
async def test_main_agent_context_window_getter_reads_configured_model() -> None:
    async def get_main_agent_config() -> MainAgentConfigResponse:
        return MainAgentConfigResponse(
            model=MainAgentModelConfig(
                provider="deepseek",
                api_base="https://api.deepseek.com/v1",
                api_protocol="openai_compatible",
                upstream_model="deepseek-v4-flash",
                credential_ref="secret://main-agent",
                capabilities=[ModelCapability.TEXT],
            )
        )

    assert await _MainAgentContextWindowGetter(get_main_agent_config)() == 128_000

