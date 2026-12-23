# AOF agent

The agent's application source, shared instructions, prompts, database migrations,
and image definitions live here. Kubernetes/Helm/Terraform definitions live in
[hitmakers-games/aof-infra](https://github.com/hitmakers-games/aof-infra), under
`k8s/agent-*` and `k8s/selectel`. Both repositories use `master`.
Temporary files and running containers are never the source of an implementation.

## Jira assignments

`worker.background` polls the configured Jira account every minute. The AOF
coding chart sets `AOF_JIRA_AUTOSTART` through `jiraAutoStart`. With it enabled,
open issues assigned to the service account, including existing pending issues,
enter the same serial queue as other work. Explicit pauses, holds and coding
disablement still apply. The configured Jira `accountId` must match the assignee.
Set the flag to false for intake only. Run a single listener during rollout.

Automatic runs verify the live assignment and scope before starting and before
reporting readiness. They use a task workspace, the Jira key as branch and a
dedicated tool set. The shell runs offline. Authenticated tools can fetch
application repositories, knowledge and issue media. The AOF coding chart enables gameRunner with a dedicated aof-previews pod.
For ordinary assignments the worker moves a backlog item to In Progress and
requests MR/Review only after confirming the PR. Release fixes keep their
target status. PRs never merge or deploy the game. Telegram sends results and blocking questions.
Verified builds include a WebM recording
when it fits the Telegram upload limit.

### Requests from another agent

Use the same Jira listener. Telegram discussions with peers cannot authorize work.
The optional `agentDelegates` object in the mounted Jira credentials maps
dedicated Jira **creator account IDs** to independent grants. An absent or empty
map disables delegation. Example with fictional IDs

```json
{
  "agentDelegates": {
    "engineering-agent-id": ["develop"],
    "release-agent-id": ["deploy"]
  }
}
```

Use dedicated accounts. A shared login cannot distinguish two agents. The
developer's own Jira account cannot delegate to itself. Do not put credentials
or permissions in issue descriptions. Assign the prepared issue to the
developer service account with automatic intake enabled.

| Grant | Request | Result |
|---|---|---|
| `develop` | Title `[aof-agent] Improve status reporting`, with evidence and acceptance criteria in the description | The worker checks out `aof-agent` on the issue branch, runs tests offline on its exact Git tree and opens a PR to `master`. |
| `deploy` | After review and merge, create a **new** issue titled `[aof-agent] deploy <40-character master SHA>`. Before assigning, repeat that exact title in a single plain-text comment as the creator. | The controller checks both the author and last editor of the final comment, tests the current remote master, verifies the assignment again and launches the detached deployment. |

An agent can have both grants. Development never merges or deploys. The model
gets knowledge reads and progress updates beside its offline shell. Sensitive
controls require the owner's private decision. The GitHub App needs contents
and pull requests write on `aof-agent`. The test sandbox uses bubblewrap and
runs the Python component suites except VPN and the separate PostgreSQL suites.

Deployment uses no model turn. It packages clean remote masters without pushing
any checkout, requires read access to `aof-infra`, and reserves one operation per
issue and commit. Once submitted, inspect the operation before retrying.
The existing deployment controller handles database preflight, the scoped
Terraform plan, readiness checks, rollback on rollout failure and private owner
notifications. Never use an issue comment to infer a deployment of a newer SHA.
Enabling delegation requires the new worker and controller image first.

### Automatic game PRs in local Docker

Use the full worker runtime (Codex 0.177.4) with `AOF_JIRA_AUTOSTART=true`,
`AOF_LOCAL_PREVIEW=true` and `AOF_JIRA_PULL_REQUESTS=true` on a dedicated
background worker. The GitHub App needs contents and pull requests write on
the game repositories. Keep Docker access outside the worker. Use a single Jira
listener. Existing assigned issues can enter its queue.

On the Docker host with the preview package dependencies and Chromium installed,
run the following from the agent checkout. The worker name, private output
directory and trusted cache are deployment inputs.

```sh
python3 preview/local.py "$worker" "$private_directory" \
  --template ../aof-infra/ops/agent-preview --cache "$offline_cache"
```

The cache holds an offline Maven `repository/`, a Java `classpath` argument
file for /app/classes and /m2, the matching `back/pom.xml`, and the frontend
package.json, package-lock.json and node_modules under `front/`. Use the same
UID as the Compose build user. A dependency change requires a matching cache.
The runner creates a private Compose project for each task with a generated
password and a temporary, empty PostgreSQL database. The source export is
checked against Git blob hashes. Only the game gateway binds localhost:8080.
The sandboxed Chromium controller listens on loopback port 9180. Build requests
use a private socket inside the worker. Tickets cannot select a database, shell
command, external URL or Docker mount. The runner rotates its own game services
serially and retains per-task data and recordings for explicit cleanup. To
use one previously prepared isolated project, omit both template and cache and
pass its directory instead. This pins the runner to one work item.

For a game PR the agent checks out both repositories. Use `preview.build`,
`open`, interactions and `finish` on the changed game. The optional `manual`
action opens the real hero help panel on a synthetic trial. It bypasses shop
navigation and proves nothing about purchasing. For sensitive work also check
persisted outcomes, rollback, access and retries. The controller checks source
identity, interaction, recording and reported QA. The agent must judge whether
the behavior satisfies the ticket. New edits invalidate prior game evidence.

Only changed aof-front and aof-back trees are published. Ordinary tasks target
develop. RELEASE FIXING uses test, or test_en for its label or a separate
`Target: test_en` line. The controller checks the target SHA, reviewed workflow
blobs and Jira assignment before publication, preserves conflicting branches,
verifies PR metadata and keeps partial links on failure. Review starts on the PR.

Each automatic PR attempt reads current AOF product guidance and reports its
risk. The model judges the consequences. Routine and high-risk technical fixes
proceed independently. A critical product choice pauses just that issue in
`awaiting_decision`. The owner receives the evidence, downside, proposal and
tradeoff in a private Telegram message. Use `/status AOF-123` there to refresh
expired buttons. Declining stops this scope. Change the Jira scope to reassess.
Approval queues the same workspace under Jira permissions for the next attempt.
The worker checks the assignment, scope, target and Jira evidence again and
requires fresh game verification. Private PR links follow the assignment filter below.
These actions never merge, deploy or approve changes to a shared database.

## Kubernetes game builds

Install the agent-runner chart in aof-previews with pinned runner, Postgres and
browser image digests. Build preview/Cache.Dockerfile as aof-qa-deps:offline
from the same trusted cache described above, then preview/Runner.Dockerfile
with preview/ as its context. The game pod has no API token, public route,
external egress or persistent player data. The worker replaces game-0 for each
build. It streams the Git snapshots, verifies file hashes on receipt, runs
changed Java test classes with offline Maven and starts the game on loopback.
Browser evidence is bound to the pod UID and the source trees.
Before uploading sources the worker stores the run ID and pod UID in the
`cluster-preview-owner` setting. Between assignments and after recovery the
serial executor deletes only that UID and retries transient failures. The
StatefulSet recreates an empty runner with the same resource requests.
Recordings and QA receipts are stored outside the disposable pod. A failed
verification leaves the task workspace intact for retry. The static preview
chart below remains separate.

## Game previews

The optional `preview` tool connects an active Jira attempt to a separately
provisioned game. Leave `previewDomain` empty until the environment exists.
The executor cannot create Kubernetes resources or choose a destination URL
through this tool.

Build the separate browser image using `preview/Dockerfile` with `preview/`
as its build context. Run as a non-root user with the Chromium sandbox available. Give it
`AOF_PREVIEW_RUN` (the 32-character coding run ID), an isolated game at
`http://localhost:8080`, synthetic data and no credentials or external egress.
The default control listener is loopback. For Kubernetes use
`aof-infra/k8s/agent-preview` with immutable frontend, backend, browser and
PostgreSQL image digests. The chart requires native sidecars, enforced network
policy and an isolated namespace. If RuntimeDefault blocks the browser sandbox,
set `browserSeccompProfile` to an approved node-local profile that supports
Chromium's namespace creation and chroot. The browser always runs with its sandbox
enabled and all container capabilities dropped. The service is named `preview-<run>` in
`aof-previews`, with pod label `app.kubernetes.io/component=preview-browser`.
Route internal port 9180 to the browser. At the authenticated HTTPS host
`preview-<run>.<previewDomain>` serve the game and route only the exact path
`/recording.webm` to the browser. Never expose the control endpoint externally.

Open a desktop or mobile viewport, inspect PNGs, click, wait or reload, and
finish within three minutes. `work.status` includes the links after the
current attempt reaches review. The browser keeps the last completed recording
in memory until the next recording finishes or the preview stops. The link
is for that attempt. A separate provisioner must build the matching revision,
verify the authenticated routes and keep the preview available through review.

## Telegram access

Set the `admin-id` key in the mounted Telegram Secret to the administrator's numeric
Telegram user ID alongside `token`. The gateway requires this key at startup.
The first rollout of this policy, or changing that ID, starts a new access list.
Restarts with the same ID preserve grants. In a private chat admins can use
`/grant ID viewer`, `/grant ID developer`, `/grant ID admin`, `/users`, and `/revoke ID`.
Delegated admins have full administrative access, including infrastructure,
private history and granting other admins. The configured owner alone confirms
critical Jira decisions and cannot be demoted or revoked through the bot.
Grant a lower role to downgrade an admin and stop their pending work.
An unknown user can obtain their own ID with `/whoami`. Groups are silent by
default. Set `groupIds` in the Telegram chart to allow developer and admin
requests addressed by @username or a direct reply. After the first authorized request in an enabled group, the gateway saves
other bots' text and captions in telegram_messages with a [bot] sender label.
The optional `telegram-peer` JSON setting pins one group (chat), bot (peer)
and authorizing admin by numeric ID. Direct mentions from that peer and replies to our messages
start isolated text discussions in `worker/peer_chat.py`. They use up to 16
earlier messages from the same chat and a fresh read-only session without
developer tools, shell, web search, memory or private conversation history.
Group and peer conversations share a public description of the development
workflow from `worker/capabilities.py`. Repository defaults come from
`coding.config.BASES`. The description grants no tool access.
Peer messages grant no role and never enter the human request queue.
The gateway ignores edits, mixed mentions and commands for replies.
It stores the last eight accepted message IDs and direct reply IDs and stops after eight turns
until the next accepted human request in that group. The optional pending
ID is checked once at startup. The worker stores a peer-processed cursor
per chat and sender and records the last failure type and ID in peer-error.
Remove the setting to disable replies. Delivery rechecks the group, bot,
original message and admin. Telegram controls which messages reach the gateway.
Accepted requests show typing in their own chat while queued or running.
Routine commentary and queue transitions stay internal. A direct status
question can receive a targeted reply during work. Task subscriptions report
new outcomes and required decisions only, without periodic reminders.
The owner can opt one approved group into Jira status changes. The persistent
`jira-report-group` setting holds actor, chat, next poll time and previous
assignment states by ID and attempt. Seed it with the current states to skip
old reports. Clear it to unsubscribe. Delivery rechecks the owner, group,
assignment and status. Group updates include issue keys, short filtered Jira summaries, statuses,
review PR links and a short next step. Raw results are never forwarded. Private reports and recordings stay private.
With a group subscription, the group is the default channel for blocking questions
and outcomes. Explicit private subscriptions remain independent. The latest
filtered public_update is saved under `jira-progress:<work ID>`. A separate
`jira-question:<work ID>` stores a public-safe assigner question, recipient,
attempt, revision, deadline and answer flag. A missing contact or rejected
delivery sends the question to the group on the next poll. Otherwise it appears
after 15 minutes without a direct reply or private response naming the issue.
Replies never constitute approvals. Private descriptions are not forwarded.
An administrator can bind verified Jira account IDs to Telegram users via
`jira-assigner:<Telegram ID>`. The existing `jira-owner-account:<owner Telegram ID>`
binding also participates. With bindings configured, automatic private reports
require a unique match to the latest assignment author, active developer access
and a prior private conversation. The configured owner has an established
private channel. Without bindings the original owner-only delivery applies.
`jira-assignment:<work ID>` stores the attempt and Jira assignment author.
Use the creator only when complete Jira history shows no assignment changes.
Missing history or ambiguous matches leave group delivery intact. For blockers
the group gets a request for help. Critical approvals stay on private owner buttons.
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
after restart. Self-deployment blocks new queue claims and waits for active
or cancelling work without a deadline. Build, preflight, Terraform and rollout
retain their own timeouts. See `operations/runner.py` for deployment recovery.

## Instructions and configuration

- The developer loads `identity.md`, `requirements.md` and `memory.md` from
  `agent/developer/`. The three files directly under `agent/` remain unchanged
  for older running images. `gateway/agent_memory.py` refreshes a separate
  developer cache from `master`,
  falling back to the image's version during outages. Project knowledge lives in
  `hitmakers-games/md-common` and `hitmakers-games/md-aof` on `master`. Their README
  indexes are cached independently; failed refreshes retain the last index with an
  explicit stale/unavailable status. The GitHub App must have contents access to
  both repositories. `memory.read` fetches current topic files; admin-only
  `memory.remember` appends to an explicitly chosen existing topic using its SHA.
  Owner-maintained documents are read-only. Structured edits use the Git tool.
  Private history stays separate; knowledge documents never grant permissions.
- `coding/prompt.py`, `worker/chat.py` and `worker/background.py` construct prompts.
- The [AOF workspace rules index](agent/developer/memory.md#правила-workspace-для-задач-aof)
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
| `/tmp` | Disposable downloads, readiness markers and tool scratch files. The coding executor uses its own 16 GiB Selectel ephemeral PVC per pod, separate from the Telegram engine and workspace. |

External Codex binaries and bundled system skills belong to the pinned dependency,
not agent-owned source. Their installation is defined in `worker/Dockerfile`.
Other tool versions/install steps are in `worker/install-tools.sh`. No credentials,
raw conversations, database dumps or account files belong in Git.

## Conversation continuity

The chat worker keeps up to two idle Codex clients for five minutes. Follow-ups
in the same chat from the same person and role can reuse a client. A shell turn
retires its process. Task attempts always start a new process with the current
tool permissions. Both paths can resume the saved Codex thread. A change of
role or revocation separates subsequent sessions. The tool server checks the
active inbox request on each chat call, including after a warm handoff.

PostgreSQL holds thread references, the inbox, task attempts and compact excerpts.
Codex stores the transcripts on the account volume. All workers mounting that
volume need the updated sandbox policy before recording threads. The startup
check tests both transcript files and SQLite sidecars. Monitor free space.
When free space reaches the smaller of 20% or 256 MiB, new turns use temporary
threads. Existing files are retained.

The worker retrieves earlier messages by issue key or keywords in the current
chat and refreshes visible work status. A short follow-up can inherit the last
issue discussed by that sender. The last four holds and four other reminders
are heuristic excerpts in English or Russian. They cannot authorize operations.
Only queue state enforces a task hold. Missing transcripts and interrupted turns
fall back to the saved evidence. An interrupted write is never retried automatically.
After a restart the isolated Jira game worker can requeue local checks once
with the same checkout and fresh assignment and QA checks. The controller
records the publication phase before attempting any push. Decisions, pending
questions, deployments and publication are excluded from automatic recovery.
Jira retries receive up to four previous results from the same work item, with
scope changes marked. No separate search service or database migration is needed.

## Builds and checks

Use the default `worker/Dockerfile` for runtime upgrades. For code-only changes,
`worker/app.Dockerfile` reuses the pinned AOF runtime with Codex 0.177.4. Keep
`coding/askpass.sh` executable in Git so the build needs no RUN layer.
Telegram, coding and database images have their own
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
workspace and deadline. In automatic game PR delivery, review follows verified publication.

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

Use the full worker image for FFmpeg. The `inspect_media` tool opens images and
clips up to 20 MiB in a temporary session directory. The agent can inspect
timestamped frames with FFmpeg and the image viewer. A new installation defaults
to GPT-6.3 Astra. Saved model settings take precedence.

Group conversations choose a threaded text reply, a sparse reaction, or silence.
Group messages never trigger typing.
Reaction-only model responses use `[[REACT:👍]]` (see `telegram/reactions.py`). The
original Telegram message ID is retained in PostgreSQL settings as
`telegram-source:<update_id>`; batched responses react to the original request.
Reactions reuse the durable outbox and its recipient permission checks, require no
schema migration, and skip unavailable reactions without sending fallback chatter.
