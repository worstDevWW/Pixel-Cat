# CONVENTIONS.md

Each rule: what, why, and the enforcing test ("not enforced" = judgement). Read only the section you need.

## Ports and adapters
- `pixelcat/domain/` holds plain data types and pure logic, standard library only. Why: importable and testable anywhere. Enforced: `tests/test_boundaries.py` (`test_domain_imports_only_stdlib_and_itself`).
- `pixelcat/ports/` holds `typing.Protocol` interfaces (`desktop.py`, `storage.py`, `llm.py`, `updates.py`) with platform-neutral types; window and monitor handles are opaque IDs. Why: the core must not know an OS. Enforced: imports only by `tests/test_boundaries.py`; the Protocol shape by `tests/adapters/test_conformance.py`; opaque IDs not enforced.
- The desktop and storage ports are gathered in the frozen `Platform` (`pixelcat/ports/__init__.py`). Not enforced beyond the conformance test.
- `pixelcat/adapters/{windows,macos,null,llm}/` implement the ports; every adapter implements every port method with the port's parameter names and defaults. Why: no adapter can silently lack a feature. Enforced: `tests/adapters/test_conformance.py`.
- Adding a port method: port first, then every adapter (including `null`), then the conformance test passes. Not enforced separately.
- `pixelcat/bootstrap.py` is the only module outside `adapters/` that imports adapters. Why: one composition root. Enforced: `tests/test_boundaries.py` (`test_core_does_not_import_adapters`), `tests/test_bootstrap.py`.
- Win32 (`ctypes`, `winreg`, `msvcrt`, ...) only in `adapters/windows/`; pyobjc only in `adapters/macos/`, reached through its lazy proxies in `_objc.py`. Why: other OSes must import cleanly. Enforced: `tests/test_boundaries.py` (`test_only_the_windows_adapter_uses_win32`, `test_only_the_macos_adapter_uses_pyobjc`, `test_macos_adapter_reaches_pyobjc_only_through_its_lazy_proxies`).
- `sys.platform` checks only in files listed in `SYS_PLATFORM_ALLOWED`. Why: platform choice belongs to bootstrap. Enforced: `tests/test_boundaries.py` (`test_core_asks_for_the_os_only_where_allowed`).
- PySide6 only in files listed in `QT_ALLOWED` (each with a reason); `domain/`, `ports/`, `adapters/llm/` and the plain `app/` modules are Qt-free. Lists may shrink; don't grow one to make a test pass (only for a deliberate, explained change). Enforced: `tests/test_boundaries.py` (`test_qt_stays_in_the_qt_layer`, `test_llm_adapter_is_qt_free`).
- A dynamic import in core or the LLM adapter names its module (`DYNAMIC_IMPORTS_ALLOWED`). Why: the scans must see every import. Enforced: `tests/test_boundaries.py`.
- Platform-specific user-facing texts and shortcuts go in `Platform.profile` (`pixelcat/domain/profile.py`); Windows defaults stay byte-identical to the original texts. Enforced: `tests/domain/test_profile.py`, `tests/llm_agent/test_platform_profile.py`.
- Errors crossing ports: `SecretStoreUnavailable` (`domain/secrets.py`; never lose or overwrite a save, tell the user) and `PermissionNeeded` (`domain/permissions.py`; surfaced as a tool error). Not enforced.
- No module-level platform globals or hidden registries; pass dependencies in. Not enforced.

## App package
- In `pixelcat/app/`, only `controller.py` takes the whole `Platform`. Parts take single ports or collaborators by constructor injection. Why: parts stay testable with small fakes. Enforced: `tests/test_boundaries.py` (`test_only_the_controller_takes_the_whole_platform`).
- Parts never import the controller Enforced: `tests/test_boundaries.py` (`test_the_parts_do_not_import_the_controller`). No back-reference to the app: not enforced.
- `app/context.py`, `geometry.py`, `state.py`, `accounts.py` stay Qt-free (`APP_QT_FREE`). Enforced: `tests/test_boundaries.py` (`test_the_apps_plain_modules_stay_qt_free`).
- `QTimer.singleShot` and signal callbacks use a context object (`QTimer.singleShot(ms, self, fn)`). Why: a callback must not fire after its owner is gone. Not enforced.
- Late-bound lookups stay late where tests swap objects. Not enforced.

## AI providers
- Providers implement `ModelProvider` (`pixelcat/ports/llm.py`); provider differences live in `ProviderInfo` and the adapters, never `if provider == ...` in the app. Enforced: `tests/adapters/test_conformance.py` covers the interface only; the rest is not enforced.
- Chat jobs in `pixelcat/adapters/llm/` are Qt-free; `QtChatWorker` (`pixelcat/llm/qt_chat.py`) bridges them to Qt. Enforced: `tests/test_boundaries.py` (`test_llm_adapter_is_qt_free`).
- The AI's key-press safety check reads shortcuts exactly as the keyboard code presses them (`InputPort.key_names` / `Profile.chords`). Why: a blocked shortcut must be blocked under any spelling. Enforced: `tests/llm_agent/test_tool_screen_prepare.py`, `tests/domain/test_profile.py`.

## Tests
- pytest runs with `--strict-markers` (`pytest.ini`). Markers: `windows` (real Windows, CI only), `macos` (real macOS, read-only, never prompts), `macos_live` (drives the real Mac, only with `PIXELCAT_MACOS_LIVE=1`), `qt` (needs a QApplication). Enforced: `pytest.ini`.
- Default run: `QT_QPA_PLATFORM=offscreen PIXELCAT_NO_PROMPTS=1`.
- `tests/conftest.py` isolates `APPDATA`, `LOCALAPPDATA`, `HOME` and `USERPROFILE`, sets `PIXELCAT_TEST_ROOT`, and refuses network except localhost. Why: tests must never touch real settings. Enforced: `tests/test_isolation.py`.
- `tests/winshim.py` fakes Win32 off Windows; it proves imports work, not Win32 behaviour. Windows-only behaviour is verified only in CI: say so in the PR.
- Snapshots stay byte-identical unless the change is intended and explained: tool catalog (`tests/llm_agent/test_tool_catalog.py`), menu per provider state (`tests/ui/test_app_menu.py`), golden saves (`tests/core/data/`). Never regenerate one just to pass. Enforced by those tests.
- Prefer fake ports (`tests/fakes/`, `tests/adapters/macos/fakes.py`) over patching ctypes or pyobjc. Not enforced.
- New behaviour gets a test that fails without the change. Not enforced.
- Every QThread a test starts is stopped and waited on (a running destroyed QThread aborts Python). Partly handled in `tests/ui/conftest.py`.

## Safety
- macOS permission checks never prompt; prompts happen only at an explicit user or agent action, once per run. Why: a background check must not pop dialogs. Enforced: `tests/adapters/macos/test_permissions.py` (partly).
- Never run osascript/System Events, AX on other apps, CGEvent, screen capture, or `security` on real Keychain items outside an explicit user request. Not enforced.
- Never write a new key over an existing save; unreadable data is moved aside, never overwritten. Enforced: `tests/adapters/macos/test_keychain.py` (`test_no_new_key_is_made_next_to_a_save`); moving data aside: `tests/core/test_persistence.py`.
- Test runs use `PIXELCAT_KEYCHAIN_SERVICE=PixelCat-tests-never` (set by `tests/conftest.py`), so tests never touch real Keychain items.
- No secrets in logs or error messages. Not enforced.

## Release
- Tag `v<version>` equals `pixelcat.__version__` equals the built Info.plist version. Enforced: `.github/workflows/release-macos.yml` ("Check the tag, the version and the keys", "Check the built version").
- The private Ed25519 key exists only as the repo secret `PIXELCAT_RELEASE_SIGNING_KEY`; the public key is `RELEASE_PUBLIC_KEY` in `pixelcat/updates/keys.py`. The workflow refuses an empty key or `RELEASE_PUBLIC_KEY == TEST_PUBLIC_KEY`. Release builds trust only the release key, dev builds only the test key.
- Dev builds (`python build_mac.py --dev`) use bundle id `io.github.worstdevww.pixelcat.dev`, so they never replace the release app.
- Release tooling tests: `tests/release/test_release_tools.py`.
