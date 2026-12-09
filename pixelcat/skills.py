"""Skills: know-how the user gives the chat's AI - folders with a ``SKILL.md`` (the open Agent
Skills format, as used by Claude and GitHub Copilot): a front matter with ``name`` and
``description``, then instructions; other files in the folder (references, templates,
examples) can be read when the instructions point to them.

They live in ``%APPDATA%\\PixelCat\\skills\\<name>\\``.  The AI sees every switched-on skill's
name and description in its prompt and loads one when it fits (``use_skill``), like any
model would - local or online.  Scripts in a skill are never run (the cat has no shell); the AI
follows the instructions with its own tools.  Only the user adds or removes skills (the chat's
menu -> Skills).
"""
from __future__ import annotations

import logging
import re
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import paths

log = logging.getLogger(__name__)

MAX_SKILLS = 60                      # listed in the prompt
MAX_FILES = 500                      # per skill (when adding one)
MAX_BYTES = 20 * 1024 * 1024         # per skill (when adding one)
MAX_READ = 60_000                    # characters per file the AI reads
DESC_CHARS = 300                     # of a description, in the prompt
TEXT_EXT = {".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".xml", ".html", ".htm", ".py", ".js", ".ts", ".ps1",
            ".sh", ".bat", ".sql", ".css", ".ini", ".toml", ".cfg", ".tex", ".rst", ".j2", ".jinja", ".tmpl", ""}


class SkillError(Exception):
    """A skill can't be added or read - the message says why."""


@dataclass
class Skill:
    name: str
    description: str
    folder: Path
    enabled: bool = True

    @property
    def scripts(self) -> list[str]:
        return [p.name for p in self.folder.rglob("*") if p.suffix.lower() in (".py", ".ps1", ".sh", ".bat", ".js")][:10]


def folder(create: bool = False) -> Path:
    f = paths.data_dir() / "skills"
    if create:
        f.mkdir(parents=True, exist_ok=True)
    return f


def parse(text: str) -> tuple[dict[str, str], str]:
    """SKILL.md -> (front matter, instructions).  A small YAML subset: ``key: value`` lines,
    quoted values, and folded/literal blocks (``>`` / ``|``) - enough for name and description."""
    text = text.lstrip("\ufeff")
    m = re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", text, re.S)
    if not m:
        return {}, text.strip()
    meta: dict[str, str] = {}
    lines = m.group(1).splitlines()
    i = 0
    while i < len(lines):
        km = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", lines[i])
        i += 1
        if not km:
            continue
        key, val = km.group(1).lower(), km.group(2).strip()
        if val in ("|", ">", "|-", ">-", "|+", ">+"):
            block = []
            while i < len(lines) and (not lines[i].strip() or lines[i][:1] in (" ", "\t")):
                block.append(lines[i].strip())
                i += 1
            val = ("\n" if val.startswith("|") else " ").join(block).strip()
        elif len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        meta[key] = val
    return meta, text[m.end():].strip()


def _read_md(path: Path) -> str:
    raw = path.read_bytes()[:400_000]
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _skill_md(d: Path) -> Path | None:
    for name in ("SKILL.md", "skill.md", "Skill.md"):
        if (d / name).is_file():
            return d / name
    return None


def scan(off: set[str] | None = None) -> list[Skill]:
    """Every skill in the skills folder (``off``: names the user switched off)."""
    out = []
    root = folder()
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        md = _skill_md(d) if d.is_dir() else None
        if md is None:
            continue
        try:
            meta, body = parse(_read_md(md))
        except OSError:
            continue
        name = (meta.get("name") or d.name).strip()[:64]
        desc = " ".join((meta.get("description") or body[:200]).split())
        out.append(Skill(name, desc, d, name not in (off or set())))
    return out


def find(name: str, off: set[str] | None = None) -> Skill:
    skills = scan(off)
    want = name.strip().lower()
    hit = next((s for s in skills if s.name.lower() == want), None) or next(
        (s for s in skills if s.folder.name.lower() == want), None)
    if hit is None:
        names = ", ".join(s.name for s in skills if s.enabled) or "none"
        raise SkillError(f"There is no skill '{name}'. Skills: {names}.")
    if not hit.enabled:
        raise SkillError(f"The skill '{hit.name}' is switched off (the user can switch it on in the chat's menu).")
    return hit


def load(name: str, off: set[str] | None = None) -> str:
    """What use_skill gives the AI: the instructions and the skill's other files."""
    s = find(name, off)
    md = _skill_md(s.folder)
    assert md is not None
    _meta, body = parse(_read_md(md))
    files = sorted(str(p.relative_to(s.folder)).replace("\\", "/") for p in s.folder.rglob("*")
                   if p.is_file() and p != md)
    parts = [f"Skill '{s.name}' - its instructions (follow them for this task):", body[:MAX_READ]]
    if files:
        shown = files[:80]
        parts.append("Its other files (read one with read_skill_file when the instructions need it): "
                     + ", ".join(shown) + (f" ...and {len(files) - 80} more" if len(files) > 80 else ""))
    if s.scripts:
        parts.append("Scripts in it can't be run here (no shell) - do their job with your own tools instead, or "
                     "tell the user what to run.")
    return "\n\n".join(parts)


def read_file(name: str, rel: str, off: set[str] | None = None) -> str:
    """A file inside a skill's folder (never outside it), as text."""
    s = find(name, off)
    pure = PurePosixPath(rel.replace("\\", "/").strip())
    if not str(pure) or pure.is_absolute() or ".." in pure.parts or ":" in str(pure):
        raise SkillError("Give the file's path inside the skill's folder, like 'reference/forms.md'.")
    p = (s.folder / Path(*pure.parts)).resolve()
    if s.folder.resolve() not in p.parents:
        raise SkillError("That file isn't inside the skill's folder.")
    if not p.is_file():
        raise SkillError(f"The skill '{s.name}' has no file '{rel}'.")
    if p.suffix.lower() not in TEXT_EXT:
        raise SkillError(f"'{rel}' isn't a text file - I can only read text files of a skill.")
    text = _read_md(p)
    if len(text) > MAX_READ:
        text = text[:MAX_READ] + f"\n...(shortened - {len(text):,} characters in all)"
    return text


# ------------------------------------------------------------------ adding and removing (the user's menu)
def _check_tree(src: Path) -> None:
    n = size = 0
    for p in src.rglob("*"):
        if p.is_file():
            n += 1
            size += p.stat().st_size
            if n > MAX_FILES or size > MAX_BYTES:
                raise SkillError(f"That folder is too big for a skill (at most {MAX_FILES} files, "
                                 f"{MAX_BYTES // 1024 // 1024} MB).")


def _target(name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")[:64] or "skill"
    return folder(create=True) / safe


def add_folder(src: Path) -> Skill:
    """Copy a skill folder (with a SKILL.md, maybe one level down) into the skills folder."""
    src = Path(src)
    md = _skill_md(src)
    if md is None:
        subs = [d for d in src.iterdir() if d.is_dir() and _skill_md(d)] if src.is_dir() else []
        if len(subs) != 1:
            raise SkillError("That folder has no SKILL.md - a skill is a folder with a SKILL.md in it.")
        src = subs[0]
        md = _skill_md(src)
    assert md is not None
    meta, _body = parse(_read_md(md))
    name = (meta.get("name") or src.name).strip()
    if not meta.get("description"):
        raise SkillError("Its SKILL.md has no description (the front matter needs name: and description:).")
    _check_tree(src)
    dest = _target(name)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    log.info("skill added: %s", name)
    return next(s for s in scan() if s.folder == dest)


def add_zip(path: Path) -> Skill:
    """A skill packed as .zip / .skill: unpacked safely (no paths outside, no huge files)."""
    tmp = folder(create=True) / ".unpacking"
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_BYTES:
                raise SkillError("That file is too big for a skill.")
            for i in infos:
                pure = PurePosixPath(i.filename)
                if pure.is_absolute() or ".." in pure.parts or ":" in i.filename:
                    raise SkillError("That file has paths that point outside the skill - not added.")
            z.extractall(tmp)
        return add_folder(tmp)
    except zipfile.BadZipFile:
        raise SkillError("That isn't a .zip file.") from None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def remove(name: str) -> bool:
    s = next((x for x in scan() if x.name == name), None)
    if s is None:
        return False
    shutil.rmtree(s.folder, ignore_errors=True)
    log.info("skill removed: %s", name)
    return True


def prompt_lines(off: set[str]) -> list[str]:
    """The switched-on skills for the AI's prompt (name: description)."""
    out = []
    for s in [x for x in scan(off) if x.enabled][:MAX_SKILLS]:
        d = s.description[:DESC_CHARS] + ("…" if len(s.description) > DESC_CHARS else "")
        out.append(f"- {s.name}: {d}")
    return out
