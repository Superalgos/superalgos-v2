// SEP-14.4 on the dashboard: the kill switch asks once more, lets the user keep or cancel the disaster stop, posts
// that choice, and shows what the follower did. The mock refuses the same requests the real API refuses.
import { afterAll, beforeAll, beforeEach, describe, expect, test } from "bun:test";
import { GlobalRegistrator } from "@happy-dom/global-registrator";
import fc from "fast-check";
import { createKill, KILL_OFF } from "../mock/kill";
import { api } from "../src/api/client";
import type { KillStatus } from "../src/api/types";

const ADDR = "0x5A2b00000000000000000000000000000000c0de";
const AT = 1791878400000;

describe("mock kill switch", () => {
  test("off until a signed-in session sets it; the follower's outcome is shown after", () => {
    const k = createKill(() => AT);
    expect(k.status()).toEqual(KILL_OFF);
    expect(k.post({ cancel_disaster_stop: true }, null).status).toBe(401);
    expect(k.status().on).toBe(false);
    const set = k.post({ cancel_disaster_stop: true }, ADDR);
    expect(set.status).toBe(200);
    expect(set.body).toEqual({ ...KILL_OFF, on: true, at_ms: AT, by: "dashboard", cancel_disaster_stop: true });
    k.handled("cancelled 1 open order(s) (confirmed); disaster stop: cancelled", AT + 3000);
    expect(k.status().outcome).toContain("cancelled 1 open order(s)");
  });
  test("only a JSON boolean states the choice, with no other field", () => {
    fc.assert(
      fc.property(
        fc.oneof(fc.constant(null), fc.integer(), fc.string(), fc.array(fc.boolean()), fc.object()),
        (value) => {
          const k = createKill(() => AT);
          expect(k.post({ cancel_disaster_stop: value }, ADDR).status).toBe(400);
          expect(k.status().on).toBe(false);
        },
      ),
    );
    const k = createKill(() => AT);
    expect(k.post({ cancel_disaster_stop: false, resume: true }, ADDR).status).toBe(400);
    expect(k.post(null, ADDR).status).toBe(400);
  });
});

describe("api helpers", () => {
  test("kill posts the stated choice as JSON to /api/me/kill", async () => {
    const seen: { url: string; body: unknown; method: string }[] = [];
    const orig = globalThis.fetch;
    globalThis.fetch = (async (url: string, init?: RequestInit) => {
      seen.push({ url, method: init?.method ?? "GET", body: init?.body ? JSON.parse(String(init.body)) : null });
      return new Response(JSON.stringify(KILL_OFF));
    }) as unknown as typeof fetch;
    try {
      await api.killStatus();
      await api.kill(false);
      await api.kill(true);
    } finally {
      globalThis.fetch = orig;
    }
    expect(seen).toEqual([
      { url: "/api/me/kill", method: "GET", body: null },
      { url: "/api/me/kill", method: "POST", body: { cancel_disaster_stop: false } },
      { url: "/api/me/kill", method: "POST", body: { cancel_disaster_stop: true } },
    ]);
  });
});

// ------------------------------------------------------------------------------------------ the component

const realFetch = globalThis.fetch;
beforeAll(() => {
  GlobalRegistrator.register();
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
});
afterAll(() => {
  GlobalRegistrator.unregister();
  globalThis.fetch = realFetch;
});
beforeEach(() => {
  document.body.innerHTML = "";
});

/** The mock kill switch as `fetch`, signed in as `session` (null: no session); `refuse` answers every POST with it. */
function serve(session: string | null, refuse?: { status: number; error: string }) {
  const k = createKill(() => AT);
  const posts: unknown[] = [];
  globalThis.fetch = (async (_url: string, init?: RequestInit) => {
    if (init?.method !== "POST") return new Response(JSON.stringify(k.status()));
    const body = JSON.parse(String(init.body));
    posts.push(body);
    if (refuse) return new Response(JSON.stringify({ error: refuse.error }), { status: refuse.status });
    const r = k.post(body, session);
    return new Response(JSON.stringify(r.body), { status: r.status });
  }) as unknown as typeof fetch;
  return { k, posts };
}

async function settle() {
  const { act } = await import("react");
  for (let i = 0; i < 6; i++) await act(async () => void (await new Promise((r) => setTimeout(r, 0))));
}

async function mount(signedIn: boolean) {
  const { act } = await import("react");
  const { createRoot } = await import("react-dom/client");
  const { KillSwitch } = await import("../src/components/KillSwitch");
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  await act(async () => root.render(<KillSwitch signedIn={signedIn} />));
  await settle();
  return { host, unmount: () => act(async () => root.unmount()) };
}

function button(host: HTMLElement, label: string): HTMLButtonElement {
  const b = [...host.querySelectorAll("button")].find((x) => x.textContent?.trim() === label);
  if (!b) throw new Error(`no button ${label}; buttons: ${[...host.querySelectorAll("button")].map((x) => x.textContent)}`);
  return b;
}

async function click(el: HTMLElement) {
  const { act } = await import("react");
  await act(async () => el.click());
  await settle();
}

describe("KillSwitch", () => {
  for (const [choice, cancel] of [
    ["keep", false],
    ["cancel", true],
  ] as const) {
    test(`asks once more, then posts cancel_disaster_stop=${cancel} (${choice} the disaster stop)`, async () => {
      const { posts } = serve(ADDR);
      const { host, unmount } = await mount(true);
      await click(button(host, "Kill switch…"));
      expect(posts).toEqual([]); // the first click only asks
      const radios = [...host.querySelectorAll<HTMLInputElement>('input[name="disaster-stop"]')];
      expect(radios.map((r) => r.checked)).toEqual([true, false]); // keeping it is the default
      if (cancel) await click(radios[1] as HTMLInputElement);
      await click(button(host, "Stop following"));
      expect(posts).toEqual([{ cancel_disaster_stop: cancel }]);
      const shown = host.querySelector('[role="status"]')?.textContent ?? "";
      expect(shown).toContain("The kill switch is on since");
      expect(shown).toContain(cancel ? "Disaster stop: cancelled too." : "Disaster stop: kept resting at the exchange");
      expect(shown).toContain("Waiting for the running follower");
      expect(shown).toContain("sa kill --clear");
      expect(host.querySelector("button")).toBeNull(); // there is no off switch on the dashboard
      await unmount();
    });
  }

  test("Back returns without posting anything", async () => {
    const { posts } = serve(ADDR);
    const { host, unmount } = await mount(true);
    await click(button(host, "Kill switch…"));
    await click(button(host, "Back"));
    expect(posts).toEqual([]);
    expect(button(host, "Kill switch…")).toBeDefined();
    await unmount();
  });

  test("without a session there is no button, only how to get one", async () => {
    serve(null);
    const { host, unmount } = await mount(false);
    expect(host.querySelector("button")).toBeNull();
    expect(host.textContent).toContain("Sign in with the follower's wallet");
    await unmount();
  });

  test("a refused kill shows the API's reason and leaves the switch off", async () => {
    const { k } = serve(ADDR, { status: 403, error: "signed in as 0xabc, but this follower is 0xdef" });
    const { host, unmount } = await mount(true);
    await click(button(host, "Kill switch…"));
    await click(button(host, "Stop following"));
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("but this follower is 0xdef");
    expect(k.status().on).toBe(false);
    await unmount();
  });

  test("a switch set at the CLI and handled by the follower says so", async () => {
    const on: KillStatus = {
      on: true, at_ms: AT, by: "cli", cancel_disaster_stop: false, handled_ms: AT + 2000,
      outcome: "cancelled 2 open order(s) (confirmed); disaster stop: kept",
    };
    globalThis.fetch = (async () => new Response(JSON.stringify(on))) as unknown as typeof fetch;
    const { host, unmount } = await mount(true);
    const shown = host.querySelector('[role="status"]')?.textContent ?? "";
    expect(shown).toContain("set from the cli");
    expect(shown).toContain("Follower: cancelled 2 open order(s) (confirmed); disaster stop: kept.");
    await unmount();
  });
});
