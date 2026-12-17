import { useState } from "react";
import { Button } from "@/components/ui/button";
import { OnboardingBackButton, OnboardingHeading } from "./primitives";

export function CliInstallStep({
  onBack,
  onRecheck,
  onConnectAnyway,
}: {
  onBack: () => void;
  onRecheck?: () => Promise<boolean>;
  onConnectAnyway?: () => void;
}) {
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string>();
  const recheck = async () => {
    setChecking(true);
    setError(undefined);
    try {
      if (!(await onRecheck?.())) {
        setError("Neutral CLI not found. Make sure zof-neutral is on your PATH, then check again.");
      }
    } catch {
      setError("Could not check for the Neutral CLI. Please try again.");
    } finally {
      setChecking(false);
    }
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
      <p className="text-sm text-muted-foreground">
        Check that <code>zof-neutral --version</code> works in a new terminal, or leave the checkout
        at <code>~/neutral</code> (or <code>~/zof-neutral</code>).
      </p>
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
        <Button loading={checking} disabled={!onRecheck} onClick={recheck}>
          Check again
        </Button>
      </div>
    </div>
  );
}
