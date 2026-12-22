# Claude Code in sandboxes

Claude Code in a Docker or Kubernetes sandbox can use your own Claude API key. The key stays
on the server and never enters the sandbox.

## Add your key

1. Create an API key in the [Claude Console](https://platform.claude.com/).
2. In Neutral, open **Settings > Integrations > Accounts** and find **Claude**.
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

This form takes API keys only, so it refuses a subscription token from `claude setup-token`.
A server admin can set one for the whole server instead (see below). You can also run Claude
Code on your own computer: join it to the server as a host (`zof-neutral host`) and it uses
that computer's own `claude` login. A server's model relay applies only to the computers whose
own config turns it on.

## For admins

The feature is on by default, because the people who run a server run their own sandboxes.
Add `-own_claude_key` to `ZOF_NEUTRAL_FEATURES` to turn it off. Saved keys then stop being used
within a minute, including by running sandboxes, and Settings hides the card. They stay encrypted on the server
and are used again if you turn it back on.

## A Claude credential for the whole server

The person who runs the server can give every Docker and Kubernetes sandbox one Claude
credential, kept on the server. Set exactly one reference in the server config:

```yaml
sandbox:
  provider: docker
  server_url: https://neutral.example.com
  claude:
    api_key_ref: env:ANTHROPIC_API_KEY            # a Claude Console API key
    # or: oauth_token_ref: env:CLAUDE_CODE_OAUTH_TOKEN   # from `claude setup-token`
```

- A reference is `env:VAR`, `file:/path` (for example a mounted Kubernetes Secret) or
  `keychain:name`. The server refuses to start if the block holds the value itself.
- A subscription token is the operator's own, for their own use under Anthropic's terms.
- `api_key_ref` must hold an API key and `oauth_token_ref` a subscription token
  (`sk-ant-oat…`). A mismatch, an unset variable or an unreadable file turns Claude Code off
  rather than send the wrong thing; the server logs which reference is wrong, never its value.
- Each sandbox's proxy reads the reference at most once a minute, so a rotated value applies
  within a minute, without a restart.

It travels like a personal key: through each sandbox's credential proxy, on the same model
paths only. An API key goes in `x-api-key`. A subscription token goes as
`Authorization: Bearer` with the `anthropic-beta` OAuth value Claude Code uses. The sandbox
holds only its proxy token.

Which credential a sandbox uses:

1. The sandbox owner's own saved key, if they have one.
2. Otherwise the server's credential.
3. With neither, Claude Code sessions in that sandbox are refused with a message that says how
   to add a key. Other agents still run.

Settings shows each person whether the server has a credential and which kind, never its value.
The model relay doesn't change this: with the relay on, relay agents use the relay and Claude
Code uses this credential.

If the server limits New Chat with `restrict_to_agent_names`, add Claude Code to the list so
people can pick it:

```yaml
restrict_to_agent_names: [zof, claude-native-ui, codex-native-ui]
```
