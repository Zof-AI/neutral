# Connector catalog entries

Each `<id>.yaml` file here is a ready-made connector that a workspace admin can add from
Settings > Integrations. Entries are loaded at server start by
`packages/neutral/src/zof_neutral/tools/connectors/templates.py`; an invalid file stops the server from starting,
so the tests catch it before a release.

## Rules

- **Official vendor server only.** `url` must be the vendor's own hosted MCP server, documented
  by the vendor at `official_server_docs`. No community servers, proxies or mirrors.
- **No tenant names.** An entry never names a workspace, company, org, repository or customer.
  Every workspace sees the same entry.
- **Reviewed like code.** An entry is added or changed only by pull request, with the same
  review as any code change. Bump `version` whenever anything in the file changes.

## Schema

```yaml
id: notes                     # lowercase, 1-40 chars, no "__"; the file name is <id>.yaml
version: 1.0.0                # semver
title: Notes
description: Read and write notes.
vendor: Example Inc.
official_server_docs: https://docs.example.com/mcp   # HTTPS
url: https://mcp.example.com/mcp                     # HTTPS, the vendor's official server
sign_in: oauth                # none | api_key | bearer | oauth | github
oauth_scopes: [notes:read]    # optional
tools:                        # known tools and their risk: read | write | destructive
  search: read
  create_note: write
tool_titles:                  # optional: what a tool does, in a person's words
  search: Search notes
setup:                        # only when the vendor registers no apps itself; see slack.yaml
  app_url: https://vendor.example.com/apps/new
  ...
egress_host: mcp.example.com  # the host the server calls go to
verified: probe               # probe (docs + unauthenticated probe) or sign_in
```

`sign_in: github` reuses the member's built-in GitHub connection when the server has a GitHub
App; otherwise it needs `setup`, and members sign in through the app an admin makes.
`sign_in: oauth` endpoints are discovered at sign-in from the server's metadata, and the
server registers one client per deployment when it allows registration; otherwise add
`setup`: an admin follows its three steps and enters the app's client id and secret once.
Unknown fields, plain HTTP URLs, a duplicate id or a file name that differs from the id are
refused.
