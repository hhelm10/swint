# Changelog

## 0.1.0

- `swint` watches agent sessions on your machine and streams them to a swint server: Claude Code, Codex, Antigravity
  CLI and OpenCode. OpenClaw comes as a plugin, read-only, with metadata only. Agents keep their own model keys.
- Each watch says what the console may do: `-r` read, `-w` send messages (and, for Claude Code and Codex, connect with
  other agents), `-x` pause, resume and stop (OpenCode: stop only). `-x` doesn't include `-w`: use `-wx` for both.
  Commands are signed, and your machine checks each one.
- Messages from the console go to Claude Code sessions: pasted in tmux on Linux where swint finds the pane, otherwise
  (or if the prompt stays busy for a minute) through a hook, with a label. Receipts report how delivery went.
- For Claude Code, swint reports when the agent waits for you, where files can be locked. It never answers for you.
- With `-w`, Claude Code and Codex agents in the same swarm can talk over an edge confirmed in the console.
- By default, secrets that swint recognizes are masked; it can miss some. `--capture metadata` sends lengths in place of
  text, though names, paths and tool names can still go. `--capture full` sends text unmasked.
- For an image or file, swint sends a placeholder with its type, and its size and SHA-256 when known; the placeholder
  never holds the contents, name or path.
