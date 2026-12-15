"""Async client for deploying local Haystack pipelines to Haystack Enterprise Platform service deployments."""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional
from uuid import UUID

import structlog

from haystack_enterprise_sdk._api.config import (
    API_KEY,
    API_URL,
    DEFAULT_WORKSPACE_NAME,
    CommonConfig,
)
from haystack_enterprise_sdk._api.deployments import (
    Deployment,
    DeploymentStatus,
    PipelineValidationResult,
)
from haystack_enterprise_sdk._api.haystack_enterprise_api import (
    HaystackEnterpriseAPI,
    chat_completions_base_url,
    deployment_base_url,
)
from haystack_enterprise_sdk._api.optimization import CandidateCheck
from haystack_enterprise_sdk._api.pipeline_run import DEFAULT_RUN_RETRIES, OnRetry
from haystack_enterprise_sdk._api.shared_prototypes import SharedPrototype
from haystack_enterprise_sdk._service.deployment_service import (
    DEFAULT_ACTIVATION_TIMEOUT_S,
    DEFAULT_POLL_INTERVAL_S,
    CreateOptions,
    DeploymentService,
    DeployResult,
    ShareOptions,
)
from haystack_enterprise_sdk._service.pipeline_transform import IoResolver, PipelineSettings

logger = structlog.get_logger(__name__)


# pylint: disable=too-few-public-methods
class AsyncDeploymentClient:
    """Async client for deploying local Haystack pipelines as service deployment revisions.

    Example:
        ```python
        from haystack_enterprise_sdk import AsyncDeploymentClient

        client = AsyncDeploymentClient()
        await client.deploy("pipeline.py", "my-service", activate=True)
        ```
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        workspace_name: Optional[str] = None,
        api_url: Optional[str] = None,
    ) -> None:
        """Initialize the async deployment client.

        :param api_key: deepset API key. Falls back to the ``API_KEY`` environment variable.
        :param workspace_name: Workspace to deploy into. Falls back to ``DEFAULT_WORKSPACE_NAME``.
        :param api_url: API URL. Falls back to the ``API_URL`` environment variable.
        :raises ValueError: If no workspace is configured.
        """
        self._api_config = CommonConfig(api_key=api_key or API_KEY, api_url=api_url or API_URL)
        self._workspace_name = workspace_name or DEFAULT_WORKSPACE_NAME
        if not self._workspace_name:
            raise ValueError(
                "Workspace not configured. Provide a workspace name or set the `DEFAULT_WORKSPACE_NAME` "
                "environment variable."
            )

    @property
    def workspace_name(self) -> str:
        """The workspace this client deploys into."""
        return self._workspace_name

    def deployment_base_url(self, deployment_id: Any) -> str:
        """The per-deployment base URL (for per-deployment routes like ``/chat`` and ``/chat-stream``).

        :param deployment_id: Id of the deployment (e.g. ``DeployResult.deployment.deployment_id``).
        :return: The deployment's base URL.
        """
        return deployment_base_url(self._api_config.api_url, self._workspace_name, deployment_id)

    def chat_completions_base_url(self) -> str:
        """The workspace-scoped OpenAI-compatible base URL for chat completions.

        Use ``POST <this>/chat/completions`` with ``model`` set to ``{workspace}/{deployment_id}`` (UUID).
        Pass this as ``base_url`` to an OpenAI client.

        :return: e.g. ``https://api.cloud.deepset.ai/api/v1/workspaces/my-ws/deployments/v1``.
        """
        return chat_completions_base_url(self._api_config.api_url, self._workspace_name)

    @asynccontextmanager
    async def _service(self) -> AsyncIterator[DeploymentService]:
        """Yield a :class:`DeploymentService` backed by a managed API client."""
        async with HaystackEnterpriseAPI.factory(self._api_config) as api:
            yield DeploymentService(api, self._workspace_name)

    async def deploy(  # pylint: disable=too-many-arguments
        self,
        target: Path,
        service_name: str,
        *,
        activate: bool = False,
        create: bool = False,
        create_options: Optional[CreateOptions] = None,
        comment: Optional[str] = None,
        entrypoint: Optional[str] = None,
        inputs: Optional[dict] = None,
        outputs: Optional[dict] = None,
        settings: Optional[PipelineSettings] = None,
        io_resolver: Optional[IoResolver] = None,
        python_executable: Optional[str] = None,
        validate: bool = True,
        secrets: Optional[Dict[str, str]] = None,
        timeout_s: float = DEFAULT_ACTIVATION_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        on_status: Optional[Callable[[DeploymentStatus], None]] = None,
        build: str = "yaml",
        pipeline_name: Optional[str] = None,
    ) -> DeployResult:
        """Transform ``target`` and push it as a new revision of ``service_name``.

        See :meth:`haystack_enterprise_sdk._service.deployment_service.DeploymentService.deploy` for details.
        """
        async with self._service() as service:
            return await service.deploy(
                target,
                service_name,
                activate=activate,
                create=create,
                create_options=create_options,
                comment=comment,
                entrypoint=entrypoint,
                inputs=inputs,
                outputs=outputs,
                settings=settings,
                io_resolver=io_resolver,
                python_executable=python_executable,
                validate=validate,
                secrets=secrets,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
                on_status=on_status,
                build=build,
                pipeline_name=pipeline_name,
            )

    async def validate(
        self,
        target: Path,
        *,
        entrypoint: Optional[str] = None,
        inputs: Optional[dict] = None,
        outputs: Optional[dict] = None,
        settings: Optional[PipelineSettings] = None,
        io_resolver: Optional[IoResolver] = None,
        python_executable: Optional[str] = None,
    ) -> PipelineValidationResult:
        """Transform ``target`` and validate the generated YAML against the platform without deploying.

        See :meth:`haystack_enterprise_sdk._service.deployment_service.DeploymentService.validate` for details.
        """
        async with self._service() as service:
            return await service.validate(
                target,
                entrypoint=entrypoint,
                inputs=inputs,
                outputs=outputs,
                settings=settings,
                io_resolver=io_resolver,
                python_executable=python_executable,
            )

    async def run(  # pylint: disable=too-many-arguments
        self,
        target: Path,
        *,
        entrypoint: Optional[str] = None,
        inputs: Optional[dict] = None,
        outputs: Optional[dict] = None,
        io_resolver: Optional[IoResolver] = None,
        python_executable: Optional[str] = None,
        query: Optional[str] = None,
        filters: Optional[Any] = None,
        named_inputs: Optional[Dict[str, Any]] = None,
        extra_inputs: Optional[Dict[str, Dict[str, Any]]] = None,
        include_outputs_from: Optional[List[str]] = None,
        retries: int = DEFAULT_RUN_RETRIES,
        on_retry: Optional[OnRetry] = None,
    ) -> Dict[str, Any]:
        """Transform ``target`` and run the generated YAML in the platform sandbox, without deploying.

        See :meth:`haystack_enterprise_sdk._service.deployment_service.DeploymentService.run` for details.
        """
        async with self._service() as service:
            return await service.run(
                target,
                entrypoint=entrypoint,
                inputs=inputs,
                outputs=outputs,
                io_resolver=io_resolver,
                python_executable=python_executable,
                query=query,
                filters=filters,
                named_inputs=named_inputs,
                extra_inputs=extra_inputs,
                include_outputs_from=include_outputs_from,
                retries=retries,
                on_retry=on_retry,
            )

    async def find_service(self, service_name: str) -> Optional[Deployment]:
        """Return the service deployment named ``service_name``, or ``None`` if the workspace has none."""
        async with self._service() as service:
            return await service.find_service(service_name)

    async def get_service_status(self, service_name: str) -> Deployment:
        """Return the current deployment (with live runtime status) for ``service_name``."""
        async with self._service() as service:
            return await service.get_service_status(service_name)

    async def verify_candidate(  # pylint: disable=too-many-arguments
        self,
        service_name: str,
        *,
        goal_id: UUID,
        run_id: UUID,
        candidate_id: UUID,
        before_config_yaml: str,
        after_config_yaml: str,
        own_target: bool = True,
    ) -> CandidateCheck:
        """Check an edit to a service's repository against an AI Operator candidate. See
        :meth:`haystack_enterprise_sdk._service.deployment_service.DeploymentService.verify_candidate`.
        """
        async with self._service() as service:
            return await service.verify_candidate(
                service_name,
                goal_id=goal_id,
                run_id=run_id,
                candidate_id=candidate_id,
                before_config_yaml=before_config_yaml,
                after_config_yaml=after_config_yaml,
                own_target=own_target,
            )

    async def invoke(
        self, service_name: str, *, payload: Optional[Dict[str, Any]] = None, query: Optional[str] = None
    ) -> Any:
        """Call a deployed service. See
        :meth:`haystack_enterprise_sdk._service.deployment_service.DeploymentService.invoke`.
        """
        async with self._service() as service:
            return await service.invoke(service_name, payload=payload, query=query)

    async def add_tag(self, service_name: str, tag_name: str) -> List[str]:
        """Add a tag to a service by name, independent of deploy/create. See
        :meth:`haystack_enterprise_sdk._service.deployment_service.DeploymentService.add_tag`.
        """
        async with self._service() as service:
            return await service.add_tag(service_name, tag_name)

    async def remove_tag(self, service_name: str, tag_name: str) -> List[str]:
        """Remove a tag from a service by name. See
        :meth:`haystack_enterprise_sdk._service.deployment_service.DeploymentService.remove_tag`.
        """
        async with self._service() as service:
            return await service.remove_tag(service_name, tag_name)

    async def create_shared_prototype(
        self, service_name: str, options: Optional[ShareOptions] = None
    ) -> SharedPrototype:
        """Create a shared prototype (a shareable chat UI link) for a deployed service.

        See :meth:`haystack_enterprise_sdk._service.deployment_service.DeploymentService.create_shared_prototype`.
        """
        async with self._service() as service:
            return await service.create_shared_prototype(service_name, options)
