Note: This project is entirely vibecoded. Maybe i will make my own human made version in the future, when I'm better at coding.

This is Pixel Cat, a silly AI desktop assistant running default on qwen3.5:35b-a3b with a context window of 64k tokens. The Cat can do lots of things, like open and close apps, edit text, make new files, wait for messages (for example, from Teams) and respond to them, and even more. Since the AI is local, you need quite a good PC. For the fastest and smoothest experience, you need about 23.2 GB of VRAM and 32 GB of RAM. I only have about 8, and it runs, however, with stutters, and sometimes it is really slow. With /force, the AI acts like the task manager, and it can close apps by “killing” them.

Don’t have a monster PC? No problem. In the settings you can pick a different AI model, from Tiny (0.8B) all the way up to Huge (122B), so there’s something for every computer. The menu even tells you which one fits your PC best and which ones are too big. You can also switch the model just for one chat with the little button in the chat window, so you can use a quick one for small stuff and the big one when things get serious. The model starts loading in the background as soon as the cat wakes up, and if you open the chat too fast, it just tells you to wait a sec. You can also add an Anthropic and OpenAI api key or login with your Accounts. (Not recommended for corporate PC's, or PC's with sensitive Data on it, since an AI model from a foreign server can basically see your entire PC.) You can also use your github copilot account and log in with a fine-grained token.

Normally the cat asks before it does something on your PC. If you trust it, turn on auto mode and it just does everything without asking. Anything that needs admin rights it will always ask about first though.

Installing: Just run the installer and wait for it to do the magic for you.

Compatibility: Windows 11 and macOS

On a Mac: download the app as a `.dmg` (see "Pixel Cat on macOS" below). Developers can also run it from the sources: you need Python 3.13; `pip install -r requirements.txt` also installs pyobjc there (Windows skips it), then start the cat with `python main.py`. It lives in the menu bar, not in the Dock. macOS asks for two permissions, and only the first time the AI agent needs them: Accessibility (System Settings → Privacy & Security) when the agent moves the mouse, types, reads another app's controls or moves, closes or resizes a window, and Screen Recording when it takes a screenshot. If you already allowed Screen Recording, the cat also uses it to read window titles and to find ledges to sit on; it never asks for it just for that. It never asks for Automation. Your data is kept in `~/Library/Application Support/PixelCat`, encrypted with a key that lives in your Keychain (the item "Pixel Cat data key"). "Open at Login" in the menu adds a LaunchAgent (`~/Library/LaunchAgents/com.pixelcat.PixelCat.plist`).

You can also play with the cat and throw around a ball that it will chase, so you can waste your time at work (just kidding ;)). The cat is meant as a useful assistant that can help you do work, not ditch it. You can also feed it, which doesn’t really do anything. And there are several more minigames: Laser pointer, Treat toss, Knock it off!, Mouse hunt, Fishing, Hide and seek and Box fort. Just right-click the cat and look under Minigames. If you don’t have any windows open for the cat to jump around on, it just brings its own furniture, which disappears again when the game is over. Oh, and not all games are there from the start, you have to unlock them.

That’s where the Cat Pass comes in. Every game gives you XP, which fills up the pass, and every new stage unlocks something: a new minigame, a new skin (11 of them, from simple recolors to a tabby, a calico and even a galaxy cat) or a hat (115 of them, from simple caps and beanies to wizard hats, a unicorn horn and the royal crown, which is the very last thing you get). The pass has 131 stages and every stage takes a bit more XP than the one before, so the first stuff comes quick, but the rare hats take a while. Basically, it’s a long-term thing. You’ll find all of it in the new Cosmetics tab in the menu.

And if you don’t like how the menus and the chat look, there’s a Style setting with 10 different looks (Cat Chat, Modern White, Modern Black, Midnight, Retro Terminal and more), plus accent colors, sizes and fonts.

Running the tests (for developers): `pip install -r requirements-dev.txt`, then `python -m pytest`. The suite also runs on macOS and Linux: Windows-only tests (marked `windows`) are skipped there, and Qt runs headless. Tests marked `macos` run only on macOS (read-only, they never ask for a permission); the ones that drive the real Mac (`macos_live`: mouse, keys, volume, a test Keychain item, a LaunchAgent, real windows on the screen) run only with `PIXELCAT_MACOS_LIVE=1`, so `PIXELCAT_MACOS_LIVE=1 python -m pytest -m macos_live` (it may ask for Accessibility for your terminal). GitHub Actions runs it on Windows and macOS for every push.

## Pixel Cat on macOS

Pixel Cat for Mac needs an Apple Silicon Mac (M1 or newer) with macOS 14 or newer.

### Install

1. Download `PixelCat-<version>-arm64.dmg` from the [Releases page](https://github.com/worstDevWW/Pixel-Cat/releases).
2. Open the dmg and drag **Pixel Cat** onto **Applications**. Pixel Cat closes the dmg window by itself the first time it starts. Always open Pixel Cat from the Applications folder, not from the dmg.
3. Double-click Pixel Cat in Applications. macOS shows **"Pixel Cat" Not Opened** ("Apple could not verify … is free of malware"). Click **Done**. This is normal, see "Why this dialog?" below.
4. Open **System Settings › Privacy & Security** and scroll down to **Security**. Next to the Pixel Cat message, click **Open Anyway**. Confirm with Touch ID or your password, then click **Open**. You only do this once.

**Why this dialog?** Apple only skips it for apps from developers who pay for an Apple Developer ID and send every release to Apple. Pixel Cat is a free hobby project and doesn't have one. The dmg is still checked by Pixel Cat itself (see "Updates").

**Setting up Pixel Cat (one time).** On its first start a small window says "Setting up Pixel Cat (one time) …". The app signs itself with a key that is made on your Mac and stays there. Usually within half a minute the window closes and Pixel Cat opens again. No further dialog appears. Wait for this before you give Pixel Cat any permission. Permissions (Accessibility, Screen Recording) are tied to this signature, and this is what lets them survive updates. If the setup doesn't work, Pixel Cat still runs, tells you once, and can't update itself: download the next version from the Releases page.

At every start Pixel Cat checks that its own files are unchanged. If they aren't, it says "Pixel Cat's files were changed after installation" and quits before it reads any of your data. Download it again from the Releases page.

### Updates

- Pixel Cat checks for a new version about a minute after it starts and then once a day while it runs. It **always asks first** ("Pixel Cat 1.2.0 is available … Install now?", with **Install** or **Later**).
- To check by hand: **Menu › Settings › Check for updates…**.
- Every update is signed by the maintainer. Pixel Cat checks the signature of the update list before it shows you anything, and of the download before it installs it.
- When you click Install, Pixel Cat downloads the new version, checks it, installs it and opens it again. Your cat, progress and permissions stay. You normally see no password dialog.
- **If an update fails** (it can't be put in place, or the new version doesn't start properly), Pixel Cat goes back to the old version and your data from before the update, and tells you. That version is then not offered again automatically. "Check for updates…" still lets you try it again. Pixel Cat keeps exactly one backup of the previous version.
- In rare cases macOS asks once for your login password ("Pixel Cat wants to use your confidential information stored in 'Pixel Cat data key' in your keychain"). Enter it and click **Always Allow**.
- Updates only work when Pixel Cat is in the Applications folder.

### Uninstall

The easy way: **Menu › Settings › Uninstall Pixel Cat…**. Keep **Keep my progress** ticked to save your progress to a file first (default name `Pixel Cat progress`, in Documents). After a new install, load it with **Menu › Settings › Your progress › Import progress**. Pixel Cat then removes its permissions, its Keychain item, its signing key and its data, moves itself to the Bin and quits.

By hand, in Terminal. **The order matters**: `tccutil` must run while the app still exists, and removing the data key makes saved progress unreadable (export it first if you want it). Quit Pixel Cat first (Menu › Quit).

```sh
# 1. reset the permissions (before the app is deleted)
tccutil reset All io.github.worstdevww.pixelcat
# 2. delete the data key from your login Keychain (macOS may ask for your password)
security delete-generic-password -s PixelCat -a data-key-v1
# 3. delete the signing keychain (this also takes it out of the keychain search list)
security delete-keychain "$HOME/Library/Application Support/PixelCat/signing/local-signing.keychain-db"
# 4. delete the data folder (includes the update backup)
rm -rf "$HOME/Library/Application Support/PixelCat"
# 5. delete the save marks file
rm -f "$HOME/Library/Application Support/PixelCat-marks.json"
# 6. delete the LaunchAgent, if you ever used "Open at Login"
rm -f "$HOME/Library/LaunchAgents/com.pixelcat.PixelCat.plist"
```

Last, drag **Pixel Cat** from Applications to the Bin. (If you never finished the one-time setup, step 3 says the file doesn't exist. That's fine.)

### For maintainers: releasing for macOS

A release is built and published by GitHub Actions (`.github/workflows/release-macos.yml`) when you push a tag.

**One-time key setup.** Updates are signed with an Ed25519 key. Pixel Cat only trusts the matching public key that is built into it.

1. `python tools/release/make_keys.py` writes the private key to `~/.pixelcat/release-signing-key.pem` (never inside the repo, never overwritten) and prints the public key. Back the private key up and never commit it.
2. Put the printed line into `pixelcat/updates/keys.py` as `RELEASE_PUBLIC_KEY = "…"` and commit it. While it is `None`, release builds don't update and the workflow refuses to run.
3. `gh secret set PIXELCAT_RELEASE_SIGNING_KEY --repo worstDevWW/Pixel-Cat < ~/.pixelcat/release-signing-key.pem`

**Cut a release.**

1. Bump `__version__` in `pixelcat/__init__.py` and commit it.
2. Tag it and push the tag. The tag must be `v` plus the version, or the workflow fails. An annotated tag's message becomes the release notes:
   `git tag -a vX.Y.Z -m "What's new"` then `git push origin vX.Y.Z`
3. The workflow builds the dmg, signs it, writes and signs the update feed, checks everything against `RELEASE_PUBLIC_KEY`, and publishes **`PixelCat-X.Y.Z-arm64.dmg`**, **`.dmg.sig`**, **`feed.json`** and **`feed.json.sig`** on the GitHub release. Running the workflow by hand (workflow_dispatch) is a dry run: nothing is published.

Pixel Cat reads `https://github.com/worstDevWW/Pixel-Cat/releases/latest/download/feed.json`. To use another feed, set `"update_feed_url"` in `~/Library/Application Support/PixelCat/config.json`. Its releases must still be signed with the release key.

**Testing locally.** `python build_mac.py --dev [--feed-url http://127.0.0.1:8000/feed.json]` builds `Pixel Cat Dev` (its own bundle id, data folder, Keychain item and signing name, so it never touches a real install). Dev builds trust only the **test key**, `tests/fixtures/TEST-ONLY-update-signing-key.pem`. Its private half is public on purpose. **It is for tests only and must never sign a release**; the workflow refuses a release key that equals it. `tools/e2e_macos_update.py` runs a whole install, update and rollback without a person (`PIXELCAT_MACOS_LIVE=1`).
