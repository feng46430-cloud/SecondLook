# Security & Privacy Model

SecondLook is designed to run strictly locally on Windows with minimal privileges.

## Local-Only Data Flow

- **No telemetry or cloud relay**: SecondLook does not send your code, prompts, logs, or clipboard contents to any SecondLook server. Model requests go solely through your already-installed local Codex / Antigravity CLI runtimes under your own accounts.
- **Read-only companion channels**: Companion threads deny write/command/MCP permissions and pass explicit disable flags (such as `CODEX_OFF` in `core/channels.py`) so the observer cannot mutate your workspace.
- **Sensitive file filtering**: The collector blocks credential files and key directories from being read into observation context while allowing ordinary source files to be inspected.

## Local IPC Authentication

- The host binds its WebSocket bridge strictly to `127.0.0.1` on an ephemeral port.
- Every page navigation rotates a fresh 64-hex-character token (`?token=...`) and validates both token and `Origin: https://secondlook.ui` (returning HTTP 403 otherwise).

## Desktop Interaction Boundaries

- **Clipboard writes**: Adopting an opinion appends text via atomic `Ctrl+V`, overwriting the system clipboard with the adopted plain text without reading or storing previous clipboard contents.
- **IME safety**: When active Chinese IME composition is detected, SecondLook yields click-through hit regions and blocks automated paste, undo, and manual draft review triggers until composition finishes.
- **Optional Hooks**: Hook integration is opt-in via `scripts/setup_hooks.py`, does not mount a blocking `Stop` hook, and trusts only its own Codex `PostToolUse` entry via native `hooks/list`.

## Reporting Vulnerabilities

If you discover a security issue, please report it privately through GitHub Security Advisories or contact the repository maintainers before disclosing publicly.
