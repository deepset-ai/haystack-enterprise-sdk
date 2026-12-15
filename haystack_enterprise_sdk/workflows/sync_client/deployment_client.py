"""Sync client for deploying local Haystack pipelines to Haystack Enterprise Platform service deployments."""

import asyncio
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, TypeVar
from uuid import UUID

import structlog

from haystack_enterprise_sdk._api.deployments import (
    Deployment,
    DeploymentStatus,
    PipelineValidationResult,
)
from haystack_enterprise_sdk._api.optimization import CandidateCheck
from haystack_enterprise_sdk._api.pipeline_run import DEFAULT_RUN_RETRIES, OnRetry
from haystack_enterprise_sdk._api.shared_prototypes import SharedPrototype
from haystack_enterprise_sdk._service.deployment_service import (
    DEFAULT_ACTIVATION_TIMEOUT_S,
    DEFAULT_POLL_INTERVAL_S,
    CreateOptions,
    DeployResult,
    ShareOptions,
)
from haystack_enterprise_sdk._service.pipeline_transform import IoResolver, PipelineSettings
from haystack_enterprise_sdk.workflows.async_client.deployment_client import (
    AsyncDeploymentClient,
)

logger = structlog.get_logger(__name__)

T = TypeVar("T")


def _run(coro: Awaitable[T]) -> T:
    """Run ``coro`` to completion, reusing an existing event loop (e.g. in Jupyter) when present."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("Event loop is closed")
        should_close = False
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        should_close = True
    try:
        return loop.run_until_complete(coro)
    finally:
        if should_close:
            loop.close()


class DeploymentClient:  # pylint: disable=too-few-public-methods
    """Sync client for deploying local Haystack pipelines as service deployment revisions.

    Example:
        ```python
        from haystack_enterprise_sdk import DeploymentClient

        client = DeploymentClient()
        client.deploy("pipeline.py", "my-service", activate=True)
        ```
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        workspace_name: Optional[str] = None,
        api_url: Optional[str] = None,
    ) -> None:
        """Initialize the sync deployment client. See :class:`AsyncDeploymentClient` for parameters."""
        self._async_client = AsyncDeploymentClient(
            api_key=api_key,
            workspace_name=workspace_name,
            api_url=api_url,
        )

    def deploy(  # pylint: disable=too-many-arguments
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
        """Transform ``target`` and push it as a new revision of ``service_name`` synchronously."""
        return _run(
            self._async_client.deploy(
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
        )

    def validate(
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
        """Transform ``target`` and validate the generated YAML against the platform synchronously."""
        return _run(
            self._async_client.validate(
                target,
                entrypoint=entrypoint,
                inputs=inputs,
                outputs=outputs,
                settings=settings,
                io_resolver=io_resolver,
                python_executable=python_executable,
            )
        )

    def run(  # pylint: disable=too-many-arguments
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
        """Transform ``target`` and run the generated YAML in the platform sandbox synchronously."""
        return _run(
            self._async_client.run(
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
        )

    def find_service(self, service_name: str) -> Optional[Deployment]:
        """Return the service deployment named ``service_name``, or ``None`` if the workspace has none."""
        return _run(self._async_client.find_service(service_name))

    def get_service_status(self, service_name: str) -> Deployment:
        """Return the current deployment (with live runtime status) for ``service_name``."""
        return _run(self._async_client.get_service_status(service_name))

    def verify_candidate(  # pylint: disable=too-many-arguments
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
        """Check an edit to a service's repository against an AI Operator candidate synchronously. See
        :meth:`AsyncDeploymentClient.verify_candidate`.
        """
        return _run(
            self._async_client.verify_candidate(
                service_name,
                goal_id=goal_id,
                run_id=run_id,
                candidate_id=candidate_id,
                before_config_yaml=before_config_yaml,
                after_config_yaml=after_config_yaml,
                own_target=own_target,
            )
        )

    def invoke(
        self, service_name: str, *, payload: Optional[Dict[str, Any]] = None, query: Optional[str] = None
    ) -> Any:
        """Call a deployed service synchronously. See :meth:`AsyncDeploymentClient.invoke`."""
        return _run(self._async_client.invoke(service_name, payload=payload, query=query))

    def add_tag(self, service_name: str, tag_name: str) -> List[str]:
        """Add a tag to a service by name, independent of deploy/create, synchronously."""
        return _run(self._async_client.add_tag(service_name, tag_name))

    def remove_tag(self, service_name: str, tag_name: str) -> List[str]:
        """Remove a tag from a service by name synchronously."""
        return _run(self._async_client.remove_tag(service_name, tag_name))

    def create_shared_prototype(self, service_name: str, options: Optional[ShareOptions] = None) -> SharedPrototype:
        """Create a shared prototype (a shareable chat UI link) for a deployed service synchronously."""
        return _run(self._async_client.create_shared_prototype(service_name, options))

    @property
    def workspace_name(self) -> str:
        """The workspace this client deploys into."""
        return self._async_client.workspace_name

    def deployment_base_url(self, deployment_id: Any) -> str:
        """The per-deployment base URL. See :meth:`AsyncDeploymentClient.deployment_base_url`."""
        return self._async_client.deployment_base_url(deployment_id)

    def chat_completions_base_url(self) -> str:
        """The workspace-scoped chat-completions base URL. See :meth:`AsyncDeploymentClient.chat_completions_base_url`."""
        return self._async_client.chat_completions_base_url()
