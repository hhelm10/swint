/**
 * What may be written down about an event of OpenClaw. Everything here is picked field by field: an event's text,
 * names, ids, errors and any field we don't know are never passed on.
 */
import { createHmac } from "node:crypto";

type Any = Record<string, unknown>;
export interface Fact {
  what: string;
  thread: string;
  [k: string]: string | number | boolean;
}
export interface Told {
  assistant: string;
  fact: Fact;
}
export interface Tools {
  /** OpenClaw's own check. */ incognito: unknown;
  /** The key behind the pseudonyms. */ secret: Buffer;
}

/**
 * The hooks this plugin listens to. None needs access to conversations, and none of our handlers returns anything, so
 * nothing changes in OpenClaw.
 */
export const HOOKS = [
  "message_received",
  "before_message_write",
  "message_sent",
  "after_tool_call",
  "model_call_ended",
  "session_start",
  "session_end",
  "run_stopped",
  "subagent_spawned",
  "subagent_ended",
] as const;
export type Hook = (typeof HOOKS)[number];

const STEPS = [0, 50, 200, 500, 2000, 10000];
/** A range in place of a length: an exact one can give away a short answer. */
export function range(n: number): string {
  const i = STEPS.findIndex((s) => n <= s);
  return n <= 0 ? "0" : i < 0 ? `over ${STEPS.at(-1)}` : `${STEPS[i - 1]! + 1}-${STEPS[i]}`;
}
const object = (v: unknown): Any => (v !== null && typeof v === "object" ? (v as Any) : {});
/**
 * A name out of a fixed set, such as a channel, a tool or a model. Anything that doesn't look like one becomes "other".
 */
const word = (v: unknown): string => (typeof v === "string" && /^[A-Za-z][\w.:/-]{0,79}$/.test(v) ? v : "other");
/** One of the values OpenClaw defines for this field (2026.12.15), or "other". */
const one = (v: unknown, of: readonly string[]): string => (typeof v === "string" && of.includes(v) ? v : "other");
const OUTCOMES = ["ok", "error", "timeout", "killed", "reset", "deleted"],
  REASONS = ["new", "reset", "idle", "daily", "compaction", "deleted", "shutdown", "restart", "unknown"];
const ms = (v: unknown) => (typeof v === "number" && v >= 0 && v < 1e9 ? { ms: Math.round(v) } : {});
const length = (v: unknown): string => {
  if (v == null) return "0";
  try {
    return range(typeof v === "string" ? v.length : (JSON.stringify(v) ?? "").length);
  } catch {
    return "unknown";
  }
};
const textOf = (content: unknown): string =>
  typeof content === "string"
    ? content
    : Array.isArray(content)
      ? content
          .map((x) => (object(x).type === "text" && typeof object(x).text === "string" ? object(x).text : ""))
          .join("")
      : "";

/** The assistant a thread belongs to, or null if this is no key of a thread as we know them. */
export function assistantOf(key: unknown): string | null {
  const m = typeof key === "string" ? /^agent:([a-z0-9][a-z0-9_-]{0,63}):[^:\s]/i.exec(key) : null;
  return m ? m[1]!.toLowerCase() : null;
}
/**
 * True only if we know that this thread is not incognito. No key, an unknown form, and a check that is missing, fails
 * or gives no clear answer all count as "we don't know".
 */
export function open(key: unknown, incognito: unknown): key is string {
  if (assistantOf(key) === null || /incognito/i.test(key as string) || typeof incognito !== "function") return false;
  try {
    return incognito(key) === false;
  } catch {
    return false;
  }
}
/** Every thread that an event or its context names, whatever the field is called. */
function threads(...from: Any[]): unknown[] {
  return from.flatMap((o) =>
    Object.keys(o)
      .filter((k) => /sessionkey$/i.test(k) && o[k] != null)
      .map((k) => o[k]),
  );
}

/** The facts of one event. Empty if it may not be recorded, without a word about why. */
export function told(hook: Hook, event: unknown, context: unknown, tools: Tools): Told[] {
  const e = object(event),
    c = object(context),
    may = (k: unknown): k is string => open(k, tools.incognito);
  const alias = (kind: string, n: number, ...of: unknown[]) =>
    createHmac("sha256", tools.secret)
      .update([kind, ...of.map(String)].join("\0"))
      .digest("hex")
      .slice(0, n);
  const thread = (k: string) => alias("thread", 16, k);
  const about = (key: string, what: string, more: Omit<Fact, "what" | "thread"> = {}): Told[] => [
    {
      assistant: assistantOf(key)!,
      fact: {
        what,
        thread: thread(key),
        ...(/^agent:[^:]+:subagent:/i.test(key) ? { subagent: true } : {}),
        ...more,
      } as Fact,
    },
  ];

  if (hook === "run_stopped")
    return (Array.isArray(e.sessions) ? e.sessions : [])
      .map((s) => object(s).sessionKey)
      .filter(may)
      .flatMap((k) => about(k, "stopped")); // each thread for itself
  const named = threads(e, c, object(e.requester));
  if (!named.length || !named.every(may)) return [];
  if (hook === "subagent_spawned" || hook === "subagent_ended") {
    const child = e.childSessionKey ?? e.targetSessionKey ?? c.childSessionKey,
      by = c.requesterSessionKey ?? e.requesterSessionKey;
    if (!may(child) || !may(by)) return [];
    return about(by, hook === "subagent_spawned" ? "subagent started" : "subagent ended", {
      child: thread(child),
      ...(hook === "subagent_ended" ? { outcome: one(e.outcome, OUTCOMES) } : {}),
    });
  }
  const key = c.sessionKey ?? e.sessionKey;
  if (!may(key)) return [];
  switch (hook) {
    case "message_received": {
      const channel = word(c.channelId),
        files = Array.isArray(e.media) ? e.media.length : 0,
        who = e.senderId ?? c.senderId;
      return about(key, "message received", {
        channel,
        length: length(e.content),
        ...(files ? { files } : {}),
        ...(who != null && who !== "" ? { contact: alias("contact", 12, assistantOf(key), channel, who) } : {}),
      });
    }
    case "message_sent":
      return about(key, e.success === true ? "message sent" : "message failed", {
        channel: word(c.channelId),
        length: length(e.content),
      });
    case "before_message_write": {
      const m = object(e.message),
        text = textOf(m.content);
      // written, which is not sent
      return m.role === "assistant" && text.trim() ? about(key, "text written", { length: range(text.length) }) : [];
    }
    case "after_tool_call":
      return about(key, "tool call", {
        tool: word(e.toolName),
        input: length(e.params),
        output: length(e.result),
        failed: e.error != null,
        ...ms(e.durationMs),
      });
    case "model_call_ended":
      return about(key, "model call", {
        provider: word(e.provider),
        model: word(e.model),
        failed: e.outcome !== "completed",
        ...ms(e.durationMs),
      });
    case "session_start":
      return about(key, "thread started");
    case "session_end":
      return about(key, "thread ended", { reason: one(e.reason, REASONS) });
    default:
      return [];
  }
}
