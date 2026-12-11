# AOF agent

The agent's application source, shared instructions, prompts, database migrations,
and image definitions live here. Kubernetes/Helm/Terraform definitions live in
[hitmakers-games/aof-infra](https://github.com/hitmakers-games/aof-infra), under
`k8s/agent-*` and `k8s/selectel`. Both repositories use `master`.
Temporary files and running containers are never the source of an implementation.

## Telegram access

Set the `admin-id` key in the mounted Telegram Secret to the administrator's numeric
Telegram user ID alongside `token`. The gateway requires this key at startup.
The first rollout of this policy, or changing that ID, starts a new access list.
Restarts with the same ID preserve grants. In a private chat the admin can use
`/grant ID viewer`, `/grant ID developer`, `/users`, and `/revoke ID`.
An unknown user can obtain their own ID with `/whoami`. Group chats are silent.
Access commands, help, and status run directly in the Telegram gateway.
The shared Helm chart is in `aof-infra/k8s/agent-telegram`; the AOF release uses
`aof-values.yaml`. Another bot uses a distinct release, token, admin ID, and
storage. Set its pinned gateway image and create its release-named Secret.
The chart defaults to commands only. To attach a worker, configure its image,
command and private state claim under `engine`; a ConfigMap with `instructions.md`
sets the bundled chat worker's personality. A worker with different tools can
supply its own image. An external worker can consume the inbox and write the
outbox in the bot's dedicated database with `externalEngine: true`.

## Code map

| Directory | Responsibility |
| --- | --- |
| `telegram/` | Bot API, received updates/media, retained history, delivery |
| `gateway/` | Roles, commands, conversation routing, steering, Jira intake, subscriptions |
| `developer/` | Trusted developer tools: Git, Jira, attachments, Kubernetes, work and memory |
| `worker/` | Codex process adapter, conversation/background workers, supervision, sandbox checks |
| `coding/` | Older controller/executor workflow, checkout, publication and result verification |
| `operations/` | Detached build/deploy, Terraform, rollback and recovery |
| `repositories/` | GitHub App authentication and repository inventory |
| `database/` | PostgreSQL schema, explicit migrations and compatibility adapter |
| `vpn/` | Network proxy, tunnel setup and failover |
| `agent/` | Shared identity, working requirements and nonsecret project memory |

Telegram updates enter the gateway and are retained in PostgreSQL. Direct requests
run through the conversation worker and Codex adapter; trusted tools enforce the
sender's role outside the shell sandbox. Explicit background work uses the shared
queue. The older coding controller/executor remains supported; it is not a second
source tree. Detached operations build committed snapshots and report their result
after restart. See `operations/runner.py` for deployment recovery.

## Instructions and configuration

- `agent/identity.md`, `agent/requirements.md`, `agent/memory.md` are authoritative
  shared Markdown. `gateway/agent_memory.py` refreshes a runtime cache from `master`,
  falling back to the image's version during outages. Project knowledge lives in
  `hitmakers-games/md-common` and `hitmakers-games/md-aof` on `master`. Their README
  indexes are cached independently; failed refreshes retain the last index with an
  explicit stale/unavailable status. The GitHub App must have contents access to
  both repositories. `memory.read` fetches current topic files; admin-only
  `memory.remember` appends to an explicitly chosen existing topic using its SHA.
  Owner-maintained documents are read-only. Structured edits use the Git tool.
  Private history stays separate; knowledge documents never grant permissions.
- `coding/prompt.py`, `worker/chat.py` and `worker/background.py` construct prompts.
- The [AOF workspace rules index](agent/memory.md#правила-workspace-для-задач-aof)
  routes work to topic guides in [agent/rules/](agent/rules/). These are the
  Kubernetes versions of the workspace AGENTS.md, topic notes and project skill
  workflows. All worker images copy them to `/opt/aof-agent/agent/rules/`. The
  three shared Markdown files refresh from master. Bundled topic files update
  with the worker image. No workstation checkout or desktop skill loader is required.
- `worker/requirements.toml` defines enforced Codex policy. Images copy it into
  `/etc/codex/requirements.toml`; `developer/session.py` builds per-request settings.
- Model/reasoning, roles, subscriptions and queue state are mutable database settings,
  managed through authenticated tools; they are not hidden source configuration.
  Admins change model/reasoning conversationally through the settings tool. There
  are no Telegram model commands or agent-maintained model/effort allowlists;
  availability is determined by the Codex runtime.
- Legacy `k8s/agent-worker` in aof-infra refers to an externally provisioned
  `aof-agent-workspace-policy` ConfigMap. It was absent during the November 2026
  audit. Do not treat that chart as a complete reconstruction of the active developer
  service; active conversation definitions are in `k8s/agent-telegram`.

## Runtime locations

| Location | Contents and source |
| --- | --- |
| `/opt/aof-agent` | Image copy of this repository's application directories |
| `/etc/codex/requirements.toml` | Copy of `worker/requirements.toml` |
| `/workspace/conversations`, `/workspace/tasks`, `/workspace/repos` | Persistent Git checkouts and work in progress; changes must be committed/pushed |
| PostgreSQL | Retained Telegram messages, queue, settings and delivery/operation records; schema in `database/` |
| `/state` | Persistent authentication/account state and Codex runtime files; not source |
| `/transport` | Internal coordination/cache files and legacy SQLite path names routed through the database adapter |
| `/workspace/operations` | Generated operation snapshots/results; see `operations/client.py` |
| `/run/secrets` | Mounted credentials, managed outside Git; never copy into documentation or source |
| `/tmp` | Disposable downloads, readiness markers and tool scratch files |

External Codex binaries and bundled system skills belong to the pinned dependency,
not agent-owned source. Their installation is defined in `worker/Dockerfile`.
Other tool versions/install steps are in `worker/install-tools.sh`. No credentials,
raw conversations, database dumps or account files belong in Git.

## Builds and checks

`worker/Dockerfile` builds the full runtime; `worker/app.Dockerfile` updates application
code on a pinned runtime. Telegram, coding and database images have their own
Dockerfiles. Application images copy whole source directories so adding a module
cannot silently omit it from another service. `.dockerignore` excludes tests,
bytecode, local environments and Git metadata. Runtime dependencies still come from
the pinned base images and their build definitions.

The VPN suites require `cryptography` (provided by the VPN image; install it in
a local virtual environment for host testing). Prefer the smallest relevant check
or manual exercise; tests are not required for every change. Keep regression tests
for concrete failure risks rather than prompt wording or implementation details.
The developer exercises acceptance criteria, fixes recoverable failures and reruns
the affected checks before asking for review. A background code task that claims
completion with an empty check report or outstanding required checks gets one
internal follow-up in the same thread. The isolated executor also gives the worker
a repair attempt when independent verification fails. Both use the original
workspace and deadline. Human approvals still apply to sensitive edits and UI acceptance.

Select component suites to run in isolated processes:

```sh
python3 tools/check.py gateway worker
```

Use `python3 tools/check.py --all` only when a full check is useful, or
`python3 tools/check.py database --postgres` for database integration tests.

PostgreSQL integration tests require their explicitly designated disposable test
database; never point them at the live service. A successful test run or pushed
commit does not prove deployment. Deployment is a separate, explicitly authorized
operation and completes only when its detached result succeeds.

Group conversations choose text, a sparse reaction, or silence. Queued/running group
messages never trigger typing; text delivery emits typing only once text is ready.
Reaction-only model responses use `[[REACT:👍]]` (see `telegram/reactions.py`). The
original Telegram message ID is retained in PostgreSQL settings as
`telegram-source:<update_id>`; batched responses react to the original request.
Reactions reuse the durable outbox and its recipient permission checks, require no
schema migration, and skip unavailable reactions without sending fallback chatter.
