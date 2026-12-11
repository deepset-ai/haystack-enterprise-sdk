"""CLI tests for the `verify-candidate` command."""

import json
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from typer.testing import CliRunner, Result

from haystack_enterprise_sdk._api.optimization import CandidateCheck, FailedToVerifyCandidateError
from haystack_enterprise_sdk._service.deployment_service import ServiceNotFoundError
from haystack_enterprise_sdk._service.pipeline_transform import PipelineTransformError
from haystack_enterprise_sdk.cli import cli_app

runner = CliRunner()

FIXTURE = "tests/test_data/deploy/pipeline.py"
GOAL, RUN, CANDIDATE = uuid4(), uuid4(), uuid4()


@pytest.fixture
def before(tmp_path: Path) -> Path:
    path = tmp_path / "before.yaml"
    path.write_text("components: {before: {}}\n", encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def rendered(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """The edited pipeline's render, without importing it."""
    render = Mock(return_value="components: {after: {}}\n")
    monkeypatch.setattr("haystack_enterprise_sdk.cli.build_config_yaml", render)
    return render


def _invoke(before: Path, *extra: str) -> Result:
    return runner.invoke(
        cli_app,
        [
            "verify-candidate",
            FIXTURE,
            "svc",
            str(CANDIDATE),
            "--goal",
            str(GOAL),
            "--run",
            str(RUN),
            "--before",
            str(before),
            *extra,
        ],
    )


class TestVerifyCandidateCommand:
    @patch("haystack_enterprise_sdk.cli.DeploymentClient")
    def test_a_passing_edit_exits_0(self, client_cls: Mock, before: Path) -> None:
        client_cls.return_value.verify_candidate.return_value = CandidateCheck(ok=True)

        result = _invoke(before)

        assert result.exit_code == 0, result.stdout
        assert "exactly the candidate's change" in result.stdout
        args, kwargs = client_cls.return_value.verify_candidate.call_args
        assert args == ("svc",)
        assert kwargs == {
            "goal_id": GOAL,
            "run_id": RUN,
            "candidate_id": CANDIDATE,
            "before_config_yaml": "components: {before: {}}\n",
            "after_config_yaml": "components: {after: {}}\n",
            "own_target": True,
        }

    @patch("haystack_enterprise_sdk.cli.DeploymentClient")
    def test_a_failing_edit_lists_the_paths_and_exits_1(self, client_cls: Mock, before: Path, tmp_path: Path) -> None:
        check = CandidateCheck(ok=False, missing=["/components/llm/model"], extra=["/components/x"], conflicting=[])
        client_cls.return_value.verify_candidate.return_value = check
        output = tmp_path / "result.json"

        result = _invoke(before, "--output", str(output))

        assert result.exit_code == 1
        assert "/components/llm/model" in result.stdout
        assert "/components/x" in result.stdout
        assert "Conflicting" not in result.stdout
        assert json.loads(output.read_text()) == {
            "ok": False,
            "missing": ["/components/llm/model"],
            "extra": ["/components/x"],
            "conflicting": [],
        }

    @patch("haystack_enterprise_sdk.cli.DeploymentClient")
    def test_other_target_checks_only_extra_changes(self, client_cls: Mock, before: Path) -> None:
        client_cls.return_value.verify_candidate.return_value = CandidateCheck(ok=True)

        _invoke(before, "--other-target")

        assert client_cls.return_value.verify_candidate.call_args.kwargs["own_target"] is False

    @pytest.mark.parametrize(
        "error", [ServiceNotFoundError("No service"), FailedToVerifyCandidateError("409 source_patch_unavailable")]
    )
    @patch("haystack_enterprise_sdk.cli.DeploymentClient")
    def test_a_check_that_cannot_run_exits_1_with_the_reason(
        self, client_cls: Mock, before: Path, error: Exception
    ) -> None:
        client_cls.return_value.verify_candidate.side_effect = error

        result = _invoke(before)

        assert result.exit_code == 1
        assert str(error) in result.stdout

    @patch("haystack_enterprise_sdk.cli.DeploymentClient")
    def test_a_pipeline_that_does_not_render_is_not_sent(self, client_cls: Mock, before: Path, rendered: Mock) -> None:
        rendered.side_effect = PipelineTransformError("cannot import")

        result = _invoke(before)

        assert result.exit_code == 1
        assert "cannot import" in result.stdout
        client_cls.return_value.verify_candidate.assert_not_called()

    def test_before_must_exist(self, tmp_path: Path) -> None:
        result = _invoke(tmp_path / "missing.yaml")

        assert result.exit_code == 2
