/**
 * Connects facts.ts to OpenClaw's hooks. Read only: no handler returns anything, waits or throws. What it logs is fixed
 * text and the kind of an error, never its message, which may quote a chat.
 */
import os from "node:os";
import path from "node:path";
import { HOOKS, told } from "./facts.ts";
import { Store } from "./store.ts";

export const BEAT = 5000,
  TESTED = ["2026.12.15"];
export function connect(api: any, incognito: unknown): void {
  const given = api.pluginConfig?.folder,
    store = new Store(
      typeof given === "string" && path.isAbsolute(given)
        ? given
        : path.join(process.env.SWINT_STATE ?? path.join(os.homedir(), ".local", "state", "swint"), "openclaw"),
    );
  const said = new Set<string>(),
    warn = (text: string) => {
      if (!said.has(text)) {
        said.add(text);
        try {
          api.logger?.warn?.(`swint: ${text}`);
        } catch {
          /* not worth a failure */
        }
      }
    };
  const told_ = String(api.runtime?.version ?? ""),
    version = /^[\d.]{1,20}$/.test(told_) ? told_ : "unknown";
  if (!TESTED.includes(version)) warn(`not tested with this version of OpenClaw, only with ${TESTED.join(", ")}`);
  if (typeof incognito !== "function")
    warn("this version of OpenClaw can't say which threads are incognito, so nothing is recorded");
  const kind = (e: unknown) => {
    try {
      const n = (e as Error).constructor.name;
      return /^[A-Z][A-Za-z]{2,30}$/.test(n) ? n : "error";
    } catch {
      return "error";
    }
  };
  const quietly = (what: string, f: () => void) => {
    try {
      f();
    } catch (e) {
      warn(`${what} was not recorded (${kind(e)})`);
    }
  };

  for (const hook of HOOKS)
    api.on(hook, (event: unknown, context: unknown) => {
      quietly(hook, () => {
        if (!store.assistants().length) return;
        for (const x of told(hook, event, context, { incognito, secret: store.secret() })) store.write(x);
      });
    });
  for (const [hook, what] of [
    ["gateway_start", "openclaw started"],
    ["gateway_stop", "openclaw stopped"],
  ] as const)
    api.on(hook, () => {
      quietly(hook, () => {
        for (const assistant of store.assistants()) store.write({ assistant, fact: { what, version } });
      });
    });
  // a sign of life only while it can do its work
  if (typeof incognito === "function") {
    const beat = setInterval(() => quietly("the sign of life", () => store.beat(version)), BEAT);
    beat.unref();
    api.on("gateway_stop", () => {
      clearInterval(beat);
    });
  }
}
