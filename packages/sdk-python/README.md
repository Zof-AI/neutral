# zof-neutral-client

Python client SDK for the [zof-neutral](https://github.com/Zof-AI/zof-neutral)
server API.

`zof-neutral-client` is a typed client for driving zof-neutral sessions over the
server's HTTP + SSE API — creating sessions, sending turns, and streaming
responses. It shares the `StreamEvent` / `SessionStreamEventType` types that the
server emits, so streamed envelopes are validated against a single source of
truth.

It is released in lockstep with the core `zof-neutral` package at a matching
version:

```bash
pip install zof-neutral-client
```

See the [zof-neutral repository](https://github.com/Zof-AI/zof-neutral) for full
documentation.
