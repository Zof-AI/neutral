# Changelog

Neutral is based on an Apache-2.0 project; see [NOTICE](NOTICE).

Notable changes to Neutral, newest first. Work on `dev` is listed under
Unreleased until it ships to `main`.

## Unreleased

### Fixed

- Connecting Zof for the Tests page or `@Zof` no longer stops **Land**. Zof checks work
  before Land only where `ZOF_VERIFICATION_URL` and `ZOF_VERIFICATION_TOKEN` are set. That
  check also needs `ZOF_CONTROL_PLANE_URL` and a Zof credential (see `docs/zof-setup.md`).
  With verification set and any of the rest missing, Land refuses.

### Upgrade notes

- If you filled in `ZOF_VERIFICATION_URL` from the old `zof.env.example` and have no
  `ZOF_VERIFICATION_TOKEN`, remove it: with only one of the two, Land refuses.

## [2026-12-23] — 0.29.2: Docker servers can start Connect to Zof

**Upgrade notes (Docker Compose):**

- The compose file now needs Docker Compose 2.24 or newer.
- Put Zof and credential-key settings in `deploy/docker/zof.env` (copy
  `zof.env.example`). Settings you pass from your own override file still apply.
- Agents can now post Inbox items on Docker servers, as they already could
  elsewhere. Set `ZOF_NEUTRAL_FEATURES=-user_inbox` to turn that off.
- With `ZOF_NEUTRAL_CREDENTIAL_CIPHER=local`, back up the key file
  (`/data/credential-key` by default): without it, saved credentials can't be read.

### Fixed

- **Connect to Zof** works on a server run from the Docker image. It no longer
  says it needs a credential store key when one is set.
- `ZOF_NEUTRAL_CREDENTIAL_CIPHER=local` works in Docker without a key path: the
  key is kept with the server's data. If no lasting folder is known, the server
  says which setting to add instead of starting.
- The Docker image also gets what `zof-neutral server` already had: Inbox items
  from agents, each person's own Claude key, spaces when they are turned on, and
  the `memory` and `shared_preferences_authority_id` settings.
- Docker and Databricks logs no longer show the one-time codes used to connect to
  Zof or sign in, and local server logs no longer name a pending Zof connect.
- If this server has no https address, **Connect to Zof** says which setting to add.

## [2026-12-23] — 0.29.1: docker-check leaves running sandboxes alone

Update the server before you run `zof-neutral sandbox docker-check` again.

### Fixed

- In 0.29.0, `sandbox docker-check` run beside the server could stop running
  sandboxes. Their files were kept, and the next message started them again.
  Update before you run the check: it now leaves every other sandbox alone, and
  says so when no place is free for its test.

## [2026-12-23] — 0.29.0: Command policies for the codex agent

Update Codex to 0.154 or later, and update the server and every host together.

### Upgrade notes

- Codex 0.154 or later is now required, also for Codex in the terminal. Setup
  asks to update an older one. The `codex` agent doesn't start with it, and says
  which version it found.
- While a policy applies to a `codex` session, your own Codex hooks that run
  before a tool are off, because they could change a command after it was
  checked. The session says so. Without a policy they run as before.
- If your organization requires such hooks, `codex` sessions with a policy
  can't run commands.
- Update the host as well as the server. Until then, a `codex` session says
  that its commands aren't checked.
- The `codex` agent can't use interactive prompts any more, such as a Python
  shell, and its background sub-agents can't run commands between turns. This
  applies to every `codex` session, with or without a policy. The session says
  so.

### Changed

- Command policies now apply to the `codex` agent. It checks with Neutral
  before each command, file change and tool call, and so do the sub-agents it
  starts. Without an answer, the call doesn't run. On Windows its commands
  still aren't checked, and the session says so.

### Fixed

- When Neutral cleans up after a Codex terminal that didn't close, it stops only
  processes it recorded starting, never one that merely has a similar command.
- If Neutral can't close Codex after stopping it for an unchecked command, it
  ends Codex, and your next message starts a new one or says what to do.
- A sub-agent that still waited for an approval when the turn ended could keep
  the session busy for up to a day. It is now denied, and its card goes away.
- The sign-in page shows only sign-in, and says when a server restart signed
  you out.
- Someone who can only view a session is told so in plain words, with a
  pointer to ask its owner for edit access.
- One damaged entry among waiting approvals no longer stops sessions from
  opening or being created.
- The "All sandboxes are busy" card shows its whole message, and goes away
  once the agent has answered.
- Resuming a session keeps your message on screen while the sandbox starts.
- `sandbox docker-check` run inside a server container uses the server's
  sandbox settings, and never shows a password from the Docker address.

## [2026-12-22] — 0.28.1: Clearer approvals and stronger command policies

Update the server and every host together: the command policies need both.

### Upgrade notes

- Until a host is updated, a command policy asks before every terminal command
  an agent submits there. The approval card shows the text that was sent, or
  says that the host needs an update. Terminal commands sent in the background
  also wait for approval.
- An updated host on an older server works as before, without the new terminal
  checks.
- Command policies ask more often than before, so an unattended run may wait
  for an approval. This includes `blast_radius` with `gate_pushes: false`.

### Added

- A test with no saved steps shows its plan and its cost first, with Start and
  Cancel; tests with saved steps start at once. In a room, only the person who
  asked sees a plan that is waiting.
- When an agent in use isn't fully checked by a command policy, the policy form
  and the session say so, for the agents it may start too.
- CEL rules can read every command a call would run as
  `event.data.shell_commands`. Existing rules keep working.

### Fixed

- Approval cards show the exact command that will run, or say that it isn't
  known. Hidden characters are shown as codes, and a long command opens in full
  before it can be approved.
- The command policies (`blast_radius`, GitHub, GitLab and working directory)
  read commands more completely, cover more agents and terminals, and ask when
  they can't read a command in full.
  [docs/POLICIES.md](docs/POLICIES.md) lists what is checked for each agent.
- Text typed into a terminal no longer appears on approval cards, except for a
  host that needs an update. When what is on the terminal's line isn't known,
  the card says so and how to clear it (Ctrl-C).
- When every Docker sandbox is in use, a new or waking session takes the place
  of the one idle longest. Its files are kept, its programs stop, and its next
  message starts it again. If none can be stopped, the session says so and you
  can try again. Archiving a session always stops its sandbox, and asks first
  if it has a timer.
- The website card on the Tests page lists only website routines, and shows
  each result once: the status, the steps passed and the step that failed.
- Claude Code with no Claude key is refused before a sandbox is made. New
  session says so first, with a link to add a key.
- A failed sandbox launch shows one message, and loading stops.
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

- The check before the sandbox launcher starts an agent now also covers virtual
  environments made with Debian's or Ubuntu's Python.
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
