<div align="center">

# <img src="docs/images/zip-wave.webp" alt="Zip, Neutral's mascot, waving" width="64" align="center" /> Meet Neutral

### Bring every coding agent into one room.

Neutral is an open-source group chat for people and AI agents. Bring Claude Code, Codex, Cursor, OpenCode and your own agents into one room, see who changed what, and approve what they do, from the browser, the terminal, your phone or the desktop app. **Zof**, the third eye, checks the work with a test and evidence before you ship.

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
![Status: early](https://img.shields.io/badge/status-early-orange.svg)

⬇️ Download the desktop app: **[Windows](docs/download/windows.md)** (signed) · **[macOS](docs/download/macos.md)** (not signed yet) · **[Linux](docs/download/linux.md)**

</div>

It is for teams that write code with AI coding agents and want one shared place to work, where any check on a change leaves a receipt that everyone in the room can read.

<p align="center">
  <img src="docs/images/neutral-home-light.png" alt="Neutral's opening screen: Zip, the mascot, above the box where you start a new session" width="900" />
</p>

<p align="center">
  <img src="docs/images/neutral-room.png" alt="A room with one person and two agents, Claude Code and Codex, and the member list open" width="880" />
  <br />
  <sub>Claude Code and Codex in one room. Each works in its own copy until you land their work.</sub>
</p>

<img src="docs/images/zip-scan.webp" alt="The mascot scanning a change" width="120" align="right" />

## Why Neutral

Neutral lets you:

- **👁️ Put a third eye on your agents' work.** Agents say a change works; Zof
  runs it and shows the evidence. A result is Passed, Failed or Inconclusive,
  never a guess, and every result has a receipt the whole room can read.

- **📱 Work with agents from any device, including your phone.** Sessions
  follow you: start in your terminal, continue in the browser, pick it up on
  your phone. Messages, sub-agents, terminals, and files stay in sync.

- **🤖 Supervise multiple agents.** Mix Claude Code, Codex, Cursor, OpenCode,
  Goose, Antigravity, GitHub Copilot, Devin, Kiro, Qwen Code, Kimi Code, Grok
  Build, Jcode, Hermes, Pi, OpenAI Agents / Open Responses, and custom agents
  (defined in YAML) together in the same session. Ask one agent to review
  another's work, or split a task across agents that are each good at
  different things.

- **🔌 Use any model.** A first-party API key, a Claude/ChatGPT subscription,
  or any OpenAI- or Anthropic-compatible gateway (OpenRouter, LiteLLM, Ollama,
  vLLM, Azure). All first-class.

- **🤝 Collaborate.** Share a room so teammates can chat with your agents
  and watch them work live, co-drive on your machine, or fork the
  conversation to continue on their own.

- **☁️ Run agents away from your laptop, in our free sandbox.** Run the server on
  your own machine, or on any server with Docker Compose, and each session
  gets its own locked-down [Docker sandbox](#run-each-session-in-a-docker-sandbox),
  built into Neutral: free, no sandbox vendor or cloud account to sign up for,
  and no model keys or git tokens inside the box. Scale out on
  [Kubernetes](https://kubernetes.io) with the same protection (one server replica),
  or [plug in another provider](#add-your-own-sandbox-provider) if you prefer.
  You are never locked in.

- **🛡️ Govern your agents.** Create
  [policies](#govern-your-agents-with-policies) to pause for your approval
  before risky actions, cap spend, or limit which tools an agent reaches.
  They apply to the whole server, one agent, or a single chat.

Everything except the third eye comes from the open-source project Neutral is built on; Neutral adds rooms and Zof on top of it. How to use each part is below, after the [Quick start](#quick-start).

See [Credits and licence](#credits-and-licence) for where Neutral comes from.

## Quick start

These steps install Neutral on your own machine and run it.

### What you need

- macOS, Linux or Windows (PowerShell). On Windows the Claude Code and Codex terminal commands need tmux, so use WSL2 for those.
- tmux, for Claude Code and Codex terminals (`brew install tmux` or `apt install tmux`). On Linux, also bubblewrap (`apt install bubblewrap`).
- The coding agent you want to use, installed and signed in on your machine. For example, the `claude` or `codex` CLI. These agent CLIs need Node.js 22 or newer; Neutral itself does not.
- Only to install from source: Node.js **22.13 or newer** (`node --version`). The web build needs it; an older Node 22 isn't enough.

### 1. Install

macOS or Linux (Terminal):

```bash
curl -fsSL https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install_oss.sh | sh
```

Windows (PowerShell):

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install.ps1 | iex"
```

Both install [uv](https://docs.astral.sh/uv/) if it is missing, then install the `zof-neutral` command from PyPI with `uv tool install zof-neutral`. The package already contains the web app, so there is no clone, no Node.js build and no `uv run`. If you have uv, `uv tool install zof-neutral` does the same on any system. Options for the macOS and Linux script: `--version X` installs a given release, `--extra NAME` adds an optional extra (for example `--extra databricks`, which also installs the Databricks CLI), and `--repo URL` builds from a git checkout instead. Pass them with `curl ... | sh -s -- --extra databricks`.

To update, run the install command again. To remove the CLI but keep your data, run `zof-neutral uninstall --yes`.

#### Install from source

For development, or to try unreleased changes. You also need git, [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13.4 or newer, and Node.js 22.13 or newer with pnpm (`corepack enable`); `uv sync` builds the web app with pnpm. Only if you use Databricks models: jq.

```bash
git clone https://github.com/Zof-AI/neutral.git
cd neutral
uv sync --extra all --group dev
```

The same commands work in PowerShell. `uv sync` builds the web app the first time, which takes a few minutes. It puts `zof-neutral` inside the clone's virtualenv, not on your PATH: run the commands below as `uv run zof-neutral ...` from the `neutral` folder, or activate the virtualenv first with `source .venv/bin/activate` (macOS, Linux) or `.venv\Scripts\Activate.ps1` (Windows). If PowerShell blocks the script, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.

### 2. Run it

One command starts Neutral, with accounts turned on (macOS, Linux or Windows):

```bash
zof-neutral start
```

Add `--no-accounts` to run single-user with no sign-in. A data folder you already used without accounts stays that way, and `start` prints how to turn them on.

`zof-neutral start` runs the server and connects this computer as a host (a machine where agents run), both in the background, then opens Neutral in your browser, already signed in. The first time, there is no account yet, so the browser shows a "Create admin" form: choose your admin username and password there, and the command carries on once you have, also with `--no-open` or without a terminal. With `--non-interactive` it stops instead and says what to do. To stop everything, run `zof-neutral stop`.

The command prints the server's address, like `server: http://127.0.0.1:6767`. Port 6767 is used when it is free; otherwise the command picks another, and a restart keeps the same port when it is free. Always use `127.0.0.1`, as printed: `localhost` and `127.0.0.1` are separate sign-ins. Add `--no-open` to skip opening the browser, for example over SSH.

The browser is signed in for you only on a server on this computer. Because that sign-in didn't come from your password, Neutral asks for your password before you invite a member or change a password.

#### Run the server and host yourself

To watch the server's output, or to connect this computer to a server elsewhere, run them separately. Terminal 1 runs the server (`ZOF_NEUTRAL_AUTH_ENABLED=1 zof-neutral server`, which opens the "Create admin" form on first start). Terminal 2 signs in and registers this computer as a host:

```bash
zof-neutral login http://127.0.0.1:6767
zof-neutral host --server http://127.0.0.1:6767
```

`zof-neutral login` asks for the username and password you chose on the "Create admin" form, and saves this server as your default in `~/.zof-neutral/config.yaml`.

To change the web app itself, run its dev server with hot reload: `pnpm install --frozen-lockfile --filter web`, then `cd apps/web && ZOF_NEUTRAL_URL=http://127.0.0.1:6767 pnpm run dev`, and open the URL it prints. Set `ZOF_NEUTRAL_URL` to your server's URL: the dev server sends API calls there, and to port 6767 when it is unset.

#### Run a separate test setup

Your data lives in `~/.zof-neutral` and your settings in `~/.zof-neutral/config.yaml`. To try Neutral without touching them, give it its own folders:

```bash
export ZOF_NEUTRAL_DATA_DIR=/tmp/neutral-test/data     # database, accounts, sign-ins, logs
export ZOF_NEUTRAL_CONFIG_HOME=/tmp/neutral-test/config # config.yaml, including the default server
zof-neutral start                                       # stop it with `zof-neutral stop`, same exports
```

The test setup starts with no account, so you create a new admin. A few agent session folders stay in `~/.zof-neutral` either way; [docs/DATA_DIR_LAYOUT.md](docs/DATA_DIR_LAYOUT.md) lists them. Delete `/tmp/neutral-test` to start again.

### 3. Connect a coding agent

In the web app, choose **New session**. Around the message box, check the host (your computer), pick a folder on it, and pick an agent such as Claude Code, Codex or Cursor. Type a task and press **Start session**. The agent runs on your machine with its own sign-in. That session is your room.

A new Claude Code session starts in **Manual**, so the agent asks before its first edit or command. Codex, Cursor and Antigravity start in **Default**, which follows your own settings for that agent and may not ask first. When the agent asks, a card titled "Approval required" appears in the chat: choose **Approve** to let it go ahead, or **Reject**. The same question may also show in the agent's terminal, in the **Terminal** view (the `>_` button at the top right of the chat). To change how much the agent may do without asking, use the **Manual** menu under the message box.

<p align="center">
  <img src="docs/images/neutral-chat.png" alt="A session with Claude Code: the agent added a function to tip.py and explains what it checked" width="880" />
</p>

A room starts with one coding agent. To put several to work and pass work between them, see [Agents working together](#agents-working-together). Tag an agent that isn't there, like `@claude` in a Codex room, and Zof replies that the agent isn't in the room and how to fork the session to it.

### 4. Invite someone to the room

1. Open **Settings → Members → Invite member**. This makes a single-use link. Send it privately. Your teammate opens it and chooses a username and password. Sign-up is invite-only.
2. In the room, choose **Share** and give them **Can edit**.

A server on `localhost` is only reachable from your machine. To work with people elsewhere, run the server where they can reach it. [deploy/](deploy/) has the deploy options.

### 5. Ask Zof to check a commit

Zof's answers and checks use Zof's hosted service. It is not open to the public yet. The hosted pilot is next on the [roadmap](#status-and-roadmap). Without it, everything above still works. Zof is left out of the agent picker, and `@Zof` replies that Zof isn't set up on this server yet.

With access, an operator sets these on the server:

- **Zof answers:** the Zof service URL, plus the Zof Control Plane URL and this server's instance credential. The setting names are in [deploy/azure/README.md](deploy/azure/README.md). To show Zof in the agent picker, also set `ZOF_NEUTRAL_BUILTIN_AGENT_DIRS` to the full path of `deploy/azure/agents/zof`.
- **Personal Zof workspaces:** `ZOF_CONSOLE_ORIGIN`, and `ZOF_NEUTRAL_CREDENTIAL_CIPHER` set to `vault`, `kms` or `azure` to encrypt each sign-in.
- **Commit checks:** `ZOF_VERIFICATION_URL` and `ZOF_VERIFICATION_TOKEN`, plus `ZOF_CONTROL_PLANE_URL` and a Zof credential. These also turn on Zof's check before **Land**; set only one of the two verification settings and Land refuses.

A workspace admin connects the Neutral workspace to a Zof company once. With `ZOF_CONTROL_PLANE_URL` and `ZOF_CONSOLE_ORIGIN` set and no credential yet, the admin chooses **Connect to Zof** on the Tests page or in **Settings → Integrations → Accounts**, then approves it in the Zof Console. That saves this server's credential in its credential store, so you don't set one yourself. The store needs a cipher first: set `ZOF_NEUTRAL_CREDENTIAL_CIPHER` to `vault`, `kms` or `azure`, or to `local` to keep a key file next to the data (see [Turn them on](#turn-them-on)). Until then, admins see that message instead of **Connect to Zof**. Members see a note to ask an admin. After that, any room in the workspace can check commits from any repository that company connected to Zof. Rooms need no setup.

Then, in a room:

1. Post the full commit link, like `https://github.com/owner/repo/commit/<40-character SHA>`. Use one commit link per message. A person or an agent can post it.
2. Choose **Reply** on that message and send `@Zof, check this`. You can also use the `@Zof, check this` action on the message. You need edit access to the room.
3. Zof shows "Checking…", then posts the result and its receipt in the room.

Zof runs a check only after the Zof Control Plane confirms that the workspace's company connected the link's repository. Otherwise no check starts, and the room says why:

- "This workspace isn't connected to Zof yet. A workspace admin can connect it in the Zof Console."
- "owner/repo isn't connected to Zof for this workspace."
- "Zof couldn't check whether owner/repo is connected right now, so Zof is waiting. Try again in a minute." Zof says this when the Control Plane is busy or unavailable, or doesn't answer in time. It never treats that as "not connected", and never as allowed. When the Control Plane asks Zof to wait, the message says how long.

If a repository is disconnected while a check runs, Zof doesn't show its result.

## Agents working together

Several coding agents can work in one room, each in its own copy of the folder. They can pass work to each other, and you choose when it lands. This is on by default: the server decides for every computer, so hosts need no setting.

If adding an agent says to update Neutral on a computer, update it there and restart its host.

An admin can turn this off in **Settings > Sharing** with **Agents working together**, without a restart. Each room then becomes an ordinary chat with its own agent. Nothing is deleted: every other agent keeps its chat, its copy and its branch, and the person who added it can continue it from their chats. To turn it off for good, start the server with `ZOF_NEUTRAL_FEATURES=-room_collaboration`. Admins can't turn it back on then.

If the room's folder isn't in a git repository, the room makes one inside it, under `rooms/`, for the agents to share.

1. Open the member list at the top of the room and choose **Add agent**, or pick **Add agent…** in the agent menu beside the message box.
   That menu shows who gets your next message. Pick another agent there, or start a message with its name, like `@Menu finisher`, to reach it just once.
2. To pass its work on, open the member list again and choose **Hand off** next to it. You can hand off only agents you added.
3. Pick the next agent, check the brief, and press **Start**. The next agent continues on the same branch and files. The first one takes no more work.
4. To put the agents' work in the room's folder, choose **Land** at the top of the room; on a phone or tablet it's in the member list. Only the room's owner and managers can. Zof checks the work first. If commit checks aren't set up here, or your repository isn't connected to Zof, Neutral only checks that the agents' changes don't conflict, shows you what will land, and lands it once you confirm. The room then says the work was not checked by Zof.

Start the server with accounts, as `zof-neutral start` does in the [Quick start](#quick-start). Without them, Neutral can't reliably tell you from a program on the same computer, so an agent running there could confirm a Land itself.

### Before you share a room

**A room's agents run on the room's computer**: the one you picked when you started the chat. They use its files and the sign-ins of the agents installed there. So only the person whose computer it is can add agents.

Anyone you give **Can edit** can give those agents work, and that work runs on your computer and counts toward your agent accounts. Once a room has added agents, a teammate's message to an agent you added waits for your OK: you see the exact text and approve or decline it, and an approval runs it once. While the room has only its first agent, teammates with **Can edit** can still give it work without asking you, and approve its requests one at a time. Only you, the owner, can let it do more than one request, and in a shared chat each call to a connected app waits for your OK. Share a room only with people you trust with that.

<p align="center">
  <img src="docs/images/neutral-approval.png" alt="A teammate's message to Claude Code waits as a card, with Approve and Decline for the person who added the agent" width="880" />
  <br />
  <sub>A teammate asked your agent for a change. It runs only if you approve.</sub>
</p>

### What you can do

- **Add agents.** Open the member list at the top of the room and choose **Add agent**, or pick **Add agent…** in the agent menu beside the message box. In a chat with only its own agent, that menu says **Add an agent to this chat…**. You can name them, like "Menu finisher", and have several of one kind. Agents that can't run on that computer say why.
- **Choose who gets a message.** The button beside the message box shows who gets your next one. Pick another agent there, or start a message with its name, like `@Menu finisher`, to reach it just once. A message that starts with a name nobody in the room has is held until you choose.
- **Let them work side by side.** Once a second agent joins, each works in its own copy of the folder, so they don't overwrite each other. If the room's folder isn't in a git repository, the room makes one inside it, under `rooms/`. When two agents' changes don't fit together, the room says which agents, files and lines.
- **See who changed what.** Each reply names its agent and lists the files it changed. In the side panel's **Diffs** tab, pick a turn to see what it changed. **All changes** shows the room's folder, so work that hasn't landed isn't in it.

  <img src="docs/images/neutral-changes.png" alt="The Diffs tab of the side panel, showing the lines an agent added to tip.py" width="600" />
- **Hand work over.** Choose **Hand off** next to an agent you added, pick the next agent, check the brief and press **Start**. The next agent continues on the same branch and files, and the first takes no more work. If it may still be running a command, Neutral asks before stopping it.
- **Switch the main agent.** The room's owner can pick **Switch agent…** in the agent menu beside the message box, in a room or a plain chat, to move the work to another kind of agent and model. The next agent picks up the same files, unsaved ones included, and gets your untagged messages from then on; the first stays listed but takes no more work.
- **Land the work.** **Land** puts the agents' work in the room's folder. It's at the top of the room; on a phone or tablet it's in the member list. Only the room's owner and managers can use it. Zof checks the work first; for that, Neutral pushes the combined work to the room's own branch on the folder's git remote. If commit checks aren't set up here, or your repository isn't connected to Zof, Neutral only checks that the agents' changes don't conflict, shows whose work will land and how many files it changes, and lands it once you confirm. The room then says the work was not checked by Zof.

An agent stops after 15 idle minutes to free memory. The room says so, and your next message starts it again. Claude Code and Codex are left running while they report a command in the background. Other agents can't report one, so a command they left running can stop with them.

### Rooms from the terminal

`zof-neutral room` lists the rooms you can open; `--json` prints them for scripts. `zof-neutral room "Checkout retry"` (a name or an ID) opens one in the chat screen: messages with who wrote them, the agents and what each is doing (working, idle, offline, or waiting for your approval), and who gets what you type. A message goes to the room's own agent unless it starts with an agent's name, like `@Codex`. `/people` lists everyone in the room. The server applies the same rules as in the browser.

`zof-neutral waiting` lists what waits for you across your rooms and chats: agents asking for your OK and teammates' requests to your agents, each with the page to answer on (`--json` for scripts). `zof-neutral room "Checkout retry" --bring` brings your own Claude Code or Codex work into a room (see [Bring your work into a room](#bring-your-work-into-a-room)); in a shell without a terminal, such as a coding agent's, the review opens in your browser.

From Claude Code, install the `neutral` plugin (`/plugin marketplace add Zof-AI/claude-plugins`, then `/plugin install neutral@zof`) to get `/neutral:rooms`, `/neutral:status` and `/neutral:bring "Checkout retry"`, plus a one-line note when something waits for you. Codex gets the same skill from the same repository.

In a room, `/land` shows whose work would land and `/land yes` lands it (owner and managers). `/handoff codex` shows the brief, and `/handoff codex to claude` starts the next agent (the person who added it). A teammate's request to your agent shows its full text, and `/waiting` lists your agents waiting for approval with a link to each. On a server with sign-in, landing, handing off and answering requests need your signed-in browser: the terminal then says so and prints the page to open.

Typed text follows the room's rules, as in the browser. If you can only view the room, nothing is sent. A message that starts with a name nobody in the room has, or an agent that handed its work on, is held with a sentence instead of going to the room's agent. A message to a teammate's agent says it waits for their OK. `!` shell lines, and commands that change one agent's own session such as `/model`, are off in a room. Esc stops following a reply here but never stops a room's agent. Until the chat's room has loaded, only room commands like `/people` go through.

### Bring your work into a room

Work you started in Claude Code or Codex on your own computer can join a room as a new agent. From the project folder where you worked, run:

```bash
zof-neutral room "Checkout retry" --bring
```

Neutral picks your most recent Claude Code or Codex session in that folder. It skips the sessions Neutral runs itself, such as a room's own agents, and prints the other sessions it found as `--from … --session …` options. For Codex it finds interactive sessions and `codex exec` runs, but not Codex's sub-agent threads. It then shows a brief of the work: what was asked, the replies, and the files that changed.

Your files come too only when the folder is a git checkout of the room's repository on the room's computer. Files that look like secrets, such as `.env` or key files, are left out and listed. You read the brief and answer yes. If there's no terminal to answer in, as with `!zof-neutral room "Checkout retry" --bring` inside Claude Code, or on a server with sign-in, the room opens in your browser instead: check the brief there and press **Start**. Nothing starts until you do.

A new agent joins the room as Claude Code or Codex, with its own copy of the work. Your folder's files, its current branch and your session are not changed. Neutral does add to the repository, as it does for every room agent: a branch `neutral/<room>/…` and refs under `refs/neutral/` for each agent's copy, and a `<project>-worktrees` folder next to your project that holds the copies.

- `--from claude` or `--from codex` picks which agent's session to bring.
- `--session <id>` picks one session; use it with `--from`.
- `--brief-only` sends only the brief, without the folder's files; the brief then lists no files. Use it when the folder is not the room's repository, or is on another computer.
- `--browser` opens the review in your browser even at a terminal.

### Take a room's work home

To keep going on a room's work in your own Claude Code, Codex or editor, run this in your checkout of the room's repository:

```bash
zof-neutral room "Checkout retry" --take
```

Neutral shows the room's landed work as one commit on a commit you already have, lists its files and any left out because they look like secrets, and asks before it makes the new branch `neutral/checkout-retry`. Your current branch and uncommitted work stay as they are; run `git switch neutral/checkout-retry` to continue. Add `--agent Codex` to take one agent's current work instead. You need the same access as for seeing the room's files.

### What isn't there yet

- Agents that run on each person's own computer.
- Asking you before a teammate's message reaches the room's first agent, while it is the only agent.

## Connectors on your machine

A connector gives your agents tools from an MCP server, like Linear or your own server. For each tool you choose **allow**, **ask** (the room asks you before each call) or **block**. The server enforces these rules for every harness.

### Turn them on

You don't need to set anything when `zof-neutral server` runs on `localhost`, as in the [Quick start](#quick-start). On first start, the server writes two private files (mode `0600`) to its data folder, `~/.zof-neutral/` by default:

- `credential-key` encrypts the keys and sign-ins that connectors store.
- `mcp-oauth-state-secret` signs connector sign-ins.

Keep both files with `chat.db`. If you delete `credential-key`, everyone has to connect each connector again.

A server that others can reach (bound to `0.0.0.0`, or run in Docker) never makes its own key. Set `ZOF_NEUTRAL_CREDENTIAL_CIPHER` to `vault`, `kms` or `azure`, or to `local` to keep a key file next to the data. Until a key is set, **Settings → Integrations** tells admins that connectors are off and what to set.

### Add a connector

1. Open **Settings → Integrations**. Only admins can add a connector.
2. On **Apps**, choose **Connect** on a ready-made app (Atlassian, GitHub, Linear, Notion, Sentry or Slack); the first Connect adds it. Or, on **MCP servers**, choose **Add MCP server** and enter its HTTPS URL. Zof checks the server and lists its tools.
3. Check each tool's rule. New tools start safe: tools that change things are blocked until you allow them, and a custom server's read tools ask first. Members can make a rule stricter for themselves, never looser.

   When a tool asks first, only a person signed in to the web app can approve it; a token, such as the one `zof-neutral login` saves, can only decline. The command-line chat and Slack show the link to approve. **Without sign-in** (or behind a proxy header), the server can't tell a person from an agent on the same machine. There, "ask first" is a prompt, not a security boundary: block what an agent must never do.
4. In a new chat, open **MCP services** and pick the connector. The agent sees its tools as `<connector>__<tool>`, such as `linear__list_issues`. A blocked tool isn't listed at all, and a call to it is refused.

### Sign in to a connector

- **Atlassian, Linear, Notion and Sentry:** choose **Connect**, then sign in on the provider's page. Nothing to set up first.
- **Slack and GitHub:** these need an app of your own, which an admin makes once. See [Set up Slack](#set-up-slack) and [Set up GitHub](#set-up-github). Until then, admins see **Set up** and members see that their admin needs to do it first.

Sign-in needs accounts mode, which `zof-neutral start` turns on, because that is how the server knows its own address. Start the web app with `pnpm run dev --host 127.0.0.1` and open it at `http://127.0.0.1:5173`, so your sign-in cookie also reaches the server. After you sign in, you land back on the app you connected.

- **Key-based servers:** add the key when you add the connector, or later with **Add my key**.

### Set up Slack

Slack's guide says an app's redirect URLs [must use HTTPS](https://docs.slack.dev/authentication/installing-with-oauth/), so it may refuse a plain `http://` address. On your own machine, put an HTTPS tunnel in front of the server first, and start the server with `ZOF_NEUTRAL_ACCOUNTS_BASE_URL` set to the tunnel's address.

1. In **Settings → Integrations**, choose **Set up** on Slack, then **Open Slack**. Pick your workspace and create the app. The redirect URL and scopes are already filled in.
2. In the Slack app's settings, open **Agents** and check that **Slack Model Context Protocol (MCP) Server** is on. Then install the app to your workspace.
3. Open **Basic Information → App Credentials**. Copy the **Client ID** and **Client Secret** into Neutral, choose **Test**, then **Save and sign in**.

### Set up GitHub

1. In **Settings → Integrations**, choose **Set up** on GitHub, then **Open GitHub**. Create the app. The redirect URL and read-only permissions are already filled in.
2. On the app's page, generate a client secret. Then, under **Install App**, choose the repositories your agents may read.
3. Copy the **Client ID** and the client secret into Neutral, choose **Test**, then **Save and sign in**.

If the server already has its own GitHub App ([docs/GITHUB_APP_SETUP.md](docs/GITHUB_APP_SETUP.md)), GitHub uses that instead and shows **Connect**.

Client secrets are stored encrypted, like every other connector key, and are never shown again.

### Use an MCP server on your own machine

By default, connectors reach only the public internet over HTTPS. To use a server on this machine over plain HTTP:

1. Write a boundary file, for example `~/.zof-neutral/egress.yaml`:

   ```yaml
   mode: allowlist
   allow:
     - 127.0.0.1/32 # your local MCP server
     - ::1/128
     - mcp.linear.app # list every remote connector host, and the host it signs in through
   ```

2. Restart the server with `ZOF_NEUTRAL_CONNECTOR_EGRESS="$HOME/.zof-neutral/egress.yaml"` set.
3. Add the server by URL, such as `http://127.0.0.1:8765/mcp`.

Every address a connector reaches must be in the list, loopback included. Plain HTTP works only for `localhost`, a loopback address, or an address inside a listed range. A host name in the list allows HTTPS to that host, never plain HTTP. Connectors reach MCP servers by URL (streamable HTTP), not over stdio. To give an agent a stdio MCP server, add it to the agent's own MCP config. See "Limit which MCP servers launched agents load" below.

## How Zof works in a room

Zof does two different things, and the room always shows which one you got.

**Advice.** Tag `@Zof` anywhere in a message, like `@Zof, how should I test this?` or `thanks @Zof`, to ask a question in a room. The reply always shows Zof's mark. Zof reads the recent messages you can see as background and answers the latest one. Zof's service is told that a commit ID typed in the room is a commit, not a run, and not to name a run or give a Console link that it hasn't looked up. Every answer ends with "This is advice from Zof, not a recorded test result." Advice is never a verdict.

If you type a check request with a commit ID, like `@Zof verify this 1a2b3c4`, Zof does not guess. It tells you to post the full commit link and reply `@Zof, check this`, or that checks aren't set up on this server. If the session was started from one GitHub repository, Zof names it. Otherwise Zof asks which repository the commit is in.

**Recorded verification.** `@Zof, check this` on a posted commit runs a test against that exact commit. Today there is one test: a payment retry after a lost response, which checks that a retried checkout does not charge twice. The result is **Passed**, **Failed** or **Inconclusive**.

**Receipts.** Each result has a receipt in the room. It shows:

- the repository and commit
- the order and each charge in the ledger, with the number of charges and duplicate charges
- the run ID and the SHA-256 of the evidence bundle

Before Zof calls a result Passed or Failed, it downloads the log of the service it tested. It checks that the run and the evidence bundle belong to the posted repository and commit. It checks the log's length and SHA-256, that the service ran the posted commit, and that the log shows the checkout and ledger requests. If the evidence is missing or doesn't match, the result is Inconclusive, or the check does not finish.

**Privacy.** When Zof answers a later question, it sees a receipt only as the room shows it. Private ledger details stay out of the question.

**Your own Zof workspace.** When the server is set up for it, each person can connect their own Zof Console account in **Settings → Integrations → Zof**. Answers from your workspace go only to you, not to the whole room. The server stores each sign-in encrypted, with HashiCorp Vault, AWS KMS or Azure Key Vault.

Replies from Claude Code, the Claude Agent SDK and Codex show their official logo. Zof's replies show Zof's mark.

## Start your first agent

These commands use the `zof-neutral` CLI from the [Quick start](#quick-start). From a source checkout, run each command with `uv run` in front, like `uv run zof-neutral claude`, or activate the environment once with `source .venv/bin/activate`.

> [!TIP]
> On first run, Neutral picks up model credentials already in your
> environment (an `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`, or a `claude` /
> `codex` CLI you're logged into) and offers one as the default.

`zof-neutral` on its own picks a model with you and starts a session in your terminal. It also starts a local server so the same session shows in the browser, or on a phone on your network (see [Deploy a server](#deploy-a-server-and-use-it-from-your-phone)). The server serves the web app bundled in the package (from a source checkout, the one `uv sync` built).

```bash
zof-neutral
```

Or launch a specific agent runtime:

```bash
zof-neutral claude                      # Claude Code, in a session your team can join
zof-neutral codex                       # Codex
zof-neutral cursor                      # Cursor
zof-neutral agy                         # Antigravity
zof-neutral opencode                    # OpenCode
zof-neutral goose                       # Goose
zof-neutral kiro                        # Kiro
zof-neutral qwen                        # Qwen Code
zof-neutral kimi                        # Kimi Code
zof-neutral devin                       # Devin
zof-neutral hermes                      # Hermes Agent (Nous Research)
zof-neutral pi                          # Pi
zof-neutral copilot                     # GitHub Copilot (SDK harness, via `zof-neutral run`)
```

<details>
<summary>Per-agent notes (Antigravity, OpenCode, OpenClaw, Devin, Kiro)</summary>

`zof-neutral agy` requires agy 1.1.13 or newer. When `GEMINI_API_KEY` is set,
direct Gemini API authentication takes precedence over agy's saved OAuth login.

To configure native agy credentials, run `zof-neutral setup` →
**Antigravity** → **Configure native agy API key / gateway** → **Add a credential**
and choose the option matching your connection:

- **Gemini — API key** for a Google AI Studio key.
- **Gemini API gateway — URL + key** for an external gateway implementing native
  Gemini requests and `x-goog-api-key` authentication. Supply its API root, such
  as `https://gateway.example/gemini`, without `/v1beta` or a model operation.

OpenAI Responses and Chat Completions endpoints are **not supported by native
agy**, even when they serve Gemini models. A separate protocol adapter would be
required. The first Gemini credential becomes the default; select **Make default
for Gemini** when switching, then start a fresh `zof-neutral agy` session.

See the [native agy gateway guide](docs/native-agy-gateways.md) for compatibility
requirements, model and authentication behavior, troubleshooting, and smoke
steps. These settings configure native agy; the Antigravity Python SDK retains
its separate key/Vertex setup.

`zof-neutral opencode` requires OpenCode 2.0.x (`npm i -g @opencode/cli@2.0.32`).
Its free models need no sign-in; run `opencode auth login` to add your own
providers. See the [OpenCode harness guide](docs/opencode-native.md).

Using OpenClaw? See the [OpenClaw integration guide](docs/openclaw.md) to import
its coding agents or drive a live OpenClaw Gateway session over ACP.

**Devin CLI**, for `zof-neutral devin`: install with
`curl -fsSL https://cli.devin.ai/install.sh | bash`, then sign in with
`devin auth login`. Devin tool approvals appear as Chat approval cards
(its `PermissionRequest` hook is mirrored to the web UI) and stay
answerable in the embedded Terminal. See [docs/devin-native.md](docs/devin-native.md).

**Kiro CLI**, for `zof-neutral kiro`: install with
`curl -fsSL https://cli.kiro.dev/install | bash`, then sign in with Kiro.
Kiro tool approvals stay answerable in the embedded Terminal; supported
one-time approvals also appear as Chat cards. See
[docs/kiro-native-elicitation.md](docs/kiro-native-elicitation.md).

The native terminal wrappers (`claude`, `codex`, `cursor`, `devin`, `hermes`,
`kiro`, `pi`) need `tmux`. On Linux they and the `pi` harness also need
`bubblewrap` (`bwrap`): each agent terminal runs in a `bwrap` sandbox, and
without it those terminals fail to start. macOS uses the built-in `seatbelt`
sandbox and needs nothing extra.

</details>

<details>
<summary>Grok Build and Jcode</summary>

Two more coding agents are built in but have no `zof-neutral <name>` launcher of
their own, because each ships a CLI that owns its own login or provider
config. Install the vendor CLI, set it up, then name the harness:

```bash
# Grok Build (xAI)
curl -fsSL https://x.ai/cli/install.sh | bash
grok login --device-auth              # xAI OAuth
zof-neutral run --harness grok           # 'grok-build' also works

# Jcode (https://jcode.sh)
curl -fsSL https://jcode.sh/install | bash
# configure a provider in ~/.jcode/config.toml
zof-neutral run --harness jcode
```

Both speak the [Agent Client Protocol](https://agentclientprotocol.com) over
stdio, and Neutral stores no credential for either — each CLI reads back the
login or config it wrote to disk. That also means `--model` is refused rather
than silently dropped: each runs its own default model. To pin one, configure
an `acp:` agent whose command passes the vendor's own model flag. The exception
is Jcode bound to an OpenAI-compatible Chat Completions provider in Neutral's
inference config: Neutral then writes a session-private Jcode config and
forwards the agent's `model`. Jcode's ACP server ignores session-scoped MCP
servers, so Neutral's MCP tools are not offered to it.

Use the vendor login or explicitly forward an API key. The builtin Grok row
declares `XAI_API_KEY` for runner-to-Grok forwarding. Host-to-runner forwarding
still requires `ZOF_NEUTRAL_RUNNER_ENV_PASSTHROUGH=XAI_API_KEY`; exporting the key
in your host shell alone does not reach a host-managed runner. Custom `acp:`
agents can declare their own passthrough variables.

</details>

<details>
<summary>Forward variables from your shell to one session</summary>

Sessions run under the host daemon, which may have started from a different
shell, so your terminal's variables don't reach the agent by default. To
forward specific ones to the session you're launching, list their names:

```bash
ZOF_NEUTRAL_SESSION_ENV_PASSTHROUGH=TERMINAL_PANE_SOCKET,TOOL_TOKEN zof-neutral claude
```

The values go only to the runner this command launches, through an owner-only
file the local daemon deletes at launch. They aren't sent to the server or
stored. They become part of that runner's environment, so the agent and any
stdio MCP server that declares `env` inherit them too. A session whose runner is
already running keeps its original values, and a runner the server relaunches
later (for example, after an idle timeout) starts without them. Names starting
with `ZOF_NEUTRAL` and `RUNNER_SERVER_URL` are rejected. Forwarding isn't
available on Windows yet.

</details>

### 🐙 Polly and 🟠🔵 Debby

Example agents ship with the repo, and they make good first sessions:

```bash
zof-neutral run examples/polly/
zof-neutral run examples/debby/
zof-neutral run examples/deep-research/

# ...or on a different harness (sub-agents keep their own):
zof-neutral run examples/polly/ --harness <harness>
zof-neutral run examples/debby/ --harness <harness>
```

Add `-p "your prompt"` to run headlessly. The CLI waits up to 30 minutes for
first-turn recovery or additional asynchronous turns. Set
`ZOF_NEUTRAL_HEADLESS_TIMEOUT_S` to a positive finite number of seconds for that
invocation to change this wait budget; separate process or job deadlines still
apply.

**🐙 Polly** is a multi-agent coding orchestrator who writes no code herself.
She's the tech lead: she plans, delegates the work to coding sub-agents
(Claude Code, Codex, or Pi) in parallel git worktrees, then routes each diff
to a reviewer from a different vendor than the one that wrote it. You merge.

**🟠🔵 Debby** is a brainstorming partner with two heads, one Claude and one GPT.
Every question you ask goes to both heads, and she lays the two answers out
side by side. Type `/debate` and the heads critique each other for a few
rounds before converging. (She needs both a Claude and an OpenAI credential;
see [Choose & switch models](#choose--switch-models).)

**🔎 Deep Research** is a single agent that answers a question with a cited,
cross-checked report. It plans sub-queries, searches the live web and reads
full pages through an MCP search server, and verifies each claim across
independent sources. It's also the simplest example to copy from: one agent
plus one `tools/mcp/*.yaml` server, no sub-agents.

### Prefer the browser?

One command starts the local server and registers this machine as a host:

```bash
zof-neutral start   # starts the local server and registers this machine as a host
```

Open the web app, hit **New Chat**, pick your machine, and go. Check status
with `zof-neutral server status`; stop everything with `zof-neutral stop`.

Integrations can open the new-chat composer with text already filled in using
`/?prompt=Explain%20this%20code`. Build links with
`URLSearchParams` to preserve newlines, Unicode, and characters such as `&` and
`+`. For a deployment under `/tools/zof-neutral`, use
`/tools/zof_neutral/?prompt=Explain%20this%20code`.

The text is an editable draft: the user chooses a host and agent and presses
Send to start the session. The prompt parameter is removed from the current URL
after loading, while other query parameters and the fragment are retained.

To suppress the automatic browser tab, use `zof-neutral host --no-open` or set
`ZOF_NEUTRAL_HOST_NO_OPEN=1` in your shell. Both also apply to `zof-neutral host
--background` and `zof-neutral start`. Sign-in may still open a browser; use
`--non-interactive` in scripts to fail if sign-in is required.

To open it in the Neutral desktop app instead, use `--open-in-desktop` or set
`ZOF_NEUTRAL_HOST_OPEN_IN_DESKTOP=1`; it falls back to the browser if the app is
not installed, too old to accept the request, or does not respond within five
seconds. URLs with base paths or query/fragment selectors stay in the browser
to preserve their destination. To install the desktop app, see
[the desktop preview](docs/desktop-preview.md): downloads, the warning each system
shows, and how to check the checksum.

### Automations

A session can also start itself: the **Automations** page runs an agent on a
recurring schedule. See the [automations guide](docs/AUTOMATIONS.md)
for the schedule format, the REST API, and the current limits.

<details>
<summary>Customize automatic session titles</summary>

Set additional natural-language requirements for the isolated title generator:

```bash
zof-neutral config set --global \
  'session_title_instructions=Prefix titles with the current date as lowercase mon-dd. Use PR-number-short-name for pull requests, issue-number-short-description for issues, and a short snake_case activity otherwise.'
```

The title generator receives the current date as `YYYY-MM-DD`, then applies
these requirements to the first user message. The setting is server-owned and
does not alter an agent's portable instructions. Default generated titles are
limited to 100 characters; custom title requirements may use up to 200.
Default titles over 100 characters are rejected, leaving the first-message
fallback title in place. Custom titles over 200 characters are truncated with
a trailing ellipsis. Manually assigned titles are also limited to 200
characters. The setting applies after the local Neutral server restarts, both
to new sessions and to later agent-initiated renames through `sys_session_rename`.
Agent proposals are formatted using the same title requirements; if formatting
fails, the existing title is preserved. Manual renames remain unchanged.
For longer instructions, edit `~/.zof-neutral/config.yaml` directly and use a YAML
block scalar:

```yaml
session_title_instructions: |
  Prefix every title with the current date as lowercase mon-dd.
  For pull requests use mon-dd-PR-number-short-name.
  For issues use mon-dd-issue-number-short-description.
  For other work use mon-dd-short_snake_case_activity.
```

Server operators can set the same key in the YAML passed to
`zof-neutral server --config`.

Each user can also add personal requirements under Settings → General →
**Title instructions** in the web UI, up to 4,000 characters. The server stores
them per user and adds them after the server's `session_title_instructions`
when titling that user's sessions; where the two conflict, the personal ones
win. Leave the field blank to use only the server setting or the default
prompt. Runners older than this server accept at most 4,000 characters, so for
them the server shortens longer guidance: it drops the language rule first,
then the server's instructions, and keeps the personal ones.

Claude Code sessions generate titles with the `haiku` model alias. If that
model answers the message instead of returning a title, set
`ZOF_NEUTRAL_BACKGROUND_TITLE_CLAUDE_MODEL` to another Claude model alias, such as
`sonnet`, in the environment of the `zof-neutral` or `zof-neutral host` process that
runs the session.

</details>

<details>
<summary>Limit which MCP servers launched agents load</summary>

By default, Claude Code and Codex sessions that Neutral launches load the same
MCP servers as the CLI on its own. To restrict inherited file-configured servers to Neutral's tools plus
servers you name (within the limits below), add this to `~/.zof-neutral/config.yaml`:

```yaml
mcp:
  inherit: false
  allow: [github] # optional; Neutral's own `zof-neutral` server is always kept
harness:
  codex-native:
    mcp:
      inherit: true # optional per-harness override
```

This applies to `zof-neutral claude`, `zof-neutral codex`, and Claude/Codex SDK
sessions started on this machine, including new sessions and cold resumes.
Claude receives an `allowedMcpServers` setting, plus a `deniedMcpServers`
entry for each other entry in the `allowedMcpServers` lists of your user,
project, local and managed Claude settings (project and local files are read
from the launch directory, its Git root and, for a linked worktree, the main
checkout); Claude would otherwise combine those
lists with Neutral's. Servers other than allowed ones in `managed-mcp.json` are
denied by name, since Claude does not apply the allowlist to them. This also covers
`managedMcpServers` in managed settings and their drop-ins. A `serverUrl`
entry stops the launch when an allowed server uses HTTP or SSE, even if the
URL pattern differs: Claude then admits remote servers by URL alone and ignores
their names. Any `serverCommand` entry also stops the launch: Claude admits stdio
servers by command alone, which would bypass the names or reject Neutral's relay. Codex
receives `-c mcp_servers.<name>.enabled=false` for every other server it would
load from the system, user, trusted project, command-line, and managed config
layers; a managed `enabled = true` for any other server stops the launch, since
that layer outranks the override. For host-launched native Claude sessions,
Claude's settings are read for the launched CLI's working directory and
environment, including a configured `env -C` or `CLAUDE_CONFIG_DIR` wrapper.
Strict mode refuses `env` wrapper forms whose launch environment cannot be resolved.
Arbitrary Claude launcher scripts can change that context or discard injected settings;
strict discovery does not inspect them. Use Claude directly or a supported `env` wrapper
when relying on the allowlist.
A file-managed `allowManagedMcpServersOnly: true` also stops strict launches,
because Claude can ignore the invocation allowlist. These checks inspect managed
settings files and their drop-ins. Claude remote, MDM and Windows registry
managed-policy sources are not inspected.
If one of those Claude settings or
Codex config files exists but cannot be read or parsed, or a `-c mcp_servers`
override is not a TOML table, the launch stops with an error naming it. A malformed `inherit` or `allow` value is
ignored with a warning, so `inherit: false` with an invalid `allow` allows only
`zof-neutral`; an unreadable `config.yaml` inherits everything. Your own Claude
and Codex configuration files are not modified, and project
`.zof-neutral/config.yaml` files cannot change this setting. Per-harness keys are
`claude-native`, `claude-sdk` (or `claude`), `codex-native`, and `codex`.
Claude plugin MCP servers cannot be allowlisted by name, so strict mode blocks
them. Codex plugin MCP servers are not discovered, so strict mode does not
disable them.

</details>

### Install, update and uninstall

<details>
<summary>Optional integrations and extras</summary>

The Quick start installs the `all` extra. The Kubernetes sandbox provider, some
model providers and some SDK harnesses are separate extras. Add them to the same
`uv sync` command, for example:

```bash
uv sync --extra all --extra kubernetes --group dev
```

Available user-facing extras include:

- **Model providers:** `bedrock`, `vertex`
- **Sandbox providers:** `kubernetes` (Docker needs no extra)
- **SDK harnesses:** `antigravity`, `copilot`, `cursor`, `agents-sdk`
- **Storage and memory:** `s3`, `hindsight`

</details>

<details>
<summary>Windows</summary>

Neutral is checked on macOS. On Windows, use WSL2.

Neutral also runs natively on Windows in a degraded mode: `zof-neutral
server`, the web UI, and the SDK-based harnesses (`zof-neutral run <agent.yaml>`
with the claude-sdk / cursor / codex harnesses) work, with agents in a Windows
**Job Object** for process-tree containment. What is **not** available natively:

- the native `zof-neutral claude` / `zof-neutral codex` / `zof-neutral cursor`
  tmux/PTY terminal wrappers (run an SDK harness or the web UI instead);
- `bwrap`/`seatbelt` filesystem & network sandboxing and the L7 egress proxy
  — the Job Object backend contains the process tree and enforces resource
  limits but does **not** isolate the filesystem or network.

</details>

<details>
<summary>Updating</summary>

From a source checkout, pull the branch and rerun the install commands:

```bash
git pull
uv sync --extra all --group dev
pnpm install --frozen-lockfile --filter web
pnpm --filter web run build
```

The last command rebuilds the web app; `uv sync` builds it only the first time. Then restart the server first, and after it every host, on every computer that runs agents, before you use rooms: an older host doesn't apply the room checks when it reconnects. Every restart and upgrade signs browsers out, so sign in again and reload open tabs. If you run several copies of the server, give them all the same `ZOF_NEUTRAL_BROWSER_SESSION_KEY`. On a source checkout use `git pull`, not
`zof-neutral upgrade`. Silence Neutral's
release notice with `ZOF_NEUTRAL_NO_UPDATE_CHECK=1`.

</details>

<details>
<summary>Uninstalling</summary>

From a source checkout, stop the server and host, then delete the
`neutral` folder. Your local history, credentials and settings live in
`~/.zof-neutral`. To remove them too, preview first, then purge (Neutral backs
the folder up outside it before deleting):

```bash
zof-neutral uninstall               # preview what would be removed
zof-neutral uninstall --purge --yes
```

Your `~/zof-neutral` workspace is kept unless you add `--purge-workspace`.

</details>

## Choose & switch models

```bash
zof-neutral setup
```

Add a credential, set a default, or remove one, grouped by agent. Neutral
works with three kinds of credentials:

| | Kind | What it is |
|---|---|---|
| 🔑 | **API key** | A first-party vendor key for Anthropic, OpenAI, and similar providers |
| 🎟️ | **Subscription** | A Claude Pro/Max or ChatGPT plan, via the official `claude` / `codex` CLIs |
| 🌐 | **Gateway** | Any OpenAI- or Anthropic-compatible `base_url` and key (OpenRouter, LiteLLM, Ollama, vLLM, Azure) |

Defaults are per agent, so a Claude default and a Codex default coexist. You
can also switch models in the middle of a session with the `/model` command.

<details>
<summary>Gateway base URLs (OpenRouter, Ollama)</summary>

When you add a **Gateway** credential, `zof-neutral setup` asks for a base URL
and a key. The base URL depends on which agent you point it at:

| Provider | For | Base URL | Key |
|---|---|---|---|
| **OpenRouter** | Claude Code | `https://openrouter.ai/api` | your OpenRouter key (`sk-or-…`) |
| **OpenRouter** | Codex / OpenAI agents | `https://openrouter.ai/api/v1` | your OpenRouter key (`sk-or-…`) |
| **Ollama** (local) | Codex / OpenAI agents | `http://localhost:11434/v1` | any value (Ollama ignores it) |

For Claude Code, point at OpenRouter's Anthropic-compatible endpoint
(`…/api`, **not** `…/api/v1`). For Codex and the OpenAI-agents harness, use
the OpenAI-compatible `…/api/v1`.

</details>

## Deploy a server (and use it from your phone📱)

Run the server somewhere with a stable URL and your sessions become reachable
from anywhere, including your phone. The web UI is built for mobile, so you get
the same chat, sub-agents, terminals, and files, in sync with your laptop.

[`deploy/README.md`](deploy/README.md) is the full guide, kept from the upstream project. Docker Compose runs the server on any host you have (a VPS,
a home server). **Render**, **Railway**, **Fly.io**, **Hugging Face Spaces** and
**Cloudflare** have configs, but each pulls a server image that isn't published
yet, so for now you build the image yourself and point the config at it.
**Databricks Apps** (backed by Lakebase Postgres and Unity Catalog Volumes) is
covered too — and a **Cloudflare quick tunnel** (public) or **Tailscale**
(private) reaches a server running on your own laptop without a deploy. The
server can also run each session in its own
[Docker sandbox](#run-each-session-in-a-docker-sandbox) or Kubernetes pod, so no
laptop has to stay online. The guide also covers database options, sandbox
setup and [branding/white-labeling](deploy/README.md#branding-white-labeling).

> [!IMPORTANT]
> No Neutral image is published yet, so the Docker Compose file's default
> `ghcr.io/zof-ai/zof-neutral-server` image does not exist. Build this checkout: in `deploy/docker`, set `ZOF_NEUTRAL_IMAGE` to an image name
> of your own and run `docker compose up --build`. Our Azure deploy with Zof's
> settings is in [deploy/azure/README.md](deploy/azure/README.md).

Once the server is up, sign in and register your laptop as a host:

```bash
zof-neutral login https://your-host    # sign in once; run / attach / host reuse the token
zof-neutral host  https://your-host    # new sessions can now run on this machine
```

> [!TIP]
> On your own network you don't need a deploy. Open your machine's LAN
> address on your phone (e.g. `http://192.168.x.x:6767`).

### Run each session in a Docker sandbox

If you self-host with Docker, the server can start every managed session in
its own disposable container on the same machine. It is built into Neutral:
free, with no sandbox vendor or cloud account, and you can switch providers at
any time. Each sandbox:

- runs under gVisor, rootless Docker or user namespaces (plain rootful Docker
  is refused unless you accept it);
- runs as a non-root user with a read-only root filesystem, no capabilities,
  `no-new-privileges`, and pids, memory and CPU limits;
- mounts only its own workspace volumes, never the Docker socket or host paths;
- sits on an internal network whose only way out is a gateway that relays the
  server port and, if you allow it, proxies public addresses or an allow-list;
- reaches models and git only through a proxy that the server runs for that
  session, so no model key or git token ever enters the box. This includes
  providers served by the [model relay](deploy/relay/README.md#docker-sandboxes);
- is removed when the session ends, or within a minute of its 24-hour lifetime;
- counts toward a per-machine cap (4 running sandboxes by default).

Build the host image, then start the stack with the overlay:

```bash
docker build -t zof-neutral-host:local --target host -f deploy/docker/Dockerfile .
cd deploy/docker
ZOF_NEUTRAL_DOCKER_HOST_IMAGE=zof-neutral-host:local \
  docker compose -f docker-compose.yaml -f docker-compose.docker-sandbox.yaml up -d
docker compose exec zof-neutral zof-neutral sandbox docker-check
```

On Docker Desktop or another daemon without gVisor, rootless Docker or user
namespaces, `docker-check` says so. On a machine only you use, add
`ZOF_NEUTRAL_DOCKER_ALLOW_SHARED_KERNEL=1` to the `up` command to accept the
shared kernel.

GitHub repositories open with your own GitHub connection or, once this server has a
Zof address, only through Zof. A repository that isn't connected is opened without
signing in, so only public ones work, and git says what to connect. If the Zof
connection is broken or unreachable, a new sandbox with a GitHub repository doesn't
start. An existing Docker sandbox still starts, but git inside it can't reach GitHub;
on Kubernetes, waking may clone again, and that fails until the connection works.

Not yet supported from a sandbox:

- `git push`, because the proxy is read-only.
- `gh` and opening pull requests, because the box holds no GitHub token.
- Landing a room's work. Support for this is coming.

These rules apply to sandboxes that use the proxy, meaning those with a GitHub
repo or a keyed or relay model:

- After a server restart, these sandboxes are ended cleanly, and the session's
  next message starts a fresh one.
- Give each server its own data folder: two servers that share one end each
  other's sandboxes that use the proxy.

The overlay gives the server the Docker socket, which is root-equivalent on
that host. [Docker sandboxes](deploy/docker/README.md#docker-sandboxes)
covers the risk, isolation, the network modes and every option.

### Add your own sandbox provider

Core ships the `docker`, `kubernetes` and `agent_sandbox` providers. To run
sessions on another sandbox service, write a small package: implement
`SandboxHostLauncher` (add `SandboxExecTransport`, or extend
`ExecModelHostLauncher`, if you exec into a running box), register it under the
`zof_neutral.sandbox_providers` entry point, and name it in the server's
`sandbox.provider`. No change to Neutral is needed.
[Sandbox providers](docs/extending/sandbox_providers.md) has a worked example.

The Modal, Daytona, Blaxel, CoreWeave, E2B, Gensee, Islo, OpenShell, Boxlite,
microsandbox, AWS Lambda MicroVM and Databricks sandbox adapters are no longer
in core. A config that names one stops the server at startup and says which
providers remain.

## Collaborate with your team

Neutral supports **multi-user accounts**, controlled by one environment
variable:

```bash
ZOF_NEUTRAL_AUTH_ENABLED=1 zof-neutral server --background
```

The Quick start turns it on, and the **Docker deploy in
[Deploy a server](#deploy-a-server-and-use-it-from-your-phone) turns it on for
you** (`ZOF_NEUTRAL_AUTH_ENABLED` defaults to `1` there).

For `zof-neutral start`, the order is: `--accounts` or `--no-accounts`, then
`ZOF_NEUTRAL_AUTH_ENABLED`, then what the data folder used before, then on.

### Invite your teammates

Sign in to the web app as the admin you created on first start. Then open
**Settings → Members → Invite member** to create a single-use invite link, no
email server needed. Send it privately; your teammate opens it, chooses a
username and password, and they're in. Sign-up is invite-only.

> [!NOTE]
> Teammates need to be able to reach the server. A local server is only
> reachable on your network; for anyone off it, deploy an always-on host
> (see [Deploy a server](#deploy-a-server-and-use-it-from-your-phone)).

### Code together

- **Share a live session.** Hit **Share** in the web UI and send the link;
  teammates watch your agent work and chat with it in real time. Give them
  **Can edit** so they can post in the room.
- **Share with everyone who can sign in.** Admins can allow public Edit in
  **Settings > Sharing > Maximum public permission**. Owners then choose
  **Share > General access > Edit**. The default stays Read.
- **Leave a shared session.** Done with a session someone shared with you?
  Pick **Leave session** from its sidebar row menu to drop it from your
  sidebar. Nothing is deleted — the owner keeps it and can share it again.
- **Co-drive.** A teammate co-attaches to your running session; their
  messages execute on **your** machine. Great for pairing or handing the
  keyboard to a domain expert mid-investigation.

  ```bash
  zof-neutral attach <session_id>
  ```

- **Fork.** Clone a conversation onto your own machine and continue
  independently from the fork point.

  ```bash
  zof-neutral run --fork <session_id>
  ```

> [!TIP]
> Want your team to sign in with the logins they already have (**Google,
> GitHub, Okta, Microsoft**)? Set `ZOF_NEUTRAL_OIDC_ISSUER` plus a client ID
> and secret on your deployed server and restart. The full walkthrough,
> domain allowlists, and the proxy-only `header` auth mode are covered in
> [`deploy/README.md#auth`](deploy/README.md#auth).

## Govern your agents with policies

**Policies** decide what an agent may do: run shell commands, edit files,
spend tokens. They check every action and either allow it, block it, or pause
to ask you first.

- **In the web UI**: open a session's info panel to browse the available
  policies and toggle them on or off.
- **In chat**: ask. *"Add a policy that asks me before running shell
  commands."* The agent sets it up for you.

Want defaults that apply to everyone, or to a specific agent? Define them in
your server config or an agent's YAML:

```yaml
policies:
  approve_shell:
    type: function
    handler: zof_neutral.policies.builtins.safety.ask_on_os_tools   # ask before shell / file writes
  cap_calls:
    type: function
    handler: zof_neutral.policies.builtins.safety.max_tool_calls_per_session
    factory_params:
      limit: 50                    # cap how many tools one session can call
  budget:
    type: function
    handler: zof_neutral.policies.builtins.cost.cost_budget
    factory_params:
      max_cost_usd: 5.00           # hard spend cap...
      ask_thresholds_usd: [3.00]   # ...with a soft warning on the way
```

Policies stack across three levels, **server-wide** (admin), **per-agent**
(developer), and **per-session** (you), with the stricter session rules
checked first. Spend caps and access limits ship as builtins.

See the [policy guide](docs/POLICIES.md) for the full catalog and trust model.

These policies govern what an agent may do while it works. They are separate
from Zof's checks, which test a change after it is made.

## Write your own agent

An agent is a short YAML file: your prompt, your tools — local Python
functions, MCP servers, and sub-agents a supervisor can delegate to. You don't
have to write it by hand: agents can build agents, so describe the agent you
want in any chat and it authors the file for you.

```yaml
name: my_agent
prompt: You are a helpful data analyst.

executor:
  harness: claude-sdk          # or: claude-native, codex, codex-native, cursor,
                               # cursor-native, opencode-native, goose,
                               # goose-native, kiro-native, antigravity,
                               # antigravity-native, copilot, devin-native,
                               # qwen, qwen-native, kimi, kimi-native, hermes,
                               # hermes-native, pi, pi-native, grok, jcode,
                               # openai-agents, open-responses, acp:<slug>

tools:
  # A local Python function (schema auto-generated from the signature)
  word_count:
    type: function
    callable: mypackage.mymodule.word_count

  # Tools from an MCP server (a local command, or a remote URL)
  docs:
    type: mcp
    url: https://example.com/mcp

  # A sub-agent the supervisor can delegate to
  researcher:
    type: agent
    prompt: Search for relevant information and summarize it.
    tools:
      word_count: inherit
```

Run it with:

```bash
zof-neutral run path/to/my_agent.yaml
```

The same file can declare sub-agents and reviewers. For a fuller example, see
Polly at [`examples/polly/`](examples/polly/), and the
[Agent YAML spec](docs/AGENT_YAML_SPEC.md) for the full schema.

For centrally managed remote tools, reusable account connections, and a gateway
with session policies around built-in or external backends, see the
[MCP registry and gateway prototype](examples/mcp-registry/README.md).
Direct MCP requests use the caller's connected account. A shared session's runner
uses its authenticated account (normally the owner), while policies evaluate the
turn's initiating user. Databricks connections ask for a workspace URL before
OAuth. KMS limits serialized grants to 4096 bytes; use Vault for larger grants.

## Telemetry

Neutral sends no usage data to the upstream project. Its telemetry points only to
Zof, and it is currently off because no Zof collection service is running.
To opt out for good, set `DO_NOT_TRACK=1` or `ZOF_NEUTRAL_DISABLE_TELEMETRY=true`,
or put `telemetry: false` in `~/.zof-neutral/config.yaml`.
`ZOF_NEUTRAL_TELEMETRY_CONFIG_URL` overrides the config location for local testing
only. The automatic update check runs only when you have configured a package
index, and the desktop app checks for updates only on Zof's feed.

## Status and roadmap

Neutral is early. New work lands on the `dev` branch first.

**On `dev` today:**

- Shared rooms for people and coding agents, with invites and edit access.
- `@Zof` anywhere in a message gets a direct answer in the room, marked as advice.
- `@Zof, check this` on a posted commit, with the result and a receipt in the room.
- Checks on any repository the workspace's company connected, confirmed with the Zof Control Plane.
- Receipt privacy in Zof's view of room history.
- Personal Zof workspace sign-ins, stored encrypted, including with Azure Key Vault.
- Official logos beside Claude and Codex replies.
- A plain reply when you tag an agent that isn't in the room.
- A plain reply that explains how to check a commit when you type its ID.
- Several coding agents and people in one room: add Claude Code or Codex from the agent list, tag them in order in one message, and ask `@Zof` to test their combined change. See [docs/agents-in-rooms/DESIGN.md](docs/agents-in-rooms/DESIGN.md).

**Next** (tracked in [issue #49](https://github.com/Zof-AI/neutral/issues/49)):

- The room's verdict comes from the company's policy in the Zof Control Plane, with the receipt as evidence.
- The **Connect to Zof** button for workspace admins in Neutral.
- Read the receipt aloud.
- The hosted pilot.

## Contributing

- Open pull requests against `dev`, not `main`.
- The team coordinates on the team board (private).
- [CONTRIBUTING.md](CONTRIBUTING.md) explains setup, tests and checks, and [docs/LAYOUT.md](docs/LAYOUT.md) where the code lives.

## Licence

Neutral is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for copyright and third-party notices.

<p align="center"><sub>Neutral by Zof</sub></p>
