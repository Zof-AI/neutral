import { useRef, useState } from "react";
import { CheckIcon, CopyIcon, ExternalLinkIcon } from "lucide-react";
import {
  AddFlowDialog,
  AddFlowField,
  type AddFlowDone,
  type AddFlowSummary,
} from "@/components/add-flow/AddFlowDialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { withBasePath } from "@/lib/basePath";
import { copyText } from "@/lib/clipboard";
import {
  checkOAuthClient,
  connectErrorText,
  createFromTemplate,
  setOAuthClient,
  startConnectorSignIn,
} from "@/lib/connectorsApi";
import { integrationsPath, type IntegrationsTabId } from "@/lib/integrationsPaths";
import { INTEGRATION_DETAIL_ENTRY } from "@/pages/settings/search/catalog/integrations";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import type { IntegrationItem } from "./integrationsModel";

const SETUP_DOCS = "https://github.com/Zof-AI/zof-neutral";

function genericSteps(title: string): string[] {
  return [
    `In ${title}'s developer settings, create an app for Neutral.`,
    "Enter the redirect URL below in that app.",
    "Copy the app's Client ID and client secret into the fields below.",
  ];
}

function credentialError(value: string, name: string): string | undefined {
  if (!value.trim()) return `Enter the ${name}.`;
  return /\s/.test(value.trim()) ? `A ${name} can't contain spaces.` : undefined;
}

/** A value to paste into the provider's page, with its own Copy button. */
function CopyRow({
  label,
  value,
  part,
}: {
  label: string;
  value: string;
  part: "copyRedirect" | "copyScopes";
}) {
  const [copied, setCopied] = useState(false);
  const [failed, setFailed] = useState(false);
  const copy = () => {
    setFailed(false);
    copyText(value)
      .then(() => setCopied(true))
      .catch(() => setFailed(true));
  };
  return (
    <div className="space-y-1">
      <p className="text-xs font-medium">{label}</p>
      <div className="flex items-start gap-2 rounded-md border border-border bg-muted/50 py-1.5 pr-1.5 pl-2.5">
        <code className="min-w-0 flex-1 py-1 text-xs [overflow-wrap:anywhere] select-all">
          {value}
        </code>
        {part === "copyRedirect" ? (
          <Button
            type="button"
            size="xs"
            variant="outline"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "copyRedirect")}
            onClick={copy}
          >
            {copied ? <CheckIcon /> : <CopyIcon />}
            {copied ? "Copied" : "Copy"}
          </Button>
        ) : (
          <Button
            type="button"
            size="xs"
            variant="outline"
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "copyScopes")}
            onClick={copy}
          >
            {copied ? <CheckIcon /> : <CopyIcon />}
            {copied ? "Copied" : "Copy"}
          </Button>
        )}
      </div>
      <span role="status" className="sr-only">
        {copied ? `${label} copied` : ""}
      </span>
      {failed && (
        <p className="text-xs text-destructive">Couldn't copy. Select the text and copy it.</p>
      )}
    </div>
  );
}

/** Three steps that give this server its own app with a provider, then the admin's own sign-in. */
export function AppSetupDialog({
  item,
  tab,
  redirectUri,
  navigate,
  onLeave,
}: {
  item: IntegrationItem;
  tab: IntegrationsTabId;
  redirectUri: string | null;
  navigate: (url: string) => void;
  /** Leaves the steps, saying what a Save already did: the connector it added, the app it stored. */
  onLeave: (addedId: string | null, saved: boolean) => void;
}) {
  const [clientId, setClientId] = useState("");
  // Write-only: it lives only while the steps are open and is never shown again.
  const [secret, setSecret] = useState("");
  // A retry after a failed save must not add the app twice.
  const added = useRef<string | null>(item.connector?.id ?? null);
  const saved = useRef(false);
  const { title, template } = item;
  const setup = template?.setup ?? null;
  const idError = credentialError(clientId, "Client ID");
  // A custom server may use an app with no secret.
  const secretNeeded = setup !== null;
  const secretError = secretNeeded || secret ? credentialError(secret, "client secret") : undefined;
  const insecure = setup?.requires_https === true && redirectUri?.startsWith("http://") === true;

  async function test(): Promise<AddFlowSummary> {
    const { accepted } = await checkOAuthClient({
      connectorId: added.current ?? undefined,
      templateId: template?.id,
      clientId,
      clientSecret: secret.trim(),
    });
    return {
      heading: accepted
        ? `${title} accepted these`
        : `${title} couldn't confirm these. Signing in will show whether they're right.`,
      facts: [{ label: "Next", value: `Save, then sign in to ${title}` }],
      groups: [],
    };
  }

  async function save(): Promise<AddFlowDone | void> {
    if (added.current === null && template) {
      added.current = (await createFromTemplate(template.id)).id;
    }
    const id = added.current;
    if (id === null) return;
    await setOAuthClient(id, clientId, secret.trim() || undefined);
    saved.current = true;
    const signIn = async () =>
      navigate(await startConnectorSignIn(id, withBasePath(integrationsPath(tab, id))));
    try {
      await signIn();
    } catch (e) {
      // The app is saved, so only the sign-in is left to try again.
      return {
        message: `${title} is set up, but sign-in didn't start. ${connectErrorText(e, title)}`,
        action: { label: "Sign in", run: signIn },
      };
    }
  }

  return (
    <AddFlowDialog
      open
      title={`Set up ${title}`}
      help={`You do this once. After that, everyone here can connect their own ${title} account.`}
      valid={!idError && !secretError && redirectUri !== null}
      values={JSON.stringify([clientId.trim(), secret.trim()])}
      check={test}
      onAdd={save}
      onOpenChange={(open) => {
        if (!open) onLeave(added.current, saved.current);
      }}
      errorText={(e) => connectErrorText(e, title)}
      save={{ label: "Save and sign in", busy: "Saving…" }}
    >
      {redirectUri === null && (
        <p role="alert" className="text-sm text-destructive">
          Neutral doesn't know its own web address yet, so sign-in can't work. Ask the person who
          runs it to set the address.
        </p>
      )}
      {insecure && template && (
        <p className="rounded-md border border-amber-500/40 bg-amber-500/10 p-2.5 text-xs">
          {title} asks for an https address. This one is {new URL(redirectUri!).origin}, so {title}{" "}
          may refuse it. Give Neutral an https address before you create the app.{" "}
          <a
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "setupHelp")}
            className="font-medium underline underline-offset-2"
            href={`${SETUP_DOCS}#set-up-${template.id}`}
            target="_blank"
            rel="noreferrer"
          >
            How to do that
          </a>
        </p>
      )}
      <ol className="space-y-2.5 text-sm">
        {(setup?.steps ?? genericSteps(title)).map((step, index) => (
          <li key={step} className="flex gap-2.5">
            <span
              aria-hidden
              className="flex size-5 shrink-0 items-center justify-center rounded-full bg-muted text-xs font-medium"
            >
              {index + 1}
            </span>
            <span className="min-w-0 space-y-2">
              <span className="block">{step}</span>
              {index === 0 && setup && (
                <Button asChild size="sm" variant="outline">
                  <a
                    {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "openProvider")}
                    data-add-flow-start
                    href={setup.app_url}
                    target="_blank"
                    rel="noreferrer"
                  >
                    Open {title}
                    <ExternalLinkIcon />
                  </a>
                </Button>
              )}
            </span>
          </li>
        ))}
      </ol>
      {redirectUri !== null &&
        (setup ? (
          // The link in step 1 already fills these in.
          <details className="text-sm">
            <summary
              {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "enterByHand")}
              className="w-fit cursor-pointer rounded-sm text-xs text-muted-foreground hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
            >
              Need to enter these by hand?
            </summary>
            <div className="mt-2 space-y-3">
              <CopyRow label="Redirect URL" value={redirectUri} part="copyRedirect" />
              {setup.scopes.length > 0 && (
                <CopyRow
                  label="Permissions to allow"
                  value={setup.scopes.join(", ")}
                  part="copyScopes"
                />
              )}
            </div>
          </details>
        ) : (
          <CopyRow label="Redirect URL" value={redirectUri} part="copyRedirect" />
        ))}
      <AddFlowField label="Client ID" error={idError}>
        {(field) => (
          <Input
            id={field.id}
            aria-invalid={field["aria-invalid"]}
            aria-describedby={field["aria-describedby"]}
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "clientId", { runtime: title })}
            autoComplete="off"
            spellCheck={false}
            value={clientId}
            onChange={(e) => setClientId(e.target.value)}
          />
        )}
      </AddFlowField>
      <AddFlowField
        label={secretNeeded ? "Client secret" : "Client secret (optional)"}
        hint="Stored encrypted. It's never shown again."
        error={secretError}
      >
        {(field) => (
          <Input
            id={field.id}
            aria-invalid={field["aria-invalid"]}
            aria-describedby={field["aria-describedby"]}
            {...settingsControlProps(INTEGRATION_DETAIL_ENTRY, "clientSecret", { runtime: title })}
            type="password"
            autoComplete="off"
            value={secret}
            onChange={(e) => setSecret(e.target.value)}
          />
        )}
      </AddFlowField>
    </AddFlowDialog>
  );
}
