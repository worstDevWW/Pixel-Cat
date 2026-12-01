# AGENTS.md (macOS adapter)

- Permission checks never prompt. Prompts and settings panes come only from an explicit user or agent action, once per run; `PIXELCAT_NO_PROMPTS=1` turns them all off.
- Call AppKit only on the main (GUI) thread (see `_objc.py`).
- Never block the GUI thread on ScreenCaptureKit.
- Test with fakes (`tests/adapters/macos/fakes.py`) plus the `macos` (read-only, never prompts) and `macos_live` (`PIXELCAT_MACOS_LIVE=1` only) markers.
- When you run commands yourself (probing, debugging, tests), never use osascript/System Events, Accessibility on other apps, CGEvent, or real Keychain items unless the user explicitly asks. This is about your own commands, not the adapter's code.
- See CONVENTIONS.md § Safety and § Ports and adapters.
