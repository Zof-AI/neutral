# Set up Zof on a self-hosted Neutral server

For whoever runs this Neutral server. Two steps; restart Neutral after each.

1. **Connect the Zof service.** Set `ZOF_COPILOT_URL`, `ZOF_CONTROL_PLANE_URL` and this server's
   instance credential `ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL` from your Zof Console. Then bind
   each Neutral workspace to its Zof company in the Zof Console. `@Zof` then answers in that
   workspace's rooms. Copilot needs no shared secret or tenant ID.
2. **Offer personal Zof Console sign-in (optional).** Set `ZOF_CONSOLE_ORIGIN` and
   `ZOF_NEUTRAL_CREDENTIAL_CIPHER` (needs Neutral's accounts sign-in). Each person then connects their own account under
   **Settings → Integrations → Zof**, and approves it in Zof Console.

`zof-neutral start`, `run` and `host` pass the Zof URLs (`ZOF_CONTROL_PLANE_URL`,
`ZOF_CONSOLE_ORIGIN`, `ZOF_COPILOT_URL`, `ZOF_VERIFICATION_URL`) to the server they start, but
never the Zof tokens. For that server, connect from the app instead.

Keep these values in your secret store, never in the repository. For the Azure pilot, see
`deploy/azure/README.md`.
