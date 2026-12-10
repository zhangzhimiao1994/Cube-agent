"""FastAPI application factory and owned process resources."""

import asyncio
import contextlib
import hashlib
import logging
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

from agent_hub.api.errors import (
    PublicAPIError,
    error_payload,
    http_exception_handler,
    public_error_handler,
)
from agent_hub.api.middleware import (
    RequestBodyLimitMiddleware,
    SafeExceptionMiddleware,
    WebAssetCompressionMiddleware,
)
from agent_hub.api.routers import (
    admin,
    auth,
    config,
    plugin_handovers,
    previews,
    runs,
    system,
    users,
    workspaces,
)
from agent_hub.auth.models import Role
from agent_hub.auth.passwords import PasswordService
from agent_hub.auth.rate_limit import RedisAuthRateLimiter
from agent_hub.auth.service import AuthService
from agent_hub.auth.tokens import AccessTokenService
from agent_hub.auth.user_admin import PersistentUserAdminService
from agent_hub.capabilities.defaults import build_runtime_capability_stack
from agent_hub.capabilities.review_contracts import ApprovalReviewConfig
from agent_hub.capabilities.tools.registry import CompositeCapabilityManifestSource
from agent_hub.capability_installer.environment import CapabilityEnvironmentManager
from agent_hub.capability_installer.scoped_probe import build_scoped_cli_probe
from agent_hub.capability_installer.service import CapabilityInstallerService
from agent_hub.channels.base import InboundMessage
from agent_hub.channels.dedup import InboundDedupRepository
from agent_hub.channels.feishu.media import FeishuOpenAPIMediaClient
from agent_hub.channels.feishu.media_factory import build_feishu_media_service_factory
from agent_hub.channels.feishu.reply import (
    FeishuOpenAPIReplySender,
    FeishuRunReplyDispatcher,
    log_feishu_reply_failure,
)
from agent_hub.channels.feishu.sdk_client import create_lark_oapi_feishu_websocket_client
from agent_hub.channels.feishu.settings import FeishuSettings, FeishuTransport
from agent_hub.channels.feishu.skill_install import FeishuSkillCommandHandler
from agent_hub.channels.feishu.webhook import (
    ChannelGatewayProtocol,
    _feishu_settings_from_runtime_config,
    create_lazy_feishu_webhook_router,
)
from agent_hub.channels.feishu.websocket import (
    FeishuWebSocketClient,
    FeishuWebSocketConnector,
    build_feishu_websocket_receiver,
)
from agent_hub.channels.gateway import ChannelGateway
from agent_hub.channels.generic_webhook import create_generic_channel_webhook_router
from agent_hub.channels.submitter import (
    ChannelSettingsService,
    RunServiceInboundSubmitter,
    RunSubmissionService,
)
from agent_hub.config.schema import PlatformConfig
from agent_hub.config.service import ConfigService
from agent_hub.db.models import AdminResourceRow, TenantRow
from agent_hub.db.session import build_database
from agent_hub.domain.runs import TaskMode
from agent_hub.execution_scope_policy import load_execution_scope_policy
from agent_hub.harness.config import harness_scheduler_from_config
from agent_hub.hermes import PersistentHermesRunAdvisor
from agent_hub.mcp.client import StdioProcessFactory
from agent_hub.mcp.runtime import (
    McpClientFactory,
    build_runtime_mcp_service,
    build_scoped_mcp_client_factory,
)
from agent_hub.mcp.types import McpServerDefinition
from agent_hub.memory.persistent import PersistentRuntimeMemoryRecall
from agent_hub.models.capabilities import is_known_video_generation_model
from agent_hub.models.capacity import CapacityPool, CredentialDescriptor, CredentialRegistry
from agent_hub.models.gateway import CapacityController, ModelGateway, ModelTransport
from agent_hub.models.litellm_client import LiteLLMClient
from agent_hub.models.registry import ModelRegistry, NoCapableDeployment
from agent_hub.models.types import Deployment, ModelCapability
from agent_hub.multimodal.generation import (
    InMemoryMultimediaGenerationJobStore,
    MultimediaArtifact,
    MultimediaDailyLimitExceeded,
    MultimediaGenerationExecutor,
    MultimediaGenerationJob,
    MultimediaGenerationKind,
    MultimediaGenerationResult,
)
from agent_hub.multimodal.minimax import MiniMaxVideoGenerationClient
from agent_hub.multimodal.video_providers import TextToVideoProvider, TextToVideoProviderRouter
from agent_hub.observability.logging import configure_logging
from agent_hub.observability.metrics import default_metrics_registry
from agent_hub.plugins.dependency_policy import plugin_package_dependency_policy_from_settings
from agent_hub.plugins.handover_stage_reservations import StageReservationStore
from agent_hub.plugins.runtime import (
    ScopedPluginAdapterFactory,
    _plugin_package_subprocess_registration_status,
    build_plugin_package_subprocess_adapters,
    build_runtime_plugin_service,
)
from agent_hub.previews import PreviewManager
from agent_hub.routing.classifier import GatewayRouteClassifier
from agent_hub.routing.service import ModeRouter, RoutingPolicy
from agent_hub.routing.types import (
    InMemoryDecisionTokenStore,
    RiskLevel,
    RouteDecision,
    RouteSource,
)
from agent_hub.runs.artifacts import PostgresArtifactRepository
from agent_hub.runs.conversation_queue import ConversationQueueRepository
from agent_hub.runs.conversations import ConversationRepository
from agent_hub.runs.project_inputs import OriginalProjectPreparer
from agent_hub.runs.project_verification_receipts import ProjectVerificationReceiptRepository
from agent_hub.runs.provider_continuation import PostgresProviderContinuationRepository
from agent_hub.runs.repository import RunRepository
from agent_hub.runs.service import (
    HarnessSchedulerProtocol,
    ModeRouterProtocol,
    RunService,
    TaskQueue,
)
from agent_hub.runs.temporary_agents import AdminResourceTemporaryAgentPolicy
from agent_hub.runtime.contracts import JsonValue
from agent_hub.runtime.defaults import (
    TenantSecretResolver,
    _gateway_for_config,
    _scope_runtime_model_config,
    configured_runtime_registry,
)
from agent_hub.runtime.instruction_context import InstructionContextLoader
from agent_hub.runtime.invalidation import (
    RuntimeConfigInvalidationBus,
    RuntimeConfigInvalidationTarget,
    StrictReloadRuntimeAdapter,
)
from agent_hub.runtime.registry import RuntimeRegistry
from agent_hub.runtime.review_assembly import (
    ReviewAssemblyBroker,
    assemble_review_capability_stack,
    build_review_broker,
)
from agent_hub.scheduler.service import (
    SCHEDULER_ADVISORY_LOCK_KEY,
    SCHEDULER_CLAIM_RECORD_TYPE,
    SchedulerService,
    scheduler_claim_from_payload,
    scheduler_claim_payload,
    scheduler_claim_resource_id,
)
from agent_hub.scheduler.types import ScheduleDefinition, TaskRequest
from agent_hub.security.secrets import SecretCipher, SecretService
from agent_hub.settings import Settings, get_settings

ReadinessProbe = Callable[[], Awaitable[None]]
CleanupCallback = tuple[str, Callable[[], Awaitable[None]]]
RuntimeReloadCallback = Callable[[UUID | None], Awaitable[None]]
_LOGGER = logging.getLogger(__name__)


class ResourceCleanupError(RuntimeError):
    """Report cleanup failure types without exposing resource error details."""

    def __init__(self, error_types: tuple[str, ...]) -> None:
        self.error_types = error_types
        super().__init__(f"resource cleanup failed: {', '.join(error_types)}")


class DatabaseResource(Protocol):
    session_factory: Any

    async def dispose(self) -> None: ...


class RedisResource(Protocol):
    async def aclose(self) -> None: ...

    def ping(self, **kwargs: Any) -> Any: ...


class CurrentConfigService(Protocol):
    async def get_current(self, tenant_id: UUID) -> object | None: ...


RouterCapacityFactory = Callable[
    [tuple[Deployment, ...]],
    Awaitable[CapacityController | CapacityPool],
]
MultimediaCapacityFactory = Callable[
    [tuple[Deployment, ...]],
    Awaitable[CapacityController | CapacityPool],
]
MainAgentConfigGetter = Callable[[], Awaitable[admin.MainAgentConfigResponse]]
RegisteredModelListGetter = Callable[[], Awaitable[tuple[admin.ModelDeploymentResponse, ...]]]
FeishuWebSocketClientFactoryForSettings = Callable[
    [FeishuSettings], Awaitable[FeishuWebSocketClient]
]


class _MainAgentModeRouter:
    """Lazy production router backed by the separately configured main Agent model."""

    def __init__(
        self,
        *,
        get_config: MainAgentConfigGetter,
        get_current_config: Callable[[UUID], Awaitable[object | None]] | None = None,
        list_models: RegisteredModelListGetter | None = None,
        secret_service: SecretService,
        tenant_id: UUID,
        redis_client: object,
        transport: ModelTransport | None = None,
        capacity_factory: RouterCapacityFactory | None = None,
    ) -> None:
        self._get_config = get_config
        self._get_current_config = get_current_config
        self._list_models = list_models
        self._secret_service = secret_service
        self._tenant_id = tenant_id
        self._redis_client = redis_client
        self._transport = transport or LiteLLMClient()
        self._capacity_factory = capacity_factory

    async def route(self, task_text: object) -> RouteDecision:
        try:
            config = await self._get_config()
            if config.model is None:
                return _waiting_route_decision("main_agent_not_configured")
            deployment = await self._deployment_from_config(config.model)
            capacity = (
                await self._capacity_factory((deployment,))
                if self._capacity_factory is not None
                else await self._default_capacity((deployment,))
            )
            gateway = ModelGateway(
                ModelRegistry((deployment,)),
                capacity,
                TenantSecretResolver(self._secret_service, self._tenant_id),
                self._transport,
                capacity_wait_timeout=60,
            )
            router = ModeRouter(
                GatewayRouteClassifier(
                    gateway,
                    logical_model="main_agent",
                    source=RouteSource.CLASSIFIER,
                    prefer_plain_json=True,
                ),
                GatewayRouteClassifier(
                    gateway,
                    logical_model="main_agent",
                    source=RouteSource.VERIFIER,
                    prefer_plain_json=True,
                ),
                token_store=InMemoryDecisionTokenStore(),
                policy=RoutingPolicy(
                    confidence_threshold=0.65,
                    parallel_classifiers=False,
                    allow_single_classifier_decision=True,
                ),
            )
            return await router.route(task_text)
        except Exception as error:  # noqa: BLE001 - auto routing must degrade safely.
            _LOGGER.warning("main_agent_router_unavailable error_type=%s", type(error).__name__)
            return _waiting_route_decision("main_agent_router_unavailable")

    async def route_scoped(
        self,
        task_text: object,
        *,
        tenant_id: UUID,
        allowed_models: tuple[str, ...],
        logical_model: str | None,
    ) -> RouteDecision:
        try:
            if not allowed_models or self._get_current_config is None:
                return _waiting_route_decision("main_agent_router_unavailable")
            current = await self._get_current_config(tenant_id)
            selection: dict[str, JsonValue] = {
                "allowed_models": allowed_models,
                "direct_model": logical_model,
            }
            config = _scope_runtime_model_config(
                PlatformConfig.model_validate(getattr(current, "document", None)),
                selection,
            )

            async def capacity_factory(
                _tenant_id: UUID,
                deployments: tuple[Deployment, ...],
            ) -> CapacityController | CapacityPool:
                return (
                    await self._capacity_factory(deployments)
                    if self._capacity_factory is not None
                    else await self._default_capacity(deployments, tenant_id=tenant_id)
                )

            gateway, selected_model, _ = await _gateway_for_config(
                config,
                tenant_id=tenant_id,
                secret_service=self._secret_service,
                capacity_factory=capacity_factory,
                transport=self._transport,
                routing_decision=selection,
            )
            router = ModeRouter(
                GatewayRouteClassifier(
                    gateway,
                    logical_model=selected_model,
                    source=RouteSource.CLASSIFIER,
                    prefer_plain_json=True,
                ),
                GatewayRouteClassifier(
                    gateway,
                    logical_model=selected_model,
                    source=RouteSource.VERIFIER,
                    prefer_plain_json=True,
                ),
                token_store=InMemoryDecisionTokenStore(),
                policy=RoutingPolicy(
                    confidence_threshold=0.65,
                    parallel_classifiers=False,
                    allow_single_classifier_decision=True,
                ),
            )
            return await router.route(task_text)
        except Exception as error:  # noqa: BLE001 - scoped routing must degrade safely.
            _LOGGER.warning("scoped_router_unavailable error_type=%s", type(error).__name__)
            return _waiting_route_decision("main_agent_router_unavailable")

    async def _deployment_from_config(self, model: admin.MainAgentModelConfig) -> Deployment:
        if self._list_models is None:
            return admin._main_agent_model_deployment(model)
        matched: admin.ModelDeploymentResponse | None = None
        try:
            for registered in await self._list_models():
                if (
                    registered.provider == model.provider
                    and registered.api_base == model.api_base
                    and registered.api_protocol == model.api_protocol
                    and registered.upstream_model == model.upstream_model
                    and registered.credential_ref == model.credential_ref
                ):
                    matched = registered
                    break
        except Exception as error:  # noqa: BLE001 - routing should still use explicit config.
            _LOGGER.warning(
                "main_agent_model_capability_lookup_failed error_type=%s",
                type(error).__name__,
            )
        if matched is None:
            return admin._main_agent_model_deployment(model)
        capabilities = set(model.capabilities)
        capabilities.update(matched.capabilities)
        parsed_capabilities = frozenset(ModelCapability(item) for item in capabilities)
        return Deployment(
            id="main_agent_1",
            logical_model="main_agent",
            provider_model=f"{model.provider}/{model.upstream_model}",
            request_model=model.upstream_model,
            api_base=model.api_base,
            structured_output_api=model.structured_output_api,
            secret_ref=model.credential_ref,
            quota_scope_id=matched.quota_scope,
            max_concurrency=matched.max_concurrency,
            target_utilization=matched.target_utilization,
            reserved_slots=matched.reserved_capacity,
            rpm=matched.rpm,
            tpm=matched.tpm,
            weight=matched.weight,
            capabilities=parsed_capabilities,
        )

    async def _default_capacity(
        self,
        deployments: tuple[Deployment, ...],
        *,
        tenant_id: UUID | None = None,
    ) -> CapacityPool:
        credentials = CredentialRegistry(
            [
                CredentialDescriptor(
                    deployment.secret_ref,
                    await self._secret_service.fingerprint(
                        self._tenant_id if tenant_id is None else tenant_id,
                        deployment.secret_ref,
                    ),
                )
                for deployment in deployments
            ]
        )
        return CapacityPool(self._redis_client, deployments=deployments, credentials=credentials)


class _MainAgentContextWindowGetter:
    def __init__(self, get_config: MainAgentConfigGetter) -> None:
        self._get_config = get_config

    async def __call__(self) -> int | None:
        config = await self._get_config()
        if config.model is None:
            return None
        return _infer_main_agent_context_window_tokens(
            config.model.provider,
            config.model.upstream_model,
        )


async def _harness_scheduler_from_current_config(
    config_service: CurrentConfigService,
    tenant_id: UUID,
) -> HarnessSchedulerProtocol | None:
    try:
        revision = await config_service.get_current(tenant_id)
        if revision is None:
            return None
        document = getattr(revision, "document", None)
        if not isinstance(document, Mapping):
            return None
        return harness_scheduler_from_config(PlatformConfig.model_validate(document))
    except Exception as error:  # noqa: BLE001 - startup harness must degrade safely.
        _LOGGER.warning(
            "harness_scheduler_config_unavailable error_type=%s",
            type(error).__name__,
        )
        return None


async def _require_tool_approval_from_settings(
    get_settings: Callable[[], Awaitable[admin.SystemSettingsResponse]],
) -> bool:
    try:
        return (await get_settings()).require_approval_for_tools
    except Exception as error:  # noqa: BLE001 - tool approval must fail closed.
        _LOGGER.warning(
            "tool_approval_settings_unavailable error_type=%s",
            type(error).__name__,
        )
        return True


async def _tool_approval_mode_from_settings(
    get_settings: Callable[[], Awaitable[admin.SystemSettingsResponse]],
) -> str:
    try:
        mode = (await get_settings()).tool_approval_mode
    except Exception as error:  # noqa: BLE001 - approval review mode must fail closed.
        _LOGGER.warning(
            "tool_approval_mode_settings_unavailable error_type=%s",
            type(error).__name__,
        )
        return "ask"
    return mode if mode in {"ask", "auto_review"} else "ask"


def _admin_settings_getter_for_tenant(
    service: admin.AdminResourceService,
    tenant_id: UUID,
) -> Callable[[], Awaitable[admin.SystemSettingsResponse]]:
    scope_for_principal = getattr(service, "for_principal", None)
    if callable(scope_for_principal):
        scoped = cast(
            admin.AdminResourceService,
            scope_for_principal(tenant_id, tenant_id),
        )
        return scoped.get_settings
    return service.get_settings


class _ConfigBackedMultimediaGenerationExecutor:
    """Build a generation gateway from the current registered model resources."""

    def __init__(
        self,
        *,
        list_models: RegisteredModelListGetter | None = None,
        admin_service: admin.AdminResourceService | None = None,
        secret_service: SecretService,
        tenant_id: UUID,
        redis_client: object,
        transport: ModelTransport | None = None,
        capacity_factory: MultimediaCapacityFactory | None = None,
        media_store_dir: Path | None = None,
        video_provider_router: TextToVideoProviderRouter | None = None,
    ) -> None:
        if list_models is None and admin_service is None:
            raise ValueError("list_models or admin_service is required")
        self._admin_service = admin_service
        self._list_models = list_models or cast(admin.AdminResourceService, admin_service).list_models
        self._secret_service = secret_service
        self._tenant_id = tenant_id
        self._redis_client = redis_client
        self._transport = transport or LiteLLMClient()
        self._capacity_factory = capacity_factory
        self._media_store_dir = (media_store_dir or Path("/var/lib/agent-hub/media")).resolve()
        self._video_provider_router = video_provider_router or TextToVideoProviderRouter(
            (("minimax", MiniMaxVideoGenerationClient()),)
        )
        self._daily_usage: dict[tuple[date, str, str], int] = {}
        self._job_store = InMemoryMultimediaGenerationJobStore()
        self._scoped_executors: dict[UUID, _ConfigBackedMultimediaGenerationExecutor] = {
            tenant_id: self
        }

    def for_tenant(self, tenant_id: UUID) -> "_ConfigBackedMultimediaGenerationExecutor":
        if tenant_id in self._scoped_executors:
            return self._scoped_executors[tenant_id]
        admin_service = self._admin_service
        scoped_admin_service = admin_service
        if admin_service is not None:
            scope_for_principal = getattr(admin_service, "for_principal", None)
            if callable(scope_for_principal):
                scoped_admin_service = cast(
                    admin.AdminResourceService,
                    scope_for_principal(tenant_id, tenant_id),
                )
        scoped_executor = _ConfigBackedMultimediaGenerationExecutor(
            list_models=(
                None
                if scoped_admin_service is not None
                and scoped_admin_service is not admin_service
                else self._list_models
            ),
            admin_service=scoped_admin_service,
            secret_service=self._secret_service,
            tenant_id=tenant_id,
            redis_client=self._redis_client,
            transport=self._transport,
            capacity_factory=self._capacity_factory,
            media_store_dir=self._media_store_dir,
            video_provider_router=self._video_provider_router,
        )
        scoped_executor._scoped_executors = self._scoped_executors
        self._scoped_executors[tenant_id] = scoped_executor
        return scoped_executor

    def submit(
        self,
        *,
        kind: MultimediaGenerationKind,
        logical_model: str,
        prompt: str,
    ) -> MultimediaGenerationJob:
        return self._job_store.create(
            kind=kind,
            logical_model=logical_model,
            prompt=prompt.strip(),
        )

    def get_job(self, job_id: str) -> MultimediaGenerationJob:
        return self._job_store.get(job_id)

    async def run_job(
        self,
        job_id: str,
        *,
        executor_id: str,
    ) -> MultimediaGenerationJob:
        job = self._job_store.start(job_id, executor_id=executor_id)
        try:
            result = await self.generate(
                kind=job.kind,
                logical_model=job.logical_model,
                prompt=job.prompt,
            )
        except Exception as error:
            self._job_store.fail(job_id, error=str(error))
            raise
        return self._job_store.succeed(
            job_id,
            artifacts=(
                MultimediaArtifact(
                    kind=result.kind,
                    uri=result.text,
                    text=result.text,
                ),
            ),
        )

    async def generate(
        self,
        *,
        kind: MultimediaGenerationKind,
        logical_model: str,
        prompt: str,
    ) -> MultimediaGenerationResult:
        deployments = tuple(
            _deployment_from_model_resource(model) for model in await self._list_models()
        )
        registry = ModelRegistry(deployments)
        candidates = registry.candidates(logical_model, {_multimedia_required_capability(kind)})
        _require_supported_multimedia_generation(
            kind=kind,
            logical_model=logical_model,
            candidates=candidates,
        )
        daily_limit = _multimedia_daily_limit(kind, deployments, logical_model)
        self._claim_daily_slot(
            kind=kind,
            logical_model=logical_model,
            daily_limit=daily_limit,
        )
        direct_result = await self._generate_with_direct_provider(
            kind=kind,
            prompt=prompt,
            candidates=candidates,
        )
        if direct_result is not None:
            return direct_result
        capacity = (
            await self._capacity_factory(deployments)
            if self._capacity_factory is not None
            else await self._default_capacity(deployments)
        )
        gateway = ModelGateway(
            registry,
            capacity,
            TenantSecretResolver(self._secret_service, self._tenant_id),
            self._transport,
            capacity_wait_timeout=60,
        )
        return await MultimediaGenerationExecutor(gateway).generate(
            kind=kind,
            logical_model=logical_model,
            prompt=prompt,
        )

    async def _generate_with_direct_provider(
        self,
        *,
        kind: MultimediaGenerationKind,
        prompt: str,
        candidates: tuple[Deployment, ...],
    ) -> MultimediaGenerationResult | None:
        if kind is not MultimediaGenerationKind.VIDEO:
            return None
        selected: tuple[Deployment, TextToVideoProvider] | None = None
        for candidate in candidates:
            provider = self._video_provider_router.provider_for(candidate)
            if provider is not None:
                selected = (candidate, provider)
                break
        if selected is None:
            return None
        deployment, provider = selected
        api_key = await self._secret_service.resolve(self._tenant_id, deployment.secret_ref)
        artifact = await provider.generate_text_to_video(
            api_key=api_key,
            api_base=deployment.api_base,
            model=deployment.request_model or deployment.provider_model,
            prompt=prompt,
            output_dir=self._media_store_dir / str(self._tenant_id),
            duration=6,
            resolution="768P",
        )
        return MultimediaGenerationResult(
            kind=kind,
            logical_model=deployment.logical_model,
            deployment_id=deployment.id,
            text=artifact.uri,
        )

    def _claim_daily_slot(
        self,
        *,
        kind: MultimediaGenerationKind,
        logical_model: str,
        daily_limit: int | None,
    ) -> None:
        if daily_limit is None:
            return
        today = datetime.now(UTC).date()
        self._daily_usage = {
            key: count for key, count in self._daily_usage.items() if key[0] == today
        }
        key = (today, kind.value, logical_model)
        current = self._daily_usage.get(key, 0)
        if current >= daily_limit:
            raise MultimediaDailyLimitExceeded("daily multimedia generation limit exceeded")
        self._daily_usage[key] = current + 1

    async def _default_capacity(
        self,
        deployments: tuple[Deployment, ...],
    ) -> CapacityPool:
        credentials = CredentialRegistry(
            [
                CredentialDescriptor(
                    secret_ref,
                    await self._secret_service.fingerprint(self._tenant_id, secret_ref),
                )
                for secret_ref in dict.fromkeys(deployment.secret_ref for deployment in deployments)
            ]
        )
        return CapacityPool(self._redis_client, deployments=deployments, credentials=credentials)


def _deployment_from_model_resource(model: admin.ModelDeploymentResponse) -> Deployment:
    return Deployment(
        id=str(model.id),
        logical_model=model.logical_model,
        provider_model=f"{model.provider}/{model.upstream_model}",
        request_model=model.upstream_model,
        api_base=model.api_base,
        structured_output_api=model.structured_output_api,
        secret_ref=model.credential_ref,
        quota_scope_id=model.quota_scope,
        max_concurrency=model.max_concurrency,
        target_utilization=model.target_utilization,
        reserved_slots=model.reserved_capacity,
        rpm=model.rpm,
        tpm=model.tpm,
        weight=model.weight,
        capabilities=frozenset(ModelCapability(item) for item in model.capabilities),
    )


def _multimedia_required_capability(kind: MultimediaGenerationKind) -> ModelCapability:
    if kind is MultimediaGenerationKind.IMAGE:
        return ModelCapability.IMAGE_GENERATION
    if kind is MultimediaGenerationKind.VIDEO:
        return ModelCapability.VIDEO_GENERATION
    if kind is MultimediaGenerationKind.AUDIO:
        return ModelCapability.AUDIO_GENERATION
    raise ValueError("generation kind is invalid")


def _multimedia_daily_limit(
    kind: MultimediaGenerationKind,
    deployments: tuple[Deployment, ...],
    logical_model: str,
) -> int | None:
    if kind is not MultimediaGenerationKind.VIDEO:
        return None
    matching = [
        deployment for deployment in deployments if deployment.logical_model == logical_model
    ]
    if any(_is_minimax_video_deployment(deployment) for deployment in matching):
        return 3
    return None


def _require_supported_multimedia_generation(
    *,
    kind: MultimediaGenerationKind,
    logical_model: str,
    candidates: tuple[Deployment, ...],
) -> None:
    if kind is not MultimediaGenerationKind.VIDEO:
        return
    if any(_is_supported_video_generation_deployment(deployment) for deployment in candidates):
        return
    raise NoCapableDeployment(
        f"no supported video generation deployment for logical model {logical_model!r}: "
        "video_generation"
    )


def _is_supported_video_generation_deployment(deployment: Deployment) -> bool:
    provider, upstream_model = _deployment_provider_and_model(deployment)
    return (
        ModelCapability.VIDEO_GENERATION in deployment.capabilities
        and is_known_video_generation_model(provider, upstream_model)
    )


def _is_minimax_video_deployment(deployment: Deployment) -> bool:
    provider, _upstream_model = _deployment_provider_and_model(deployment)
    return "minimax" in provider.casefold() and _is_supported_video_generation_deployment(
        deployment
    )


def _deployment_provider_and_model(deployment: Deployment) -> tuple[str, str]:
    provider, separator, upstream_model = deployment.provider_model.partition("/")
    if not separator:
        return "", deployment.request_model or deployment.provider_model
    return provider, upstream_model


def _infer_main_agent_context_window_tokens(provider: str, upstream_model: str) -> int:
    normalized = f"{provider}/{upstream_model}".casefold()
    if "gemini" in normalized:
        return 1_000_000
    if "gpt-5" in normalized or "gpt-4.1" in normalized:
        return 400_000
    if "claude" in normalized:
        return 200_000
    if any(marker in normalized for marker in ("deepseek", "qwen", "kimi", "gpt-4o")):
        return 128_000
    return 32_768


def _waiting_route_decision(reason: str) -> RouteDecision:
    return RouteDecision(
        mode=None,
        needs_user_choice=True,
        status="waiting_user_mode",
        assessments=(),
        clarification_reason=reason,
        options=(TaskMode.DIRECT, TaskMode.DISPATCH, TaskMode.DISCUSS, TaskMode.HYBRID),
        decision_token=None,
        version=1,
        risk=RiskLevel.LOW,
        requires_approval=False,
        permissions_still_apply=True,
    )


class InProcessRunQueue:
    """Minimal queue adapter for single-process tests and explicit publisher wiring."""

    def __init__(self) -> None:
        self.enqueued: list[tuple[UUID, str]] = []

    async def enqueue_run(self, run_id: UUID, *, idempotency_key: str) -> None:
        self.enqueued.append((run_id, idempotency_key))


def _runtime_reload_with_invalidation(
    reload_config: RuntimeReloadCallback,
    bus: RuntimeConfigInvalidationBus,
    target: RuntimeConfigInvalidationTarget,
    config_service: CurrentConfigService | None = None,
) -> RuntimeReloadCallback:
    async def reload_and_publish(tenant_id: UUID | None = None) -> None:
        await reload_config(tenant_id)
        if tenant_id is not None:
            await bus.publish(
                tenant_id,
                target,
                config_version=await _current_config_version(config_service, tenant_id),
            )

    return reload_and_publish


async def _current_config_version(
    config_service: CurrentConfigService | None,
    tenant_id: UUID,
) -> int | None:
    if config_service is None:
        return None
    try:
        current = await config_service.get_current(tenant_id)
    except Exception as error:  # noqa: BLE001 - invalidation still works without a watermark.
        _LOGGER.warning(
            "runtime_config_invalidation_version_unavailable error_type=%s",
            type(error).__name__,
        )
        return None
    version = getattr(current, "version", None)
    if type(version) is int and version >= 1:
        return version
    return None


async def _run_runtime_config_invalidation_listener(
    bus: RuntimeConfigInvalidationBus,
    *,
    mcp_runtime: object,
    plugin_runtime: object,
    retry_delay_seconds: float = 1.0,
) -> None:
    stream_consumer_id = f"api-{uuid4()}"
    strict_plugin_runtime = StrictReloadRuntimeAdapter(plugin_runtime)
    while True:
        try:
            await bus.listen(
                mcp_runtime=cast(Any, mcp_runtime),
                plugin_runtime=cast(Any, strict_plugin_runtime),
                stream_consumer_group=stream_consumer_id,
                stream_consumer_name=stream_consumer_id,
                reload_on_empty_stream_replay=True,
            )
            return
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - listener should recover from transient Redis failures.
            _LOGGER.warning(
                "runtime_config_invalidation_listener_restarting error_type=%s",
                type(error).__name__,
            )
            await asyncio.sleep(retry_delay_seconds)


def _task_cleanup_callback(task: asyncio.Task[object]) -> Callable[[], Awaitable[None]]:
    async def cleanup() -> None:
        await _cancel_background_tasks({task})

    return cleanup


async def _cleanup_owned_resources(
    cleanup_callbacks: list[CleanupCallback],
    *,
    primary_error: BaseException | None,
) -> None:
    first_cancellation: asyncio.CancelledError | None = None
    cleanup_error_types: list[str] = []
    for resource_name, cleanup in reversed(cleanup_callbacks):
        try:
            await cleanup()
        except asyncio.CancelledError as error:
            if first_cancellation is None:
                first_cancellation = error
            _LOGGER.error(
                "resource_cleanup_failed resource=%s error_type=CancelledError",
                resource_name,
            )
        except Exception as error:  # noqa: BLE001 -- all ordinary cleanups are attempted.
            error_type = type(error).__name__
            cleanup_error_types.append(error_type)
            _LOGGER.error(
                "resource_cleanup_failed resource=%s error_type=%s",
                resource_name,
                error_type,
            )
    if primary_error is not None:
        return
    if first_cancellation is not None:
        raise first_cancellation
    if cleanup_error_types:
        raise ResourceCleanupError(tuple(cleanup_error_types)) from None


async def ensure_bootstrap_tenant(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    slug: str,
    name: str,
) -> None:
    """Idempotently ensure the configured tenant exists once at process startup."""

    statement = (
        insert(TenantRow)
        .values(id=tenant_id, slug=slug, name=name)
        .on_conflict_do_update(
            index_elements=[TenantRow.id],
            set_={"slug": slug, "name": name},
        )
    )
    async with session_factory() as session, session.begin():
        await session.execute(statement)


async def _tick_persisted_schedules_once(
    session_factory: async_sessionmaker[AsyncSession],
    service: SchedulerService,
    *,
    now: datetime,
    tenant_id: UUID | None = None,
) -> tuple[UUID, ...]:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    async with session_factory() as session:
        await session.begin()
        lock_result = await session.execute(
            text(
                "SELECT pg_try_advisory_xact_lock("
                "hashtextextended(:lock_key, 0))"
            ),
            {"lock_key": SCHEDULER_ADVISORY_LOCK_KEY},
        )
        if not bool(lock_result.scalar_one()):
            await session.rollback()
            return ()

        rows_result = await session.execute(
            select(AdminResourceRow)
            .where(AdminResourceRow.kind == "schedule")
            .order_by(AdminResourceRow.tenant_id, AdminResourceRow.resource_id)
        )
        rows = tuple(rows_result.scalars().all())
        schedules: list[ScheduleDefinition] = []
        schedule_rows: dict[tuple[UUID, UUID], AdminResourceRow] = {}
        pending_claims: dict[str, TaskRequest] = {}
        for row in rows:
            if row.payload.get("record_type") == SCHEDULER_CLAIM_RECORD_TYPE:
                try:
                    claim = scheduler_claim_from_payload(row.payload)
                    if row.tenant_id != claim.tenant_id:
                        raise ValueError("persisted scheduler claim identity mismatch")
                    if row.resource_id != scheduler_claim_resource_id(claim):
                        raise ValueError("persisted scheduler claim resource mismatch")
                except (KeyError, TypeError, ValueError):
                    _LOGGER.warning(
                        "scheduler_persisted_claim_invalid resource_id=%s",
                        row.resource_id,
                    )
                    continue
                if tenant_id is None or claim.tenant_id == tenant_id:
                    pending_claims[row.resource_id] = claim
                continue
            try:
                schedule = admin._schedule_from_payload(row.payload)
                key = (schedule.tenant_id, schedule.id)
                if row.tenant_id != schedule.tenant_id or row.resource_id != str(schedule.id):
                    raise ValueError("persisted schedule identity mismatch")
                if key in schedule_rows:
                    raise ValueError("duplicate persisted schedule")
            except (KeyError, TypeError, ValueError):
                _LOGGER.warning(
                    "scheduler_persisted_schedule_invalid resource_id=%s",
                    row.resource_id,
                )
                continue
            schedules.append(schedule)
            schedule_rows[key] = row

        await service.replace_schedules(tuple(schedules))
        claims = await service.claim_due(tenant_id=tenant_id, now=now)
        for claim in claims:
            resource_id = scheduler_claim_resource_id(claim)
            if resource_id in pending_claims:
                continue
            session.add(
                AdminResourceRow(
                    tenant_id=claim.tenant_id,
                    kind="schedule",
                    resource_id=resource_id,
                    payload=scheduler_claim_payload(claim),
                )
            )
            pending_claims[resource_id] = claim
        tenant_ids = {schedule.tenant_id for schedule in schedules}
        current = {
            (schedule.tenant_id, schedule.id): schedule
            for tenant_id in tenant_ids
            for schedule in await service.list_schedules(tenant_id=tenant_id)
        }
        for key, row in schedule_rows.items():
            current_schedule = current.get(key)
            if current_schedule is not None:
                row.payload = admin._schedule_to_payload(current_schedule)
        await session.commit()
    return await _drain_scheduler_claims(
        session_factory,
        service,
        pending_claims,
    )


async def _drain_scheduler_claims(
    session_factory: async_sessionmaker[AsyncSession],
    service: SchedulerService,
    claims: Mapping[str, TaskRequest],
) -> tuple[UUID, ...]:
    fired: list[UUID] = []
    for resource_id, claim in claims.items():
        try:
            submitted = await service.submit_claimed((claim,))
        except Exception as error:  # noqa: BLE001 -- the durable claim is retried next tick.
            _LOGGER.warning(
                "scheduler_claim_submission_failed resource_id=%s error_type=%s",
                resource_id,
                type(error).__name__,
            )
            continue
        fired.extend(submitted)
        try:
            await _ack_scheduler_claim(
                session_factory,
                tenant_id=claim.tenant_id,
                resource_id=resource_id,
            )
        except Exception as error:  # noqa: BLE001 -- idempotent submission makes retry safe.
            _LOGGER.warning(
                "scheduler_claim_ack_failed resource_id=%s error_type=%s",
                resource_id,
                type(error).__name__,
            )
    return tuple(fired)


async def _ack_scheduler_claim(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID,
    resource_id: str,
) -> None:
    async with session_factory() as session:
        await session.begin()
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": SCHEDULER_ADVISORY_LOCK_KEY},
        )
        await session.execute(
            text(
                "DELETE FROM agent_hub_admin_resources "
                "WHERE tenant_id = :tenant_id AND kind = 'schedule' "
                "AND resource_id = :resource_id"
            ),
            {"tenant_id": tenant_id, "resource_id": resource_id},
        )
        await session.commit()


async def _run_scheduler_tick_loop(
    tick_once: Callable[[], Awaitable[object]],
    *,
    interval_seconds: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    while True:
        try:
            await tick_once()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 -- a later tick must still run.
            _LOGGER.error(
                "scheduler_tick_failed error_type=%s",
                type(error).__name__,
            )
        await sleep(interval_seconds)


async def _stop_scheduler_tick_loop(application: FastAPI) -> None:
    task = getattr(application.state, "scheduler_task", None)
    application.state.scheduler_task = None
    if not isinstance(task, asyncio.Task):
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
    except Exception as error:  # noqa: BLE001 -- shutdown should continue.
        _LOGGER.error(
            "scheduler_shutdown_failed error_type=%s",
            type(error).__name__,
        )


def _unavailable_scoped_stdio_factory(server: McpServerDefinition) -> StdioProcessFactory:
    raise OSError("Execution scope policy unavailable")


def _plugin_snapshot_store_root(configured: Settings, *, separate: bool = False) -> Path:
    selected = configured.plugin_source_snapshot_store_dir
    if selected is not None:
        if not selected.is_absolute() or selected == Path(selected.anchor) or ".." in selected.parts:
            raise ValueError("Source snapshot store must be an absolute non-root directory")
    elif separate:
        selected = configured.plugin_package_store_dir.with_name(
            configured.plugin_package_store_dir.name + "-sources"
        ).absolute()
    else:
        return configured.plugin_package_store_dir
    if separate:
        source = selected.resolve()
        artifacts = configured.plugin_package_store_dir.resolve()
        if source.is_relative_to(artifacts) or artifacts.is_relative_to(source):
            raise ValueError("Source snapshot and publication stores overlap")
    return selected


def _execution_scope_protected_paths(configured: Settings) -> tuple[Path, ...]:
    return (
        configured.skill_store_dir,
        configured.plugin_package_store_dir,
        _plugin_snapshot_store_root(configured, separate=True),
        configured.plugin_package_dependency_cache_dir,
        configured.attachment_store_dir,
        configured.generated_artifact_dir,
        configured.project_workspace_dir,
        configured.capability_environment_root_dir,
        Path(__file__).resolve().parent,
        Path.cwd() / ".env",
        Path("/etc/agent-hub"),
        Path("/run/agent-hub"),
    )


def create_app(
    *,
    settings: Settings | None = None,
    database: DatabaseResource | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    redis_client: RedisResource | None = None,
    database_probe: ReadinessProbe | None = None,
    redis_probe: ReadinessProbe | None = None,
    readiness_timeout_seconds: float = 1.0,
    auth_service: object | None = None,
    rate_limiter: object | None = None,
    config_service: object | None = None,
    admin_resource_service: object | None = None,
    user_admin_service: object | None = None,
    run_service: object | None = None,
    runtime_registry: RuntimeRegistry | None = None,
    mode_router: ModeRouterProtocol | None = None,
    task_queue: TaskQueue | None = None,
    preview_manager: PreviewManager | None = None,
    plugin_adapter_factory: ScopedPluginAdapterFactory | None = None,
    mcp_client_factory: McpClientFactory | None = None,
    plugin_publication_reservations: StageReservationStore | None = None,
    feishu_gateway: ChannelGatewayProtocol | None = None,
    feishu_websocket_client_factory: FeishuWebSocketClientFactoryForSettings | None = None,
    database_factory: Callable[[str], DatabaseResource] = build_database,
    redis_factory: Callable[[str], RedisResource] = Redis.from_url,
) -> FastAPI:
    """Create an application without opening network resources at import time."""

    configured_settings = settings or Settings.model_construct()
    if plugin_publication_reservations is not None and (
        type(plugin_publication_reservations) is not StageReservationStore
        or plugin_publication_reservations.store_root
        != configured_settings.plugin_package_store_dir.resolve()
    ):
        raise ValueError("Publication reservation store differs from configured storage")
    if plugin_publication_reservations is not None or configured_settings.plugin_source_snapshot_store_dir is not None:
        _plugin_snapshot_store_root(configured_settings, separate=True)
    active_runtime_registry = runtime_registry
    configure_logging(level=configured_settings.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        nonlocal active_runtime_registry
        configured = settings or get_settings()
        active_database = database
        active_redis = redis_client
        active_sessions = session_factory
        active_mode_router = mode_router
        review_broker: ReviewAssemblyBroker | None = None
        cleanup_callbacks: list[CleanupCallback] = []
        token_service = (
            AccessTokenService(configured.jwt_signing_key_value()) if auth_service is None else None
        )
        try:
            application.state.plugin_handover_services = None
            application.state.plugin_review_services = None
            application.state.settings = configured
            application.state.trusted_proxy_ips = configured.trusted_proxy_ips
            application.state.bootstrap_tenant_id = configured.bootstrap_tenant_id
            application.state.attachment_store_dir = configured.attachment_store_dir
            if getattr(application.state, "preview_manager", None) is None:
                application.state.preview_manager = previews.WebPreviewService(
                    preview_manager or PreviewManager(configured.project_workspace_dir)
                )
            if getattr(application.state, "capability_installer_service", None) is None:
                application.state.capability_installer_service = CapabilityInstallerService(
                    environment_manager=CapabilityEnvironmentManager(
                        configured.capability_environment_root_dir,
                        quota_bytes=configured.capability_environment_disk_quota_bytes,
                        cli_probe=(
                            None if configured.execution_scope_policy_file is None
                            else build_scoped_cli_probe(
                                configured.execution_scope_policy_file,
                                _execution_scope_protected_paths(configured),
                            )
                        ),
                    )
                )
            if getattr(application.state, "project_workspace_store", None) is None:
                from agent_hub.files.workspace import ProjectWorkspaceStore

                application.state.project_workspace_store = ProjectWorkspaceStore(
                    configured.project_workspace_dir
                )
            needs_sessions = (
                auth_service is None
                or config_service is None
                or run_service is None
                or admin_resource_service is None
                or user_admin_service is None
            )
            if active_sessions is None and active_database is not None:
                active_sessions = active_database.session_factory
            if active_sessions is None and needs_sessions:
                active_database = database_factory(configured.database_url_value())
                cleanup_callbacks.append(("database", active_database.dispose))
                active_sessions = active_database.session_factory
            conversation_repository = (
                ConversationRepository(active_sessions) if active_sessions is not None else None
            )
            application.state.conversation_repository = conversation_repository

            needs_redis = (
                rate_limiter is None
                or redis_probe is None
                or (run_service is None and active_runtime_registry is None)
            )
            if active_redis is None and needs_redis:
                active_redis = redis_factory(configured.redis_url_value())
                cleanup_callbacks.append(("redis", active_redis.aclose))

            if auth_service is None:
                assert token_service is not None
                assert active_sessions is not None
                await ensure_bootstrap_tenant(
                    active_sessions,
                    configured.bootstrap_tenant_id,
                    configured.bootstrap_tenant_slug,
                    configured.bootstrap_tenant_name,
                )
                application.state.auth_service = AuthService(
                    active_sessions,
                    configured.bootstrap_tenant_id,
                    PasswordService(),
                    token_service,
                )
            if config_service is None:
                assert active_sessions is not None
                application.state.config_service = ConfigService(active_sessions)
            active_secret_service = None
            if active_sessions is not None:
                active_secret_service = SecretService(
                    active_sessions,
                    SecretCipher(configured.master_key_bytes()),
                )
                from agent_hub.files.workspace import ProjectWorkspaceStore
                from agent_hub.plugins.handover_confirmation import (
                    GeneratedPluginConfirmationService,
                )
                from agent_hub.plugins.handover_grants import DurableSourceGrantService
                from agent_hub.plugins.handover_plans import GeneratedPluginPlanService
                from agent_hub.plugins.handover_public import GeneratedPluginHandoverService
                from agent_hub.plugins.handover_reviews import GeneratedPluginReviewService
                from agent_hub.plugins.handover_snapshots import (
                    FrozenSourceSnapshotStore,
                    InvalidSnapshot,
                    SnapshotUnavailable,
                )
                from agent_hub.plugins.handover_sources import HandoverSourceService
                from agent_hub.plugins.handover_storage import PluginHandoverStorage

                # Missing or unsafe storage disables this lifecycle, not the whole API.
                # Never replace durable authorization with an in-memory fallback.
                try:
                    handover_snapshots = FrozenSourceSnapshotStore(
                        package_root=_plugin_snapshot_store_root(
                            configured, separate=plugin_publication_reservations is not None,
                        )
                    )
                except (InvalidSnapshot, SnapshotUnavailable) as error:
                    _LOGGER.warning(
                        "plugin_handover_unavailable error_type=%s", type(error).__name__
                    )
                else:
                    handover_storage = PluginHandoverStorage(active_sessions)
                    handover_grants = DurableSourceGrantService()
                    handover_sources = HandoverSourceService(
                        runs=RunRepository(active_sessions),
                        workspaces=cast(
                            ProjectWorkspaceStore, application.state.project_workspace_store
                        ),
                        generated_root=configured.generated_artifact_dir,
                    )
                    handover_confirmation = GeneratedPluginConfirmationService(
                        storage=handover_storage,
                        snapshots=handover_snapshots,
                        grants=handover_grants,
                    )
                    application.state.plugin_review_services = GeneratedPluginReviewService(
                        confirmation=handover_confirmation,
                    )
                    application.state.plugin_handover_services = GeneratedPluginHandoverService(
                        plans=GeneratedPluginPlanService(
                            sources=handover_sources,
                            snapshots=handover_snapshots,
                            grants=handover_grants,
                            storage=handover_storage,
                        ),
                        confirmation=handover_confirmation,
                        storage=handover_storage,
                        grants=handover_grants,
                    )
            if admin_resource_service is None and active_sessions is not None:
                assert active_secret_service is not None
                application.state.admin_resource_service = admin.PersistentAdminResourceService(
                    config_service=ConfigService(active_sessions),
                    secret_service=active_secret_service,
                    run_repository=RunRepository(active_sessions),
                    tenant_id=configured.bootstrap_tenant_id,
                    actor_id=configured.bootstrap_tenant_id,
                    session_factory=active_sessions,
                    skill_store_dir=configured.skill_store_dir,
                    generated_artifact_dir=configured.generated_artifact_dir,
                    generated_plugin_approval_validator=(
                        None if application.state.plugin_review_services is None else
                        application.state.plugin_review_services.validate_generated_approval_in_session
                    ),
                )
            if user_admin_service is None and active_sessions is not None:
                application.state.user_admin_service = PersistentUserAdminService(active_sessions)
            if run_service is None:
                assert active_sessions is not None
                artifact_repository = PostgresArtifactRepository(active_sessions)
                if active_runtime_registry is None:
                    assert active_redis is not None
                    assert active_secret_service is not None
                    admin_service_for_capabilities = cast(
                        admin.AdminResourceService,
                        admin_resource_service
                        if admin_resource_service is not None
                        else application.state.admin_resource_service,
                    )
                    capability_run_repository = RunRepository(active_sessions)
                    selected_plugin_factory = plugin_adapter_factory
                    selected_mcp_factory = mcp_client_factory
                    application.state.execution_scope_policy_status = "disabled"
                    if configured.execution_scope_policy_file is not None:
                        if plugin_adapter_factory is not None or mcp_client_factory is not None:
                            raise ValueError("Execution policy and injected selectors are mutually exclusive")
                        protected_scope_paths = _execution_scope_protected_paths(configured)
                        try:
                            scope_policy = load_execution_scope_policy(
                                configured.execution_scope_policy_file,
                                protected_paths=protected_scope_paths,
                                environment_manager=getattr(
                                    application.state.capability_installer_service,
                                    "_environment_manager", None,
                                ),
                                authorized_workspace_root=configured.project_workspace_dir,
                            )
                        except (OSError, ValueError):
                            selected_plugin_factory = lambda tenant, plugin: {}
                            selected_mcp_factory = build_scoped_mcp_client_factory(
                                _unavailable_scoped_stdio_factory
                            )
                            application.state.execution_scope_policy_status = "unavailable"
                        else:
                            selected_plugin_factory = scope_policy.plugin_adapters
                            selected_mcp_factory = scope_policy.mcp_client_factory
                            application.state.execution_scope_policy_status = "loaded"
                    runtime_mcp_service = await build_runtime_mcp_service(
                        tenant_id=configured.bootstrap_tenant_id,
                        admin_service=admin_service_for_capabilities,
                        run_repository=capability_run_repository,
                        client_factory=selected_mcp_factory,
                    )
                    application.state.mcp_service = runtime_mcp_service
                    runtime_config_invalidation_bus = RuntimeConfigInvalidationBus(
                        cast(Any, active_redis)
                    )
                    application.state.runtime_config_invalidation_bus = (
                        runtime_config_invalidation_bus
                    )
                    reload_mcp_runtime_config = getattr(runtime_mcp_service, "reload", None)
                    if callable(reload_mcp_runtime_config):
                        application.state.reload_mcp_runtime_config = (
                            _runtime_reload_with_invalidation(
                                cast(RuntimeReloadCallback, reload_mcp_runtime_config),
                                runtime_config_invalidation_bus,
                                RuntimeConfigInvalidationTarget.MCP,
                                cast(
                                    CurrentConfigService,
                                    config_service
                                    if config_service is not None
                                    else application.state.config_service,
                                ),
                            )
                        )
                    plugin_package_subprocess_registration_status = (
                        _plugin_package_subprocess_registration_status(
                            enabled=(configured.plugin_package_subprocess_runner_enabled),
                            adapter_ids=tuple(configured.plugin_package_subprocess_adapter_ids),
                            isolation_backend=(
                                configured.plugin_package_subprocess_isolation_backend
                            ),
                            bubblewrap_executable=(
                                configured.plugin_package_subprocess_bubblewrap_executable
                            ),
                        )
                    )
                    application.state.plugin_package_subprocess_registration_status = (
                        plugin_package_subprocess_registration_status
                    )
                    plugin_dependency_policy = plugin_package_dependency_policy_from_settings(
                        configured
                    )
                    runtime_plugin_service = await build_runtime_plugin_service(
                        tenant_id=configured.bootstrap_tenant_id,
                        admin_service=admin_service_for_capabilities,
                        dependency_policy=plugin_dependency_policy,
                        adapter_factory=selected_plugin_factory,
                        adapters=build_plugin_package_subprocess_adapters(
                            enabled=configured.plugin_package_subprocess_runner_enabled,
                            adapter_ids=tuple(configured.plugin_package_subprocess_adapter_ids),
                            package_store_dir=configured.plugin_package_store_dir,
                            isolation_backend=(
                                configured.plugin_package_subprocess_isolation_backend
                            ),
                            bubblewrap_executable=(
                                configured.plugin_package_subprocess_bubblewrap_executable
                            ),
                            timeout_seconds=(configured.plugin_package_subprocess_timeout_seconds),
                            max_stdin_bytes=(configured.plugin_package_subprocess_max_stdin_bytes),
                            max_stdout_bytes=(
                                configured.plugin_package_subprocess_max_stdout_bytes
                            ),
                            dependency_policy=plugin_dependency_policy,
                            protected_paths=(
                                configured.skill_store_dir,
                                configured.plugin_package_dependency_cache_dir,
                                configured.attachment_store_dir,
                                configured.generated_artifact_dir,
                                configured.project_workspace_dir,
                                configured.capability_environment_root_dir,
                                Path(__file__).resolve().parent,
                                Path.cwd() / ".env",
                                Path("/etc/agent-hub"),
                                Path("/run/agent-hub"),
                            ),
                        ),
                    )
                    application.state.plugin_service = runtime_plugin_service
                    reload_plugin_runtime_config = getattr(
                        runtime_plugin_service,
                        "reload",
                        None,
                    )
                    if callable(reload_plugin_runtime_config):
                        application.state.reload_plugin_runtime_config = (
                            _runtime_reload_with_invalidation(
                                cast(RuntimeReloadCallback, reload_plugin_runtime_config),
                                runtime_config_invalidation_bus,
                                RuntimeConfigInvalidationTarget.PLUGIN,
                                cast(
                                    CurrentConfigService,
                                    config_service
                                    if config_service is not None
                                    else application.state.config_service,
                                ),
                            )
                        )
                    reload_plugin_runtime_config_strict = getattr(
                        runtime_plugin_service,
                        "reload_strict",
                        None,
                    )
                    if callable(reload_plugin_runtime_config_strict):
                        application.state.reload_plugin_runtime_config_strict = (
                            _runtime_reload_with_invalidation(
                                cast(
                                    RuntimeReloadCallback,
                                    reload_plugin_runtime_config_strict,
                                ),
                                runtime_config_invalidation_bus,
                                RuntimeConfigInvalidationTarget.PLUGIN,
                                cast(
                                    CurrentConfigService,
                                    config_service
                                    if config_service is not None
                                    else application.state.config_service,
                                ),
                            )
                        )
                    runtime_config_invalidation_task = asyncio.create_task(
                        _run_runtime_config_invalidation_listener(
                            runtime_config_invalidation_bus,
                            mcp_runtime=runtime_mcp_service,
                            plugin_runtime=runtime_plugin_service,
                        )
                    )
                    application.state.runtime_config_invalidation_task = (
                        runtime_config_invalidation_task
                    )
                    cleanup_callbacks.append(
                        (
                            "runtime_config_invalidation_listener",
                            _task_cleanup_callback(
                                cast(asyncio.Task[object], runtime_config_invalidation_task)
                            ),
                        )
                    )
                    async def review_config(tenant_id: UUID) -> ApprovalReviewConfig:
                        return (await _admin_settings_getter_for_tenant(
                            admin_service_for_capabilities, tenant_id,
                        )()).approval_review

                    review_broker = build_review_broker(
                        config_service=ConfigService(active_sessions), config_getter=review_config,
                        run_repository=capability_run_repository, session_factory=active_sessions,
                        secret_service=active_secret_service, redis_client=active_redis,
                        runtime_authorization_timeout_seconds=configured.runtime_authorization_timeout_seconds,
                    )
                    application.state.review_assembly_broker = review_broker
                    capability_stack_builder = partial(
                        assemble_review_capability_stack, review_broker, build_runtime_capability_stack,
                        tenant_id=configured.bootstrap_tenant_id,
                        run_repository=capability_run_repository,
                        skill_store_dir=configured.skill_store_dir,
                        workspace_root=configured.attachment_store_dir,
                        generated_artifact_dir=configured.generated_artifact_dir,
                        project_workspace_dir=configured.project_workspace_dir,
                        require_approval_for_tools=lambda tenant_id: (
                            _require_tool_approval_from_settings(
                                _admin_settings_getter_for_tenant(
                                    admin_service_for_capabilities,
                                    tenant_id,
                                )
                            )
                        ),
                        tool_approval_mode=(
                            admin.PersistentToolApprovalMode(admin_service_for_capabilities)
                            if type(admin_service_for_capabilities) is admin.PersistentAdminResourceService
                            else lambda tenant_id: _tool_approval_mode_from_settings(
                                _admin_settings_getter_for_tenant(admin_service_for_capabilities, tenant_id)
                            )
                        ),
                        tool_registry=CompositeCapabilityManifestSource(
                            (
                                runtime_mcp_service.capability_manifest_source(),
                                runtime_plugin_service.capability_manifest_source(),
                            )
                        ),
                        mcp_backend=runtime_mcp_service,
                        plugin_backend=runtime_plugin_service,
                    )
                    action_capability_stack = capability_stack_builder(
                        artifact_repository=artifact_repository,
                        receipt_repository=ProjectVerificationReceiptRepository(active_sessions),
                    )
                    runtime_capability_stack = capability_stack_builder()
                    if isinstance(runtime_capability_stack.project_input_preparer, OriginalProjectPreparer):
                        runtime_capability_stack.project_input_preparer.bind_artifact_repository(artifact_repository)
                    application.state.runtime_capability_gateway = (
                        runtime_capability_stack.runtime_gateway
                    )
                    application.state.project_input_preparer = runtime_capability_stack.project_input_preparer
                    application.state.project_cache_cleanup_hook = getattr(runtime_capability_stack, "project_cache_cleanup_hook", None)
                    application.state.action_project_cache_cleanup_hook = getattr(
                        action_capability_stack, "project_cache_cleanup_hook", None,
                    )
                    active_runtime_registry = configured_runtime_registry(
                        config_service=ConfigService(active_sessions),
                        secret_service=active_secret_service,
                        redis_client=active_redis,
                        capability_gateway=runtime_capability_stack.runtime_gateway,
                        harness_tool_gateway=runtime_capability_stack.harness_tool_gateway,
                        action_capability_gateway=action_capability_stack.runtime_gateway,
                        action_harness_tool_gateway=action_capability_stack.harness_tool_gateway,
                        artifact_repository=artifact_repository,
                        provider_continuation_repository=PostgresProviderContinuationRepository(active_sessions),
                    )
                if active_mode_router is None and active_secret_service is not None:
                    assert active_redis is not None
                    admin_service_for_router = cast(
                        admin.AdminResourceService,
                        admin_resource_service
                        if admin_resource_service is not None
                        else application.state.admin_resource_service,
                    )
                    active_mode_router = _MainAgentModeRouter(
                        get_config=admin_service_for_router.get_main_agent_config,
                        get_current_config=cast(
                            CurrentConfigService,
                            config_service
                            if config_service is not None
                            else application.state.config_service,
                        ).get_current,
                        list_models=admin_service_for_router.list_models,
                        secret_service=active_secret_service,
                        tenant_id=configured.bootstrap_tenant_id,
                        redis_client=active_redis,
                    )
                queue = task_queue if task_queue is not None else InProcessRunQueue()
                active_harness_scheduler = await _harness_scheduler_from_current_config(
                    cast(
                        CurrentConfigService,
                        config_service
                        if config_service is not None
                        else application.state.config_service,
                    ),
                    configured.bootstrap_tenant_id,
                )

                async def stop_conversation_preview(
                    tenant_id: UUID,
                    conversation_id: str,
                ) -> None:
                    preview_service = cast(
                        previews.WebPreviewService,
                        application.state.preview_manager,
                    )
                    await asyncio.to_thread(
                        preview_service.stop_conversation,
                        tenant_id,
                        conversation_id,
                    )

                application.state.run_service = RunService(
                    RunRepository(active_sessions),
                    review_broker=review_broker,
                    conversation_artifact_repository=artifact_repository,
                    project_input_preparer=getattr(application.state, 'project_input_preparer', None),
                    terminal_run_hooks=tuple(hook for hook in (
                        getattr(application.state, "project_cache_cleanup_hook", None),
                        getattr(application.state, "action_project_cache_cleanup_hook", None),
                    ) if hook is not None),
                    instruction_context_loader=InstructionContextLoader(
                        repository=RunRepository(active_sessions),
                        project_root=configured.project_workspace_dir,
                    ),
                    runtime_registry=active_runtime_registry,
                    router=active_mode_router,
                    task_queue=queue,
                    harness_scheduler=active_harness_scheduler,
                    hermes_advisor=PersistentHermesRunAdvisor(active_sessions),
                    runtime_memory_recall=PersistentRuntimeMemoryRecall(active_sessions),
                    temporary_agent_policy=AdminResourceTemporaryAgentPolicy(active_sessions),
                    runtime_timeout_seconds=configured.runtime_timeout_seconds,
                    runtime_authorization_timeout_seconds=configured.runtime_authorization_timeout_seconds,
                    runtime_token_budget=configured.runtime_token_budget,
                    main_agent_context_window_getter=_MainAgentContextWindowGetter(
                        cast(
                            admin.AdminResourceService,
                            admin_resource_service
                            if admin_resource_service is not None
                            else application.state.admin_resource_service,
                        ).get_main_agent_config
                    ),
                    conversation_repository=conversation_repository,
                    conversation_queue_repository=ConversationQueueRepository(active_sessions),
                    conversation_preview_stopper=stop_conversation_preview,
                )
                application.state.run_queue = queue
                application.state.mode_router = active_mode_router
            if (
                getattr(application.state, "schedule_service", None) is None
                and getattr(application.state, "run_service", None) is not None
            ):
                application.state.schedule_service = SchedulerService(
                    lambda task: _submit_scheduled_task(application, task)
                )
            if active_sessions is not None and isinstance(
                application.state.schedule_service, SchedulerService
            ):
                schedule_service = application.state.schedule_service

                async def tick_persisted_schedules(
                    *,
                    now: datetime,
                    tenant_id: UUID | None = None,
                ) -> tuple[UUID, ...]:
                    return await _tick_persisted_schedules_once(
                        active_sessions,
                        schedule_service,
                        now=now,
                        tenant_id=tenant_id,
                    )

                application.state.persisted_schedule_tick = tick_persisted_schedules
                if configured.scheduler_enabled:

                    async def tick_schedules() -> None:
                        await tick_persisted_schedules(now=datetime.now(UTC))

                    application.state.scheduler_task = asyncio.create_task(
                        _run_scheduler_tick_loop(
                            tick_schedules,
                            interval_seconds=configured.scheduler_tick_interval_seconds,
                        ),
                        name="scheduler-tick-loop",
                    )
            if (
                feishu_gateway is None
                and active_sessions is not None
                and getattr(application.state, "run_service", None) is not None
            ):
                application.state.feishu_gateway = ChannelGateway(
                    submitter=RunServiceInboundSubmitter(
                        run_service=cast(
                            RunSubmissionService,
                            application.state.run_service,
                        ),
                        tenant_id=configured.bootstrap_tenant_id,
                        settings_service=cast(
                            ChannelSettingsService,
                            admin_resource_service
                            if admin_resource_service is not None
                            else application.state.admin_resource_service,
                        ),
                    ),
                    deduplicator=InboundDedupRepository(active_sessions),
                )
            if active_sessions is not None:
                application.state.feishu_reply_dispatcher = FeishuRunReplyDispatcher(
                    run_repository=RunRepository(active_sessions),
                    sender=FeishuOpenAPIReplySender(),
                )
            if active_secret_service is not None and active_redis is not None:
                admin_service_for_generation = cast(
                    admin.AdminResourceService,
                    admin_resource_service
                    if admin_resource_service is not None
                    else application.state.admin_resource_service,
                )
                application.state.multimedia_generation_executor = (
                    _ConfigBackedMultimediaGenerationExecutor(
                        admin_service=admin_service_for_generation,
                        secret_service=active_secret_service,
                        tenant_id=configured.bootstrap_tenant_id,
                        redis_client=active_redis,
                    )
                )
                media_factory = build_feishu_media_service_factory(
                    config_service=cast(ConfigService, application.state.config_service),
                    secret_service=active_secret_service,
                    redis_client=active_redis,
                    tenant_id=configured.bootstrap_tenant_id,
                    attachment_store_dir=configured.attachment_store_dir,
                    log_service=application.state.admin_resource_service,
                    environment=configured.environment,
                )
                application.state.feishu_media_service_factory = media_factory
                application.state.feishu_skill_command_handler = FeishuSkillCommandHandler(
                    admin_service=cast(
                        Any,
                        admin_resource_service
                        if admin_resource_service is not None
                        else application.state.admin_resource_service,
                    ),
                    media_client_factory=lambda settings: FeishuOpenAPIMediaClient(
                        settings=settings
                    ),
                )
                cleanup_callbacks.append(("feishu_media_service_factory", media_factory.aclose))

            await _start_feishu_websocket_connector_if_configured(
                application,
                client_factory=feishu_websocket_client_factory,
            )

            if rate_limiter is None:
                assert active_redis is not None
                hmac_key = hashlib.sha256(
                    configured.jwt_signing_key_value().encode("utf-8")
                ).digest()
                application.state.rate_limiter = RedisAuthRateLimiter(active_redis, hmac_key)

            if database_probe is None and active_sessions is not None:
                application.state.database_probe = _database_probe(active_sessions)
            if redis_probe is None and active_redis is not None:
                application.state.redis_probe = _redis_probe(active_redis)
            if configured.litellm_health_url is not None:
                extra_checks = dict(application.state.extra_readiness_checks)
                extra_checks["litellm"] = _http_readiness_probe(
                    configured.litellm_health_url,
                    timeout_seconds=readiness_timeout_seconds,
                )
                application.state.extra_readiness_checks = extra_checks
            yield
        finally:
            await _stop_scheduler_tick_loop(application)
            await _stop_feishu_websocket_connector(application)
            await _cancel_background_tasks(application.state.feishu_reply_tasks)
            active_preview_service = getattr(application.state, "preview_manager", None)
            application.state.preview_manager = None
            if active_preview_service is not None:
                await asyncio.to_thread(active_preview_service.close)
            await _cleanup_owned_resources(
                cleanup_callbacks,
                primary_error=sys.exception(),
            )

    application = FastAPI(
        title="魔方 agent",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.database_probe = database_probe
    application.state.redis_probe = redis_probe
    application.state.readiness_timeout_seconds = readiness_timeout_seconds
    application.state.auth_service = auth_service
    application.state.rate_limiter = rate_limiter
    application.state.config_service = config_service
    application.state.admin_resource_service = admin_resource_service
    application.state.user_admin_service = user_admin_service
    application.state.bootstrap_tenant_id = configured_settings.bootstrap_tenant_id
    application.state.run_service = run_service
    application.state.runtime_registry = active_runtime_registry
    application.state.runtime_capability_gateway = None
    application.state.runtime_config_invalidation_bus = None
    application.state.runtime_config_invalidation_task = None
    application.state.mode_router = mode_router
    application.state.run_queue = task_queue
    application.state.schedule_service = None
    application.state.capability_installer_service = None
    application.state.scheduler_task = None
    application.state.persisted_schedule_tick = None
    application.state.feishu_gateway = feishu_gateway
    application.state.feishu_reply_dispatcher = None
    application.state.feishu_reply_tasks = set()
    application.state.feishu_websocket_connector = None
    application.state.feishu_websocket_task = None
    application.state.multimedia_generation_executor = None
    application.state.project_workspace_store = None
    application.state.plugin_handover_services = None
    application.state.plugin_review_services = None
    application.state.plugin_publication_reservations = plugin_publication_reservations
    application.state.preview_manager = (
        previews.WebPreviewService(preview_manager) if preview_manager is not None else None
    )

    async def refresh_channel_runtime_config(runtime_config: Mapping[str, str]) -> None:
        application.state.channel_runtime_config = dict(runtime_config)
        await _restart_feishu_websocket_connector(
            application,
            client_factory=feishu_websocket_client_factory,
        )

    application.state.refresh_channel_runtime_config = refresh_channel_runtime_config
    application.state.metrics_registry = default_metrics_registry()
    application.state.extra_readiness_checks = {}
    application.state.channel_runtime_config = None
    application.state.trusted_proxy_ips = configured_settings.trusted_proxy_ips
    application.add_exception_handler(PublicAPIError, public_error_handler)
    application.add_exception_handler(StarletteHTTPException, http_exception_handler)

    async def validation_error_handler(request: Request, error: Exception) -> JSONResponse:
        del request
        assert isinstance(error, RequestValidationError)
        return JSONResponse(
            status_code=422,
            content=error_payload("request_validation", "request validation failed"),
        )

    application.add_exception_handler(RequestValidationError, validation_error_handler)
    application.add_middleware(RequestBodyLimitMiddleware)
    application.add_middleware(WebAssetCompressionMiddleware)
    application.add_middleware(SafeExceptionMiddleware)
    application.router.routes.extend(system.router.routes)
    application.router.routes.extend(auth.router.routes)
    application.router.routes.extend(config.router.routes)
    application.router.routes.extend(runs.router.routes)
    application.router.routes.extend(plugin_handovers.router.routes)
    application.router.routes.extend(runs.admin_queue_router.routes)
    application.router.routes.extend(workspaces.router.routes)
    application.router.routes.extend(previews.router.routes)
    application.router.routes.extend(admin.router.routes)
    application.router.routes.extend(users.router.routes)
    application.router.routes.extend(
        create_lazy_feishu_webhook_router(
            gateway_provider=_feishu_gateway_from_request,
            runtime_config_provider=_channel_runtime_config_from_request,
        ).routes
    )
    application.router.routes.extend(
        create_generic_channel_webhook_router(
            env=os.environ,
            gateway_provider=_feishu_gateway_from_request,
            runtime_config_provider=_channel_runtime_config_from_request,
        ).routes
    )

    @application.get("/{path:path}", include_in_schema=False, response_model=None)
    async def web_ui(path: str) -> Response:
        if path == "api" or path.startswith("api/"):
            return JSONResponse(
                status_code=404,
                content=error_payload("not_found", "resource not found"),
            )
        configured = settings or get_settings()
        if configured.web_dir is None:
            return JSONResponse(
                status_code=404,
                content=error_payload("not_found", "resource not found"),
            )
        return _web_ui_response(configured.web_dir, path)

    return application


async def _cancel_background_tasks(tasks: set[asyncio.Task[object]]) -> None:
    if not tasks:
        return
    for task in tuple(tasks):
        task.cancel()
    await asyncio.gather(*tuple(tasks), return_exceptions=True)
    tasks.clear()


def _web_ui_response(web_dir: Path, path: str) -> Response:
    root = web_dir.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root) or target.is_dir() or not target.exists():
        target = root / "index.html"
    if not target.exists() or not target.is_file():
        return JSONResponse(
            status_code=404,
            content=error_payload("not_found", "resource not found"),
        )
    return FileResponse(target)


def _feishu_gateway_from_request(request: Request) -> ChannelGatewayProtocol | None:
    gateway = getattr(request.app.state, "feishu_gateway", None)
    if gateway is None:
        return None
    return cast(ChannelGatewayProtocol, gateway)


async def _start_feishu_websocket_connector_if_configured(
    application: FastAPI,
    *,
    client_factory: FeishuWebSocketClientFactoryForSettings | None,
) -> None:
    runtime_config = await _channel_runtime_config_from_app(application)
    application.state.channel_runtime_config = runtime_config
    settings = _feishu_settings_from_runtime_config(FeishuSettings(), runtime_config)
    if not _should_start_feishu_websocket(settings, runtime_config):
        return
    gateway = getattr(application.state, "feishu_gateway", None)
    if gateway is None:
        return
    receiver = build_feishu_websocket_receiver(
        settings,
        gateway=cast(ChannelGatewayProtocol, gateway),
        submission_handler=_feishu_websocket_submission_handler(application, settings),
    )
    resolved_factory = client_factory or create_lark_oapi_feishu_websocket_client

    async def create_client() -> FeishuWebSocketClient:
        return await resolved_factory(settings)

    connector = FeishuWebSocketConnector(
        receiver=receiver,
        client_factory=create_client,
        reconnect_min_seconds=settings.websocket_reconnect_min_seconds,
        reconnect_max_seconds=settings.websocket_reconnect_max_seconds,
    )
    task: asyncio.Task[object] = asyncio.create_task(
        connector.run_forever(), name="feishu-websocket-connector"
    )
    application.state.feishu_websocket_connector = connector
    application.state.feishu_websocket_task = task
    _LOGGER.info("feishu_websocket_connector_started")


def _feishu_websocket_submission_handler(
    application: FastAPI,
    settings: FeishuSettings,
) -> Callable[[InboundMessage, object], Awaitable[None]]:
    async def handle(message: InboundMessage, submission: object) -> None:
        _schedule_feishu_websocket_reply(application, settings, message, submission)

    return handle


def _schedule_feishu_websocket_reply(
    application: FastAPI,
    settings: FeishuSettings,
    message: InboundMessage,
    submission: object,
) -> None:
    if bool(getattr(submission, "duplicate", False)):
        return
    dispatcher = getattr(application.state, "feishu_reply_dispatcher", None)
    if not isinstance(dispatcher, FeishuRunReplyDispatcher):
        return
    tenant_id = getattr(application.state, "bootstrap_tenant_id", None)
    if tenant_id is None:
        return
    tasks = getattr(application.state, "feishu_reply_tasks", None)
    if not isinstance(tasks, set):
        return
    run_id = getattr(submission, "run_id", None)
    log_service = getattr(application.state, "admin_resource_service", None)

    async def task() -> None:
        try:
            await dispatcher.sender.reply_text(
                settings=settings,
                message_id=message.message_id,
                text="已收到，主 Agent 正在判断入口、模式和可用资源。",
            )
            if run_id is not None:
                await dispatcher.reply_when_terminal(
                    tenant_id=tenant_id,
                    run_id=run_id,
                    source_message_id=message.message_id,
                    settings=settings,
                )
        except Exception as error:  # noqa: BLE001 - best-effort channel delivery boundary
            await log_feishu_reply_failure(
                log_service=log_service,
                run_id=run_id,
                message_id=message.message_id,
                error=error,
            )

    created = asyncio.create_task(task())
    tasks.add(created)
    created.add_done_callback(tasks.discard)


async def _stop_feishu_websocket_connector(application: FastAPI) -> None:
    connector = getattr(application.state, "feishu_websocket_connector", None)
    task = getattr(application.state, "feishu_websocket_task", None)
    if isinstance(connector, FeishuWebSocketConnector):
        connector.request_shutdown()
    if isinstance(task, asyncio.Task):
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    application.state.feishu_websocket_connector = None
    application.state.feishu_websocket_task = None


async def _restart_feishu_websocket_connector(
    application: FastAPI,
    *,
    client_factory: FeishuWebSocketClientFactoryForSettings | None,
) -> None:
    await _stop_feishu_websocket_connector(application)
    await _start_feishu_websocket_connector_if_configured(
        application,
        client_factory=client_factory,
    )


def _should_start_feishu_websocket(
    settings: FeishuSettings, runtime_config: Mapping[str, str]
) -> bool:
    raw_transport = (
        runtime_config.get("FEISHU_TRANSPORT")
        or os.environ.get("FEISHU_TRANSPORT")
        or FeishuTransport.WEBSOCKET.value
    )
    try:
        transport = FeishuTransport(raw_transport)
    except ValueError:
        transport = FeishuTransport.WEBSOCKET
    if FeishuTransport.WEBSOCKET not in (
        {FeishuTransport.WEBHOOK, FeishuTransport.WEBSOCKET}
        if transport is FeishuTransport.BOTH
        else {transport}
    ):
        return False
    has_app_id = bool(runtime_config.get("FEISHU_APP_ID") or os.environ.get("FEISHU_APP_ID"))
    has_app_secret = bool(
        runtime_config.get("FEISHU_APP_SECRET") or os.environ.get("FEISHU_APP_SECRET")
    )
    return has_app_id and has_app_secret and bool(settings.app_id and settings.app_secret_value())


async def _channel_runtime_config_from_app(application: FastAPI) -> dict[str, str]:
    cached = getattr(application.state, "channel_runtime_config", None)
    if isinstance(cached, dict):
        return cast(dict[str, str], cached)
    service = getattr(application.state, "admin_resource_service", None)
    if service is None:
        return {}
    provider = getattr(service, "channel_runtime_config", None)
    if provider is None:
        return {}
    try:
        config = await provider()
    except Exception as error:  # noqa: BLE001 - channel startup must not break app lifespan.
        _LOGGER.warning("channel_runtime_config_unavailable error_type=%s", type(error).__name__)
        return {}
    if isinstance(config, dict):
        return cast(dict[str, str], config)
    return {}


async def _submit_scheduled_task(application: FastAPI, request: TaskRequest) -> object:
    run_service = getattr(application.state, "run_service", None)
    if run_service is None or not hasattr(run_service, "submit"):
        raise RuntimeError("run service is unavailable")
    metadata = {str(key): str(value) for key, value in request.metadata.items()}
    execution_backend = await _scheduled_task_execution_backend(application, request.tenant_id)
    return await cast(Any, run_service).submit(
        tenant_id=request.tenant_id,
        actor_id=request.actor_id,
        actor_role=Role.OPERATOR,
        message=request.message,
        mode=request.mode,
        workflow_id=request.workflow,
        channel_context=metadata,
        execution_backend=execution_backend,
        idempotency_key=request.idempotency_key,
    )


async def _scheduled_task_execution_backend(application: FastAPI, tenant_id: UUID) -> str:
    service = getattr(application.state, "admin_resource_service", None)
    if service is None or not hasattr(service, "get_settings"):
        return "systemd"
    try:
        get_settings = _admin_settings_getter_for_tenant(
            cast(admin.AdminResourceService, service),
            tenant_id,
        )
        settings = await get_settings()
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return "systemd"
    configured = settings.default_execution_backend
    return configured if configured in {"systemd", "docker"} else "systemd"


async def _channel_runtime_config_from_request(request: Request) -> Mapping[str, str]:
    cached = getattr(request.app.state, "channel_runtime_config", None)
    if isinstance(cached, dict):
        return cast(dict[str, str], cached)
    service = getattr(request.app.state, "admin_resource_service", None)
    if service is None:
        return {}
    provider = getattr(service, "channel_runtime_config", None)
    if provider is None:
        return {}
    try:
        config = await provider()
    except Exception as error:  # noqa: BLE001 - webhook config lookup degrades to env settings.
        _LOGGER.warning("channel_runtime_config_unavailable error_type=%s", type(error).__name__)
        return {}
    if isinstance(config, dict):
        request.app.state.channel_runtime_config = config
        return cast(dict[str, str], config)
    return {}


def _database_probe(
    session_factory: async_sessionmaker[AsyncSession],
) -> ReadinessProbe:
    async def probe() -> None:
        async with session_factory() as session:
            await session.execute(text("SELECT 1"))

    return probe


def _redis_probe(redis_client: RedisResource) -> ReadinessProbe:
    async def probe() -> None:
        await redis_client.ping()

    return probe


def _http_readiness_probe(url: str, *, timeout_seconds: float) -> ReadinessProbe:
    async def probe() -> None:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.get(url)
            response.raise_for_status()

    return probe


app = create_app()
