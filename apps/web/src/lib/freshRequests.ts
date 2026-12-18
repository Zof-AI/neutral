// When each request from an agent arrived, until it's announced. One that was already waiting
// when its chat opened is never in here.
const arrivals = new Map<string, number>();

/** Long enough to draw the card; a chat opened later shows an old request. */
export const FRESH_REQUEST_MS = 5000;

/** The live stream calls this when an agent asks for something, also for a chat off screen. */
export function noteRequestArrived(requestId: string): void {
  arrivals.set(requestId, Date.now());
}

/** Whether the request just arrived; true only once, so a card that mounts again stays quiet. */
export function takeFreshRequest(requestId: string): boolean {
  const arrivedAt = arrivals.get(requestId);
  arrivals.delete(requestId);
  return arrivedAt !== undefined && Date.now() - arrivedAt < FRESH_REQUEST_MS;
}
