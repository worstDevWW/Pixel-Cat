# AGENTS.md

Pixel Cat: Python 3.13 + PySide6 desktop pet with an AI agent. Runs on Windows and macOS through ports and adapters.

## Check your work
- Install: `python -m pip install -r requirements-dev.txt`
- All tests: `QT_QPA_PLATFORM=offscreen PIXELCAT_NO_PROMPTS=1 python -m pytest -q`
- One file or test: same, plus `tests/path/test_x.py::test_name`
- Architecture rules: `python -m pytest -q tests/test_boundaries.py tests/adapters/test_conformance.py`
- Windows-only tests (`@pytest.mark.windows`) run only in CI (`.github/workflows/tests.yml`). On macOS you can't verify them; say so instead of claiming they pass.

## Rules that aren't obvious from the code
- Platform code lives only in `pixelcat/adapters/<platform>/`. The core talks to `pixelcat/ports/`. `pixelcat/bootstrap.py` is the only place that picks adapters. `tests/test_boundaries.py` enforces this: fix the code, never widen its allow-lists (`QT_ALLOWED`, `SYS_PLATFORM_ALLOWED`) to make it pass.
- Refactors must not change behaviour on the other platform. User-facing texts per platform go in `Platform.profile` (`pixelcat/domain/profile.py`).
- Never regenerate these to make a test pass: `tests/llm_agent/test_tool_catalog.py`, `tests/ui/test_app_menu.py`, `tests/core/data/`. Change them only for an intended, explained behaviour change.
- Never overwrite or recreate a user's save, keys or data key. On errors, move the data aside and tell the user.

## Read before you change
- `pixelcat/ports/` or an adapter: CONVENTIONS.md § Ports and adapters
- `pixelcat/app/`: CONVENTIONS.md § App package
- `pixelcat/adapters/llm/` or `pixelcat/llm/`: CONVENTIONS.md § AI providers
- Tests, fixtures or markers: CONVENTIONS.md § Tests
- Anything permission-, Keychain- or key-press-related: CONVENTIONS.md § Safety
- Release, signing or the updater: CONVENTIONS.md § Release

## Gotchas
- Off Windows, `tests/winshim.py` fakes Win32 so modules import. A test passing on macOS says nothing about real Win32 behaviour.
- `macos_live` tests drive the real Mac. They run only with `PIXELCAT_MACOS_LIVE=1`; don't enable them unless asked.
- When you run commands yourself (probing, debugging, tests), never run anything that triggers a macOS permission or Keychain prompt (osascript/System Events, AX on other apps, CGEvent, screen capture, `security` on real items) outside an explicit user request.
