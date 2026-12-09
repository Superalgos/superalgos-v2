// Mock of the follower's kill switch (`/api/me/kill`, SEP-14.4). Like the real API: only a signed-in session may set
// it, the choice about the disaster stop must be a JSON boolean, and nothing turns it off (`sa kill --clear` does).

import type { KillStatus } from "../src/api/types";
import type { Reply } from "./auth";

export const KILL_OFF: KillStatus = {
  on: false,
  at_ms: null,
  by: null,
  cancel_disaster_stop: false,
  handled_ms: null,
  outcome: null,
};

export function createKill(now: () => number) {
  let state: KillStatus = KILL_OFF;
  return {
    status: (): KillStatus => state,
    /** What a running follower writes back once it acted (the mock has no follower; the contract dump uses it). */
    handled(outcome: string, atMs: number): void {
      if (state.on) state = { ...state, handled_ms: atMs, outcome };
    },
    post(body: unknown, sessionAddress: string | null): Reply {
      if (sessionAddress === null) {
        return {
          status: 401,
          body: { error: "no valid session; sign in first (POST /api/auth/nonce)" },
        };
      }
      const b = (typeof body === "object" && body !== null ? body : {}) as Record<string, unknown>;
      const keys = Object.keys(b);
      if (typeof b.cancel_disaster_stop !== "boolean" || keys.length !== 1) {
        return {
          status: 400,
          body: { error: "bad request: send {cancel_disaster_stop: true|false} as JSON" },
        };
      }
      state = {
        ...KILL_OFF,
        on: true,
        at_ms: now(),
        by: "dashboard",
        cancel_disaster_stop: b.cancel_disaster_stop,
      };
      return { status: 200, body: state };
    },
  };
}
