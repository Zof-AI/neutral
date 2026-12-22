# Changelog

Neutral is based on an Apache-2.0 project; see [NOTICE](NOTICE).

Notable changes to Neutral, newest first. Work on `dev` is listed under
Unreleased until it ships to `main`.

## Unreleased

### Fixed

- OpenCode's approval card shows the exact command that will run, with its
  operators (`&&`, `||`, `;`, `|`), instead of a list of its parts. When the
  exact command isn't known, the card says so. Policies check both the exact
  command and its parts, and the stricter answer wins.
- Approval cards show hidden and text-direction characters as their codes.
- An approval card for a long command opens in full before it can be approved;
  it no longer ends silently after 1,024 characters.
- The shell command policies (`blast_radius`, GitHub, GitLab and working
  directory) also judge each command nested in another, for example in a
  subshell, a loop or `bash -c`, and the strictest answer wins. No answer is
  weaker than before. See "How shell commands are read" in
  [docs/POLICIES.md](docs/POLICIES.md) for what isn't covered.
- These policies now ask before running a command they can't fully read, or a
  shell that runs piped text (`… | sh`). `blast_radius` does so even with
  `gate_pushes: false`, so an unattended run may wait for an approval.
- CEL rules can read the nested commands as `event.data.shell_commands`.
  Existing rules see the same command text as before.
- The shell command policies now also see commands from Qwen Code, Devin,
  Copilot, Antigravity and any ACP agent that declares it runs a command, and
  text typed into a terminal with `sys_terminal_send`.
  [docs/POLICIES.md](docs/POLICIES.md) lists which agents are checked before a
  command runs.
- These policies judge every argument that may hold a command, joined with its
  arguments, and ask when one can't be read or isn't known. An ACP call of an
  unknown kind asks only when it carries a command.
- A command typed into a terminal in several sends is judged whole when it is
  submitted, and runs only if nothing on the line changed since. Keys that
  submit nothing, such as arrows, no longer ask. Approval
  cards and reasons no longer show text typed into a terminal. With a server
  too old to check this, a host types sends as before.
- When an agent in use isn't fully checked, the policy form says what the
  policy can't do. So does the start of a session, in the app and the terminal,
  if a policy on commands applies to it. Agents a session may start count too,
  and a line that appears during a session is shown below the latest message.
- A command inside JSON text, such as `{"command": "…"}`, is judged as that
  command. An ACP call without a kind that looks like a shell call but shows no
  command asks.
- Codex command approvals keep argument quotes, and Hermes ones keep line
  breaks.
- Claude Code with no Claude key is refused before a Docker or Kubernetes
  sandbox is made. New session says so before you send, with a link to add one.
- A failed sandbox launch shows one open message, and the files panel and the
  composer stop loading.
- When New session skips your usual agent, it names the agent, the machine and
  the reason.

## [2026-12-22] — 0.28.0: Claude Code in sandboxes, and clearer Zof refusals

### Added

- Each person can save their own Claude API key in Settings > Accounts >
  Claude. Their Docker and Kubernetes sandboxes use it through the session's
  credential proxy, so the box never holds it. Admins can turn it off with the
  `own_claude_key` feature.
- An operator can set one server-wide Claude credential for every sandbox,
  `sandbox.claude` with `api_key_ref` or `oauth_token_ref`. The proxy adds it;
  a person's own key wins over it.

### Fixed

- When Zof refuses a linked account, Neutral says why and what to do (link
  again, turn on two-step sign-in, approved networks, or ask your admin). The
  live view stops retrying, and the cached Zof token is dropped.
- Removing your Claude key or turning the feature off applies within a minute,
  and a bad key-save request never echoes what was sent.
- An agent CLI newer than the supported range says "newer than supported", and
  a CLI that can't run says "not installed", instead of "outdated".

## [2026-12-22] — 0.27.1: Clearer sharing and a calmer first visit

### Added

- A view-only member of a shared session sees the controls they can't use as
  off, and can ask the owner for edit access.

### Fixed

- Sharing with a username that has no account is refused instead of saved, and
  the Share dialog keeps the access level you chose.
- A new chat opens in your last project folder; with none yet, it asks you to
  pick one instead of running in your home folder.
- The agent picker shows agent names, and the app says "agent" instead of
  "harness".
- The first visit shows one Zof Tests line until Zof is set up.
- Zof connect controls can be found with the settings search.

## [2026-12-22] — 0.27.0: Run Zof tests from Neutral, and Land from sandboxes

### Added

- Connect a workspace to Zof from Neutral, and link your own Zof account so runs
  name you. Start a Zof test from a Tests card or with `@Zof run` in a room or
  chat, watch it live, and get the result in the room.
- Land works from Docker and Kubernetes sandboxes. The server opens a one-push
  window for that Land only; the write token never enters the box.

### Fixed

- Sandboxes under gVisor reach the server and the egress proxy, and the proxy
  resolves names itself. Set `sandbox.docker.egress_dns` to choose its resolvers.
- Codex and OpenCode run in sandbox boxes. Inside our managed boxes only, Codex
  uses the box as its sandbox; approvals stay on.
- The Kubernetes `sandbox-runners` overlay mounts the config where the server
  reads it, and the server refuses to start with a config it can't read.
- `zof-neutral start`, `run` and `host` pass the Zof URLs to the server they
  start. A server with Zof set up but no credential yet offers Connect.
- `--help` shows plain text; `docker-check` asks whether Docker is running;
  sign-up says the 8-character password minimum; "Import your recent sessions"
  waits until a computer is connected.
- The deploy docs no longer promise hosted one-click deploys before a server image
  is published.

## [2026-12-21] — 0.26.0: Bring your work into a room and take it home

### Changed

- Kubernetes sandboxes (`provider: kubernetes`) hold no model key or git token: Pods
  reach both through the server's credential proxy on port 8788
  (`sandbox.kubernetes.credential_proxy_port`). Put model keys in the server's env
  (`api_key_ref: env:VAR`); `secret_name` and `secret_mounts` now refuse the launch.
  Re-apply `deploy/kubernetes/overlays/sandbox-runners` for the Service port,
  NetworkPolicies (enforced only by a CNI that supports them) and a single-replica
  `Recreate` rollout; the proxy needs exactly one server replica.
- `zof-neutral start` turns accounts on by default. A data folder already used
  without accounts keeps running without them; `--accounts` / `--no-accounts`
  choose either way.
- The repository layout changed. If you run from a git clone, run `uv sync
  --extra all --group dev` after `git pull` (or `pip install -e .` again if you
  installed with pip). Until then `zof-neutral` fails with
  `ModuleNotFoundError: No module named 'zof_neutral'`.
- Python modules are grouped into folders. Old import paths, plugins and saved
  settings keep working until 1.0; an old import now warns and names the new
  path. See [docs/LAYOUT.md](docs/LAYOUT.md).

## [2026-12-16] — Meet Neutral

The first version of Neutral. Update the server first, then restart or update every
host before you use rooms: an older host doesn't apply the room checks when it
reconnects. Every restart and upgrade signs browsers out (unless every copy
shares a set `ZOF_NEUTRAL_BROWSER_SESSION_KEY`), and web tabs open during
the update need a reload. Run one copy of the server, or use sticky sessions and
give every copy the same `ZOF_NEUTRAL_BROWSER_SESSION_KEY`.

### Added

- Connectors work on a fresh local install with nothing to configure. The
  README explains how to add one on your own machine.
- Test an MCP server and see what it offers before you add it.
- A Connectors menu in the composer turns connectors on or off for a chat that
  has already started.
- An allowlist can admit a plain-HTTP MCP server running on your own machine.
- Rooms with several coding agents, now on by default: a Land button that puts
  the agents' combined work in the room's folder after Zof's check passes, a conflict check on your computer after every turn, handing work to
  another agent on the same branch, and agents starting each turn from the
  latest landed work.
- A local model relay that Codex, OpenCode and Pi can use, so the model
  credential stays out of the agent's process. It is off unless you configure
  it.
- Land works without Zof. Neutral checks the agents' work for conflicts on your
  computer, shows you what will land, and lands it once you confirm. The room
  always says the work was not checked by Zof. Where Zof is connected, its check is still required.
- In a room with agents, a message to an agent someone else added waits for that
  person. They see the exact text and approve or decline it; an approval runs it
  once on their account. Still behind the room collaboration flag. Turning
  rooms off expires every request still waiting.
- Once a room has agents, its own agent starts no turn by itself, typing into
  its terminals is refused, and its sub-agents stop with it when another agent
  joins.
- A request asked before an admin turned rooms off shows as expired on its card
  at once. Each server keeps its rooms setting in its own data folder
  (`ZOF_NEUTRAL_DATA_DIR`); a setting saved before is still read until the next save.
- Turning rooms off and back on in the admin settings expires every request
  asked before, without a restart. Removing an agent from a room needs a person
  in the browser, as adding one does. Only a room's owner can ask Zof to test
  its agents' work together, or restart the room's own agent once it has agents.
- Rooms with several coding agents, on by default. Each agent works in its own
  copy of the folder, and the room checks for conflicts after every turn. Hand
  work to another agent on the same branch, and land the combined work in the
  room's folder with **Land**. Agents start each turn from the latest landed work.
- Land works without Zof: Neutral checks the agents' work for conflicts, shows
  you what will land, and lands it once you confirm. The room says the work was
  not checked by Zof. Where Zof is connected, its check is still required.
- In a room, a message to an agent someone else added waits for that person.
  They see the exact text and approve or decline it, and an approval runs it
  once on their account. Turning rooms off expires every request still waiting.
- Once a room has added agents, its first agent starts no turn by itself, typing
  into its terminals is refused, its sub-agents stop, and only Land can write to
  the room's own folder.
- A copy of a room with agents leaves out requests nobody approved, and Zof's
  answers don't see them either. Agents never read them: a session's history
  read by anything but a person's signed-in browser leaves them out.
- Admins can turn rooms off in **Settings > Sharing**, without a restart. Each
  room becomes an ordinary chat with its own agent; the other agents keep their
  chats, copies and branches. `ZOF_NEUTRAL_FEATURES=-room_collaboration` turns
  them off for the whole deployment. The server decides for every computer, and
  an old computer is asked to update before an agent is added.
- Connectors work on a fresh local install with nothing to configure. Test an
  MCP server before you add it, turn connectors on or off in a chat that has
  started, and allow a plain-HTTP MCP server on your own machine.
- A local model relay that Codex, OpenCode and Pi can use, so the model
  credential stays out of the agent's process. It is off unless you configure it.
- Zip, Neutral's mascot, on the opening screen and the new-session screen.

### Changed

- The app calls itself Neutral, with a small "Neutral by Zof" credit.
- A new session starts in the permission mode on screen. In **Manual**, the agent
  asks before its first edit or command. Codex, Cursor and Antigravity's
  "Default" says it follows your own settings, which may not ask first.
- New OpenCode chats ask before editing files or running commands, and the
  composer shows the mode. The owner can turn asking off. Chats that already
  exist keep running without asking, and say so.
- Codex, OpenCode and Pi no longer ask before every connector write. They ask
  once a tool from outside Neutral has returned something; a tool server that
  copies Neutral's name counts as outside. After that, connector writes keep
  asking until you send new messages from the web app. Without sign-in, or behind
  a proxy header or custom sign-in, they keep asking for the rest of that session.
- Only a session's owner can allow more than one request: switch to auto mode,
  allow all edits or folders, or answer "always allow". Everyone else can still
  approve each request once.
- In a chat others can write in, each connector call waits for the session
  owner's OK in the browser. Chats only you can write in are unchanged.
- On servers with sign-in, starting or copying a chat, or saving an automation,
  in a mode that asks for less approval than the default (or than the chat it
  copies) needs a browser sign-in; a token may still start in the default mode
  or a stricter one. A chat counts as shared for connected apps when its
  project lets others write in it or anyone but its owner has written in it,
  admins included, and only the owner approves those calls.
- On servers with sign-in, a token starting a native session may pass only
  `--model` and `--effort` and the default or a stricter mode; any other
  command-line flag (for example `-c`, `--verbose`, `--mcp-config`) needs the
  browser there. Servers without sign-in are unchanged.
- On servers with sign-in (accounts or OIDC), decisions that belong to a person
  need someone signed in to the web app. A bearer token, including the one
  `zof-neutral login` saves and the desktop and mobile apps' OIDC sign-in, gets a
  403 that names the page to open. This covers:
  - approving a connector write or anything a server policy asks about (the
    command-line chat, the terminal pop-up and Slack show the link, and can still
    decline);
  - looser connector rules, and adding or changing a connector or its sign-in;
  - server policies, and changing or removing a session's policies;
  - invites and password resets (**Settings → Members**), and approving another
    device or command line;
  - a looser permission mode, new launch options, or a different agent for a
    running session;
  - sharing settings, sharing anything or raising someone's access, letting
    viewers browse a session's files, moving work into a shared project, changing
    where a shared automation runs, turning Factory on or letting other projects
    read a board, and, in a room, adding an agent, handing off, landing and
    changing the room's settings.

  This includes client-credentials tokens, and resuming a session from the
  command line with other launch options (start a new session instead). Claude
  Code's ordinary prompts about commands and files can still be approved from
  the command line.

  A token can still decline, remove or lower access, make rules stricter, and
  switch a session to its strictest mode. On every server, a person is required
  for sharing, adding agents, hand-off, Land and room settings: these are refused
  when an agent asks. Scripted servers set their policies in
  the config file before the first start; see
  [docs/POLICIES.md](docs/POLICIES.md#setting-up-server-wide-policies). Apart
  from that, servers without sign-in work as before.
- On those servers, a mode you switch to inside Claude Code's or Codex's own
  terminal shows as "(reported)" and isn't kept when the session restarts. A
  session keeps its policies through `/clear` and `/rewind`.
- An answer to an approval names the exact request it was given for. If the
  request changed, the answer is refused with "This request changed. Reload to
  see the current request." Scripts that answer approvals must send back the
  card's `params.request_digest` as `request_digest`. A long request shows only
  its start, and can be approved once its full text is opened.
- Zof's test cards say **Learn more** and explain the test in a window, with one
  next step.
- The README calls the product Neutral, and its quick start matches what a fresh
  install shows.

### Fixed

- `zof-neutral host` finds your sign-in whether you type `localhost` or
  `127.0.0.1`.
- Connector sign-in returns you to the page you started from and says whether
  it worked.
- Session labels are kept when a connector call needs your approval.
- Stop shows as soon as OpenCode starts, and says when stopping didn't work.
- The web app no longer sends workspace requests that a host can't answer.

### Security

- Browser sessions now end on every server restart and upgrade; CLI logins keep working. Replicas that serve the same browsers must share one ZOF_NEUTRAL_BROWSER_SESSION_KEY.
- Codex keeps the model provider key away from tool shells, hooks and workspace
  MCP servers, and the agent can't write to Codex's own home folder.
- An agent can no longer reset the marker that says its turn read untrusted
  content. If the marker file is damaged, the agent must ask first.
- A connector's OAuth app saved by one workspace's admin is never used to sign
  in people from another workspace.
- Known limit: agents run as the server's own computer user, so code they run on
  that machine can do what that user can. Running each agent as its own user
  comes next.

## [2026-12-13] — Connectors and safer agents

### Added

- Connectors that admins can allow, ask about or block, with a catalog, sign-in
  for the first official connectors, tool lists that refresh on
  a schedule, and a Settings > Connectors page.
- Each reply shows the agent's name, and a "Hosted by" note shows where the
  model runs.
- The Files tree can be pinned beside an open file.
- A Docker sandbox for people who host Neutral themselves.
- The first room collaboration steps, behind a flag that is off by default.

### Changed

- The workspace model is the default, and OpenCode runs through the Responses
  API.

### Fixed

- Custom agents always appear in the agent picker.

### Security

- An agent needs approval before it writes through a connector after reading
  untrusted content.
- OpenCode keeps the model key out of tool shells. Repo plugins, formatters and
  tool servers are not loaded when Neutral holds the key.
- Harness safety checks block when they can't get an answer, and the runner's
  git never runs programs named in a repo's settings.
- [SECURITY.md](SECURITY.md) explains how to run agents safely on shared or
  hosted machines.

## [2026-12-12] — Shared cards and clearer setup

### Added

- A compact, comfortable or spacious density setting.
- A notice when the server can't be reached, and another when it is back.

### Changed

- Cards and settings rows share one design with clearer text sizes, and the
  home Tests cards sit in two columns with new copy.
- Credential setup no longer offers the Databricks option.
- Command help uses neutral server examples.

### Fixed

- A clearer message when a session can't be resumed.

## [2026-12-12] — Desktop app and home Tests

### Added

- The Neutral desktop app.
- A Tests section on the home page that connects to Zof's test types.
- A check that a workspace's repository is connected to Zof.

## [2026-12-12] — New names for settings and folders

### Changed

- Environment variables start with `ZOF_NEUTRAL_`, the state folder is
  `~/.zof-neutral` and the desktop app id is `ai.zof.neutral`.
- Data saved before the rename keeps loading. To upgrade an older install, stop
  every server, rename its environment variables to the `ZOF_NEUTRAL_` prefix,
  move its state folder to `~/.zof-neutral`, then migrate the database.

## [2026-12-11] — The `zof-neutral` command

### Added

- Zof is always first in the @ menu. Picking it before Zof is connected opens
  the setup card.
- Names, colors and avatars show who is speaking in a room.
- The server warns when the web app's build is older than the source checkout.

### Changed

- The command is `zof-neutral`.
- Telemetry is off, and telemetry and update checks point only at Zof.
- A link to another session reads as "history" instead of an @-tag.

## [2026-12-11] — First release: Zof in shared rooms

### Added

- Start a message with `@Zof` in a room and Zof answers there under its own
  name, next to people and coding agents.
- Reply `@Zof, check this` to a posted commit link and Zof checks that exact
  commit, then shows a receipt.
- Zof chats for questions and diff reviews, with every answer marked as
  advisory.
- An Azure Container Apps recipe for an invite-only pilot.
- Codex, Claude Code and Zof replies show the product's logo.
