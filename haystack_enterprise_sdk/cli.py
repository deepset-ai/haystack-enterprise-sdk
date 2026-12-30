"""The CLI for the Haystack Enterprise SDK."""

import asyncio
import dataclasses
import functools
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version
from pathlib import Path
from socket import gethostname
from typing import Any, Callable, Dict, Iterator, List, Literal, NamedTuple, Optional, Sequence, Tuple, Union
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from uuid import UUID

import httpx
import structlog
import truststore
import typer
from dotenv import dotenv_values
from tabulate import tabulate

__version__ = version("haystack-enterprise-sdk")
from haystack_enterprise_sdk._api.config import (
    API_KEY,
    API_URL,
    API_VERSION_PATH,
    ASYNC_CLIENT_TIMEOUT,
    CREDENTIALS_PATH,
    DEFAULT_WORKSPACE_NAME,
    ENV_FILE_PATH,
    LEGACY_ENV_FILE_PATH,
    PLATFORM_URL,
    CommonConfig,
    _write_private_file,
    normalize_base_url,
)
from haystack_enterprise_sdk._api.deployments import (
    CodeBundleRequestError,
    DeploymentMode,
    DeploymentServiceLevel,
    FailedToInvokeDeploymentError,
    FailedToTagDeploymentError,
    PipelineValidationError,
)
from haystack_enterprise_sdk._api.haystack_enterprise_api import (
    HaystackEnterpriseAPI,
    HaystackEnterpriseAPIError,
    _client_auth,
    _unauthorized_message,
)
from haystack_enterprise_sdk._api.oauth import (
    CliOAuthConfig,
    DeviceLoginUnsupported,
    OAuthCredentials,
    OAuthError,
    authorization_code_login,
    delete_credentials,
    device_login,
    fetch_cli_config,
    revoke,
)
from haystack_enterprise_sdk._api.optimization import CandidateCheck, FailedToVerifyCandidateError
from haystack_enterprise_sdk._api.pipeline_run import DEFAULT_RUN_RETRIES, PipelineRunError
from haystack_enterprise_sdk._api.pipeline_versions import FailedToPublishPipelineVersionError
from haystack_enterprise_sdk._api.secrets import FailedToSetServiceSecretError
from haystack_enterprise_sdk._api.shared_prototypes import FailedToCreateSharedPrototypeError
from haystack_enterprise_sdk._api.upload_sessions import WriteMode
from haystack_enterprise_sdk._console import animations_enabled, in_ci, status_spinner
from haystack_enterprise_sdk._service import deployment_service
from haystack_enterprise_sdk._service.code_bundle import build_code_bundle
from haystack_enterprise_sdk._service.deployment_service import (
    CreateOptions,
    DeploymentFailedError,
    DeployResult,
    ServiceNotFoundError,
    ShareOptions,
)
from haystack_enterprise_sdk._service.io_spec import (
    PLATFORM_SERVING_SPEC,
    IntegrationIoSpec,
    render_io_config,
)
from haystack_enterprise_sdk._service.pipeline_service import HaystackEnterpriseValidationError, PipelineService
from haystack_enterprise_sdk._service.pipeline_transform import (
    KNOWN_SETTING_KEYS,
    STANDARD_INPUT_KEYS,
    STANDARD_OUTPUT_KEYS,
    ExtractionBundle,
    IoResolver,
    PipelineSettings,
    PipelineTransformError,
    SocketOption,
    build_config_yaml,
    is_yaml_target,
    pins_haystack_3_or_later,
    socket_options,
    unmapped_mandatory_inputs,
    unmapped_mandatory_warning,
    validate_extra_root_keys,
)
from haystack_enterprise_sdk.models import PipelineOutputType
from haystack_enterprise_sdk.workflows.sync_client.deployment_client import DeploymentClient
from haystack_enterprise_sdk.workflows.sync_client.files import download as sync_download
from haystack_enterprise_sdk.workflows.sync_client.files import (
    get_upload_session as sync_get_upload_session,
)
from haystack_enterprise_sdk.workflows.sync_client.files import list_files as sync_list_files
from haystack_enterprise_sdk.workflows.sync_client.files import (
    list_upload_sessions as sync_list_upload_sessions,
)
from haystack_enterprise_sdk.workflows.sync_client.files import upload as sync_upload

cli_app = typer.Typer(pretty_exceptions_show_locals=False)

# How long a sandbox run has to be waiting before the spinner explains that this is normal.
_RUN_HINT_AFTER_S = 20


class IoConfig(NamedTuple):
    """Everything an io-config file can pin: the socket mapping, plus the top-level pipeline settings.

    Three slots that do not grow. The mapping is separate from `settings` because it has a different
    lifecycle — inferred from the pipeline, then possibly edited interactively — while a setting is
    only ever declared. A new platform setting is a field on `PipelineSettings`, so it costs nothing
    here and nothing at any call site; one the SDK has no field for rides in `settings.extra`.
    """

    inputs: Optional[dict] = None
    outputs: Optional[dict] = None
    settings: PipelineSettings = PipelineSettings()


def _configure_cli_logging(verbose: bool) -> None:
    """Set the log verbosity for a CLI run.

    The SDK configures structlog at ``INFO`` on import (see ``haystack_enterprise_sdk/__init__.py``),
    which prints diagnostic log lines from the ``_service``/``_api``/``workflows`` layers over the
    CLI's own output. For the CLI we want a clean console by default, so we override that here:
    hide ``INFO``/``DEBUG`` unless ``--verbose`` is given (``WARNING``+ always shows).

    Only the CLI entry path calls this, so the library default is left unchanged for SDK users.

    :param verbose: When True, show ``INFO``/``DEBUG`` logs; otherwise only ``WARNING`` and above.
    """
    level = logging.DEBUG if verbose else logging.WARNING

    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(level),
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="%H:%M:%S"),
            structlog.dev.ConsoleRenderer(),
        ],
        # Pin the factory: importing ``haystack`` reconfigures structlog globally to route through
        # stdlib logging, which would send our already-rendered lines through the root logger
        # instead of the console. The CLI owns its own output, so print directly.
        logger_factory=structlog.PrintLoggerFactory(),
    )

    # Cover the one module that uses stdlib logging (``_service/pipeline_extract.py``). Without a
    # handler its sub-WARNING records are dropped, so add one only in verbose mode.
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    if verbose and not any(getattr(h, "_deepset_cli", False) for h in root_logger.handlers):
        handler = logging.StreamHandler()
        handler._deepset_cli = True  # type: ignore[attr-defined]  # marker to avoid duplicate handlers
        root_logger.addHandler(handler)


# cli commands
@cli_app.command()
def upload(  # pylint: disable=too-many-arguments
    paths: List[Path],
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
    write_mode: WriteMode = WriteMode.KEEP,
    blocking: bool = True,
    timeout_s: Optional[int] = None,
    show_progress: bool = True,
    recursive: bool = False,
    use_type: Optional[List[str]] = None,
    enable_parallel_processing: bool = False,
    safe_mode: bool = False,
) -> None:
    """Upload a folder to Haystack Enterprise Platform.

    :param paths: Path to the folder to upload. If the folder contains unsupported file types, they're skipped.
    deepset supports CSV, DOCX, HTML, JSON, MD, TXT, PDF, PPTX, XLSX, XML.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Name of the workspace to upload the files to. It uses the workspace from the .ENV file by default.
    :param write_mode: Specifies what to do when a file with the same name already exists in the workspace.
    Possible options are:
    KEEP - uploads the file with the same name and keeps both files in the workspace.
    OVERWRITE - overwrites the file that is in the workspace.
    FAIL - fails to upload the file with the same name.
    :param blocking: Whether to wait for the files to be uploaded and displayed in Haystack Enterprise Platform.
    :param timeout_s: Timeout in seconds for the `blocking` parameter.
    :param show_progress: Shows the upload progress.
    :param recursive: Uploads files from subfolders as well.
    :param use_type: A comma-separated string of allowed file types to upload.
    :param enable_parallel_processing: If `True`, Haystack Enterprise Platform ingests the files in parallel.
        Use this to speed up the upload process. Make sure you are not running concurrent uploads for the same files.
    :param safe_mode: If `True`, disables ingesting files in parallel.
    """
    sync_upload(
        paths=paths,
        api_key=api_key,
        api_url=api_url,
        workspace_name=workspace_name,
        write_mode=write_mode,
        blocking=blocking,
        timeout_s=timeout_s,
        show_progress=show_progress,
        recursive=recursive,
        desired_file_types=use_type,
        enable_parallel_processing=enable_parallel_processing,
        safe_mode=safe_mode,
    )


@cli_app.command()
def download(  # pylint: disable=too-many-arguments
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
    file_dir: Optional[str] = None,
    name: Optional[str] = None,
    odata_filter: Optional[str] = None,
    include_meta: bool = True,
    batch_size: int = 50,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    show_progress: bool = True,
    safe_mode: bool = False,
) -> None:
    """Download files from Haystack Enterprise Platform to your local machine.

    :param workspace_name: Name of the workspace to download the files from. Uses the workspace from the .ENV file by default.
    :param file_dir: Path to the folder where you want to download the files.
    :param name: Name of the file to odata_filter for.
    :param odata_filter: odata_filter to apply to the file list.
    :param include_meta: Downloads metadata of the files.
    :param batch_size: Batch size for file listing.
    :param api_key: API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param show_progress: Shows the upload progress.
    :param safe_mode: If `True`, disables ingesting files in parallel.
    """
    sync_download(
        workspace_name=workspace_name,
        file_dir=file_dir,
        name=name,
        odata_filter=odata_filter,
        include_meta=include_meta,
        batch_size=batch_size,
        api_key=api_key,
        api_url=api_url,
        show_progress=show_progress,
        safe_mode=safe_mode,
    )


@cli_app.command()
def login(
    api_key: Optional[str] = None,
    workspace_name: Optional[str] = None,
    api_url: Optional[str] = None,
    ui_url: Optional[str] = None,
    browser: bool = True,
    device: bool = True,
) -> None:
    """Log in to Haystack Enterprise Platform.

    Run `haystack-enterprise login` before performing any tasks in Haystack Enterprise Platform using the SDK or CLI,
    unless you already created the .ENV file.

    By default, this command prints a link and a code that you confirm in a browser on any device, so it works over
    SSH, VPNs, and in containers. Use `--no-device` to log in through a browser on this machine instead. Where the
    platform supports it, the CLI gets an OAuth session that refreshes itself, stored in
    ~/.haystack-enterprise/credentials.json. Otherwise the platform creates an API key and hands it back to the CLI.
    Either way, ~/.haystack-enterprise/.env stores the `API_URL` and `DEFAULT_WORKSPACE_NAME` used for all operations.
    It also removes the legacy ~/.deepset-cloud/.env file from deepset-cloud-sdk 1.x, if present.

    The SDK uses a cascading configuration model with the following precedence:
    1. Explicit parameters (passed via code or CLI)
    2. Environment variables
    3. Local .env file in project root
    4. Global ~/.haystack-enterprise/.env file (supplements local .env)
    5. Legacy ~/.deepset-cloud/.env file from deepset-cloud-sdk 1.x (supplements both)
    6. Built-in defaults

    :param api_key: API key to store. Together with `--workspace-name`, skips the browser and all prompts.
    :param workspace_name: Default workspace to store.
    :param api_url: Base API URL. Defaults to the deepset platform URL.
    :param ui_url: Platform UI URL to open in the browser. Derived from the API URL by default.
    :param browser: Log in through the browser. Use `--no-browser` to paste an API key instead.
    :param device: Log in with a link and code you confirm in a browser on any device. Use `--no-device` to log in
        through a browser on this machine instead.
    """
    typer.echo("Log in to Haystack Enterprise Platform")

    # Check for local .env file in the current directory
    local_env = Path.cwd() / ".env"
    if local_env.is_file():
        typer.echo(f"\nNote: Found .env file in the current directory ({local_env}).")
        typer.echo(
            "This local configuration will take precedence over the global configuration you're about to create."
        )

    if api_key and workspace_name:
        _write_env(api_key, normalize_base_url(api_url or PLATFORM_URL), workspace_name)
        return

    if browser:
        api_url = normalize_base_url(api_url or PLATFORM_URL)
        oauth_config = fetch_cli_config(api_url)
        if oauth_config is not None:
            _oauth_login(api_url, oauth_config, workspace_name, device)
            return
        browser_api_key, browser_workspace_name = _browser_login(ui_url or _ui_url_for(api_url))
        _write_env(browser_api_key, api_url, browser_workspace_name)
        return

    if api_url is None:
        if typer.confirm(f"Use the deepset platform URL ({PLATFORM_URL})?", default=True):
            api_url = PLATFORM_URL
        else:
            api_url = typer.prompt("Enter the base API URL")

    # Store the bare base URL; the SDK appends the API version when building requests.
    api_url = normalize_base_url(api_url)

    passed_api_key = api_key or typer.prompt("Your Haystack Enterprise Platform API_KEY", hide_input=True)
    passed_default_workspace_name = workspace_name or typer.prompt("Your DEFAULT_WORKSPACE_NAME", default="default")
    _write_env(passed_api_key, api_url, passed_default_workspace_name)


# How long `login` waits for the browser to hand back an API key.
LOGIN_TIMEOUT_SECONDS = 300.0

_LOGIN_SUCCESS_PAGE = (
    b"<!doctype html><title>Logged in</title>"
    b"<p>You're logged in to Haystack Enterprise Platform. You can close this tab and return to your terminal.</p>"
)


def _write_env(api_key: Optional[str], api_url: str, workspace_name: str) -> None:
    """Write the global .env file, readable by the current user only, since it may hold the API key.

    :param api_key: The API key, or None after an OAuth login, whose credentials live in their own file.
    """
    key_line = f"API_KEY={api_key}\n" if api_key else ""
    _write_private_file(ENV_FILE_PATH, f"{key_line}API_URL={api_url}\nDEFAULT_WORKSPACE_NAME={workspace_name}")
    # The new file supersedes the 1.x login; drop it so it stops supplementing the new one.
    LEGACY_ENV_FILE_PATH.unlink(missing_ok=True)
    typer.echo("Logged in.")


def _ui_url_for(api_url: str) -> str:
    """Derive the platform UI URL from the API URL, for example `https://api.cloud.deepset.ai` -> `https://cloud.deepset.ai`.

    :param api_url: The normalized base API URL.
    :return: The UI base URL.
    """
    # ponytail: host-prefix heuristic, add a /config endpoint lookup if regions don't follow api.<ui-host>
    parts = urlsplit(api_url)
    return urlunsplit(parts._replace(netloc=parts.netloc.removeprefix("api."), path="", query="", fragment=""))


def _browser_login(ui_url: str, timeout: float = LOGIN_TIMEOUT_SECONDS) -> Tuple[str, str]:
    """Open the platform in the browser and wait for it to post an API key back to a loopback server.

    The platform's `/cli-login` page creates the key once the user authorizes the CLI, then submits it in a form POST
    to `http://127.0.0.1:<port>/callback`, together with the `state` we generated. A callback with any other state is
    rejected, so only the page we opened can log us in.

    :param ui_url: The platform UI base URL.
    :param timeout: Seconds to wait for the callback.
    :return: The API key and the workspace the user picked.
    :raises typer.Exit: If no valid callback arrives in time.
    """
    state = secrets.token_urlsafe(32)
    received: Dict[str, str] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - name required by BaseHTTPRequestHandler
            body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8", "replace")
            form = {key: values[0] for key, values in parse_qs(body).items()}
            valid = (
                self.path == "/callback"
                and secrets.compare_digest(form.get("state", "").encode(), state.encode())
                and form.get("api_key")
                and form.get("workspace")
            )
            if not valid:
                self.send_error(400, "Invalid login callback")
                return
            received.update(form)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(_LOGIN_SUCCESS_PAGE)

        def log_message(self, format: str, *args: Any) -> None:  # pylint: disable=redefined-builtin
            """Keep the default request log off the terminal."""

    with HTTPServer(("127.0.0.1", 0), _CallbackHandler) as server:
        query = urlencode({"port": server.server_port, "state": state, "hostname": gethostname()})
        url = f"{ui_url.rstrip('/')}/cli-login?{query}"
        typer.echo(f"Opening your browser to log in. If it doesn't open, visit:\n\n  {url}\n")
        webbrowser.open(url)

        deadline = time.monotonic() + timeout
        while not received:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                typer.echo(
                    "Timed out waiting for the browser login. Run `haystack-enterprise login --no-browser` "
                    "to paste an API key instead.",
                    err=True,
                )
                raise typer.Exit(code=1)
            server.timeout = remaining
            server.handle_request()

    return received["api_key"], received["workspace"]


def _oauth_login(api_url: str, config: CliOAuthConfig, workspace_name: Optional[str], device: bool) -> None:
    """Log in with OAuth, pick an organization and workspace, and store the session.

    :param api_url: The normalized base API URL.
    :param config: The platform's CLI OAuth client.
    :param workspace_name: The default workspace, or None to pick one.
    :param device: Use the device flow instead of a local browser.
    """
    credentials: Optional[OAuthCredentials] = None
    try:
        if device:
            try:
                credentials = device_login(api_url, config, _show_device_code)
            except DeviceLoginUnsupported:
                pass  # e.g. a self-hosted identity provider without the device grant
        if credentials is None:
            credentials = authorization_code_login(api_url, config, _open_login_url, LOGIN_TIMEOUT_SECONDS)
    except OAuthError as error:
        typer.echo(f"Login failed: {error}", err=True)
        raise typer.Exit(code=1) from error

    headers = {"Authorization": f"Bearer {credentials.access_token}"}
    credentials.organization_id = _pick_organization(api_url, headers)
    headers["X-Organization-ID"] = credentials.organization_id
    workspace = workspace_name or _pick_workspace(api_url, headers)

    credentials.save()
    _write_env(None, api_url, workspace)


def _open_login_url(url: str) -> None:
    typer.echo(f"Opening your browser to log in. If it doesn't open, visit:\n\n  {url}\n")
    webbrowser.open(url)


def _show_device_code(user_code: str, verification_uri: str, verification_uri_complete: Optional[str]) -> None:
    url = verification_uri_complete or verification_uri
    typer.echo(f"Opening your browser to log in. If it doesn't open, on any device visit:\n\n  {url}\n")
    typer.echo(f"and confirm the code {user_code}. Waiting for approval...")
    # Over SSH the only "browser" is a console one (lynx, w3m) that would take over the terminal.
    if not os.environ.get("SSH_CONNECTION"):
        webbrowser.open(url)


def _choose(label: str, options: List[str], default: Optional[str] = None) -> str:
    """Let the user pick one of ``options`` by number or name. A single option is picked without asking."""
    if len(options) == 1:
        return options[0]
    for number, option in enumerate(options, start=1):
        typer.echo(f"  {number}. {option}")
    while True:
        choice: str = typer.prompt(f"{label} (number or name)", default=default if default in options else options[0])
        # An exact name wins, so an option literally named "2" stays reachable.
        if choice in options:
            return choice
        if choice.isdigit() and 1 <= int(choice) <= len(options):
            return options[int(choice) - 1]
        typer.echo(f"'{choice}' is not one of the options above.", err=True)


def _pick_organization(api_url: str, headers: Dict[str, str]) -> str:
    """:return: The id of the organization the CLI acts in, asking if the user belongs to several."""
    response = httpx.get(f"{api_url}/{API_VERSION_PATH}/sso/organizations", headers=headers, timeout=30)
    response.raise_for_status()
    organizations = {org["name"]: str(org["organization_id"]) for org in response.json()["organizations"]}
    if not organizations:
        typer.echo("Your account doesn't belong to any organization.", err=True)
        raise typer.Exit(code=1)
    return organizations[_choose("Organization", sorted(organizations))]


def _pick_workspace(api_url: str, headers: Dict[str, str]) -> str:
    """:return: The default workspace, asking if the user has access to several."""
    # /workspaces lists every workspace of the organization to its members; /me only the user's own.
    response = httpx.get(f"{api_url}/{API_VERSION_PATH}/me", headers=headers, timeout=30)
    response.raise_for_status()
    names = sorted(workspace["name"] for workspace in response.json()["organization"]["workspaces"])
    return _choose("Default workspace", names, default="default") if names else "default"


async def _list_workspaces(config: CommonConfig) -> httpx.Response:
    """:return: The workspaces response. Async because OAuthAuth only attaches and refreshes tokens on async clients."""
    headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
    async with httpx.AsyncClient(auth=_client_auth(config), timeout=30) as client:
        return await client.get(f"{config.api_url}/{API_VERSION_PATH}/workspaces", headers=headers)


@cli_app.command()
def whoami() -> None:
    """Check that you're logged in, without prompting. Exits with 1 if the credentials don't work.

    Example:
    `haystack-enterprise whoami`
    """
    try:
        config = CommonConfig()
    except ValueError:
        typer.echo("Not logged in. Run `haystack-enterprise login`.", err=True)
        raise typer.Exit(code=1)  # noqa: B904
    try:
        response = asyncio.run(_list_workspaces(config))
    except httpx.HTTPError as err:
        typer.echo(f"Could not reach {config.api_url}: {err}", err=True)
        raise typer.Exit(code=1)  # noqa: B904
    if response.status_code in (401, 403):
        typer.echo(_unauthorized_message(config.api_key), err=True)
        raise typer.Exit(code=1)
    if response.is_error:
        typer.echo(f"Request to {config.api_url} failed with status {response.status_code}.", err=True)
        raise typer.Exit(code=1)

    typer.echo(f"Logged in to {config.api_url} with {'an API key' if config.api_key else 'a login session'}.")
    workspaces = sorted(workspace["name"] for workspace in response.json())
    if not DEFAULT_WORKSPACE_NAME:
        typer.echo("No default workspace set. Pass --workspace-name or set DEFAULT_WORKSPACE_NAME.")
    elif DEFAULT_WORKSPACE_NAME in workspaces:
        typer.echo(f"Default workspace: {DEFAULT_WORKSPACE_NAME}")
    else:
        typer.echo(f"Default workspace '{DEFAULT_WORKSPACE_NAME}' not found. Available: {', '.join(workspaces)}")


@cli_app.command()
def logout() -> None:
    """Log out of Haystack Enterprise Platform. This command revokes your login session and deletes the .ENV file,
    and the legacy ~/.deepset-cloud/.env file if it exists.

    Example:
    `haystack-enterprise logout`
    """
    typer.echo("Log out of Haystack Enterprise Platform.")
    credentials = OAuthCredentials.load()
    if credentials is not None:
        revoke(credentials)
    if delete_credentials():
        typer.echo(f"Login session revoked and {CREDENTIALS_PATH} removed.")
    env_files = [path for path in (ENV_FILE_PATH, LEGACY_ENV_FILE_PATH) if path.exists()]
    if not env_files:
        typer.echo("No global configuration file found. Nothing to do!")
        return
    for path in env_files:
        path.unlink()
        typer.echo(f"Global configuration file {path} removed successfully.")


@cli_app.command()
def list_files(
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    name: Optional[str] = None,
    odata_filter: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
    batch_size: int = 10,
    timeout_s: Optional[int] = None,
) -> None:
    """List files that exist in the specified workspace.

    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Name of the workspace to list the files from. Uses the workspace from the .ENV file by default.
    :param name: Name of the file to odata_filter for.
    :param odata_filter: odata_filter to apply to the file list.
    :param batch_size: Batch size to use for the file list.
    :param timeout_s: The timeout for this request, in seconds.

    Example:
    `haystack-enterprise list-files --batch-size 10`

    Example using an odata filter to show only files whose category is "news":
    `haystack-enterprise list-files --odata-filter 'category eq "news"'`
    """
    try:
        headers = [
            "file_id",
            "url",
            "name",
            "size",
            "created_at",
            "meta",
        ]  # Assuming the first row contains the headers
        for files in sync_list_files(api_key, api_url, workspace_name, name, odata_filter, batch_size, timeout_s):
            table = tabulate(files, headers, tablefmt="grid")  # type: ignore
            typer.echo(table)
            if len(files) > 0:
                prompt_input = typer.prompt("Print more results ?", default="y")
                if prompt_input != "y":
                    break
    except TimeoutError:
        typer.echo("Command timed out.")


@cli_app.command()
def list_upload_sessions(
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    is_expired: Optional[bool] = False,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
    batch_size: int = 10,
    timeout_s: Optional[int] = None,
) -> None:
    """List the details of all upload sessions for the specified workspace, including closed sessions.

    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Name of the workspace to list the files from. Uses the workspace from the .ENV file by default.
    :param is_expired: Whether to list expired upload sessions.
    :param batch_size: Batch size to use for the file list.
    :param timeout_s: Timeout in seconds for the API requests.

    Example:
    `haystack-enterprise list-upload-sessions --workspace-name default`
    """
    headers: List[str] = [
        "session_id",
        "created_by",
        "created_at",
        "expires_at",
        "write_mode",
        "status",
    ]
    try:
        for upload_sessions in sync_list_upload_sessions(
            api_key=api_key,
            api_url=api_url,
            workspace_name=workspace_name,
            is_expired=is_expired,
            batch_size=batch_size,
            timeout_s=timeout_s,
        ):
            table = tabulate(
                [
                    {
                        "session_id": str(el.session_id),
                        "created_by": f"{el.created_by.given_name} {el.created_by.family_name}",
                        "created_at": str(el.created_at),
                        "expires_at": str(el.expires_at),
                        "write_mode": el.write_mode.name,
                        "status": el.status.name,
                    }
                    for el in upload_sessions
                ],
                dict(enumerate(headers)),  # type: ignore
                tablefmt="grid",
            )
            typer.echo(table)
            if len(upload_sessions) > 0:
                prompt_input = typer.prompt("Print more results?", default="y")
                if prompt_input != "y":
                    break
    except TimeoutError:
        typer.echo("Command timed out. Please try again later.")


@cli_app.command()
def get_upload_session(
    session_id: UUID,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
) -> None:  # noqa: D400, D205
    """Fetch an upload session from Haystack Enterprise Platform. This method is useful for checking
    the status of an upload session after uploading files.

    :param session_id: ID of the upload session whose status you want to check.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Name of the workspace where you upload your files. Uses the workspace from the .ENV file by default.

    Example:
    `haystack-enterprise get-upload-session --workspace-name default`
    """
    session = sync_get_upload_session(
        session_id=session_id,
        api_key=api_key,
        api_url=api_url,
        workspace_name=workspace_name,
    )
    typer.echo(
        json.dumps(
            {
                "session_id": str(session.session_id),
                "expires_at": str(session.expires_at),
                "documentation_url": str(session.documentation_url),
                "ingestion_status": {
                    "failed_files": session.ingestion_status.failed_files,
                    "finished_files": session.ingestion_status.finished_files,
                },
            },
            indent=4,
        )
    )


@cli_app.command()
def deploy(  # pylint: disable=too-many-arguments,too-many-locals
    target: Path,
    service_name: str,
    skip_activation: bool = False,
    create: Optional[bool] = typer.Option(None, "--create/--no-create"),
    managed: bool = False,
    comment: Optional[str] = typer.Option(None, "--comment", "-m"),
    entrypoint: Optional[str] = None,
    service_level: Optional[DeploymentServiceLevel] = None,
    min_replicas: Optional[int] = None,
    max_replicas: Optional[int] = None,
    cpu: Optional[str] = None,
    memory: Optional[str] = None,
    gpu: Optional[int] = None,
    idle_timeout: Optional[int] = None,
    tag: Optional[List[str]] = typer.Option(
        None, "--tag", help="Tag to add when creating the service (repeatable; up to 3)."
    ),
    python: Optional[str] = None,
    dry_run: bool = False,
    output: Optional[Path] = None,
    io_config: Optional[Path] = None,
    skip_io_validation: bool = False,
    skip_validation: bool = False,
    env: Optional[List[str]] = typer.Option(
        None, "--env", help="Service secret as KEY=VALUE, or KEY to take the value from your environment (repeatable)."
    ),
    env_file: Optional[Path] = typer.Option(
        None, "--env-file", exists=True, dir_okay=False, help="Dotenv file whose variables become service secrets."
    ),
    share: Optional[bool] = typer.Option(None, "--share/--no-share"),
    share_expiration_days: int = 30,
    share_login_required: Optional[bool] = typer.Option(None, "--share-login-required/--no-share-login-required"),
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
    build: Literal["auto", "yaml", "code"] = typer.Option(
        "auto",
        "--build",
        help="How to build the deployable: yaml, code (experimental), or auto: code for a directory, else yaml.",
    ),
    pipeline: Optional[str] = typer.Option(
        None, "--pipeline", help="Also save the YAML as a new version of this platform pipeline and deploy from it."
    ),
) -> None:
    """Deploy a pipeline as a new revision of a service, creating the service if it does not exist.

    There is no separate create command: a service is the named, long-lived endpoint, and each deploy
    adds one revision (one version of your pipeline) to it. The steps, in order:
    1. Transform the pipeline (rewriting local custom components into the platform Code component)
       and validate it. If it is invalid, nothing is created.
    2. Reuse the service if it exists, otherwise create it (serverless, or managed with --managed).
    3. Push the pipeline as a new revision of the service.
    4. Activate the revision so the service serves it (skipped with --skip-activation).

    The pipeline is loaded in your project's Python environment (auto-detected virtualenv, or the
    interpreter given by --python), so this CLI's own environment does not need your pipeline's
    dependencies installed.

    :param target: Path to the Python file or platform pipeline YAML that defines the pipeline.
    :param service_name: Name of the target service deployment.
    :param skip_activation: Push the revision without activating it (skips the rollout and wait).
        By default the new revision is activated and the CLI waits for the rollout to finish.
    :param create: A guard, not a separate create step. By default the service is reused when it
        exists and created (serverless unless --managed is passed) when it does not. Pass --create to
        fail if the service already exists, or --no-create to fail if it does not (catches a mistyped
        service name in CI). Either way the check runs before anything is deployed.
    :param managed: Create the service as a managed (provisioned) deployment instead of a serverless
        one. Required to use any of the sizing options below, which serverless ignores. Only applies
        when the service is created.
    :param comment: Comment stored on the new revision (the platform requires one). Defaults to the
        HEAD commit's short sha and subject (suffixed "(dirty)" for uncommitted changes) when the file sits in a git
        repository, otherwise to a message naming the pipeline file. On an interactive terminal (not in CI) you are
        prompted for it, with that default, when the tree is dirty or there is no git repository.
    :param entrypoint: Name of the pipeline instance or factory when the file defines more than one.
    :param service_level: Service sizing tier when creating the service (with --managed).
    :param min_replicas: Minimum query replicas (with --managed).
    :param max_replicas: Maximum query replicas (with --managed).
    :param cpu: CPU limit, e.g. '1' (with --managed).
    :param memory: Memory limit, e.g. '2Gi' (with --managed).
    :param gpu: GPU memory limit in gigabytes (with --managed).
    :param idle_timeout: Idle timeout in seconds before scale-down (with --managed).
    :param tag: Tag to add to the service when it is created (repeatable; the platform allows at
        most 3 per service). Only applies when the service is created -- pass --create, or omit
        --create against a service name that does not exist yet. Rejected if the service already
        exists, same as --managed and the sizing flags -- use `tag-add`/`tag-remove` to change
        tags on a service after creation.
    :param python: Path to the Python interpreter used to load your pipeline (defaults to an
        auto-detected virtualenv near the target file, else the current interpreter).
    :param dry_run: Transform the pipeline and print/write the resulting YAML without deploying. No
        API credentials are needed.
    :param output: With --dry-run, write the transformed YAML to this file instead of stdout.
    :param io_config: Path to a YAML/JSON file with explicit `inputs:`/`outputs:` sections plus any
        top-level setting (`pipeline_output_type`, `session_storage`, `async_enabled`, `dependencies`, or a platform
        config key this SDK does not know, passed through as-is). These replace inference and skip all
        mapping prompts. Defaults to `<target>.io.yaml` next to the pipeline file when that exists
        (the file the interactive review offers to save).
    :param skip_io_validation: Skip all input/output mapping prompts and deploy with whatever was
        inferred, warning about nothing. The platform rejects a pipeline with no query input or no
        output, so expect the deploy to fail validation unless you also pass --skip-validation.
    :param skip_validation: Skip validating the generated YAML against the platform before deploying.
        By default the YAML is validated and the deploy is aborted on blocking (ERROR) issues.
    :param env: Environment variable to set on the service as a service secret, as KEY=VALUE or as a bare
        KEY whose value is read from your environment -- the way CI systems such as GitHub Actions expose
        their secrets, and it keeps the value off the command line. Repeatable; overrides --env-file.
        Service secrets override workspace and organization secrets of the same name, and take effect on
        the next request. Secrets already on the service that are not passed here are left untouched.
    :param env_file: Dotenv file whose variables are set as service secrets, like --env.
    :param share: Create a shareable prototype link (opens a chat UI) after deploying. Not created
        unless asked for; a plain deploy prints the service's chat-completions endpoint instead.
        Because the chat UI routes through the pipeline's input/output mapping, --share is also what
        triggers the interactive mapping review.
    :param share_expiration_days: Days until the shared prototype link expires (default 30).
    :param share_login_required: Whether recipients must log in to open the shared link. Omit to be
        prompted when sharing interactively (default require login).
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Workspace to deploy into. Uses the workspace from the .ENV file by default.
    :param pipeline: Also save the YAML as a new version of this platform pipeline (created when missing) and
        deploy the revision from that version, so the service links back to it. Unsaved changes in the
        pipeline's draft are kept as their own version first, and the pipeline ends with a fresh draft of
        what was deployed. Needs write access to pipelines. Not supported with --build code.

    Example (reuses the service, or creates it serverless when missing, and activates the revision):
    `haystack-enterprise deploy pipeline.py my-service`

    Create a managed service with explicit sizing (activates and waits for the rollout):
    `haystack-enterprise deploy pipeline.py my-service --managed --service-level PRODUCTION --cpu 2`

    Create a service tagged for a team and a hackathon, up to 3 tags:
    `haystack-enterprise deploy pipeline.py my-service --create --tag team-success --tag hackathon`

    Describe the revision instead of using the auto-generated comment:
    `haystack-enterprise deploy pipeline.py my-service -m "Bump embedder model to bge-large"`

    Push a revision without rolling it out:
    `haystack-enterprise deploy pipeline.py my-service --skip-activation`

    Preview the transformed YAML without deploying:
    `haystack-enterprise deploy pipeline.py my-service --dry-run --output out.yaml`

    Set service secrets from a committed file plus CI secrets exported in the environment:
    `haystack-enterprise deploy pipeline.py my-service --env-file .env.prod --env OPENAI_API_KEY`
    """
    # `.` has no name, and the io-config lookup, revision comment and source metadata all use it.
    target = target.resolve()
    # `auto` means a code build for a directory (only a code build takes one), else YAML.
    if build == "auto":
        build = "code" if target.is_dir() else "yaml"
    if build == "code":
        typer.echo("Code builds are experimental: the bundle format and the /run API may change.", err=True)

    if pipeline is not None and build == "code":
        typer.echo("--pipeline is not supported with a code build: a pipeline version holds YAML, not code.")
        raise typer.Exit(1)

    io_config_path = _resolve_io_config_path(target, io_config)
    io_cfg = _load_io_config(io_config_path) if io_config_path is not None else IoConfig()
    env_vars = _collect_env_vars(env or [], env_file)

    if dry_run:
        _deploy_dry_run(target, entrypoint, python, output, skip_io_validation, io_cfg, build)
        if env_vars:
            typer.echo(f"Would set service secrets: {', '.join(sorted(env_vars))}.", err=True)
        return

    # The sizing flags only mean something for a managed service being created, so a combination that
    # would silently drop them is rejected before anything is created on the platform.
    sizing_flags = {
        "--service-level": service_level,
        "--idle-timeout": idle_timeout,
        "--min-replicas": min_replicas,
        "--max-replicas": max_replicas,
        "--cpu": cpu,
        "--memory": memory,
        "--gpu": gpu,
    }
    given_sizing = [flag for flag, value in sizing_flags.items() if value is not None]
    if given_sizing and not managed:
        applies = "only applies" if len(given_sizing) == 1 else "only apply"
        typer.echo(
            f"{', '.join(given_sizing)} {applies} to managed services. "
            f"Add --managed to size the service, or drop the flag to create a serverless one."
        )
        raise typer.Exit(1)

    client = DeploymentClient(api_key=api_key, api_url=api_url, workspace_name=workspace_name)

    # Resolving the service is the first thing we do: a name clash with --create, a missing service
    # with --no-create, or creation-only flags on an existing service are all reported before the
    # pipeline is loaded and transformed. The service itself is only created later, after validation.
    existing = client.find_service(service_name)
    if create is True and existing is not None:
        typer.echo(
            f"Service '{service_name}' already exists in workspace '{workspace_name}'. "
            f"Drop --create to deploy a new revision to it."
        )
        raise typer.Exit(1)
    if create is False and existing is None:
        typer.echo(f"No service named '{service_name}' in workspace '{workspace_name}'. Drop --no-create to create it.")
        raise typer.Exit(1)
    if existing is not None and (managed or given_sizing or tag):
        creation_flags = (["--managed"] if managed else []) + given_sizing + (["--tag"] if tag else [])
        applies = "only applies" if len(creation_flags) == 1 else "only apply"
        typer.echo(
            f"Service '{service_name}' already exists; {', '.join(creation_flags)} {applies} when a "
            f"service is created. Drop the flag to deploy to the existing service."
        )
        raise typer.Exit(1)

    if existing is not None:
        create_options = None
    elif managed:
        create_options = CreateOptions(
            deployment_mode=DeploymentMode.MANAGED,
            service_level=service_level,
            idle_timeout_in_seconds=idle_timeout,
            min_query_replica_count=min_replicas,
            max_query_replica_count=max_replicas,
            cpu_limit=cpu,
            memory_limit=memory,
            gpu_limit_gigabyte=gpu,
            tags=tuple(tag or ()),
        )
    else:
        create_options = CreateOptions(deployment_mode=DeploymentMode.SERVERLESS, tags=tuple(tag or ()))

    activate = not skip_activation

    # A shared prototype requires the service to be deployed, so it is only offered when we activate.
    # The share questions themselves are asked after the deploy (see _offer_shared_prototype), so all
    # of them sit together at the end of the run instead of straddling the rollout.
    if skip_activation and share:
        typer.echo("--share requires activation; drop --skip-activation to share a prototype.")
        raise typer.Exit(1)

    # An io-config (explicit or auto-detected) pins the mapping, so nothing is asked. Otherwise --share
    # reviews the whole mapping, because its chat UI routes through all of it; a plain deploy asks only
    # for the two things the platform requires of a servable pipeline (a query input and one output) and
    # only when inference did not already supply them. A pipeline YAML has no live sockets to offer, so
    # its own mapping is used as-is.
    # A code build defines its own API (/run), so the chat mapping is optional and never asked for unless
    # it is about to be shared.
    pinned = io_cfg.inputs is not None or io_cfg.outputs is not None
    if pinned or is_yaml_target(target) or (build == "code" and not share):
        io_resolver = functools.partial(_resolve_io_interactive, skip_validation=skip_io_validation, mode="warn")
    elif share:
        io_resolver = functools.partial(
            _resolve_io_interactive,
            skip_validation=skip_io_validation,
            mode="review",
            save_path=Path(target).with_suffix(".io.yaml"),
        )
    else:
        io_resolver = functools.partial(_resolve_io_interactive, skip_validation=skip_io_validation, mode="serve")

    # The auto comment misdescribes a dirty tree or a file outside git, so ask (Enter accepts it).
    if comment is None and _stdin_is_tty() and not in_ci():
        auto_comment, exact = deployment_service.default_revision_comment(Path(target))
        if not exact:
            comment = typer.prompt("Revision comment", default=auto_comment)

    started = time.monotonic()
    try:
        if activate:
            with status_spinner() as spinner:
                spinner.text = f"Deploying '{service_name}'."

                def _on_status(status: object) -> None:
                    spinner.text = f"Rolling out '{service_name}' ({getattr(status, 'value', status)})."

                # The I/O mapping review is interactive and runs mid-deploy; hide the spinner while it
                # prompts so the mapping and "Press Enter to accept" prompt aren't drawn over.
                spinner_resolver = _spinner_paused_resolver(spinner, io_resolver) if io_resolver else None

                result = client.deploy(
                    target,
                    service_name,
                    activate=True,
                    create=create is not False,
                    create_options=create_options,
                    comment=comment,
                    entrypoint=entrypoint,
                    inputs=io_cfg.inputs,
                    outputs=io_cfg.outputs,
                    settings=io_cfg.settings,
                    io_resolver=spinner_resolver,
                    python_executable=python,
                    validate=not skip_validation,
                    secrets=env_vars,
                    on_status=_on_status,
                    build=build,
                    pipeline_name=pipeline,
                )
        else:
            result = client.deploy(
                target,
                service_name,
                create=create is not False,
                create_options=create_options,
                comment=comment,
                entrypoint=entrypoint,
                inputs=io_cfg.inputs,
                outputs=io_cfg.outputs,
                settings=io_cfg.settings,
                io_resolver=io_resolver,
                python_executable=python,
                validate=not skip_validation,
                secrets=env_vars,
                build=build,
                pipeline_name=pipeline,
            )
    except KeyboardInterrupt:
        typer.echo(
            f"\nDetached. The rollout continues on the platform. "
            f"Check with `haystack-enterprise service-status {service_name}`."
        )
        raise typer.Exit(0)  # noqa: B904
    except DeploymentFailedError as err:
        _echo_verdict(False, f"Deploy failed — {err}")
        raise typer.Exit(1)  # noqa: B904
    except (
        ServiceNotFoundError,
        PipelineTransformError,
        PipelineValidationError,
        FailedToSetServiceSecretError,
        CodeBundleRequestError,
        FailedToPublishPipelineVersionError,
    ) as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904

    # Taken here, before the share prompt below waits on the user.
    elapsed = _duration(time.monotonic() - started)

    if existing is None:
        # Highlighted: creating a service is a side effect the user did not explicitly ask for, so it
        # should stand out from the regular deploy output.
        _secho_bold(
            f"Created {result.deployment.deployment_mode.value.lower()} service '{service_name}' "
            f"in workspace '{workspace_name}'.",
            typer.colors.GREEN,
        )

    if result.pipeline_version_id is not None:
        typer.echo(f"Saved as version {result.pipeline_version_number} of pipeline '{pipeline}'.")

    if not activate:
        typer.echo(
            f"Pushed revision {result.revision.revision_id} to '{service_name}' (status: PENDING). "
            f"Re-run without --skip-activation or activate it in the platform to roll it out."
        )
    elif result.timed_out:
        typer.echo(
            f"The rollout of '{service_name}' did not finish within the wait limit, so the new revision is "
            f"not confirmed to be serving. The rollout continues on the platform. "
            f"Check with `haystack-enterprise service-status {service_name}`."
        )
    elif result.deployment.deployment_mode is DeploymentMode.SERVERLESS:
        # A serverless service has no rollout status to report; the activated revision is what runs.
        typer.echo(f"Serverless service '{service_name}' is serving revision {result.revision.revision_id}.")
    else:
        typer.echo(f"Service '{service_name}' is now {result.deployment.status.value}.")

    if activate:
        _offer_shared_prototype(
            client,
            service_name,
            result,
            share=share,
            expiration_days=share_expiration_days,
            login_required=share_login_required,
        )
        _echo_endpoint(client, service_name, result, shared=bool(share))

    # Last on purpose: the endpoint block above is long, and the outcome has to be the final line.
    if activate and result.is_deployed:
        _echo_verdict(
            True,
            f"Deployed '{service_name}' in {elapsed} — revision {str(result.revision.revision_id)[:8]} is active",
        )

    # A job result answers "is the new revision serving?", so an unfinished rollout must not look like success.
    if result.timed_out:
        _echo_verdict(False, f"Deploy not confirmed — '{service_name}' still rolling out after {elapsed}")
        raise typer.Exit(1)


@cli_app.command()
def deploy_index(  # pylint: disable=too-many-arguments
    target: Path,
    index_name: str,
    skip_activation: bool = False,
    entrypoint: Optional[str] = None,
    python: Optional[str] = None,
    dry_run: bool = False,
    output: Optional[Path] = None,
    io_config: Optional[Path] = None,
    skip_validation: bool = False,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
) -> None:
    """Deploy an indexing pipeline as an index, creating the index if it does not exist.

    Indexes are not services: this transforms the pipeline exactly like `deploy` (local custom
    components become Code components), then saves it as the index's YAML and deploys the index.

    :param target: Path to the Python file or platform YAML that defines the indexing pipeline.
    :param index_name: Name of the index to create or update.
    :param skip_activation: Save the index without deploying it.
    :param entrypoint: Name of the pipeline instance or factory when the file defines more than one.
    :param python: Path to the Python interpreter used to load your pipeline (defaults to an
        auto-detected virtualenv near the target file, else the current interpreter).
    :param dry_run: Transform the pipeline and print/write the YAML without deploying. No credentials needed.
    :param output: With --dry-run, write the transformed YAML to this file instead of stdout.
    :param io_config: YAML/JSON file with an `inputs:` section (its `files` key names the sockets that
        receive uploaded files) plus settings. Defaults to `<target>.io.yaml` next to the pipeline file.
    :param skip_validation: Skip validating the YAML against the platform before saving it.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Workspace of the index. Uses the workspace from the .ENV file by default.

    Example:
    `haystack-enterprise deploy-index indexing.py my-index`
    """
    target = target.resolve()
    io_config_path = _resolve_io_config_path(target, io_config)
    io_cfg = _load_io_config(io_config_path) if io_config_path is not None else IoConfig()
    settings = io_cfg.settings
    # Indexes run on the platform's own image, so the auto-detected haystack-ai pin is dropped unless declared.
    if settings.dependencies is None:
        settings = dataclasses.replace(settings, dependencies=[])
    try:
        config_yaml = build_config_yaml(
            target,
            entrypoint=entrypoint,
            inputs=io_cfg.inputs,
            outputs=io_cfg.outputs,
            settings=settings,
            python_executable=python,
            allow_index=True,
        )
    except PipelineTransformError as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904
    from ruamel.yaml import YAML  # local import to keep CLI startup light

    if not (YAML(typ="safe").load(config_yaml).get("inputs") or {}).get("files"):
        typer.echo(
            "Warning: no `files` input was inferred, so the index will receive no files. "
            "Map one in the io-config, for example `inputs: {files: [converter.sources]}`.",
            err=True,
        )

    if dry_run:
        if output is not None:
            output.write_text(config_yaml, encoding="utf-8")
            typer.echo(f"Wrote transformed index YAML to {output}.")
        else:
            typer.echo(config_yaml)
        return

    async def _deploy() -> None:
        config = CommonConfig(api_key=api_key or API_KEY, api_url=api_url or API_URL)
        async with HaystackEnterpriseAPI.factory(config) as api:
            await PipelineService(api, workspace_name).deploy_index_yaml(
                index_name, config_yaml, validate=not skip_validation, activate=not skip_activation
            )

    try:
        asyncio.run(_deploy())
    except HaystackEnterpriseValidationError as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904
    except httpx.HTTPStatusError as err:
        typer.echo(f"Deploying index '{index_name}' failed ({err.response.status_code}): {err.response.text}")
        raise typer.Exit(1)  # noqa: B904

    if skip_activation:
        typer.echo(f"Saved index '{index_name}' in workspace '{workspace_name}' without deploying it.")
    else:
        _echo_verdict(True, f"Deployed index '{index_name}' in workspace '{workspace_name}'")


@cli_app.command()
def validate(
    target: Path,
    entrypoint: Optional[str] = None,
    python: Optional[str] = None,
    io_config: Optional[Path] = None,
    skip_io_validation: bool = False,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
) -> None:
    """Validate the YAML generated from a local pipeline against the platform, without deploying.

    Runs the same transform the deploy uses, then checks the result against the platform and reports
    any issues. Exits non-zero if there are blocking (ERROR) issues.

    :param target: Path to the Python file or platform pipeline YAML that defines the pipeline.
    :param entrypoint: Name of the pipeline instance or factory when the file defines more than one.
    :param python: Path to the Python interpreter used to load your pipeline (defaults to an
        auto-detected virtualenv near the target file, else the current interpreter).
    :param io_config: Path to a YAML/JSON file with explicit `inputs:`/`outputs:` sections plus any
        top-level setting (`pipeline_output_type`, `session_storage`, `async_enabled`, `dependencies`, or a platform
        config key this SDK does not know, passed through as-is), replacing inference. Defaults to
        `<target>.io.yaml` next to the pipeline file when that exists.
    :param skip_io_validation: Skip the warning about mandatory pipeline inputs that aren't mapped to a
        platform input. Validation never prompts for the mapping.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Workspace to validate against. Uses the workspace from the .ENV file by default.

    Example:
    `haystack-enterprise validate pipeline.py`
    """
    io_config_path = _resolve_io_config_path(target, io_config)
    io_cfg = _load_io_config(io_config_path) if io_config_path is not None else IoConfig()
    client = DeploymentClient(api_key=api_key, api_url=api_url, workspace_name=workspace_name)
    # Validation never sends a query and never serves a chat UI, so the mapping is used as inferred.
    io_resolver = functools.partial(_resolve_io_interactive, skip_validation=skip_io_validation, mode="warn")
    try:
        result = client.validate(
            target,
            entrypoint=entrypoint,
            inputs=io_cfg.inputs,
            outputs=io_cfg.outputs,
            settings=io_cfg.settings,
            io_resolver=io_resolver,
            python_executable=python,
        )
    except PipelineTransformError as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904

    for issue in result.warnings:
        typer.echo(str(issue))
    for issue in result.errors:
        typer.echo(str(issue))

    if result.has_errors:
        typer.echo(f"Pipeline is invalid: {len(result.errors)} error(s).")
        raise typer.Exit(1)
    typer.echo("Pipeline is valid.")


@cli_app.command()
def run(  # pylint: disable=too-many-arguments,too-many-locals
    target: Path,
    query: Optional[str] = None,
    set_input: Optional[List[str]] = typer.Option(
        None,
        "--set",
        help="A named platform input as KEY=VALUE, e.g. --set github_token=ghs_abc. Repeat for several. "
        "VALUE may be '@path/to/file' to read it from a file. Routed through the same mapping as "
        "--query, so it works for any input key the pipeline declares, not only the standard ones.",
    ),
    inputs: Optional[str] = None,
    include_outputs_from: Optional[List[str]] = None,
    entrypoint: Optional[str] = None,
    python: Optional[str] = None,
    io_config: Optional[Path] = None,
    skip_io_validation: bool = False,
    output: Optional[Path] = None,
    retries: int = DEFAULT_RUN_RETRIES,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
) -> None:
    """Run a Haystack pipeline defined in a local Python file in the platform sandbox, without deploying.

    Transforms the pipeline the same way ``deploy`` does (rewriting local custom components into the
    platform Code component), then executes the resulting YAML on the platform with the given inputs
    and prints the pipeline output. This is the same "run without deploying" the builder/playground does.

    The pipeline is loaded in your project's Python environment (auto-detected virtualenv, or the
    interpreter given by --python), so this CLI's own environment does not need your pipeline's
    dependencies installed.

    :param target: Path to the Python file or platform pipeline YAML that defines the pipeline.
    :param query: Query text routed to the sockets mapped under the pipeline's 'query' input. Convenient
        for the common case; on an interactive terminal you are prompted for it when neither --query,
        --set, nor --inputs is given.
    :param set_input: Named platform input(s) as 'KEY=VALUE'. Repeat the option to pass several. Routed
        through the same 'inputs:' mapping as --query, so it reaches any input key the pipeline
        declares -- not only the standard query/filters/files ones. 'VALUE' may be '@path/to/file' to
        read a large value (e.g. a system prompt) from a file instead of the command line. Wins over
        --query for the same input key; loses to --inputs, which is the lowest-level escape hatch.
    :param inputs: Explicit run inputs as JSON, either a literal JSON string or '@path/to/file.json'.
        Shape is the Haystack run inputs dict, '{"component": {"socket": value}}'. Merged over (and
        wins against) any inputs derived from --query/--set.
    :param include_outputs_from: Component name(s) whose outputs to include in the result. Repeat the
        option to pass several. Defaults to all components.
    :param entrypoint: Name of the pipeline instance or factory when the file defines more than one.
    :param python: Path to the Python interpreter used to load your pipeline (defaults to an
        auto-detected virtualenv near the target file, else the current interpreter).
    :param io_config: Path to a YAML/JSON file with explicit `inputs:`/`outputs:` sections that
        replace inference and skip the query-socket prompt. Only the mapping is read; the top-level
        settings describe a deployed revision, not a sandbox run. Defaults to `<target>.io.yaml`
        next to the pipeline file when that exists.
    :param skip_io_validation: Skip the query-socket prompt and use whatever was inferred. Nothing is
        asked anyway when a query can already be routed, or when only --inputs is given.
    :param output: Write the pipeline output JSON to this file instead of printing it to stdout.
    :param retries: Number of retry attempts after a transient failure (network error, timeout, 429,
        5xx). 0 disables retrying. Config and input errors are never retried.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Workspace to run in. Uses the workspace from the .ENV file by default.

    Example:
    `haystack-enterprise run pipeline.py --query "What is deepset?"`

    With a pipeline's own named inputs:
    `haystack-enterprise run pipeline.py --set github_token=ghs_abc --set security_prompt=@security.md`

    With explicit inputs from a file:
    `haystack-enterprise run pipeline.py --inputs @inputs.json`
    """
    named_inputs = _parse_set_option(set_input)
    extra_inputs = _parse_inputs_option(inputs)
    io_config_path = _resolve_io_config_path(target, io_config)
    # Only the mapping is forwarded. The settings all describe a deployed revision rather than an
    # ad-hoc invocation, and `DeploymentService.run` strips them (`DEPLOY_ONLY_KEYS`) even when they
    # arrive some other way, so dropping them here is the intent and that is the enforcement.
    io_cfg = _load_io_config(io_config_path) if io_config_path is not None else IoConfig()

    if query is None and named_inputs is None and extra_inputs is None and _stdin_is_tty():
        query = typer.prompt("Query")

    client = DeploymentClient(api_key=api_key, api_url=api_url, workspace_name=workspace_name)
    # The mapping is only consumed to route a query onto a socket. With --inputs alone there is nothing
    # to route, so there is nothing to ask about.
    io_resolver = functools.partial(
        _resolve_io_interactive,
        skip_validation=skip_io_validation,
        mode="query" if query is not None else "warn",
    )

    def _invoke(resolver: Any, on_retry: Optional[Any]) -> dict:
        return client.run(
            target,
            entrypoint=entrypoint,
            inputs=io_cfg.inputs,
            outputs=io_cfg.outputs,
            io_resolver=resolver,
            python_executable=python,
            query=query,
            named_inputs=named_inputs,
            extra_inputs=extra_inputs,
            include_outputs_from=include_outputs_from or None,
            retries=retries,
            on_retry=on_retry,
        )

    # The spinner line is `<status>... <elapsed>s <hint>`; a retry swaps both parts. Kept short so it
    # still fits an 80-column terminal, which truncates rather than wraps.
    status = "Running pipeline in the sandbox"
    hint = f"(runs can take minutes; timeout {ASYNC_CLIENT_TIMEOUT}s)"
    # A quick run needs no reassurance -- hold the "this is normal" hint back until the wait is long
    # enough that someone might start wondering whether it hung. A retry shows its reason right away.
    hint_after_s = _RUN_HINT_AFTER_S

    try:
        # No status line at all here rather than a printed one: the payload is JSON on stdout that
        # people pipe into jq, and the ticker below repaints once a second -- as plain lines, that is
        # the CI log spam we are avoiding.
        if not _stdout_is_tty() or not animations_enabled():
            result = _invoke(io_resolver, None)
        else:
            with status_spinner() as spinner:

                def _text(elapsed: int) -> str:
                    if elapsed < hint_after_s:
                        return f"{status}... {elapsed}s"
                    return f"{status}... {elapsed}s {hint}"

                with _elapsed_ticker(spinner, _text) as reset_elapsed:

                    def _on_retry(attempt: int, attempts: int, reason: str) -> None:
                        nonlocal status, hint, hint_after_s
                        status = f"Retrying ({attempt}/{attempts})"
                        hint = f"({_first_line(reason, limit=45)})"
                        hint_after_s = 0
                        reset_elapsed()

                    # The I/O mapping prompt runs mid-flight; hide the spinner while it asks so the
                    # prompt isn't drawn over (same reason as in deploy).
                    result = _invoke(_spinner_paused_resolver(spinner, io_resolver), _on_retry)
    except KeyboardInterrupt:
        typer.echo("\nCancelled.")
        raise typer.Exit(130)  # noqa: B904
    except (PipelineTransformError, PipelineRunError) as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904

    rendered = json.dumps(result, indent=2, ensure_ascii=False)
    if output is not None:
        output.write_text(rendered, encoding="utf-8")
        typer.echo(f"Wrote pipeline output to {output}.")
    else:
        typer.echo(rendered)


def _parse_inputs_option(inputs: Optional[str]) -> Optional[dict]:
    """Parse the ``--inputs`` option into a dict: a literal JSON string, or ``@path`` to a JSON file.

    Returns ``None`` when no ``--inputs`` was given. Exits with an error on invalid JSON or a missing file.
    """
    if inputs is None:
        return None
    if inputs.startswith("@"):
        path = Path(inputs[1:])
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as err:
            typer.echo(f"Could not read --inputs file '{path}': {err}")
            raise typer.Exit(1)  # noqa: B904
    else:
        raw = inputs
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as err:
        typer.echo(f"--inputs is not valid JSON: {err}")
        raise typer.Exit(1)  # noqa: B904
    if not isinstance(parsed, dict):
        typer.echo("--inputs must be a JSON object.")
        raise typer.Exit(1)
    return parsed


def _parse_set_option(values: Optional[List[str]]) -> Optional[Dict[str, str]]:
    """Parse repeated ``--set KEY=VALUE`` options into a dict, resolving an ``@path`` value from a file.

    Returns ``None`` when no ``--set`` was given. Exits with an error on a malformed 'KEY=VALUE' entry
    or an unreadable file.

    :param values: The raw 'KEY=VALUE' strings from repeated --set options.
    """
    if not values:
        return None
    parsed: Dict[str, str] = {}
    for item in values:
        key, sep, value = item.partition("=")
        if not sep or not key:
            typer.echo(f"--set '{item}' is not in KEY=VALUE form.")
            raise typer.Exit(1)
        if value.startswith("@"):
            path = Path(value[1:])
            try:
                value = path.read_text(encoding="utf-8")
            except OSError as err:
                typer.echo(f"Could not read --set '{key}' file '{path}': {err}")
                raise typer.Exit(1)  # noqa: B904
        parsed[key] = value
    return parsed


def _deploy_dry_run(
    target: Path,
    entrypoint: Optional[str],
    python: Optional[str],
    output: Optional[Path],
    skip_io_validation: bool = False,
    io_cfg: IoConfig = IoConfig(),
    build: str = "yaml",
) -> None:
    """Transform the pipeline and print/write the YAML without contacting the API.

    Uses the same extract → resolve → render path as the real deploy (:func:`build_config_yaml`).
    Never prompts (``mode="warn"``): a dry run renders YAML, it does not serve or query anything.
    A code build prints its settings YAML and writes the code bundle itself to ``output``.
    """
    io_resolver = functools.partial(_resolve_io_interactive, skip_validation=skip_io_validation, mode="warn")
    if build == "code":
        try:
            packed = build_code_bundle(
                target,
                entrypoint=entrypoint,
                inputs=io_cfg.inputs,
                outputs=io_cfg.outputs,
                settings=io_cfg.settings,
                io_resolver=io_resolver,
                python_executable=python,
            )
        except PipelineTransformError as err:
            typer.echo(str(err))
            raise typer.Exit(1)  # noqa: B904
        typer.echo(packed.config_yaml)
        typer.echo(
            f"Code bundle {packed.sha256}: {len(packed.files)} files, {len(packed.archive)} bytes, "
            f"entrypoint {packed.entrypoint} ({packed.kind})."
        )
        if output is not None:
            output.write_bytes(packed.archive)
            typer.echo(f"Wrote the code bundle to {output}.")
        return
    config_yaml = _render_yaml(target, entrypoint, python, io_cfg, io_resolver)
    if output is not None:
        output.write_text(config_yaml, encoding="utf-8")
        typer.echo(f"Wrote transformed pipeline YAML to {output}.")
    else:
        typer.echo(config_yaml)


def _render_yaml(
    target: Path, entrypoint: Optional[str], python: Optional[str], io_cfg: IoConfig, io_resolver: Any
) -> str:
    """Render ``target`` to platform YAML as a dry run does, or exit 1 with the transform's error."""
    try:
        return build_config_yaml(
            target,
            entrypoint=entrypoint,
            inputs=io_cfg.inputs,
            outputs=io_cfg.outputs,
            settings=io_cfg.settings,
            io_resolver=io_resolver,
            python_executable=python,
        )
    except PipelineTransformError as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904


def _stdin_is_tty() -> bool:
    """Whether stdin is an interactive terminal (indirection kept simple to patch in tests)."""
    return sys.stdin.isatty()


def _duration(seconds: float) -> str:
    """``2m 14s`` / ``45s``: elapsed time for the closing deploy line."""
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


def _secho_bold(text: str, fg: str) -> None:
    """Print ``text`` in bold ``fg``; ``NO_COLOR`` turns the colour off (click only strips it off a TTY)."""
    typer.secho(text, fg=fg, bold=True, color=False if os.environ.get("NO_COLOR") else None)


def _echo_verdict(ok: bool, text: str) -> None:
    """Print the one-line outcome that ends a ``deploy``, so success and failure cannot be confused.

    Bold green with ``✔`` for success, bold red with ``✖`` otherwise. The glyph falls back to ``OK`` /
    ``FAIL`` on a console that cannot encode it, and is what tells the two apart in a colourless CI log.

    :param ok: Whether the deploy succeeded.
    :param text: The message after the glyph.
    """
    glyph, fallback = ("✔", "OK") if ok else ("✖", "FAIL")
    try:
        glyph.encode(sys.stdout.encoding or "ascii")
    except UnicodeEncodeError:
        glyph = fallback
    _secho_bold(f"{glyph} {text}", typer.colors.GREEN if ok else typer.colors.RED)


def _first_line(text: str, *, limit: int) -> str:
    """The first line of ``text``, shortened to ``limit`` characters, for one-line spinner output."""
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else f"{line[: limit - 1]}\N{HORIZONTAL ELLIPSIS}"


def _stdout_is_tty() -> bool:
    """Whether stdout is an interactive terminal (indirection kept simple to patch in tests)."""
    return sys.stdout.isatty()


def _stderr_is_tty() -> bool:
    """Whether stderr is an interactive terminal (indirection kept simple to patch in tests)."""
    return sys.stderr.isatty()


@contextmanager
def _elapsed_ticker(spinner: Any, text: Callable[[int], str]) -> Iterator[Callable[[], None]]:
    """Repaint ``spinner.text`` once a second with the seconds elapsed so far.

    A long sandbox run is a single blocking HTTP call with nothing to report until it returns; a
    plain static spinner still leaves users wondering whether it hung. Ticking the elapsed seconds
    is the cheap proof that the CLI is alive and still waiting.

    Yields a ``reset()`` callable that restarts the counter -- used when a retry begins, so the
    elapsed time always refers to the attempt currently in flight.
    """
    started = time.monotonic()
    stop = threading.Event()

    def reset() -> None:
        nonlocal started
        started = time.monotonic()

    def tick() -> None:
        while not stop.wait(1.0):
            spinner.text = text(int(time.monotonic() - started))

    spinner.text = text(0)
    thread = threading.Thread(target=tick, daemon=True)
    thread.start()
    try:
        yield reset
    finally:
        stop.set()
        thread.join(timeout=2.0)


def _prompt_login_required() -> bool:
    """Ask whether the shared link should require login. Returns True (the safe default) on non-TTY."""
    if not _stdin_is_tty():
        return True
    return typer.confirm("Require login to open the shared link?", default=True)


def _offer_shared_prototype(
    client: DeploymentClient,
    service_name: str,
    result: DeployResult,
    *,
    share: Optional[bool],
    expiration_days: int,
    login_required: Optional[bool],
) -> None:
    """Create a shared prototype link for a just-deployed service when ``--share`` asked for one.

    A prototype is never created unless asked for: the useful default for a deployed service is the
    chat-completions endpoint (see :func:`_echo_endpoint`), and only ``--share`` opts into a chat UI.

    :param client: Client used to create the link.
    :param service_name: Name of the deployed service.
    :param result: The deploy result; the link is only created once the service is serving.
    :param share: True when ``--share`` was passed.
    :param expiration_days: Days until the link expires.
    :param login_required: ``--share-login-required/--no-...`` if given, else None to prompt.
    """
    if not share:
        return

    if not result.is_deployed:
        # The platform only accepts a prototype for a DEPLOYED service, so say why nothing was created.
        typer.echo(
            f"Skipped shared prototype: '{service_name}' is not deployed yet "
            f"(status: {result.deployment.status.value}). Create the link in the platform "
            f"once it is deployed."
        )
        return

    if result.deployment.output_type is not PipelineOutputType.CHAT:
        # The shared prototype is a chat UI. The platform still allows the link, so this is a warning
        # rather than a refusal -- and --share was an explicit request.
        reported = result.deployment.output_type.value if result.deployment.output_type else "not reported"
        typer.echo(
            f"Note: the platform classifies '{service_name}' as {reported}, not a chat pipeline, so the "
            f"shared chat UI may not render its output well. Set `pipeline_output_type: chat` in the "
            f"io-config if that is wrong."
        )

    require_login = login_required if login_required is not None else _prompt_login_required()
    try:
        prototype = client.create_shared_prototype(
            service_name,
            ShareOptions(expiration_days=expiration_days, login_required=require_login),
        )
    except FailedToCreateSharedPrototypeError as err:
        # The deploy itself succeeded, so this is a warning, not a failure exit.
        typer.echo(f"Deployed, but could not create the shared prototype link: {err}")
    else:
        typer.echo(f"Shared prototype link: {prototype.link}")


def _echo_endpoint(client: DeploymentClient, service_name: str, result: DeployResult, *, shared: bool) -> None:
    """Print the ready-to-use chat-completions endpoint for a just-deployed service.

    This is what a deployed service is for, and it needs no interactive mapping ceremony from us — so a
    plain deploy hands it back instead of asking questions. The platform requires an active revision, so
    it is only printed once the service is serving.

    :param client: Client the endpoint is derived from (its api_url and workspace).
    :param service_name: Name of the deployed service; goes into the request's ``model`` field.
    :param result: The deploy result, for the deployment id the endpoint is keyed on.
    :param shared: Whether a shared prototype link was already created, so the chat-pipeline hint that
        points at ``--share`` is not repeated.
    """
    if not result.is_deployed:
        return

    code = result.code_bundle
    if code is not None and code.has_run:
        _echo_run_endpoint(client, service_name, result.deployment.deployment_id, code.input_schema)
    if code is not None and not code.has_chat:
        return

    base_url = client.chat_completions_base_url()
    model = f"{client.workspace_name}/{result.deployment.deployment_id}"
    typer.echo(f"\nChat completions endpoint (OpenAI-compatible):\n  POST {base_url}/chat/completions")
    typer.echo(
        f"\n  curl -N {base_url}/chat/completions \\\n"
        f'    -H "Authorization: Bearer $API_KEY" \\\n'
        f'    -H "Content-Type: application/json" \\\n'
        f'    -d \'{{"model": "{model}", "messages": [{{"role": "user", "content": "Hello"}}]}}\''
    )
    typer.echo(f'\n  Or point an OpenAI client at base_url={base_url} with model="{model}".')
    typer.echo(f'\n  Or: haystack-enterprise invoke {service_name} --query "Hello"')

    if not shared and result.deployment.output_type is PipelineOutputType.CHAT:
        typer.echo("\nThis is a chat pipeline — re-run with --share for a shareable chat UI link.")


# Placeholder values for the example payload of a function build, by JSON schema type.
_EXAMPLE_VALUES: Dict[str, Any] = {
    "string": "...",
    "integer": 0,
    "number": 0,
    "boolean": False,
    "array": [],
    "object": {},
}


def _echo_run_endpoint(
    client: DeploymentClient, service_name: str, deployment_id: Any, input_schema: Optional[dict]
) -> None:
    """Print the ``/run`` endpoint (function or PipelineWrapper build), with a curl whose body follows the input schema.

    The body's fields are listed with their types and descriptions first, so the API reads off the terminal.
    """
    schema = input_schema or {}
    payload = {
        name: prop.get("default", _EXAMPLE_VALUES.get(prop.get("type", ""), "..."))
        for name, prop in (schema.get("properties") or {}).items()
    }
    url = f"{client.deployment_base_url(deployment_id)}/run"
    typer.echo(f'\nRun endpoint (responds with {{"result": ...}}):\n  POST {url}')
    required = set(schema.get("required") or [])
    for name, prop in (schema.get("properties") or {}).items():
        default = "" if name in required else f" = {json.dumps(prop.get('default'))}"
        description = f"  {prop['description']}" if prop.get("description") else ""
        typer.echo(f"    {name}: {prop.get('type', 'any')}{default}{description}")
    typer.echo(
        f"\n  curl {url} \\\n"
        f'    -H "Authorization: Bearer $API_KEY" \\\n'
        f'    -H "Content-Type: application/json" \\\n'
        f"    -d '{json.dumps(payload)}'"
    )
    typer.echo(f"\n  Or: haystack-enterprise invoke {service_name} --inputs '{json.dumps(payload)}'")


# Sentinel returned by _select_socket when the user keeps the current mapping (Enter in edit mode).
_KEEP_CURRENT = object()


def _spinner_paused_resolver(spinner: Any, resolver: IoResolver) -> IoResolver:
    """Wrap an interactive ``io_resolver`` so the deploy spinner is hidden while it prompts.

    The I/O mapping review runs mid-deploy, inside the ``yaspin`` spinner context. Without this the
    spinner animation is drawn over the review summary and the "Press Enter to accept" prompt, making
    the deploy look stuck while it silently waits on stdin. Hiding the spinner for the duration of the
    resolver lets the mapping and prompt render cleanly; it resumes once the resolver returns.
    """

    def wrapped(bundle: ExtractionBundle, inputs: dict, outputs: dict) -> Tuple[dict, dict]:
        with spinner.hidden():  # type: ignore[attr-defined]
            return resolver(bundle, inputs, outputs)

    # Expose the wrapped resolver so callers/tests can introspect the underlying configuration.
    wrapped.__wrapped__ = resolver  # type: ignore[attr-defined]
    return wrapped


def _resolve_io_interactive(
    extraction: ExtractionBundle,
    current_inputs: dict,
    current_outputs: dict,
    *,
    skip_validation: bool = False,
    mode: str = "warn",
    save_path: Optional[Path] = None,
) -> Tuple[dict, dict]:
    """Resolve the pipeline's platform input/output mapping, prompting only where the mapping is used.

    Used as the ``io_resolver`` for the deploy/validate/run flows (:func:`resolve_io` always calls it
    when set). It receives the already-resolved ``current_inputs``/``current_outputs`` and, depending
    on ``mode``:

    - ``"review"`` (``deploy --share``): shows the full mapping with per-key descriptions; Enter accepts,
      ``e`` edits key by key. The shared prototype's chat UI routes through the mapping, so it is worth
      confirming; any unmapped *mandatory* socket is prompted for afterwards, and the confirmed mapping
      can be saved as an io-config.
    - ``"serve"`` (a plain ``deploy``): asks at most the two questions the platform requires of a
      servable pipeline — which socket receives the query, and which socket is the main output — and
      only for whichever of the two inference did not already answer.
    - ``"query"`` (``run`` with a query): asks the single question needed to route the query onto a
      socket, and only when inference did not already answer it.
    - ``"warn"`` (``validate``, ``--dry-run``): never prompts. Neither serves nor queries the pipeline,
      so the inferred mapping is used as-is and unmapped mandatory sockets are only warned about.

    Off a TTY no mode prompts: the mappings come back unchanged with the same warning, so CI never blocks.

    :param skip_validation: When True (``--skip-io-validation``), skip all prompting and mandatory-input
        enforcement and return the current mappings.
    :param mode: ``"review"``, ``"serve"``, ``"query"``, or ``"warn"`` (see above).
    :param save_path: When set (review mode), offer to save the confirmed mapping to this io-config
        file so future deploys pick it up automatically.
    """
    spec = PLATFORM_SERVING_SPEC
    inputs = {key: list(sockets) for key, sockets in current_inputs.items()}
    outputs = dict(current_outputs)
    if skip_validation:
        return inputs, outputs

    if mode == "query" and not extraction.available_inputs:
        # No live sockets to offer (a pipeline YAML), so nothing to ask. Say so when the query would be
        # dropped, instead of letting it vanish.
        if not (inputs.get("query") or inputs.get("messages")):
            typer.echo(
                "Warning: --query is not routed anywhere: the pipeline maps no 'query' or 'messages' input. "
                "Add one under 'inputs:' or pass the value with --set/--inputs."
            )
        mode = "warn"

    if mode == "warn" or not _stdin_is_tty():
        _warn_unmapped_mandatory(extraction, inputs)
        return inputs, outputs

    if mode in ("query", "serve"):
        inputs = _ensure_query_input(extraction, inputs)
        if mode == "serve":
            outputs = _ensure_output(extraction, outputs)
        _warn_unmapped_mandatory(extraction, inputs)
        return inputs, outputs

    inputs, outputs = _review_io_mapping(spec, extraction, inputs, outputs)

    # Any mandatory socket still unmapped would crash the pipeline at query time — map each one. Only
    # worth insisting on here: in review mode the mapping is about to be served to a chat UI.
    for socket in unmapped_mandatory_inputs(extraction.mandatory_inputs, inputs):
        key = _select_input_key_for_socket(socket)
        if socket not in inputs.setdefault(key, []):
            inputs[key].append(socket)
        typer.echo(f"  Mapped mandatory input '{socket}' to '{key}'.")

    if save_path is not None:
        _offer_io_config_save(spec, save_path, inputs, outputs)

    return inputs, outputs


def _warn_unmapped_mandatory(extraction: ExtractionBundle, inputs: dict) -> None:
    """Warn (never prompt) about mandatory pipeline inputs no platform input routes to."""
    unmapped = unmapped_mandatory_inputs(extraction.mandatory_inputs, inputs)
    if unmapped:
        typer.echo(f"Warning: {unmapped_mandatory_warning(unmapped)}")


def _ensure_query_input(extraction: ExtractionBundle, inputs: dict) -> dict:
    """Make sure a query can be routed somewhere, asking at most one question.

    A query reaches the pipeline only through this mapping: the sockets under the ``query`` key get the
    raw text, and those under ``messages`` get it wrapped as a user ``ChatMessage``. Both the sandbox
    (:func:`build_run_inputs`) and the platform's own runtime drop the query silently when neither key is
    mapped, so one of them has to exist. Silent when inference already produced one.
    """
    if inputs.get("query") or inputs.get("messages"):
        return inputs

    options = socket_options(extraction.available_inputs)
    socket = _select_socket(options, "\nWhich socket receives the query?", required=False)
    if not isinstance(socket, str):
        return inputs

    # A List[ChatMessage] socket needs the query wrapped as a chat message, which is what the 'messages'
    # key does; everything else takes the raw string under 'query'.
    chosen = next((option for option in options if option.path == socket), None)
    key = "messages" if _mentions(chosen, "ChatMessage") else "query"
    inputs.setdefault(key, []).append(socket)
    typer.echo(f"  Mapped '{key}' to '{socket}'.")
    return inputs


def _ensure_output(extraction: ExtractionBundle, outputs: dict) -> dict:
    """Make sure at least one output is mapped, asking at most one question.

    The platform rejects a query pipeline with no outputs at all ("A query pipeline needs at least one
    output"), and an unmapped output means the served result comes back empty. One is enough, so this is
    silent whenever inference produced any. The key is picked from the socket's type, matching how
    ``infer_outputs`` reads socket names.
    """
    if outputs:
        return outputs

    options = socket_options(extraction.available_outputs)
    socket = _select_socket(options, "\nWhich socket is the main output?", required=False)
    if not isinstance(socket, str):
        return outputs

    chosen = next((option for option in options if option.path == socket), None)
    if _mentions(chosen, "ChatMessage"):
        key = "messages"
    elif _mentions(chosen, "Document"):
        key = "documents"
    else:
        key = "answers"
    outputs[key] = socket
    typer.echo(f"  Mapped '{key}' to '{socket}'.")
    return outputs


def _mentions(option: Optional[SocketOption], type_name: str) -> bool:
    """Whether a socket's declared type mentions ``type_name`` (e.g. ``List[ChatMessage]``)."""
    return bool(option is not None and option.type_str and type_name in option.type_str)


def _review_io_mapping(
    spec: IntegrationIoSpec, extraction: ExtractionBundle, inputs: dict, outputs: dict
) -> Tuple[dict, dict]:
    """Show the resolved I/O mapping summary and let the user accept it or edit it key by key."""
    _echo_io_summary(spec, inputs, outputs)
    while True:
        choice = typer.prompt("Press Enter to accept, or 'e' to edit", default="accept", show_default=False)
        normalized = choice.strip().lower()
        if normalized in ("", "accept", "a", "y", "yes"):
            return inputs, outputs
        if normalized in ("e", "edit"):
            inputs, outputs = _edit_io_mapping(spec, extraction, inputs, outputs)
            _echo_io_summary(spec, inputs, outputs)
            continue
        typer.echo("  Press Enter to accept, or type 'e' to edit.")


def _echo_io_summary(spec: IntegrationIoSpec, inputs: dict, outputs: dict) -> None:
    """Print the I/O mapping summary: every platform key, its mapped sockets, and its description."""
    width = max(len(key.name) for key in (*spec.inputs, *spec.outputs))
    typer.echo("\nI/O mapping (how the platform talks to your pipeline):")
    typer.echo("\n  Inputs")
    for key in spec.inputs:
        sockets = inputs.get(key.name) or []
        mapped = ", ".join(sockets) if sockets else "(not mapped)"
        typer.echo(f"    {key.name:<{width}}  →  {mapped}")
        typer.echo(f"    {'':<{width}}     {key.description} ({key.type_hint})")
    typer.echo("\n  Outputs")
    for key in spec.outputs:
        socket = outputs.get(key.name)
        typer.echo(f"    {key.name:<{width}}  →  {socket or '(not mapped)'}")
        typer.echo(f"    {'':<{width}}     {key.description} ({key.type_hint})")
    typer.echo("")


def _edit_io_mapping(
    spec: IntegrationIoSpec, extraction: ExtractionBundle, inputs: dict, outputs: dict
) -> Tuple[dict, dict]:
    """Walk every platform key, letting the user remap, keep, or unmap it."""
    input_options = socket_options(extraction.available_inputs)
    output_options = socket_options(extraction.available_outputs)
    for key in spec.inputs:
        current = inputs.get(key.name) or []
        choice = _select_socket(
            input_options,
            f"{key.name} — {key.description} ({key.type_hint})",
            required=False,
            current=current,
        )
        if choice is _KEEP_CURRENT:
            continue
        if choice is None:
            inputs.pop(key.name, None)
        else:
            inputs[key.name] = [choice]
    for key in spec.outputs:
        current_socket = outputs.get(key.name)
        choice = _select_socket(
            output_options,
            f"{key.name} — {key.description} ({key.type_hint})",
            required=False,
            current=[current_socket] if current_socket else [],
        )
        if choice is _KEEP_CURRENT:
            continue
        if choice is None:
            outputs.pop(key.name, None)
        else:
            outputs[key.name] = choice
    return inputs, outputs


def _offer_io_config_save(spec: IntegrationIoSpec, save_path: Path, inputs: dict, outputs: dict) -> None:
    """Offer to persist the confirmed mapping as an io-config file next to the pipeline."""
    if not typer.confirm(
        f"Save this mapping to {save_path.name} so future deploys use it automatically?", default=True
    ):
        return
    try:
        save_path.write_text(render_io_config(spec, inputs, outputs), encoding="utf-8")
    except OSError as err:
        typer.echo(f"Could not write {save_path}: {err}")
        return
    typer.echo(f"Saved {save_path}. Edit it freely, or delete it to map interactively again.")


def _collect_env_vars(env: List[str], env_file: Optional[Path]) -> Dict[str, str]:
    """Merge --env-file and --env into the service secrets to set; --env wins.

    :param env: ``KEY=VALUE`` entries, or bare ``KEY`` entries read from the process environment.
    :param env_file: Optional dotenv file.
    :raises typer.BadParameter: If a bare ``KEY`` is not set in the environment.
    :return: Secret name to value.
    """
    env_vars: Dict[str, str] = {}
    if env_file is not None:
        for key, value in dotenv_values(env_file).items():
            if value is None:
                typer.echo(f"Skipping '{key}' in {env_file}: it has no value.", err=True)
            else:
                env_vars[key] = value
    for entry in env:
        key, sep, value = entry.partition("=")
        if not sep:
            # Bare KEY: read it from our own environment, which is how CI secrets arrive. A missing one
            # fails here rather than silently setting an empty secret.
            if key not in os.environ:
                raise typer.BadParameter(f"'{key}' is not set in the environment.", param_hint="--env")
            value = os.environ[key]
        env_vars[key] = value
    return env_vars


def _resolve_io_config_path(target: Path, io_config: Optional[Path]) -> Optional[Path]:
    """Pick the io-config file to use: an explicit ``--io-config`` wins, else ``<target>.io.yaml``.

    Announces the auto-detected file so a saved mapping never changes behavior silently.
    """
    if io_config is not None:
        return io_config
    candidate = Path(target).with_suffix(".io.yaml")
    if candidate.is_file():
        typer.echo(f"Using I/O mapping from {candidate} (pass --io-config to override, or delete the file to re-map).")
        return candidate
    return None


def _load_io_config(path: Path) -> IoConfig:
    """Load an explicit pipeline I/O mapping and the top-level pipeline settings from an io-config file.

    The file may contain optional ``inputs:``/``outputs:`` sections plus any of the settings in
    :data:`io_spec.PIPELINE_SETTINGS`. Input values may be a string or a list of strings (coerced to a
    list); output values are single ``"component.socket"`` strings. Absent sections come back as
    ``None`` (a section that is present but empty — e.g. fully commented out — also counts as absent).

    Keys beyond the ones the SDK knows are passed through to the pipeline config with a note, at both
    levels: an unknown key under ``inputs:``/``outputs:`` and an unknown top-level key alike. That is
    what lets a platform config key the SDK has never heard of be set from here without an SDK release;
    the alternative — dropping it silently — is how a setting written in good faith goes missing.

    :raises typer.Exit: On a missing/unreadable file, invalid YAML/JSON, or a bad shape.
    """
    from ruamel.yaml import YAML  # local import to keep CLI startup light
    from ruamel.yaml.error import YAMLError

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as err:
        typer.echo(f"Could not read --io-config file '{path}': {err}")
        raise typer.Exit(1)  # noqa: B904
    try:
        data = YAML(typ="safe").load(raw)
    except YAMLError as err:
        typer.echo(f"--io-config is not valid YAML/JSON: {err}")
        raise typer.Exit(1)  # noqa: B904
    if not isinstance(data, dict):
        typer.echo("--io-config must be a mapping with optional 'inputs' and 'outputs' sections.")
        raise typer.Exit(1)

    inputs: Optional[dict] = None
    outputs: Optional[dict] = None
    if data.get("inputs"):
        if not isinstance(data["inputs"], dict):
            typer.echo("--io-config 'inputs' must be a mapping of input keys to socket paths.")
            raise typer.Exit(1)
        inputs = {}
        for key, value in dict(data["inputs"]).items():
            sockets = [value] if isinstance(value, str) else value
            if not isinstance(sockets, list) or not all(isinstance(socket, str) for socket in sockets):
                typer.echo(f"--io-config 'inputs.{key}' must be a socket path or a list of socket paths.")
                raise typer.Exit(1)
            if key not in STANDARD_INPUT_KEYS:
                typer.echo(f"Note: '{key}' is not a standard platform input; passing it through as-is.")
            inputs[key] = sockets
    if data.get("outputs"):
        if not isinstance(data["outputs"], dict):
            typer.echo("--io-config 'outputs' must be a mapping of output keys to socket paths.")
            raise typer.Exit(1)
        outputs = {}
        for key, value in dict(data["outputs"]).items():
            if not isinstance(value, str):
                typer.echo(f"--io-config 'outputs.{key}' must be a single socket path string.")
                raise typer.Exit(1)
            if key not in STANDARD_OUTPUT_KEYS:
                typer.echo(f"Note: '{key}' is not a standard platform output; passing it through as-is.")
            outputs[key] = value

    output_type: Optional[str] = data.get("pipeline_output_type")
    if output_type is not None:
        valid = [item.value for item in PipelineOutputType]
        if output_type not in valid:
            typer.echo(f"--io-config 'pipeline_output_type' must be one of: {', '.join(valid)}.")
            raise typer.Exit(1)

    session_storage: Optional[bool] = data.get("session_storage")
    # Rejected rather than coerced: YAML turns an unquoted `yes`/`on` into a bool already, so anything
    # left over is a string or a number the author did not mean to write here.
    if session_storage is not None and not isinstance(session_storage, bool):
        typer.echo("--io-config 'session_storage' must be true or false.")
        raise typer.Exit(1)

    # A present-but-empty `dependencies:` is absent, but an explicit `[]` is not: it means "install no
    # pins", which suppresses the haystack-ai pin the extractor reads off the loading interpreter.
    dependencies: Optional[List[str]] = data.get("dependencies")
    if dependencies is not None and (
        not isinstance(dependencies, list) or not all(isinstance(pin, str) for pin in dependencies)
    ):
        typer.echo("--io-config 'dependencies' must be a list of pip requirement strings.")
        raise typer.Exit(1)

    # Read after `dependencies` on purpose: the key is only accepted on a revision pinned to
    # haystack-ai 3.x. Below that the pipeline class is what carries async execution (`AsyncPipeline`
    # vs `Pipeline`) and the extractor infers it from the instance, so a second source for the same
    # property is refused rather than silently losing to the first. An unpinned file counts as 2.x —
    # the auto-detected pin comes off whichever interpreter loaded the pipeline, not necessarily the
    # one the revision installs.
    async_enabled: Optional[bool] = data.get("async_enabled")
    if async_enabled is not None:
        if not isinstance(async_enabled, bool):
            typer.echo("--io-config 'async_enabled' must be true or false.")
            raise typer.Exit(1)
        if not pins_haystack_3_or_later(dependencies):
            typer.echo(
                "--io-config 'async_enabled' needs a 'dependencies' pin of haystack-ai==3.0 or later. "
                "On earlier versions, build the pipeline as an AsyncPipeline instead — the class "
                "carries it and this key is not read."
            )
            raise typer.Exit(1)

    known = {"inputs", "outputs"} | KNOWN_SETTING_KEYS
    extra = {key: value for key, value in data.items() if key not in known}
    # Validated before the notes, so a rejected key is never also announced as passed through.
    try:
        validate_extra_root_keys(extra)
    except PipelineTransformError as err:
        typer.echo(f"--io-config: {err}")
        raise typer.Exit(1)  # noqa: B904
    for key in sorted(extra):
        typer.echo(f"Note: '{key}' is not a setting this SDK knows; passing it through to the config as-is.")

    settings = PipelineSettings(
        pipeline_output_type=output_type,
        session_storage=session_storage,
        async_enabled=async_enabled,
        dependencies=dependencies,
        extra=extra,
    )
    return IoConfig(inputs, outputs, settings)


def _socket_menu_label(option: Union[str, SocketOption]) -> str:
    """Render one menu entry: the socket path plus its type and mandatory flag when known."""
    if isinstance(option, str):
        return option
    details = [detail for detail in (option.type_str, "mandatory" if option.is_mandatory else None) if detail]
    return f"{option.path} ({', '.join(details)})" if details else option.path


def _select_socket(
    options: Sequence[Union[str, SocketOption]],
    prompt: str,
    *,
    required: bool,
    current: Optional[List[str]] = None,
) -> Any:
    """Prompt the user to pick one socket from a numbered menu.

    :param options: The available sockets (plain paths or :class:`SocketOption` with display metadata).
    :param prompt: The question to show above the menu.
    :param required: If True the user must pick one; if False a ``0`` unmaps/skips (returns None).
    :param current: The currently mapped socket path(s), marked in the menu. When set, Enter keeps
        them and :data:`_KEEP_CURRENT` is returned.
    :return: The chosen socket path; None if skipped/unmapped; :data:`_KEEP_CURRENT` if kept.
    """
    if not options:
        return _KEEP_CURRENT if current else None
    values = [option if isinstance(option, str) else option.path for option in options]
    typer.echo(prompt)
    for index, option in enumerate(options, start=1):
        marker = "   [current]" if current and values[index - 1] in current else ""
        typer.echo(f"  {index}. {_socket_menu_label(option)}{marker}")
    if not required:
        typer.echo("  0. not mapped")
    if current:
        default = "keep"
        hint = "enter a number, Enter keeps current" if required else "enter a number, 0 to unmap, Enter keeps current"
    else:
        default = "1" if required else "0"
        hint = "enter a number" if required else "enter a number, or 0 to skip"
    while True:
        choice = typer.prompt(f"  Choice ({hint})", default=default, show_default=False)
        if current and choice.strip().lower() in ("", "keep"):
            return _KEEP_CURRENT
        try:
            number = int(choice)
        except ValueError:
            typer.echo("  Please enter a number.")
            continue
        if number == 0 and not required:
            return None
        if 1 <= number <= len(values):
            return values[number - 1]
        typer.echo("  Out of range.")


def _select_input_key_for_socket(socket: str) -> str:
    """Ask which platform input should feed an otherwise-unmapped mandatory socket.

    Returns the chosen input key (one of the standard inputs); defaults to ``"query"`` since the
    Playground's chat box sends the user text under ``query``.
    """
    typer.echo(
        f"Mandatory input '{socket}' is not mapped to any platform input; "
        "the pipeline would fail at query time without it."
    )
    choice = _select_socket(list(STANDARD_INPUT_KEYS), f"  Which input feeds '{socket}'?", required=True)
    return choice if isinstance(choice, str) else "query"


@cli_app.command()
def service_status(
    service_name: str,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
) -> None:
    """Show the current status of a service deployment.

    :param service_name: Name of the service deployment.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Workspace of the service. Uses the workspace from the .ENV file by default.

    Example:
    `haystack-enterprise service-status my-service`
    """
    client = DeploymentClient(api_key=api_key, api_url=api_url, workspace_name=workspace_name)
    try:
        deployment = client.get_service_status(service_name)
    except ServiceNotFoundError as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904
    typer.echo(
        json.dumps(
            {
                "name": deployment.name,
                "deployment_id": str(deployment.deployment_id),
                "status": deployment.status.value,
                "deployment_mode": deployment.deployment_mode.value,
                "service_level": deployment.service_level.value,
                "active_revision_id": str(deployment.active_revision_id) if deployment.active_revision_id else None,
                "pending_revision_id": (
                    str(deployment.pending_revision_id) if deployment.pending_revision_id else None
                ),
                "tags": deployment.tags,
            },
            indent=4,
        )
    )


@cli_app.command(hidden=True)
def verify_candidate(  # pylint: disable=too-many-arguments,too-many-locals
    target: Path,
    service_name: str,
    candidate_id: UUID,
    goal: UUID = typer.Option(..., "--goal", help="Id of the service's AI Operator goal."),
    run: UUID = typer.Option(..., "--run", help="Id of the run that proposed the candidate."),
    before: Path = typer.Option(
        ...,
        "--before",
        exists=True,
        dir_okay=False,
        help="Pipeline YAML rendered before the edit by deploy --dry-run, with the same --entrypoint, --python "
        "and --io-config as this command.",
    ),
    other_target: bool = typer.Option(
        False, "--other-target", help="TARGET renders another service than the candidate's, with its own values."
    ),
    output: Optional[Path] = None,
    entrypoint: Optional[str] = None,
    python: Optional[str] = None,
    io_config: Optional[Path] = None,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
) -> None:
    """Check that an edit makes exactly an AI Operator candidate's change, before opening a pull request.

    Internal: the AI Operator workflow in a service's repository calls this; it is hidden from --help.

    On a service deployed from git, accepting an AI Operator candidate puts nothing live: the change has to
    land in the repository and reach the service with its release. This renders TARGET as it is now (with
    the edit), and has the platform compare it with --before (the same file rendered without the edit) and
    with the candidate, loading each with the service's secrets. It passes when the edit:

    - changes only the paths in the candidate's patch (otherwise they are listed as extra),
    - sets them to the candidate's values (otherwise missing),
    - and the repository has not changed those paths since the commit the patch was made against
      (otherwise conflicting: the candidate was measured without that change, so a person combines them).

    When the repository renders the same pipeline for other services (other regions or environments), check
    each of them with --other-target: only extra changes are checked there, since their values are their own.

    Render --before with the same --entrypoint, --python and --io-config as this command: a mismatch cannot be
    detected and shows up as extra paths. Services built as code (a directory TARGET) are not supported yet.

    Exit code 0 when the edit passes, 1 when it does not or the check could not run. Nothing is stored.

    :param target: Path to the Python file or platform pipeline YAML that defines the pipeline, with the edit.
    :param service_name: Name of the service the candidate was accepted on.
    :param candidate_id: Id of the candidate.
    :param goal: Id of the service's AI Operator goal.
    :param run: Id of the run that proposed the candidate.
    :param before: The pipeline YAML rendered from TARGET before the edit, with
        `haystack-enterprise deploy TARGET SERVICE --dry-run --output before.yaml`.
    :param other_target: TARGET renders another service the repository deploys the same pipeline to.
    :param output: Write the result as JSON to this file as well.
    :param entrypoint: Name of the pipeline instance or factory when the file defines more than one.
    :param python: Path to the Python interpreter used to load your pipeline.
    :param io_config: Path to the io-config file. Defaults to `<target>.io.yaml` next to the pipeline file.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Workspace of the service. Uses the workspace from the .ENV file by default.

    Example:
    `haystack-enterprise deploy pipeline.py my-service --dry-run --output before.yaml`
    (edit the pipeline)
    `haystack-enterprise verify-candidate pipeline.py my-service CANDIDATE --goal GOAL --run RUN --before before.yaml`
    """
    target = target.resolve()
    if target.is_dir():
        typer.echo("verify-candidate does not support services built as code (a directory TARGET) yet.")
        raise typer.Exit(1)
    try:
        before_yaml = before.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        typer.echo(f"Could not read --before '{before}' as pipeline YAML: {err}")
        raise typer.Exit(1)  # noqa: B904
    io_config_path = _resolve_io_config_path(target, io_config)
    io_cfg = _load_io_config(io_config_path) if io_config_path is not None else IoConfig()
    # Never prompts: the I/O mapping must match the one --before was rendered with.
    io_resolver = functools.partial(_resolve_io_interactive, skip_validation=False, mode="warn")
    after_yaml = _render_yaml(target, entrypoint, python, io_cfg, io_resolver)

    client = DeploymentClient(api_key=api_key, api_url=api_url, workspace_name=workspace_name)
    try:
        check = client.verify_candidate(
            service_name,
            goal_id=goal,
            run_id=run,
            candidate_id=candidate_id,
            before_config_yaml=before_yaml,
            after_config_yaml=after_yaml,
            own_target=not other_target,
        )
    except (ServiceNotFoundError, FailedToSetServiceSecretError, FailedToVerifyCandidateError) as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904
    except httpx.HTTPError as err:
        typer.echo(f"Could not reach the platform to check the edit: {err!r}")
        raise typer.Exit(1)  # noqa: B904

    result = dataclasses.asdict(check)
    if output is not None:
        output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    typer.echo(_describe_check(check))
    if not check.ok:
        raise typer.Exit(1)


def _describe_check(check: CandidateCheck) -> str:
    """The check's result for a person: a verdict, then each list of paths that failed it."""
    if check.ok:
        return "The edit makes exactly the candidate's change."
    lines = ["The edit does not make exactly the candidate's change."]
    for label, pointers in (
        ("Missing: the candidate's value is not set at", check.missing),
        ("Extra: the edit also changes", check.extra),
        ("Conflicting: the repository changed since the patch's commit, at", check.conflicting),
    ):
        if pointers:
            lines.append(label)
            lines.extend(f"  {pointer}" for pointer in pointers)
    return "\n".join(lines)


@cli_app.command()
def invoke(
    service_name: str,
    query: Optional[str] = typer.Option(None, help="Send a user message to the service's chat completions."),
    inputs: Optional[str] = typer.Option(
        None,
        help="JSON body for the service's /run endpoint (run_api of a PipelineWrapper), or '@path' to a JSON file.",
    ),
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
) -> None:
    """Call a deployed service and print its answer.

    :param service_name: Name of the service deployment.
    :param query: User message, sent to chat completions (run_chat_completion of a PipelineWrapper).
    :param inputs: JSON body for /run, the keyword arguments of a PipelineWrapper's run_api.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Workspace of the service. Uses the workspace from the .ENV file by default.

    Example:
    `haystack-enterprise invoke my-service --query "What is Haystack?"`
    `haystack-enterprise invoke my-function --inputs '{"name": "Ada"}'`
    """
    if (query is None) == (inputs is None):
        typer.echo("Pass exactly one of --query or --inputs.")
        raise typer.Exit(2)
    client = DeploymentClient(api_key=api_key, api_url=api_url, workspace_name=workspace_name)
    try:
        answer = client.invoke(service_name, payload=_parse_inputs_option(inputs), query=query)
    except (ServiceNotFoundError, FailedToInvokeDeploymentError) as err:
        typer.echo(str(err), err=True)
        raise typer.Exit(1)  # noqa: B904
    typer.echo(answer if isinstance(answer, str) else json.dumps(answer, indent=2))


@cli_app.command()
def tag_add(
    service_name: str,
    tag_name: str,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
) -> None:
    """Add a tag to a service deployment, independent of deploy/create.

    :param service_name: Name of the service deployment.
    :param tag_name: Tag name (1-50 chars; letters, digits, spaces, underscores, hyphens).
        Rejected as a duplicate case-insensitively, and past the third tag on one service.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Workspace of the service. Uses the workspace from the .ENV file by default.

    Example:
    `haystack-enterprise tag-add my-service hackathon`
    """
    client = DeploymentClient(api_key=api_key, api_url=api_url, workspace_name=workspace_name)
    try:
        tags = client.add_tag(service_name, tag_name)
    except (ServiceNotFoundError, FailedToTagDeploymentError) as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904
    typer.echo(f"Tags on '{service_name}': {', '.join(tags) or '(none)'}")


@cli_app.command()
def tag_remove(
    service_name: str,
    tag_name: str,
    api_key: Optional[str] = None,
    api_url: Optional[str] = None,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
) -> None:
    """Remove a tag from a service deployment. Matching is case-insensitive.

    :param service_name: Name of the service deployment.
    :param tag_name: Tag name to remove.
    :param api_key: deepset API key to use for authentication.
    :param api_url: API URL to use for authentication.
    :param workspace_name: Workspace of the service. Uses the workspace from the .ENV file by default.

    Example:
    `haystack-enterprise tag-remove my-service hackathon`
    """
    client = DeploymentClient(api_key=api_key, api_url=api_url, workspace_name=workspace_name)
    try:
        tags = client.remove_tag(service_name, tag_name)
    except (ServiceNotFoundError, FailedToTagDeploymentError) as err:
        typer.echo(str(err))
        raise typer.Exit(1)  # noqa: B904
    typer.echo(f"Tags on '{service_name}': {', '.join(tags) or '(none)'}")


def version_callback(value: bool) -> None:
    """Show the SDK version and exit.

    :param value: Value of the version option.

    Example:
    `haystack-enterprise --version`
    """
    if value:
        typer.echo(f"Haystack Enterprise SDK version: {__version__}")
        raise typer.Exit()


@cli_app.callback()
def main(
    _: Optional[bool] = typer.Option(
        None,
        "--version",
        callback=version_callback,
        is_eager=True,
        help="Show the SDK version and exit.",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Show INFO/DEBUG logs from the SDK. By default only warnings and errors are shown.",
    ),
) -> None:  # noqa
    """The CLI for the Haystack Enterprise SDK.

    This documentation uses Python type hints to provide information about the arguments and return values.
    Typer turns these type hints into a CLI interface. To see how these arguments are used in the CLI, check the
    Typer documentation: https://typer.tiangolo.com/tutorial/arguments/optional or run
    `haystack-enterprise <command> --help` to see the arguments for a specific command.

    Boolean values are converted to `-no-<variable>` or `-<variable>` flags in the CLI. For example, to disable
    the progress bar, use `--no-show-progress`.

    Lists can be passed by using the same flag multiple times. For example, to scan only `.txt` and `.pdf` files,
    when uploading use `--use-type .txt --use-type .pdf`.

    Pass `--verbose` (or `-v`) to any command to see the SDK's INFO/DEBUG logs.
    """
    _configure_cli_logging(verbose)


VERSION_CHECK_PATH = ENV_FILE_PATH.parent / "version_check.json"
_VERSION_CHECK_INTERVAL_S = 24 * 60 * 60
_PYPI_URL = "https://pypi.org/pypi/haystack-enterprise-sdk/json"


def _latest_version() -> Optional[str]:
    """The latest release on PyPI, cached for a day; ``None`` if it cannot be determined.

    :return: The latest version string, or ``None``.
    """
    try:
        cached = json.loads(VERSION_CHECK_PATH.read_text(encoding="utf-8"))
        if time.time() - cached["checked_at"] < _VERSION_CHECK_INTERVAL_S:
            return str(cached["latest"])
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    try:
        latest = str(httpx.get(_PYPI_URL, timeout=1).raise_for_status().json()["info"]["version"])
        _write_private_file(VERSION_CHECK_PATH, json.dumps({"checked_at": time.time(), "latest": latest}))
        return latest
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def _maybe_print_update_hint() -> None:
    """Print a hint on stderr when a newer release is on PyPI.

    Skipped in CI, off a TTY, when ``HAYSTACK_ENTERPRISE_NO_UPDATE_CHECK`` is set, and after ``upgrade``
    (this process still carries the old version). Never raises.
    """
    if (
        not animations_enabled()
        or not _stderr_is_tty()
        or os.environ.get("HAYSTACK_ENTERPRISE_NO_UPDATE_CHECK")
        or "upgrade" in sys.argv[1:]
    ):
        return
    latest = _latest_version()
    try:
        if latest is None or tuple(map(int, latest.split("."))) <= tuple(map(int, __version__.split("."))):
            return
    except ValueError:  # a pre-release or dev version on either side: don't guess
        return
    typer.echo(
        f"A new version of haystack-enterprise-sdk is available: {__version__} -> {latest}. "
        "Run: haystack-enterprise upgrade",
        err=True,
    )


@cli_app.command()
def upgrade() -> None:
    """Upgrade the CLI to the latest release, the same way it was installed.

    A `uv tool install` (the installer's and README's way) is upgraded in place, keeping its extras.
    Any other install is left alone and the command to upgrade it is printed instead.

    Example:
    `haystack-enterprise upgrade`
    """
    # `uv tool install` puts the environment at .../uv/tools/<name>.
    prefix = Path(sys.prefix)
    if prefix.parent.name == "tools" and prefix.parent.parent.name == "uv" and shutil.which("uv"):
        # uv reports the result itself: "Updated ... v1.0.2 -> v1.1.0" or "Nothing to upgrade".
        completed = subprocess.run(["uv", "tool", "upgrade", "haystack-enterprise-sdk"], check=False)  # noqa: S603, S607
        raise typer.Exit(code=completed.returncode)
    typer.echo("To upgrade, run: pip install -U haystack-enterprise-sdk")


def run_packaged() -> None:
    """Run the packaged CLI.

    This is the console-script entrypoint (``haystack-enterprise``) declared in ``pyproject.toml``;
    it is not a subcommand. It runs the Typer app and turns API errors into a clean exit, then hints at
    an available upgrade. Pushes made from here are recorded as coming from the CLI rather than the SDK.
    """
    deployment_service.CLIENT_NAME = "Haystack Enterprise CLI"
    # Verify TLS against the OS trust store instead of certifi, so CAs installed by corporate
    # TLS-inspecting proxies (common on Windows) are trusted. CLI only: the library leaves `ssl` alone.
    truststore.inject_into_ssl()
    try:
        cli_app()
    except HaystackEnterpriseAPIError as err:
        typer.echo(str(err))
        sys.exit(1)
    finally:
        if not isinstance(sys.exc_info()[1], KeyboardInterrupt):
            _maybe_print_update_hint()


if __name__ == "__main__":
    run_packaged()
