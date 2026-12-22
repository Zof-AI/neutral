# Claude Code in sandboxes with your own key

Claude Code in a Docker or Kubernetes sandbox can use your own Claude API key. The key stays
on the server and never enters the sandbox.

## Add your key

1. Create an API key in the [Claude Console](https://platform.claude.com/).
2. In Neutral, open **Settings > Accounts** and find **Claude**.
3. Paste the key and choose **Save key**.

New sandboxes you start use it for Claude Code. Sandboxes that were already running keep their
setup until you start a new session. **Remove key** stops every sandbox you own from using it
within a minute.

The usage is billed to your own Claude Console account.

If you share a session that runs in your sandbox, everyone who can prompt it uses your key too.
Their prompts to Claude Code are billed to you.

## How it stays out of the sandbox

- The server keeps the key encrypted, with the same credential key it uses for GitHub
  connections. A server without a credential key doesn't offer the card.
- Each sandbox has its own credential proxy on the server. The sandbox's Claude Code points at
  that proxy and holds only the proxy's per-sandbox token. The proxy adds your key to each
  request and sends it to the Anthropic API.
- The proxy reads the key at most once a minute, and only for sandboxes you started. Another
  person's sandbox, including one in the same room, has no route to it and its token doesn't
  open your sandbox's proxy.
- Only model calls carry the key (`/v1/messages`, token counting and the model list). Every
  other Anthropic API path is refused.
- The key isn't written to logs, the sandbox's environment or files, and Settings never shows
  it again after you save it.
- The proxy stops when the sandbox ends, so the route ends with it.

Other coding agents in the sandbox keep using the server's own setup, including its model
relay if it has one.

## Subscription logins

A Claude subscription token from `claude setup-token` is yours, for your own use under
Anthropic's terms. Anthropic doesn't allow apps to collect, store or forward Claude.ai
credentials or session tokens, so Neutral's server refuses one if you paste it.

To use your subscription, run Claude Code on your own computer: join it to the server as a
host (`zof-neutral host`) and it uses that computer's own `claude` login. A server's model
relay applies only to the computers whose own config turns it on.

## For admins

The feature is on by default, because the people who run a server run their own sandboxes.
Add `-own_claude_key` to `ZOF_NEUTRAL_FEATURES` to turn it off. Saved keys then stop being used
within a minute, including by running sandboxes, and Settings hides the card. They stay encrypted on the server
and are used again if you turn it back on.
