"""Tests for the AI Operator candidates API client."""

from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from httpx import Request, Response, codes

from haystack_enterprise_sdk._api.optimization import (
    CandidateCheck,
    FailedToVerifyCandidateError,
    OptimizationCandidatesAPI,
)

_REQUEST = Request("POST", "https://test.deepset.ai")


def _resp(status_code: int, **kwargs: Any) -> Response:
    return Response(status_code=status_code, request=_REQUEST, **kwargs)


@pytest.fixture
def candidates_api(mocked_haystack_enterprise_api: Mock) -> OptimizationCandidatesAPI:
    return OptimizationCandidatesAPI(mocked_haystack_enterprise_api)


@pytest.mark.asyncio
class TestVerifySource:
    async def test_posts_both_renders_and_reads_the_result(
        self, candidates_api: OptimizationCandidatesAPI, mocked_haystack_enterprise_api: Mock
    ) -> None:
        ws, dep, goal, run, candidate = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
        mocked_haystack_enterprise_api.request.return_value = _resp(
            codes.OK, json={"ok": False, "missing": ["/a"], "extra": ["/b"], "conflicting": []}
        )

        check = await candidates_api.verify_source(
            workspace_id=ws,
            deployment_id=dep,
            goal_id=goal,
            run_id=run,
            candidate_id=candidate,
            before_config_yaml="before",
            after_config_yaml="after",
            own_target=False,
        )

        assert check == CandidateCheck(ok=False, missing=["/a"], extra=["/b"], conflicting=[])
        method, path = mocked_haystack_enterprise_api.request.await_args.args
        assert (method, path) == (
            "POST",
            f"api/v2/workspaces/{ws}/deployments/{dep}/optimization-goals/{goal}/runs/{run}"
            f"/candidates/{candidate}/verify-source",
        )
        kwargs = mocked_haystack_enterprise_api.request.await_args.kwargs
        assert kwargs["json"] == {"before_config_yaml": "before", "after_config_yaml": "after", "own_target": False}
        assert kwargs["timeout_s"] > 20

    @pytest.mark.parametrize("status", [codes.CONFLICT, codes.UNPROCESSABLE_ENTITY, codes.SERVICE_UNAVAILABLE])
    async def test_a_refusal_raises_with_the_platforms_reason(
        self, candidates_api: OptimizationCandidatesAPI, mocked_haystack_enterprise_api: Mock, status: int
    ) -> None:
        mocked_haystack_enterprise_api.request.return_value = _resp(status, text="source_patch_unavailable")

        with pytest.raises(FailedToVerifyCandidateError, match="source_patch_unavailable"):
            await candidates_api.verify_source(
                workspace_id=uuid4(),
                deployment_id=uuid4(),
                goal_id=uuid4(),
                run_id=uuid4(),
                candidate_id=uuid4(),
                before_config_yaml="before",
                after_config_yaml="after",
            )

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"ok": True, "extra": ["/x"]}, CandidateCheck(ok=False, extra=["/x"])),
            ({"ok": True, "missing": None, "extra": None, "conflicting": None}, CandidateCheck(ok=True)),
            ({"ok": True}, CandidateCheck(ok=True)),
            ({"ok": False}, CandidateCheck(ok=False)),
        ],
    )
    async def test_ok_holds_only_when_no_path_is_listed(
        self,
        candidates_api: OptimizationCandidatesAPI,
        mocked_haystack_enterprise_api: Mock,
        body: dict,
        expected: CandidateCheck,
    ) -> None:
        mocked_haystack_enterprise_api.request.return_value = _resp(codes.OK, json=body)

        check = await candidates_api.verify_source(
            workspace_id=uuid4(),
            deployment_id=uuid4(),
            goal_id=uuid4(),
            run_id=uuid4(),
            candidate_id=uuid4(),
            before_config_yaml="before",
            after_config_yaml="after",
        )

        assert check == expected
