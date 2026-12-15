// Requests from an agent that arrived while the app was open and haven't been announced. One
// that was already waiting when its chat opened is never in here.
const fresh = new Set<string>();

/** The live stream calls this when an agent asks for something. */
export function noteRequestArrived(requestId: string): void {
  fresh.add(requestId);
}

/** Whether the request just arrived; true only once, so a card that mounts again stays quiet. */
export function takeFreshRequest(requestId: string): boolean {
  return fresh.delete(requestId);
}
