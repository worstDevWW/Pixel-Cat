"""The AI's git: every git command line, run as git itself (no shell) - guarded.

What a command may do decides how it's asked (``Plan.kind``):

* ``read``    - status, log, diff, show, blame, grep, branch/tag/remote/stash lists, config reads ...: never asked.
* ``change``  - add, commit, switch, merge, rebase, cherry-pick, stash, pull, fetch, clone, init, tag, branch ...:
                inside the chat's workspace without a card; elsewhere asked (ALWAYS: group "git").
* ``discard`` - throws uncommitted work away (reset --hard, clean -f, checkout/restore of files, switch -f,
                stash drop/clear, branch -D, tag -d): a copy of every changed and new file goes to Pixel Cat's
                backups first (dropped stashes, deleted branches and tags are kept as refs/pixelcat/...).
* ``publish`` - push: always a card (also in the workspace); force / delete / mirror: also in auto mode.
* ``danger``  - prune, gc --prune=now, reflog expire/delete, update-ref, replace: always asked, also in auto mode.

Never run (``ValueError``): global options (-c, -C, --git-dir, --exec-path ...), commands and options that
start other programs or show passwords (credential, filter-branch, difftool, mergetool, submodule foreach,
bisect run, rebase --exec, --upload-pack, clone --config/--template, grep -O, daemon, send-email ...),
interactive editors, aliases, ``ext::`` URLs, and settings that run programs (config: hooks, editors,
helpers, filters ...).  Git runs without an editor, pager or password prompt (they would wait forever).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

NO_WINDOW = 0x08000000
MAX_OUT = 20_000
BACKUP_MAX_BYTES = 300 * 2 ** 20
BACKUP_MAX_FILES = 5000

READ = {"status", "log", "diff", "show", "blame", "annotate", "grep", "ls-files", "ls-tree", "ls-remote", "rev-parse",
        "rev-list", "describe", "shortlog", "cat-file", "whatchanged", "name-rev", "merge-base", "cherry", "range-diff",
        "for-each-ref", "show-ref", "count-objects", "version", "help", "check-ignore", "check-attr", "fsck",
        "diff-tree", "diff-files", "diff-index", "verify-commit", "verify-tag", "show-branch", "var", "bugreport",
        "check-ref-format", "column", "get-tar-commit-id", "hash-object"}
CHANGE = {"add", "commit", "switch", "checkout", "restore", "merge", "rebase", "cherry-pick", "revert", "stash", "pull",
          "fetch", "clone", "init", "tag", "branch", "mv", "rm", "reset", "am", "apply", "notes", "worktree",
          "submodule", "remote", "config", "gc", "maintenance", "sparse-checkout", "update-index", "format-patch",
          "bundle", "archive", "repack", "clean", "reflog", "lfs", "pack-refs", "commit-graph", "multi-pack-index",
          "bisect", "push", "prune", "update-ref", "replace", "read-tree", "write-tree", "commit-tree",
          "symbolic-ref", "fast-export", "fast-import", "request-pull", "merge-file", "mktag", "mktree", "stripspace",
          "interpret-trailers", "rerere", "checkout-index", "update-server-info", "prune-packed", "index-pack",
          "unpack-objects", "verify-pack"}
NEVER = {"credential", "credential-cache", "credential-store", "credential-manager", "filter-branch", "difftool",
         "mergetool", "daemon", "instaweb", "send-email", "imap-send", "shell", "upload-pack", "receive-pack",
         "upload-archive", "http-backend", "web--browse", "hook", "p4", "svn", "cvsimport", "cvsserver",
         "cvsexportcommit", "archimport", "quiltimport", "gui", "citool", "gitk", "filter-repo", "remote-ext",
         "remote-fd", "sh-setup", "sh-i18n", "submodule--helper", "difftool--helper", "credential-helper-selector"}
# settings git may be told to change (the rest can make git run programs, or change how it works for good)
SAFE_CONFIG = re.compile(r"^(user\.(name|email)|init\.defaultbranch|pull\.(rebase|ff)|push\.(default|autosetupremote|"
                         r"followtags)|core\.(autocrlf|eol|ignorecase|filemode|safecrlf|longpaths)|merge\.(ff|conflictstyle)|"
                         r"branch\.[^.]+\.(remote|merge|rebase|description)|remote\.[^.]+\.(url|pushurl|fetch|tagopt|prune)|"
                         r"fetch\.(prune|prunetags)|rebase\.(autostash|autosquash)|color\.[\w.]+|diff\.(renames|algorithm|"
                         r"colormoved)|log\.[\w.]+|status\.[\w.]+|commit\.(verbose|cleanup)|tag\.sort|help\.autocorrect|"
                         r"advice\.[\w.]+|lfs\.[\w.]+)$", re.I)
_URL_SECRET = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@:]+(?::[^/\s@]*)?@")


class GitError(ValueError):
    """Why a git command isn't run (said to the model)."""


@dataclass
class Plan:
    args: list[str]                     # after "git"
    sub: str                            # the subcommand
    kind: str                           # read | change | discard | publish | danger
    force: bool = False                 # ask even in auto mode
    paths: list[Path] = field(default_factory=list)   # folders/files it names outside the repo (asked)
    backup: str = ""                    # "worktree" | "worktree+ignored" | "stash" | "branch" | "tag" | ""
    names: list[str] = field(default_factory=list)    # branches / tags it deletes (kept as refs/pixelcat/...)


def find_git() -> str | None:
    """git.exe: on PATH or in the usual places."""
    hit = shutil.which("git")
    if hit:
        return hit
    cands = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "cmd" / "git.exe",
             Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Git" / "cmd" / "git.exe"]
    return next((str(c) for c in cands if c.is_file()), None)


def split(command: str) -> list[str]:
    """A command line into its words: "double" and 'single' quotes group, a backslash is just a
    character (Windows paths) - except \\" inside double quotes."""
    out: list[str] = []
    cur, quote, had = [], "", False
    i, s = 0, str(command)
    while i < len(s):
        ch = s[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(s) and s[i + 1] == '"':
                cur.append('"')
                i += 2
                continue
            if ch == quote:
                quote = ""
            else:
                cur.append(ch)
        elif ch in "\"'":
            quote, had = ch, True
        elif ch.isspace():
            if cur or had:
                out.append("".join(cur))
            cur, had = [], False
        else:
            cur.append(ch)
        i += 1
    if quote:
        raise GitError("a quote isn't closed in the command")
    if cur or had:
        out.append("".join(cur))
    return out


def _opts(args: list[str]) -> set[str]:
    out = set()
    for a in args:
        if a == "--":
            break
        if a.startswith("--"):
            out.add(a.split("=", 1)[0])
        elif a.startswith("-") and len(a) > 1:
            out.update("-" + c for c in a[1:] if c.isalpha())
            out.add(a)
    return out


def _positionals(args: list[str]) -> list[str]:
    out, after = [], False
    for a in args:
        if a == "--" and not after:
            after = True
            continue
        if after or not a.startswith("-"):
            out.append(a)
    return out


def plan(command: str, cwd: Path) -> Plan:
    """Checks a git command line (without "git") and says what kind it is.  Raises GitError when it's
    never run."""
    words = split(command.strip())
    if words and words[0].lower() in ("git", "git.exe"):
        words = words[1:]
    if not words:
        raise GitError("say which git command, e.g. 'status'")
    if words[0].startswith("-"):
        if words[0] in ("--version", "-v"):
            return Plan(["--version"], "version", "read")
        raise GitError(f"git's own options before the command ({words[0]}) aren't allowed - the folder is "
                       "chosen with 'folder', and settings like -c could make git run other programs")
    sub, args = words[0].lower(), words[1:]
    if sub in NEVER or sub.startswith(("credential", "remote-")):
        raise GitError(f"'git {sub}' isn't available to me: it can run other programs or show passwords")
    if sub not in READ and sub not in CHANGE:
        raise GitError(f"'git {sub}' isn't a git command I know (aliases aren't run - they can start other programs)")
    low = [a.lower() for a in args]
    for a in low:
        if a.startswith(("ext::", "fd::")) or a.split("=", 1)[-1].startswith(("ext::", "fd::")):
            raise GitError("ext:: and fd:: addresses run programs - not allowed")
        if a.split("=", 1)[0] in ("--git-dir", "--work-tree", "--exec-path", "--upload-pack", "--receive-pack",
                                  "--template", "--config-env", "--open-files-in-pager", "--exec", "--ext-diff-cmd"):
            raise GitError(f"the option {a.split('=', 1)[0]} isn't allowed (it can point git at other programs or "
                           "folders)")
    o = _opts(args)
    pos = _positionals(args)
    p = Plan(["--no-pager", sub, *args], sub, "change" if sub in CHANGE else "read")

    def interactive() -> None:
        raise GitError(f"'git {sub}' would open an editor or ask interactively - nobody can answer there. Give it "
                       "all it needs on the command line (commit -m \"...\", rebase without -i, add with paths)")

    if sub in ("clone", "fetch", "pull", "ls-remote", "archive") and "-u" in o:
        raise GitError("-u (upload-pack) runs a program on the other side - not allowed")
    if sub == "clone" and ({"-c", "--config"} & o):
        raise GitError("clone --config can make the new repository run programs - set settings with git config "
                       "afterwards")
    if sub == "grep" and "-O" in o:
        raise GitError("grep -O opens a program - not allowed")
    if sub == "rebase" and ({"-x", "--exec", "-i", "--interactive", "--edit-todo"} & o):
        raise GitError("rebase with --exec / -i runs commands or an editor - not allowed (a plain rebase is fine)")
    if sub == "add" and ({"-i", "--interactive", "-p", "--patch", "-e", "--edit"} & o):
        interactive()
    if sub in ("commit", "merge", "tag", "revert", "cherry-pick", "notes") and ({"-e", "--edit"} & o):
        interactive()
    if sub == "submodule" and pos[:1] == ["foreach"]:
        raise GitError("submodule foreach runs commands - not allowed")
    if sub == "bisect" and pos[:1] == ["run"]:
        raise GitError("bisect run runs commands - not allowed")
    if sub in ("checkout", "reset", "restore", "stash", "clean") and ({"-p", "--patch"} & o):
        interactive()
    # what it does
    if sub == "config":
        _config(p, args, o, pos)
    elif sub == "push" or (sub == "lfs" and pos[:1] == ["push"]):
        p.kind = "publish"
        p.force = bool({"-f", "--force", "--force-with-lease", "--force-if-includes", "--delete", "-d", "--mirror",
                        "--prune"} & o) or any(x.startswith("+") or x.startswith(":") for x in pos[1:])
    elif sub in ("prune", "update-ref", "replace") or (sub == "reflog" and pos[:1] in (["expire"], ["delete"])) \
            or (sub == "gc" and any(a.startswith("--prune") for a in args)):
        p.kind, p.force = "danger", True
    elif sub == "reset" and ({"--hard", "--merge", "--keep"} & o):
        p.kind, p.backup = "discard", "worktree"
    elif sub in ("merge", "rebase", "cherry-pick", "revert", "am") and "--abort" in o:
        p.kind, p.backup = "discard", "worktree"     # (conflicts already resolved are thrown away)
    elif sub == "rm" and ({"-f", "--force"} & o):
        p.kind, p.backup = "discard", "worktree"
    elif sub == "clean":
        if {"-n", "--dry-run"} & o:
            p.kind = "read"
        else:
            p.kind = "discard"
            p.backup = "worktree+ignored" if {"-x", "-X"} & o else "worktree"
    elif sub == "restore":
        staged_only = bool({"-S", "--staged"} & o) and not ({"-W", "--worktree"} & o)
        if not staged_only:
            p.kind, p.backup = "discard", "worktree"
    elif sub in ("checkout", "switch"):
        if ({"-f", "--force", "--discard-changes"} & o) or "--" in args or "." in pos or \
                (sub == "checkout" and any((cwd / x).exists() for x in pos)):
            p.kind, p.backup = "discard", "worktree"
    elif sub == "stash":
        act = pos[0] if pos else "push"
        if act in ("list", "show"):
            p.kind = "read"
        elif act in ("drop", "clear"):
            p.kind, p.backup = "discard", "stash"
    elif sub == "branch":
        if {"-D"} & o or ({"-d", "--delete"} & o and {"-f", "--force"} & o):
            p.kind, p.backup, p.names = "discard", "branch", [x for x in pos]
        elif not pos or ({"-l", "--list", "-a", "--all", "-r", "--remotes", "-v", "-vv", "--show-current",
                          "--contains", "--merged", "--no-merged", "--points-at"} & o and not
                         {"-m", "-M", "-c", "-C", "-d", "--delete", "-u", "--set-upstream-to", "--unset-upstream"} & o):
            p.kind = "read"
    elif sub == "tag":
        if {"-d", "--delete"} & o:
            p.kind, p.backup, p.names = "discard", "tag", list(pos)
        elif not pos or {"-l", "--list", "--contains", "--points-at", "--merged", "--no-merged"} & o:
            p.kind = "read"
    elif sub == "remote":
        if not pos or pos[0] in ("show", "get-url") or ({"-v", "--verbose"} & o and not pos):
            p.kind = "read"
        for x in pos[1:]:
            if x.lower().startswith(("ext::", "fd::")):
                raise GitError("ext:: and fd:: addresses run programs - not allowed")
    elif sub in ("worktree", "notes", "submodule", "lfs", "reflog", "bundle"):
        if not pos or pos[0] in ("list", "show", "status", "verify", "list-heads", "ls-files", "env", "summary"):
            p.kind = "read"
    elif sub == "bisect" and (not pos or pos[0] in ("log", "visualize", "view", "terms")):
        p.kind = "read"
    # places it names that may be outside the folder (absolute, file://, or with ..): the caller decides
    for a in args:
        val = a.split("=", 1)[1] if a.startswith("--") and "=" in a else a
        if re.match(r"^[a-zA-Z]:[\\/]|^\\\\|^file://", val, re.I) or ".." in re.split(r"[\\/]", val):
            try:
                p.paths.append((cwd / (val[7:] if val.lower().startswith("file://") else val)).resolve())
            except (OSError, ValueError):
                continue
    return p


def _config(p: Plan, args: list[str], o: set[str], pos: list[str]) -> None:
    if {"-e", "--edit"} & o or pos[:1] == ["edit"]:
        raise GitError("git config --edit opens an editor - set values with git config <key> <value>")
    reads = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "-l", "--list", "--show-origin", "--show-scope",
             "--name-only", "--get-color", "--get-colorbool"}
    writes = {"--unset", "--unset-all", "--add", "--replace-all", "--rename-section", "--remove-section"}
    if pos[:1] in (["get"], ["list"]) or (reads & o and not writes & o) or (len(pos) <= 1 and not writes & o):
        p.kind = "read"
        return
    key = pos[1] if pos[:1] in (["set"], ["unset"]) and len(pos) > 1 else pos[0] if pos else ""
    if not SAFE_CONFIG.match(key):
        raise GitError(f"I don't change the git setting '{key}' - settings like hooks, editors, helpers or filters "
                       "can make git run programs. The user can set it themselves.")
    if any(v.lower().startswith(("ext::", "fd::")) for v in pos[1:]):
        raise GitError("ext:: and fd:: addresses run programs - not allowed")
    if {"--global", "--system"} & o:
        p.kind = "publish"                        # (the user's git everywhere: always asked)


def redact(text: str) -> str:
    """Passwords and tokens in addresses (https://user:token@host) never reach the model or the log."""
    return _URL_SECRET.sub(lambda m: m.group(1) + "***@", text)


def env() -> dict[str, str]:
    e = dict(os.environ)
    e.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_EDITOR=":", GIT_SEQUENCE_EDITOR=":",
             GIT_PAGER="cat", PAGER="cat", GIT_ALLOW_PROTOCOL="https:http:ssh:git:file", GIT_MERGE_AUTOEDIT="no")
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_EXEC_PATH", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
              "GIT_SSH_COMMAND_EXTRA"):
        e.pop(k, None)
    return e


SAFE_C = ["-c", "core.editor=:", "-c", "sequence.editor=:", "-c", "color.ui=never", "-c", "core.quotepath=off",
          "-c", "core.fsmonitor=false", "-c", "safe.bareRepository=explicit", "-c", "protocol.ext.allow=never",
          "-c", "credential.interactive=never"]


def git(exe: str, args: list[str], cwd: Path, timeout: float = 120.0,
        cancel: threading.Event | None = None) -> tuple[int, str]:
    """Runs git (never a shell): (exit code, what it printed - passwords in addresses hidden)."""
    proc = subprocess.Popen([exe, *SAFE_C, *args], cwd=str(cwd), env=env(), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
    out: list[bytes] = []
    reader = threading.Thread(target=lambda: out.append(proc.stdout.read() if proc.stdout else b""), daemon=True)
    reader.start()
    end = time.monotonic() + timeout
    while proc.poll() is None:
        if (cancel is not None and cancel.is_set()) or time.monotonic() > end:
            proc.kill()
            reader.join(2)
            raise GitError("stopped" if cancel is not None and cancel.is_set() else f"git didn't finish in "
                                                                                       f"{timeout:.0f} s - stopped")
        time.sleep(0.05)
    reader.join(5)
    text = b"".join(out).decode("utf-8", errors="replace")
    return proc.returncode, redact(text)


def top_of(exe: str, cwd: Path) -> Path | None:
    code, out = git(exe, ["rev-parse", "--show-toplevel"], cwd, 20)
    return Path(out.strip()).resolve() if code == 0 and out.strip() else None


def backup(exe: str, p: Plan, cwd: Path, folder: Path) -> str:
    """Before work is thrown away: changed and new files copied into ``folder`` (Pixel Cat's backups);
    stashes / branches / tags about to be deleted kept as refs/pixelcat/... - says what was kept."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    if p.backup == "stash":
        code, out = git(exe, ["stash", "list", "--format=%H"], cwd, 30)
        shas = [s for s in out.split() if re.fullmatch(r"[0-9a-f]{40,64}", s)]
        for i, sha in enumerate(shas):
            git(exe, ["update-ref", f"refs/pixelcat/stash-{stamp}-{i}", sha], cwd, 30)
        return (f" The {len(shas)} stash(es) are kept as refs/pixelcat/stash-{stamp}-N (git stash apply <that ref> "
                "brings one back).") if shas else ""
    if p.backup in ("branch", "tag"):
        kept = []
        for name in p.names:
            ref = f"refs/heads/{name}" if p.backup == "branch" else f"refs/tags/{name}"
            code, out = git(exe, ["rev-parse", "--verify", "--quiet", ref], cwd, 30)
            if code == 0 and out.strip():
                safe = re.sub(r"[^\w.-]", "_", name)
                git(exe, ["update-ref", f"refs/pixelcat/{p.backup}-{safe}-{stamp}", out.strip()], cwd, 30)
                kept.append(f"{name} ({out.strip()[:10]})")
        return (f" Kept a pointer to {', '.join(kept)} as refs/pixelcat/{p.backup}-<name>-{stamp}.") if kept else ""
    top = top_of(exe, cwd)
    if top is None:
        return ""
    flags = ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
    if p.backup == "worktree+ignored":
        flags.append("--ignored=matching")
    code, out = git(exe, flags, top, 60)
    if code != 0:
        raise GitError(f"I couldn't see what would be thrown away, so I didn't run it: {out.strip()[:200]}")
    rels: list[str] = []
    entries = out.split("\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        if len(e) > 3:
            rels.append(e[3:])
            if e[0] in "RC":
                i += 1                               # (a rename: the old name follows)
        i += 1
    files = [top / r for r in rels if (top / r).is_file()]
    if not files:
        return " (Nothing uncommitted was there to lose.)"
    size = sum(f.stat().st_size for f in files)
    if size > BACKUP_MAX_BYTES or len(files) > BACKUP_MAX_FILES:
        raise GitError(f"that would throw away {len(files)} files ({size / 2**20:.0f} MB) - too much to keep a copy of. "
                       "Ask the user first, or commit / stash what should stay")
    dest = folder / f"{stamp}_git_{top.name}"
    for f in files:
        target = dest / f.relative_to(top)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target)
    return f" A copy of the {len(files)} changed / new file(s) is in Pixel Cat's backups: {dest}"


def short(text: str) -> str:
    if len(text) <= MAX_OUT:
        return text
    return text[: MAX_OUT // 2] + f"\n...({len(text) - MAX_OUT:,} characters left out)...\n" + text[-MAX_OUT // 2:]
