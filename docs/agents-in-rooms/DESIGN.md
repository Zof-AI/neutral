# Several coding agents and people in one room

Issue #49, item 4. This is the design as built. The UI pieces follow the list in the UI section below.

## Decisions

1. **No limit** on people or agents. An agent's process starts on its first tag and stops after 15 quiet minutes.
2. **Anyone who can edit the room** can tag any agent and ask Zof.
3. **People bring their own agents.** The person who adds an agent runs it on their own computer, with their own Claude or Codex sign-in. The server checks room access on every message.
4. **One message can tag several agents.** They act in order. A message with no tag goes to the room's default agent. A tag for a known agent that isn't in the room gets the #51 notice.
5. **Zof checks the combined change** of all agents. Each agent works on its own branch. Zof merges them in a temporary worktree and verifies that commit.
6. **Replies show file chips** with the patch behind each one. Raw tool output stays out of the room.

## How a room is built

A session has one runner, one harness and one folder. A second coding agent can't run inside the room's own session, so each added agent is its own session.

- **The room** is the session people open and share. Its own agent is the **default agent**. A room with one agent works as it always has.
- **A member agent** is an ordinary session that the server creates for the person who added it:
  - It runs on that person's host. That is the room's host when they own it, otherwise their first live host.
  - It works in the room's folder, on its own branch `neutral/<room>/<key>` in a new git worktree.
  - It carries labels `neutral.room` and `neutral.room_agent`, which point back to the room.
- **The room lists its members** in one label per agent, `neutral.agent.<key>`, holding `{h: harness, by: adder, s: session, at: added, m: model}`. One label per agent keeps each value under the 256-character label limit.

Only the adder can read a member session directly. Everyone else sees its replies in the room.

Clients can't set `neutral.*` labels. Before the server uses a member, it checks three things: the member's session points back to the room, the session belongs to the adder, and the adder can still edit the room. Adding, starting and removing agents happen one at a time per room. So do routed turns.

## API

All of these are additive.

| Route | Access | What it does |
| --- | --- | --- |
| `GET /v1/sessions/{room}/members` | read | People with their role, agents with status (`working`, `idle` or `offline`), `default` and `removable`, whether Zof is here, and the agents that can be added. |
| `POST /v1/sessions/{room}/agents {harness, model?}` | edit | Adds `claude-native` or `codex-native`. Returns the agent with status `offline`. Its session is made on its first tag. |
| `DELETE /v1/sessions/{room}/agents/{key}` | edit, and the adder or the room owner | Stops and archives the member session. Its branch and past replies stay. |

The room's stream also carries two events: `room.agent_status {key, status}` and `room.members_changed`.

## Routing

This happens in `routes_events.py`, at the same point as the #45 Zof branch.

- **Only a leading tag routes.** Later tags count only when they start a sentence, after `.`, `!`, `?` or a new line. `@Claude Code, reuse the payment ID. @Zof, retest.` is two turns: Claude Code first, then Zof.
- **Today's paths are unchanged** when a message has no tag, tags only the default agent, tags only an absent agent (#51), or tags only Zof without a test request (#45).
- **A routed message** is stored once in the room under the server-reserved `room_agent_<32hex>` response ID and published as consumed. The room's own runner gets nothing. The turns then run in order in the background:
  - **An agent turn** is delivered to the member session as its adder, through the saved-input queue, so a member that is still starting gets it when its runner connects. When the turn ends, the server mirrors the agent's last non-commentary reply into the room. The reply carries the agent's name, so the #48 logo shows. The server then posts a file chip.
  - **A Zof turn** with a test request ("test", "retest", "check", "charge twice", …) runs the combined check. Any other Zof turn gets #45 advice.
  - **An absent agent** gets the #51 notice, which now says to add the agent from the agent list.
- **A step that fails stops the message.** Later steps build on earlier ones, so when an agent's turn fails, times out or can't start, the rest don't run, and Zof says which and why: "Zof's retest didn't run because Claude Code's turn failed."
- **Access is checked again** before each turn. If the sender lost edit access mid-message, the remaining turns don't run.
- **Clients can't post** under `room_agent_`, as with `zof_speaker_`.

## What an agent sees

Each message an agent receives carries the room messages it hasn't seen since its last turn, at most 20, with names. They come from the same room view Zof uses, so receipt details stay masked.

That context never becomes the person's text. In the prototype, Codex echoed prepended context back as if the person had written it. Instead:

- The server holds the context against the message's stable ID.
- The context joins the message only on its way to the harness, as a `room_context` framework notice that no client can write.
- Claude Code reads notices from its one-shot context file.
- Codex gets the notice as a leading input item, and the forwarder drops that item from the echo.

## File chips

Before and after each turn, the runner snapshots the agent's tree as a commit. It does this without touching the worktree, through a temporary index and a `refs/neutral/...` ref. The chip is the diff between the two, so edits left uncommitted before the turn never show as the turn's own. When the agent's runner isn't up before the turn, the diff starts from its last snapshot, or from HEAD on its first turn.

The room gets a `neutral.room_agent.changes` resource event under the agent's reply, holding `{agent_key, agent_name, files: [{path, status, added, removed, patch, truncated}]}`. There are at most 40 files, and each patch is capped at 4,000 characters. The web shows one chip per file (path, `+N −M`), which expands to the patch.

## The combined check

On a Zof test turn in a room with members:

1. Read the room's repository binding. If the room has none, Zof says so.
2. Snapshot the default agent's tree and every started member's tree.
3. On the room's runner, add a temporary detached worktree at the first snapshot, then merge the others in order with `--no-ff`. On a conflict, abort, remove the worktree, and post the conflicting paths.
4. Push the result to `neutral/<room>/combined` on `origin`.
5. Zof posts "Testing the combined change from X and Y" with the commit link. It runs the #44 posted check on that message, so the receipt shows as usual, and then posts the result in words:
   - "Retest passed. One debit for one payment after the retry."
   - "The combined change failed the check. The retry charged the customer 2 times for one payment."

Zof reports facts. The policy verdict ("Hold") belongs to the Control Plane (item 1).

## UI

- **@ menu:** an "In this room" group with Zof and each agent.
- **Header:** "N people · N agents", with avatars.
- **Member list:** status for each agent, Add agent, and Remove for an agent you added or in a room you own.
- **Mirrored replies:** the existing bylines and logos.
- **File chips** that expand to the patch.
- **Typing:** "Claude Code is typing…" for each agent.
- **Absent agent:** the new #51 wording.

The bubble shape, composer layout and branding are unchanged.

## Free Flow

A person types one goal and presses Go. The agents plan and split the work among themselves, with no roles. Each hands over by starting a sentence with another agent's tag, read by the room's own tag rules, and ends every reply with `Status: working` or `Status: done`. When every agent is done, Zof runs the combined check, and the end goes through Land's `after_check`: on a pass the room offers Land and a link to open a pull request from `neutral/<room>/combined` into the room's base branch (else the branch it last landed on, else the repository's default). Nothing lands or merges by itself.

- **Who starts it:** a person who may edit the room. A request an agent or runner marks as its own is refused for Go and Stop, so no agent starts a run, even from inside one.
- **Who takes part:** the room's own agent, in its own copy (only Land writes the room's folder), and the agents of the person who pressed Go. Go adds the agents ready on the room's computer. Agents other people added stay out: they run on those people's computers and logins.
- **Instructions:** each agent's first turn carries the goal and the rules as the turn's hidden notice; later turns carry a short reminder.
- **Limits:** 12 turns and 45 minutes. Stop and the time limit end the current turn too. An agent that fails or is removed is out of the run, and the others go on. The run stops when no agent is left, and when the person who started it can no longer edit the room or the room is closed; that is checked between turns and every 15 seconds during one.
- **Hand-off during a run:** a person's hand-off (`start_handoff`) puts the new agent in the old one's place; its first turn in the run carries the hand-off brief.
- **People during a run:** every message, tagged or not, a lone `@Zof` or a lone tag for the room's agent included, is saved and the agents read it on their next turn. Zof says so in the room. Nothing runs outside the run.
- **One server:** the run lives in the server process. A restart ends it and the room shows it as stopped.
- **Switch:** Free Flow is on exactly when rooms are (`room_collaboration`).

## What's left

- **Agents on another computer.** The combine runs on the room's computer. An agent whose worktree is on another machine must push its branch first. Zof says so when it can't find a commit.
- **Folder per person.** A member uses the room's folder path. That works when the adder's host has the same checkout. A folder picker for the adder comes next.
- **A tagged default agent inside a multi-turn message.** It gets its turn through the saved-input queue, so the room may show that message twice.
- **Member sessions in the adder's sidebar.** The adder sees each one as "<agent> in <room>". Hiding them is a separate change.
- **Room context is lost if the server restarts** between a message being saved and its delivery. The context is held in memory, and the agent's seen marker has already moved on.
- **Codex's own terminal** still shows the room context as part of the input. Only the room transcript is cleaned.
- **Several replicas.** Status, the idle timers and the held context live in the server process. Several replicas need sticky rooms or a shared store.
- **A live checklist of several tests.** There is one payment test today. The #44 receipt shows its progress.
- **Out of scope here:** read aloud (item 3) and Control Plane verdicts (item 1). The combined check posts a normal #44 check message, so a Control Plane verdict can attach to it later.
