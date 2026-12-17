# Changelog

Neutral is based on an Apache-2.0 project; see [NOTICE](NOTICE).

Notable changes to Neutral, newest first. Work on `dev` is listed under
Unreleased until it ships to `main`.

## Unreleased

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
- Turning rooms off and back on in the admin settings expires every request
  asked before, without a restart. Removing an agent from a room needs a person
  in the browser, as adding one does. Only a room's owner can ask Zof to test
  its agents' work together, or restart the room's own agent once it has agents.
- A copy of a room with agents leaves out requests nobody approved, and Zof's
  answers don't see them either. Agents never read them: a session's history
  read by anything but a person's signed-in browser leaves them out.

### Changed

- Codex, OpenCode and Pi no longer ask before every connector write. They ask
  once a tool from outside Neutral has returned something, and a tool server
  that copies Neutral's name counts as outside.
- New OpenCode chats ask before editing files or running commands, and the
  composer shows the mode. The owner can let OpenCode run without asking. Chats
  that already exist keep running without asking, and now say so.
- The cards under "See what Zof can test" now say **Learn more** and explain the
  test in a window over the page, with one next step: Connect Zof, or the Zof
  console once it is connected.
- The README calls the product Neutral, and its quick start matches what a
  fresh install shows.
- Once a room has agents, only Land can write to the room's own folder (with
  room collaboration on).
- Only a session's owner can allow more than one request — switch to auto
  mode, allow all edits or directories, or answer "always allow" for later
  requests. Everyone else can still approve each request once.
- In a chat others can write in, connected apps (connectors) run only after
  the session's owner approves each call in the browser. Chats only you can
  write in are unchanged.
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
- Creating an invite or resetting a member's password needs a browser sign-in.
  A script that does either with a token now gets a 403: "sign in to the web app
  with your password to do this". Use **Settings → Members** instead.
  `zof-neutral login` works as before.
- On servers with sign-in (accounts or OIDC), anything that lets agents do more
  now needs a person signed in to the web app. With a bearer token these answer
  403 and say which page to open:
  - looser connector tool rules, for the workspace or for yourself; adding,
    refreshing or disabling a connector, and setting its shared account, its
    sign-in app or your own account; turning on an MCP server on a computer
    (**Settings → Integrations**);
  - changing server policies (**Settings → Policies**), or changing or removing a
    session's policies;
  - invites on OIDC servers, now on **Settings → Members**, and approving another
    device or command line;
  - switching a running session to a looser permission mode, changing its launch
    options (also when you resume it from the command line with other options; start
    a new session instead), replacing its agent, or changing an agent that sessions
    are using.

  The desktop app on OIDC servers and the iOS app sign in with a token, so make
  these changes in a browser for now. A token can still make rules stricter, switch
  a session to its strictest mode, and add built-in session policies that only
  block or ask. Scripted servers set their policies in the config file before
  the first start; see [docs/POLICIES.md](docs/POLICIES.md#setting-up-server-wide-policies).
  Servers without sign-in work as before.
- On those servers, a mode you switch to inside Claude Code's or Codex's own
  terminal shows as "(reported)" and isn't kept when the session restarts. Choose
  it in the web app to keep it.
- On servers with sign-in, a session keeps its policies through `/clear` and
  `/rewind`, also when you type `/clear` in the harness's own terminal.
- A session started from one that has read outside content asks before connector
  writes too.
- With accounts or OIDC sign-in, some decisions now need a person signed in to
  the web app: changing the server's sharing settings; sharing a session,
  automation, workflow, space or project, or raising someone's level; letting
  viewers browse a session's files; moving work into a shared project; changing
  where a shared automation runs; turning Factory on or letting other projects
  read a board; and, in a room, adding an agent, handing off, landing and
  changing the room's settings. A script or an agent's share tool that does one
  of these with a token gets a 403 with a link to the page where a person can do
  it. This includes the token `zof-neutral login` saves, client-credentials
  tokens, and the desktop and mobile apps' OIDC sign-in. A token can still
  remove access, or lower it on a session or space. On every server, sharing,
  landing, hand-offs, adding agents and changing a room's settings are refused
  when an agent asks. Otherwise servers without Neutral's sign-in work as
  before; the deploy guide says what that means behind a sign-in proxy.
- After a tool returns outside content, connector writes keep asking until you
  send new messages from the web app. Without sign-in, or behind a proxy header
  or custom sign-in, they keep asking for the rest of that session.
- With sign-in, approving a connector write or anything a server policy asks
  about needs the web app. The command-line chat, the terminal pop-up and Slack
  show the link, and can still decline. Claude Code's ordinary prompts about
  commands and files can still be approved from the command line.
- An answer to an approval now names the exact request it was given for. If the
  request changed in the meantime, the answer is refused with "This request
  changed. Reload to see the current request." Reload web tabs that were open
  during the update. A script that answers approvals must send the card's
  `params.request_digest` back as `request_digest`. A long request shows only
  its start, and can be approved once its full text is opened.
- Rooms with several coding agents are on by default, and the server decides for
  every agent's computer, so hosts need no setting. If a computer is too old,
  Neutral says to update it before an agent is added.
- Admins can turn rooms off in Settings > Sharing, without a restart. Each room
  becomes an ordinary chat with its own agent, and the other agents keep their
  chats, copies and branches. `ZOF_NEUTRAL_FEATURES=-room_collaboration` turns
  them off for the whole deployment.

### Fixed

- `zof-neutral host` finds your sign-in whether you type `localhost` or
  `127.0.0.1`.
- Connector sign-in returns you to the page you started from and says whether
  it worked.
- Session labels are kept when a connector call needs your approval.
- The web app no longer sends workspace requests that a host can't answer.

### Security

- Codex keeps the model provider key away from tool shells, hooks and workspace
  MCP servers, and the agent can't write to Codex's own home folder.
- An agent can no longer reset the marker that says its turn read untrusted
  content. If the marker file is damaged, the agent must ask first.
- A connector's OAuth app saved by one workspace's admin is never used to sign
  in people from another workspace.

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
