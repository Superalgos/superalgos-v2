import { useState } from "react";
import { api } from "../api/client";
import type { KillStatus } from "../api/types";
import { fmtTime } from "../lib/format";
import { LIVE, useApi } from "../useApi";
import { Show } from "./Remote";

/** What the switch says, in words: who set it, what happens to the disaster stop, what the follower did. */
export function killSummary(k: KillStatus): string[] {
  if (!k.on) return [];
  const lines = [
    k.at_ms === null
      ? "The kill switch is on."
      : `The kill switch is on since ${fmtTime(k.at_ms)}, set from the ${k.by ?? "unknown"}.`,
    k.cancel_disaster_stop
      ? "Disaster stop: cancelled too."
      : "Disaster stop: kept resting at the exchange, the open position's floor.",
  ];
  lines.push(
    k.outcome === null
      ? "Waiting for the running follower to act on it at its next poll. If none runs, orders an earlier run left at the exchange stay open."
      : `Follower: ${k.outcome}.`,
  );
  return lines;
}

/**
 * SEP-14.4: one action that cancels the follower's open orders and stops all following. It asks once more before
 * acting, and the user chooses there whether the disaster stop is kept (the default) or cancelled too. Only a wallet
 * session for the follower may set it; turning it off is `sa kill --clear` at the follower's machine.
 */
export function KillSwitch({ signedIn }: { signedIn: boolean }) {
  const [epoch, setEpoch] = useState(0);
  const status = useApi(api.killStatus, String(epoch), LIVE);
  const [confirming, setConfirming] = useState(false);
  const [cancelStop, setCancelStop] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const kill = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.kill(cancelStop);
      setConfirming(false);
      setEpoch((n) => n + 1);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <section aria-labelledby="kill-h">
      <h2 id="kill-h">Kill switch</h2>
      <Show remote={status}>
        {(k) =>
          k.on ? (
            <div className="warnbox" role="status">
              {killSummary(k).map((line) => (
                <p key={line}>{line}</p>
              ))}
              <p>
                Following stays stopped, across restarts, until you run <code>sa kill --clear</code>{" "}
                at the follower's machine.
              </p>
            </div>
          ) : (
            <>
              <p className="lede">
                Cancels your follower's open orders and stops all following until you turn it off at
                the follower's machine. Open positions are not sold.
              </p>
              {!signedIn ? (
                <p className="muted">Sign in with the follower's wallet to use the kill switch.</p>
              ) : !confirming ? (
                <button type="button" className="btn danger" onClick={() => setConfirming(true)}>
                  Kill switch…
                </button>
              ) : (
                <fieldset className="killconfirm">
                  <legend>Stop all following now?</legend>
                  <label>
                    <input
                      type="radio"
                      name="disaster-stop"
                      checked={!cancelStop}
                      onChange={() => setCancelStop(false)}
                    />{" "}
                    Keep the disaster stop resting at the exchange (the open position's floor)
                  </label>
                  <label>
                    <input
                      type="radio"
                      name="disaster-stop"
                      checked={cancelStop}
                      onChange={() => setCancelStop(true)}
                    />{" "}
                    Cancel the disaster stop too (the open position is left with no stop)
                  </label>
                  <div className="row">
                    <button type="button" className="btn danger" disabled={busy} onClick={kill}>
                      {busy ? "Stopping…" : "Stop following"}
                    </button>
                    <button
                      type="button"
                      className="btn"
                      disabled={busy}
                      onClick={() => setConfirming(false)}
                    >
                      Back
                    </button>
                  </div>
                </fieldset>
              )}
            </>
          )
        }
      </Show>
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
    </section>
  );
}
