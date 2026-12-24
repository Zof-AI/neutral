# Set up Zof on a self-hosted Neutral server

For whoever runs this Neutral server. Two steps; restart Neutral after each.

1. **Connect the Zof service.** Set `ZOF_COPILOT_URL`, `ZOF_CONTROL_PLANE_URL` and this server's
   instance credential `ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL` from your Zof Console. Then bind
   each Neutral workspace to its Zof company in the Zof Console. `@Zof` then answers in that
   workspace's rooms. Copilot needs no shared secret or tenant ID. Without the credential, set
   `ZOF_CONSOLE_ORIGIN` too: a workspace admin then chooses **Connect to Zof** on the Tests page
   or in **Settings → Integrations → Accounts**, and Neutral saves the credential it gets.
   Saving it needs the credential store's cipher: set `ZOF_NEUTRAL_CREDENTIAL_CIPHER` to
   `vault`, `kms` or `azure` with that backend's key setting, or to `local` to keep a key file
   next to Neutral's data. With Docker Compose, put these settings in `deploy/docker/zof.env`
   (copy `zof.env.example`; needs Docker Compose 2.24 or newer). In Docker, `local` keeps the key at `/data/credential-key`; set
   `ZOF_NEUTRAL_CREDENTIAL_LOCAL_KEY_FILE` to a path on a persistent volume to move it (required
   when artifacts go to S3 and no data folder is set). Until the cipher is set, admins see this
   step instead of **Connect to Zof**. Back up the `local` key file: without it, saved
   credentials can't be read.
2. **Offer personal Zof Console sign-in (optional).** Set `ZOF_CONSOLE_ORIGIN` and
   `ZOF_NEUTRAL_CREDENTIAL_CIPHER` (needs Neutral's accounts sign-in). Each person then connects their own account under
   **Settings → Integrations → Zof**, and approves it in Zof Console.

What each setting turns on: `ZOF_CONSOLE_ORIGIN` with `ZOF_CONTROL_PLANE_URL`, the Tests page;
`ZOF_COPILOT_URL`, `@Zof`; `ZOF_VERIFICATION_URL` with `ZOF_VERIFICATION_TOKEN`, commit checks and
Zof's check before **Land**. That check also needs `ZOF_CONTROL_PLANE_URL` and a Zof credential
(step 1): with either verification setting present and any of the rest missing, Land refuses. On
their own, the first three never stop Land.

`zof-neutral start`, `run` and `host` pass the Zof URLs (`ZOF_CONTROL_PLANE_URL`,
`ZOF_CONSOLE_ORIGIN`, `ZOF_COPILOT_URL`, `ZOF_VERIFICATION_URL`) to the server they start, but
never the Zof tokens. For that server, connect from the app instead, and leave
`ZOF_VERIFICATION_URL` unset: without its token, Land refuses.

Keep these values in your secret store, never in the repository. For the Azure pilot, see
`deploy/azure/README.md`.
