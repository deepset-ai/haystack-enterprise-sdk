"""AI Operator candidates API for Haystack Enterprise Platform.

Thin async client over :class:`HaystackEnterpriseAPI` for a candidate that AI Operator accepted on a service
deployed from git. Accepting such a candidate puts nothing live: the change has to land in the service's
repository and reach the service with its normal release. Before a pull request carries the change, the
edit is checked here: the platform compares the pipeline the repository renders before and after the edit
with the candidate's patch, loading both with the service's secrets.

The routes are keyed by workspace id, not name.
"""

from dataclasses import dataclass, field
from typing import List
from uuid import UUID

import structlog
from httpx import codes

from haystack_enterprise_sdk._api.haystack_enterprise_api import (
    HaystackEnterpriseAPI,
    raise_for_unexpected_status,
)

logger = structlog.get_logger(__name__)

# Three comparisons, each loading two pipelines on the platform's runtime.
_VERIFY_TIMEOUT_S = 120


class FailedToVerifyCandidateError(Exception):
    """Raised when the platform could not check an edit against a candidate."""


@dataclass(frozen=True)
class CandidateCheck:
    """Whether an edit makes exactly a candidate's change. Each list holds JSON Pointers into the pipeline.

    :param ok: True when all three lists are empty.
    :param missing: Patched paths where the edited pipeline does not have the candidate's value.
    :param extra: Paths the edit changes that the candidate does not.
    :param conflicting: Patched paths the repository changed since the commit the candidate's patch was made
        against. The candidate was measured without that change, so a person decides how to combine them.
    """

    ok: bool
    missing: List[str] = field(default_factory=list)
    extra: List[str] = field(default_factory=list)
    conflicting: List[str] = field(default_factory=list)


class OptimizationCandidatesAPI:
    """AI Operator candidates API for Haystack Enterprise Platform."""

    def __init__(self, haystack_enterprise_api: HaystackEnterpriseAPI) -> None:
        """Create an OptimizationCandidatesAPI object.

        :param haystack_enterprise_api: An initialized HaystackEnterpriseAPI instance.
        """
        self._api = haystack_enterprise_api

    async def verify_source(  # pylint: disable=too-many-arguments
        self,
        *,
        workspace_id: UUID,
        deployment_id: UUID,
        goal_id: UUID,
        run_id: UUID,
        candidate_id: UUID,
        before_config_yaml: str,
        after_config_yaml: str,
        own_target: bool = True,
    ) -> CandidateCheck:
        """Check an edit to the service's repository against a candidate waiting for it.

        :param workspace_id: Workspace id.
        :param deployment_id: Id of the service the candidate was accepted on.
        :param goal_id: Id of the service's AI Operator goal.
        :param run_id: Id of the run that proposed the candidate.
        :param candidate_id: Id of the candidate.
        :param before_config_yaml: The pipeline YAML the repository renders without the edit.
        :param after_config_yaml: The pipeline YAML the repository renders with the edit.
        :param own_target: Whether these render the candidate's own service. For another service the
            repository renders, only that the edit changes nothing beyond the patched paths is checked.
        :raises FailedToVerifyCandidateError: If the platform refused or could not compare them.
        :return: The result of the check.
        """
        path = (
            f"api/v2/workspaces/{workspace_id}/deployments/{deployment_id}/optimization-goals/{goal_id}"
            f"/runs/{run_id}/candidates/{candidate_id}/verify-source"
        )
        response = await self._api.request(
            "POST",
            path,
            json={
                "before_config_yaml": before_config_yaml,
                "after_config_yaml": after_config_yaml,
                "own_target": own_target,
            },
            timeout_s=_VERIFY_TIMEOUT_S,
        )
        raise_for_unexpected_status(
            response,
            (codes.OK,),
            FailedToVerifyCandidateError,
            f"Failed to check the edit against candidate {candidate_id}.",
        )
        body = response.json()
        missing, extra, conflicting = (list(body.get(key) or []) for key in ("missing", "extra", "conflicting"))
        # This gates a pull request: a listed path fails the check whatever ``ok`` the response carries.
        return CandidateCheck(
            ok=bool(body.get("ok")) and not (missing or extra or conflicting),
            missing=missing,
            extra=extra,
            conflicting=conflicting,
        )
