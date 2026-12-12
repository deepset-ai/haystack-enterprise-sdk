# CLI reference

Every command, with the flags you are most likely to reach for. Run `haystack-enterprise <command>
--help` for the exhaustive list and the current defaults.

> If `haystack-enterprise` is not on your PATH — most often on Windows — replace it with
> `python -m haystack_enterprise_sdk.cli` in every example below. See [Install](../get-started/install.md).

Three flags are accepted by nearly every command: `--api-key`, `--api-url` and `--workspace-name`. They
override whatever [Configuration](../get-started/configuration.md) resolved.

`--verbose` / `-v` turns on the SDK's INFO and DEBUG logs. It is a global option, so it goes *before*
the command name — `haystack-enterprise --verbose upload ./my-files` works,
`haystack-enterprise upload --verbose ./my-files` is rejected.

## Commands at a glance

| Command | What it does |
| --- | --- |
| [`login`](#login) | Store your API key, API URL and default workspace. |
| [`logout`](#logout) | Delete the stored configuration. |
| [`whoami`](#whoami) | Check that your credentials work, without prompting. |
| [`upload`](#upload) | Upload a file or folder to a workspace. |
| [`download`](#download) | Download files from a workspace. |
| [`list-files`](#list-files) | List files in a workspace. |
| [`list-upload-sessions`](#list-upload-sessions) | List upload sessions, including closed ones. |
| [`get-upload-session`](#get-upload-session) | Show one upload session's status. |
| [`validate`](#validate) | Check that a local pipeline is deployable. |
| [`run`](#run) | Run a local pipeline in the platform sandbox. |
| [`deploy`](#deploy) | Push a local pipeline as a new revision of a service, creating the service if it does not exist. |
| [`service-status`](#service-status) | Show a service deployment's status. |
| [`verify-candidate`](#verify-candidate) | Check that an edit makes exactly an AI Operator candidate's change. |

There is also a top-level `--version`, which prints the installed SDK version and exits, and
`--verbose`, described above.

## Authentication

### `login`

Prints a link and a code. Open the link in a browser on any device, log in (with your company's SSO if it
uses one), confirm the code, and allow the CLI access. Nothing has to reach back to your machine, so this
works over SSH, VPNs, and in containers. The CLI then gets an OAuth session that refreshes itself, stored in
`~/.haystack-enterprise/credentials.json` (readable only by you). If you belong to several organizations,
it asks which one to use, then which default workspace.

On platforms that don't offer OAuth login yet, the CLI opens the browser on this machine, which shows an **Authorize** page instead. It creates
an API key named after your machine, which the CLI writes to `~/.haystack-enterprise/.env`. You can revoke
it under **Settings → API Keys**.

```shell
haystack-enterprise login
```

| Option | Description |
| --- | --- |
| `--no-device` | Log in through a browser on this machine instead of with a code. It opens the browser and waits for a redirect to `127.0.0.1`. |
| `--no-browser` | Prompt for the API key and workspace instead. |
| `--api-key`, `--workspace-name` | Write these values directly, with no browser and no prompts. Useful in CI. |
| `--api-url` | Base API URL. Defaults to `https://api.cloud.deepset.ai`. |
| `--ui-url` | Platform UI to open. By default it's derived from the API URL by dropping the `api.` host prefix. |

### `logout`

Revokes the OAuth session and deletes the stored credentials and `.env` file.

```shell
haystack-enterprise logout
```

### `whoami`

Checks the stored credentials with one read-only request and prints the API URL, whether an API key or a
login session is used, and the default workspace. It never prompts, so it's safe in scripts and for
agents. Exits with 1 if you're not logged in or the platform rejects the credentials.

```shell
haystack-enterprise whoami
```

## Files

### `upload`

```shell
haystack-enterprise upload ./my-files
```

| Flag | Effect |
| --- | --- |
| `--recursive` | Include subfolders. Off by default. |
| `--use-type` | Which file extensions to upload. Repeat per type. Defaults to `.txt` and `.pdf`. |
| `--write-mode` | `KEEP` (default), `OVERWRITE` or `FAIL` when a name already exists. |
| `--blocking` / `--no-blocking` | Wait until the files appear in the platform. On by default. |
| `--timeout-s` | How long to wait when blocking. |
| `--show-progress` / `--no-show-progress` | Progress bar. On by default. |
| `--enable-parallel-processing` | Upload in parallel. |

See [Upload files](../guides/upload-files.md) for the concepts.

### `download`

```shell
haystack-enterprise download --workspace-name my-workspace
```

| Flag | Effect |
| --- | --- |
| `--file-dir` | Where to write the files locally. |
| `--name` | Only files whose name matches. |
| `--odata-filter` | Only files matching an OData metadata filter. |
| `--include-meta` | Also download each file's metadata. |
| `--batch-size` | Files fetched per request. |

### `list-files`

```shell
haystack-enterprise list-files
haystack-enterprise list-files --name "report.pdf"
haystack-enterprise list-files --odata-filter "key eq 'value'"
```

| Flag | Effect |
| --- | --- |
| `--name` | Filter by file name. |
| `--odata-filter` | Filter by metadata, OData syntax. |
| `--batch-size` | Files fetched per request. |

### `list-upload-sessions`

Every session for the workspace, closed ones included.

```shell
haystack-enterprise list-upload-sessions
haystack-enterprise list-upload-sessions --is-expired
```

### `get-upload-session`

One session's status, by ID.

```shell
haystack-enterprise get-upload-session <session-id>
```

## Pipelines

All three pipeline commands take the path to a local Python file as their first argument, and share
`--entrypoint` (which pipeline in the file), `--python` (which interpreter loads it), `--io-config` and
`--skip-io-validation`.

The first argument can also be a platform pipeline YAML (`.yaml` / `.yml`). It is sent as-is, with no
interpreter involved, so `--entrypoint` and `--python` are ignored. See
[Working from YAML](../guides/deploy-a-pipeline.md#working-from-yaml).

### `validate`

```shell
haystack-enterprise validate pipeline.py
```

Transforms the pipeline and asks the platform to check the result, without deploying. Exits non-zero on
blocking errors.

### `run`

```shell
haystack-enterprise run pipeline.py --query "What is deepset?"
```

| Flag | Effect |
| --- | --- |
| `--query` | Text routed to the sockets mapped to the `query` input. |
| `--inputs` | Explicit run inputs as JSON, literal or `@file.json`. Wins over `--query`. |
| `--set` | Set a single input value, e.g. `--set token=abc` or `--set prompt=@file.md`. |
| `--include-outputs-from` | Limit results to specific components. Repeatable. |
| `--output` | Write the result JSON to a file. |
| `--retries` | Retries for transient failures. Default 2; `0` disables. |

### `deploy`

```shell
haystack-enterprise deploy pipeline.py my-service
```

There is no separate `create` command. `deploy` creates the service the first time you use a name, and
every run, including the first, pushes and activates a new revision of that service. See
[Services and revisions](../guides/deploy-a-pipeline.md#services-and-revisions-what-deploy-does) for what
exists on the platform after each step.

| Flag | Effect |
| --- | --- |
| `--managed` | Create a provisioned service rather than serverless. Required for any sizing flag. Only valid when the service is created. |
| `--service-level`, `--cpu`, `--memory`, `--gpu`, `--min-replicas`, `--max-replicas`, `--idle-timeout` | Sizing. Managed services only. |
| `--create` / `--no-create` | Fail if the service already exists / does not exist yet. Without either flag, `deploy` reuses the service or creates it. |
| `--comment`, `-m` | Revision comment. Auto-generated from git when omitted. |
| `--skip-activation` | Push the revision without rolling it out. |
| `--skip-validation` | Skip the pre-deploy check. |
| `--dry-run`, `--output` | Print or save the transformed YAML without deploying. Needs no credentials. |
| `--env`, `--env-file` | Set service secrets: `KEY=VALUE`, a bare `KEY` read from your environment, or a dotenv file. |
| `--share`, `--share-expiration-days`, `--share-login-required` | Create a shareable chat UI link. |

See [Deploy a pipeline](../guides/deploy-a-pipeline.md) for the full flow.

### `service-status`

```shell
haystack-enterprise service-status my-service
```

### `verify-candidate`

On a service deployed from git, accepting an AI Operator candidate puts nothing live: the change has to land
in the repository and reach the service with its release. Before you open the pull request, check the edit.
Render the pipeline before you change it, make the edit, then compare:

```shell
haystack-enterprise deploy pipeline.py my-service --dry-run --output before.yaml
# make the edit
haystack-enterprise verify-candidate pipeline.py my-service CANDIDATE_ID --goal GOAL_ID --run RUN_ID --before before.yaml
```

The platform loads both renders and the candidate with the service's secrets. The check passes (exit code 0)
when the edit changes only the paths in the candidate's patch, sets them to the candidate's values, and the
repository has not changed those paths since the commit the patch was made against. Otherwise it lists the
paths that are missing, extra or conflicting, and exits 1. `--output result.json` writes the same as JSON.

If the repository renders the same pipeline for other services (for example, other regions), check each of
them with `--other-target`: only extra changes count there, since their values are their own.

Render `before.yaml` with the same `--entrypoint`, `--python` and `--io-config` you pass to `verify-candidate`.
The command cannot detect a mismatch, and one shows up as extra paths. Services built as code (a directory
target) are not supported yet.

## Python API

The generated reference for the Python clients is under **API Docs** in the navigation.
