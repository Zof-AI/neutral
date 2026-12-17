import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { OnboardingBackButton, OnboardingHeading } from "./primitives";

export function CliInstallStep({
  onBack,
  onRecheck,
  onConnectAnyway,
  onSetCliPath,
  onBrowseCliPath,
}: {
  onBack: () => void;
  onRecheck?: () => Promise<boolean>;
  onConnectAnyway?: () => void;
  /** Saves the path when it runs as the Neutral CLI; true when accepted. */
  onSetCliPath?: (path: string) => Promise<boolean>;
  onBrowseCliPath?: () => Promise<string | null>;
}) {
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string>();
  const [cliPath, setCliPath] = useState("");
  const run = async (check: () => Promise<boolean | undefined>, notFound: string) => {
    setChecking(true);
    setError(undefined);
    try {
      if (!(await check())) setError(notFound);
    } catch {
      setError("Could not check for the Neutral CLI. Please try again.");
    } finally {
      setChecking(false);
    }
  };
  const recheck = () =>
    run(
      async () => onRecheck?.(),
      onSetCliPath
        ? "Neutral CLI not found. Set its path below, then check again."
        : "Neutral CLI not found. Make sure zof-neutral is on your PATH, then check again.",
    );
  const applyPath = () =>
    run(
      async () => onSetCliPath?.(cliPath.trim()),
      "That path doesn't run the Neutral CLI. Check the path and try again.",
    );
  const browse = async () => {
    const picked = await onBrowseCliPath?.().catch(() => null);
    if (picked) setCliPath(picked);
  };

  return (
    <div className="flex h-full flex-col gap-4 px-2 pb-1 pt-8">
      <OnboardingHeading>Install the Neutral CLI</OnboardingHeading>
      <p className="text-base text-muted-foreground">
        Automatic installation isn&apos;t available yet. Install Neutral from source using the quick
        start steps (uv, git, and Node.js 22.13 or newer with pnpm), then return here and check
        again.
      </p>
      <Button asChild variant="outline">
        <a
          href="https://github.com/Zof-AI/zof-neutral#quick-start"
          target="_blank"
          rel="noreferrer"
        >
          Installation instructions
        </a>
      </Button>
      {onSetCliPath ? (
        <div className="flex flex-col gap-2">
          <p className="text-sm text-muted-foreground">
            Cloned somewhere else? Set the CLI path inside your clone:{" "}
            <code>.venv/bin/zof-neutral</code> on macOS and Linux, or{" "}
            <code>.venv\Scripts\zof-neutral.exe</code> on Windows.
          </p>
          <div className="flex gap-2">
            <Input
              aria-label="Path to the Neutral CLI"
              placeholder="/path/to/neutral/.venv/bin/zof-neutral"
              value={cliPath}
              onChange={(e) => setCliPath(e.target.value)}
              autoComplete="off"
              spellCheck={false}
            />
            {onBrowseCliPath && (
              <Button variant="outline" onClick={() => void browse()}>
                Browse…
              </Button>
            )}
            <Button
              variant="outline"
              disabled={checking || cliPath.trim() === ""}
              onClick={() => void applyPath()}
            >
              Use path
            </Button>
          </div>
        </div>
      ) : (
        <p className="text-sm text-muted-foreground">
          Check that <code>zof-neutral --version</code> works in a new terminal, or leave the
          checkout at <code>~/neutral</code> (or <code>~/zof-neutral</code>).
        </p>
      )}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <div className="mt-auto flex justify-between gap-2">
        <OnboardingBackButton onClick={onBack} />
        {onConnectAnyway && (
          <Button variant="outline" onClick={onConnectAnyway}>
            Continue anyway
          </Button>
        )}
        <Button loading={checking} disabled={!onRecheck} onClick={() => void recheck()}>
          Check again
        </Button>
      </div>
    </div>
  );
}
