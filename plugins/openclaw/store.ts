/**
 * The local folder between this plugin and `swint watch`. Only its owner can read it. It is written to only while a
 * watch is there:
 *
 *     pseudonym.key            made once; the same person has the same pseudonym as long as it stays
 *     <assistant>/watching     touched by the watch every few seconds
 *     <assistant>/plugin       written by this plugin every few seconds: it is loaded, and the version of OpenClaw
 *     <assistant>/<start>-<process>-<part>.jsonl      one fact per line. The watch removes a file once it is sent
 */
import fs from "node:fs";
import path from "node:path";
import { randomBytes } from "node:crypto";
import type { Fact, Told } from "./facts.ts";

export const ALIVE = 20_000,
  PART = 1_000_000,
  MOST = 50_000_000;

export class Store {
  private readonly start = Date.now();
  private readonly at = new Map<string, { n: number; part: number; bytes: number }>();
  readonly folder: string;
  constructor(folder: string) {
    this.folder = folder;
  }

  /** Makes the folder if needed. Throws if others can read it, or if it isn't a folder of this user's own. */
  check(dir = this.folder): void {
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    const s = fs.lstatSync(dir);
    if (!s.isDirectory() || s.uid !== process.getuid!() || (s.mode & 0o077) !== 0)
      throw new Error("the folder must be private");
  }
  /** Read each time, so that a new key counts at once. */
  secret(): Buffer {
    const file = path.join(this.folder, "pseudonym.key"),
      read = () => Buffer.from(fs.readFileSync(file, "utf8").trim(), "hex");
    this.check();
    try {
      fs.writeFileSync(file, randomBytes(32).toString("hex") + "\n", { mode: 0o600, flag: "wx" });
    } catch (e) {
      if ((e as NodeJS.ErrnoException).code !== "EEXIST") throw e;
    }
    const key = read();
    if (key.length !== 32) throw new Error("the key is damaged");
    return key;
  }
  watched(assistant: string): boolean {
    try {
      return Math.abs(Date.now() - fs.lstatSync(path.join(this.folder, assistant, "watching")).mtimeMs) < ALIVE;
    } catch {
      return false;
    }
  }
  assistants(): string[] {
    try {
      return fs.readdirSync(this.folder).filter((a) => this.watched(a));
    } catch {
      return [];
    }
  }
  /** `n` counts every fact, also one that finds no room, so that the watch sees the gap. */
  write({ assistant, fact }: { assistant: string; fact: Fact | Omit<Fact, "thread"> } | Told): void {
    if (!this.watched(assistant)) return;
    const dir = path.join(this.folder, assistant),
      at = this.at.get(assistant) ?? { n: 0, part: 0, bytes: 0 };
    this.at.set(assistant, at);
    const line = JSON.stringify({ v: 1, n: at.n++, t: Date.now(), ...fact }) + "\n";
    this.check(dir);
    if (at.bytes + line.length > PART) {
      at.part++;
      at.bytes = 0;
    }
    if (at.bytes === 0 && this.used(dir) > MOST) return;
    fs.appendFileSync(path.join(dir, `${this.start}-${process.pid}-${at.part}.jsonl`), line, { mode: 0o600 });
    at.bytes += line.length;
  }
  /** Tells each watch that the plugin is there, also when the assistant has nothing to do. */
  beat(version: string): void {
    for (const a of this.assistants()) {
      const dir = path.join(this.folder, a),
        tmp = path.join(dir, `plugin.${process.pid}`);
      this.check(dir);
      fs.writeFileSync(tmp, JSON.stringify({ v: 1, version }), { mode: 0o600 });
      fs.renameSync(tmp, path.join(dir, "plugin"));
    }
  }
  private used(dir: string): number {
    return fs.readdirSync(dir).reduce((a, f) => {
      try {
        return a + fs.lstatSync(path.join(dir, f)).size;
      } catch {
        return a;
      }
    }, 0);
  }
}
