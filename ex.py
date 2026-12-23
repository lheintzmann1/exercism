#!/usr/bin/env python3
"""
ex.py - Assistant tout-en-un pour Exercism.

Automatise le workflow Exercism :
  - téléchargement des exercices (`exercism download`)
  - ouverture automatique dans Sublime Text (`subl .`)
  - exécution des tests selon le langage (+ mode watch)
  - soumission (`exercism submit`) + `git add` + `git commit -m "<track>: <exercise>"`
"""

from __future__ import annotations

import argparse
import json
import os
import readline
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_EDITOR = os.environ.get("EX_EDITOR", "subl")
HISTORY_FILE = Path.home() / ".local" / "state" / "ex_exercism_history"

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
USE_READLINE_PROMPT = USE_COLOR and sys.stdin.isatty()

TRACK_ALIASES: dict[str, str] = {
    "py": "python",
    "js": "javascript",
    "ts": "typescript",
    "c++": "cpp",
    "cxx": "cpp",
    "cs": "csharp",
    "c#": "csharp",
    "rs": "rust",
    "rb": "ruby",
    "sh": "bash",
    "asm": "x86-64-assembly",
    "x86": "x86-64-assembly",
    "x86_64": "x86-64-assembly",
    "hs": "haskell",
    "kt": "kotlin",
    "ml": "ocaml",
    "clj": "clojure",
}

KNOWN_TRACKS: set[str] = {
    "awk",
    "bash",
    "c",
    "clojure",
    "coffeescript",
    "common-lisp",
    "cpp",
    "crystal",
    "csharp",
    "d",
    "dart",
    "elixir",
    "elm",
    "erlang",
    "fortran",
    "fsharp",
    "gleam",
    "go",
    "groovy",
    "haskell",
    "java",
    "javascript",
    "jq",
    "julia",
    "kotlin",
    "lua",
    "nim",
    "ocaml",
    "perl5",
    "pharo-smalltalk",
    "php",
    "prolog",
    "purescript",
    "python",
    "r",
    "racket",
    "ruby",
    "rust",
    "scala",
    "scheme",
    "sml",
    "sqlite",
    "swift",
    "tcl",
    "typescript",
    "vlang",
    "wasm",
    "wren",
    "x86-64-assembly",
    "zig",
}

IGNORED_DIRS: set[str] = {
    ".git",
    ".exercism",
    ".pytest_cache",
    ".gradle",
    "__pycache__",
    "node_modules",
    "target",
    "build",
    "bin",
    "obj",
    "CMakeFiles",
    "vendor",
}

BUILTIN_COMMANDS: set[str] = {
    "help",
    "h",
    "?",
    "exit",
    "quit",
    "q",
    "tracks",
    "ls",
    "list",
    "use",
    "track",
    "cd",
    "go",
    "ex",
    "get",
    "back",
    "..",
    "test",
    "t",
    "watch",
    "w",
    "submit",
    "s",
    "commit",
    "push",
    "status",
    "st",
    "open",
    "o",
    "readme",
    "r",
    "hints",
    "redownload",
    "resume",
    "clear",
    "cls",
}


def color(text: str, code: str, *, for_prompt: bool = False) -> str:
    if not USE_COLOR:
        return text
    if for_prompt and USE_READLINE_PROMPT:
        return f"\001\033[{code}m\002{text}\001\033[0m\002"
    return f"\033[{code}m{text}\033[0m"


def plural(n: int, singular: str, plural_form: str | None = None) -> str:
    return f"{n} {singular if n <= 1 else (plural_form or singular + 's')}"


def info(msg: str) -> None:
    print(f"{color('ℹ', '36')} {msg}")


def ok(msg: str) -> None:
    print(f"{color('✓', '32;1')} {msg}")


def warn(msg: str) -> None:
    print(f"{color('!', '33;1')} {msg}")


def err(msg: str) -> None:
    print(f"{color('✗', '31;1')} {msg}")


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    if capture:
        return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
    return subprocess.run(cmd, cwd=cwd)


def local_tracks() -> list[str]:
    tracks: list[str] = []
    for entry in sorted(REPO_ROOT.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if entry.name in KNOWN_TRACKS or any(
            (sub / ".exercism").is_dir()
            for sub in entry.iterdir()
            if sub.is_dir()
        ):
            tracks.append(entry.name)
    return tracks


def all_tracks() -> set[str]:
    return KNOWN_TRACKS | set(local_tracks())


def resolve_track(name: str) -> str | None:
    key = name.strip().lower()
    mapped = TRACK_ALIASES.get(key, key)
    if mapped in all_tracks():
        return mapped
    return None


def local_exercises(track: str) -> list[str]:
    track_dir = REPO_ROOT / track
    if not track_dir.is_dir():
        return []
    return sorted(
        entry.name
        for entry in track_dir.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    )


def dirty_exercises() -> dict[tuple[str, str], set[str]]:
    """Retourne les exercices avec des modifications non commitées via git status."""
    res = run_cmd(
        ["git", "status", "--porcelain", "-uall"],
        cwd=REPO_ROOT,
        capture=True,
    )
    if res.returncode != 0:
        return {}
    tracks = set(local_tracks()) | KNOWN_TRACKS
    dirty: dict[tuple[str, str], set[str]] = {}
    for line in res.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2].strip()
        path_str = line[3:].strip()
        if " -> " in path_str:
            path_str = path_str.split(" -> ", 1)[1]
        path_str = path_str.strip('"')
        parts = Path(path_str).parts
        if len(parts) >= 2 and parts[0] in tracks:
            key = (parts[0], parts[1])
            dirty.setdefault(key, set()).add(code or "M")
    return dirty


def read_exercism_config(ex_dir: Path) -> dict:
    cfg = ex_dir / ".exercism" / "config.json"
    if not cfg.is_file():
        return {}
    try:
        return json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def snapshot_mtimes(ex_dir: Path) -> dict[str, float]:
    snap: dict[str, float] = {}
    for root, dirs, files in os.walk(ex_dir):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".")]
        for fname in files:
            if fname.startswith(".") or fname.endswith((".out", ".o", ".pyc")):
                continue
            fpath = Path(root) / fname
            try:
                snap[str(fpath.relative_to(ex_dir))] = fpath.stat().st_mtime
            except OSError:
                pass
    return snap


def parse_exercism_download(tokens: list[str]) -> tuple[str | None, str | None, bool]:
    """Parse une commande collée depuis exercism.org : `exercism download --track=... --exercise=...`."""
    track: str | None = None
    exercise: str | None = None
    force = False
    i = 2
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-t", "--track") and i + 1 < len(tokens):
            track = tokens[i + 1]
            i += 2
        elif tok.startswith("--track="):
            track = tok.split("=", 1)[1]
            i += 1
        elif tok in ("-e", "--exercise") and i + 1 < len(tokens):
            exercise = tokens[i + 1]
            i += 2
        elif tok.startswith("--exercise="):
            exercise = tok.split("=", 1)[1]
            i += 1
        elif tok in ("-F", "--force"):
            force = True
            i += 1
        else:
            i += 1
    return track, exercise, force


def detect_js_runner(ex_dir: Path) -> list[str]:
    pkg_path = ex_dir / "package.json"
    use_pnpm = (ex_dir / "pnpm-lock.yaml").is_file()
    if pkg_path.is_file():
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
            if "pnpm" in str(pkg.get("packageManager", "")):
                use_pnpm = True
        except (OSError, json.JSONDecodeError):
            pass

    if use_pnpm:
        if shutil.which("corepack"):
            return ["corepack", "pnpm"]
        if shutil.which("pnpm"):
            return ["pnpm"]
    if (ex_dir / "yarn.lock").is_file() and shutil.which("yarn"):
        return ["yarn"]
    return ["npm"]


def run_tests_for_exercise(track: str, ex_dir: Path, extra_args: list[str]) -> bool:
    """Exécute la commande de test adaptée au langage. Retourne True si les tests passent."""
    cfg = read_exercism_config(ex_dir)
    test_files: list[str] = cfg.get("files", {}).get("test", [])

    def execute(cmd: list[str]) -> bool:
        binary = cmd[0]
        if not (binary.startswith("./") or binary.startswith("/") or shutil.which(binary)):
            err(f"Commande introuvable : {binary}")
            return False
        print(color(f"$ {' '.join(cmd)}", "90"))
        try:
            res = run_cmd(cmd, cwd=ex_dir)
            return res.returncode == 0
        except KeyboardInterrupt:
            print()
            warn("Tests interrompus.")
            return False

    if track == "python":
        return execute([sys.executable, "-m", "pytest", "-o", "markers=task", *extra_args])

    if track == "c":
        if extra_args:
            return execute(["make", *extra_args])
        return execute(["make", "test"])

    if track == "cpp":
        if (ex_dir / "CMakeCache.txt").is_file():
            return execute(["make", *extra_args])
        run_all = extra_args == ["all"]
        build_dir = ex_dir / "build"
        cache_file = build_dir / "CMakeCache.txt"
        need_configure = not cache_file.is_file()
        if not need_configure:
            try:
                cache_txt = cache_file.read_text(encoding="utf-8", errors="ignore")
                has_all = (
                    "EXERCISM_RUN_ALL_TESTS:BOOL=ON" in cache_txt
                    or "EXERCISM_RUN_ALL_TESTS:UNINITIALIZED=ON" in cache_txt
                    or "EXERCISM_RUN_ALL_TESTS:UNINITIALIZED=1" in cache_txt
                )
                if has_all != run_all:
                    need_configure = True
            except OSError:
                need_configure = True
        if need_configure:
            flag = "ON" if run_all else "OFF"
            if not execute(["cmake", "-B", "build", f"-DEXERCISM_RUN_ALL_TESTS={flag}"]):
                return False
        build_args = [] if run_all else extra_args
        return execute(["cmake", "--build", "build", *build_args])

    if track == "csharp":
        return execute(["dotnet", "test", *extra_args])

    if track in ("java", "kotlin"):
        if (ex_dir / "gradlew").is_file():
            return execute(["sh", "./gradlew", "test", *extra_args])
        return execute(["gradle", "test", *extra_args])

    if track in ("javascript", "typescript"):
        runner = detect_js_runner(ex_dir)
        if not (ex_dir / "node_modules").is_dir():
            info("node_modules absent : installation des dépendances...")
            if not execute([*runner, "install"]):
                return False
        return execute([*runner, "test", *extra_args])

    if track == "lua":
        return execute(["busted", *extra_args])

    if track == "ruby":
        files = [f for f in test_files if (ex_dir / f).is_file()]
        if not files:
            files = [p.name for p in sorted(ex_dir.glob("*_test.rb"))]
        if not files:
            err("Aucun fichier *_test.rb trouvé.")
            return False
        return all(execute(["ruby", f, *extra_args]) for f in files)

    if track == "rust":
        if extra_args == ["all"]:
            return execute(["cargo", "test", "--", "--include-ignored"])
        return execute(["cargo", "test", *extra_args])

    if track == "bash":
        files = [f for f in test_files if (ex_dir / f).is_file()]
        if not files:
            files = [p.name for p in sorted(ex_dir.glob("*.bats"))]
        if not files:
            err("Aucun fichier .bats trouvé.")
            return False
        return execute(["bats", *files, *extra_args])

    if track == "x86-64-assembly":
        return execute(["make", *extra_args])

    if track == "go":
        return execute(["go", "test", "-v", "./...", *extra_args])

    if track == "zig":
        return execute(["zig", "build", "test", *extra_args])

    if track == "elixir":
        return execute(["mix", "test", *extra_args])

    if track == "haskell":
        if (ex_dir / "stack.yaml").is_file() and shutil.which("stack"):
            return execute(["stack", "test", *extra_args])
        return execute(["cabal", "test", *extra_args])

    if track == "scala":
        return execute(["sbt", "test", *extra_args])

    if track == "php":
        return execute(["phpunit", *extra_args])

    if track == "swift":
        return execute(["swift", "test", *extra_args])

    if track == "ocaml":
        return execute(["dune", "runtest", *extra_args])

    if track == "gleam":
        return execute(["gleam", "test", *extra_args])

    if track == "perl5":
        return execute(["prove", *extra_args])

    # Auto-détection générique pour d'autres tracks
    if (ex_dir / "Makefile").is_file() or (ex_dir / "makefile").is_file():
        return execute(["make", *extra_args])
    if (ex_dir / "Cargo.toml").is_file():
        return execute(["cargo", "test", *extra_args])
    if (ex_dir / "package.json").is_file():
        return execute([*detect_js_runner(ex_dir), "test", *extra_args])
    if (ex_dir / "go.mod").is_file():
        return execute(["go", "test", "-v", "./...", *extra_args])

    err(
        f"Pas de commande de test configurée pour '{track}'. "
        "Consultez HELP.md ou lancez une commande avec !<commande>."
    )
    return False


class ExercismREPL:
    def __init__(self, *, editor: str = DEFAULT_EDITOR, auto_open: bool = True) -> None:
        self.editor = editor
        self.auto_open = auto_open
        self.track: str | None = None
        self.exercise: str | None = None
        self.last_test_ok: bool | None = None
        self.last_test_snapshot: dict[str, float] | None = None

    @property
    def track_dir(self) -> Path | None:
        return (REPO_ROOT / self.track) if self.track else None

    @property
    def exercise_dir(self) -> Path | None:
        if self.track and self.exercise:
            return REPO_ROOT / self.track / self.exercise
        return None

    @property
    def current_cwd(self) -> Path:
        if self.exercise_dir and self.exercise_dir.is_dir():
            return self.exercise_dir
        if self.track_dir and self.track_dir.is_dir():
            return self.track_dir
        return REPO_ROOT

    def prompt(self) -> str:
        base = color("ex", "35;1", for_prompt=True)
        if self.track and self.exercise:
            badge = ""
            if self.last_test_ok is True:
                badge = " " + color("✓", "32;1", for_prompt=True)
            elif self.last_test_ok is False:
                badge = " " + color("✗", "31;1", for_prompt=True)
            ctx = color(f"{self.track}/{self.exercise}", "36;1", for_prompt=True)
            return f"{base} [{ctx}{badge}] > "
        if self.track:
            ctx = color(self.track, "34;1", for_prompt=True)
            return f"{base} [{ctx}] > "
        return f"{base} > "

    def setup_readline(self) -> None:
        readline.set_completer_delims(" \t\n")
        readline.set_completer(self.complete)
        readline.parse_and_bind("tab: complete")
        try:
            if HISTORY_FILE.is_file():
                readline.read_history_file(str(HISTORY_FILE))
            readline.set_history_length(500)
        except OSError:
            pass

    def save_history(self) -> None:
        try:
            HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            readline.write_history_file(str(HISTORY_FILE))
        except OSError:
            pass

    def complete(self, text: str, state: int) -> str | None:
        buf = readline.get_line_buffer()
        parts = buf.lstrip().split()
        completing_first = len(parts) == 0 or (len(parts) == 1 and not buf.endswith(" "))

        candidates: list[str] = []
        if completing_first:
            if "/" in text:
                tr_part, ex_part = text.split("/", 1)
                resolved = resolve_track(tr_part)
                if resolved:
                    candidates = [
                        f"{resolved}/{e}"
                        for e in local_exercises(resolved)
                        if e.startswith(ex_part)
                    ]
            elif self.track and self.exercise:
                cmds = [
                    "test",
                    "watch",
                    "submit",
                    "commit",
                    "open",
                    "readme",
                    "hints",
                    "status",
                    "push",
                    "back",
                    "go",
                    "ls",
                    "redownload",
                    "help",
                    "exit",
                ]
                candidates = [c for c in cmds if c.startswith(text)]
            elif self.track:
                cmds = [
                    "ls",
                    "tracks",
                    "back",
                    "open",
                    "status",
                    "push",
                    "resume",
                    "help",
                    "exit",
                ]
                pool = sorted(set(local_exercises(self.track)) | set(cmds) | set(local_tracks()))
                candidates = [c for c in pool if c.startswith(text)]
            else:
                cmds = ["tracks", "ls", "resume", "status", "push", "help", "exit"]
                pool = sorted(set(local_tracks()) | set(cmds) | KNOWN_TRACKS)
                candidates = [c for c in pool if c.startswith(text)]
        else:
            cmd = parts[0].lower()
            if cmd in ("use", "track", "cd"):
                candidates = [t for t in sorted(all_tracks()) if t.startswith(text)]
            elif cmd in ("go", "ex", "get") and self.track:
                candidates = [e for e in local_exercises(self.track) if e.startswith(text)]
            elif cmd in ("test", "t"):
                opts = ["all"]
                if self.track == "c":
                    opts.extend(["memcheck", "clean"])
                candidates = [o for o in opts if o.startswith(text)]
            elif cmd in ("submit", "s"):
                candidates = [o for o in ["--force"] if o.startswith(text)]

        return candidates[state] if state < len(candidates) else None

    def open_editor(self, target: Path | None = None) -> None:
        dest = target or self.current_cwd
        if not shutil.which(self.editor):
            warn(f"Éditeur '{self.editor}' introuvable dans le PATH (variable EX_EDITOR).")
            return
        try:
            subprocess.Popen(
                [self.editor, "."],
                cwd=dest,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            info(f"Ouvert dans {self.editor} : {dest.relative_to(REPO_ROOT) if dest != REPO_ROOT else '.'}")
        except OSError as exc:
            err(f"Impossible de lancer {self.editor} : {exc}")

    def set_track(self, track: str) -> None:
        self.track = track
        self.exercise = None
        self.last_test_ok = None
        self.last_test_snapshot = None
        exs = local_exercises(track)
        dirty = [e for (t, e) in dirty_exercises() if t == track]
        msg = f"Track : {color(track, '34;1')} ({plural(len(exs), 'exercice local', 'exercices locaux')})"
        if dirty:
            msg += f" — en cours : {color(', '.join(sorted(dirty)), '33')}"
        ok(msg)

    def select_or_download_exercise(
        self,
        exercise: str,
        *,
        track: str | None = None,
        force: bool = False,
        open_in_editor: bool | None = None,
    ) -> None:
        if track is not None:
            resolved = resolve_track(track)
            self.track = resolved or track.lower()
        if not self.track:
            err("Choisissez d'abord un track (ex: python).")
            return

        slug = exercise.strip().lower().replace("_", "-")
        ex_dir = REPO_ROOT / self.track / slug

        if force or not ex_dir.is_dir():
            if not shutil.which("exercism"):
                err("CLI `exercism` introuvable dans le PATH.")
                return
            cmd = ["exercism", "download", f"--track={self.track}", f"--exercise={slug}"]
            if force:
                cmd.append("--force")
            info(f"Téléchargement de {self.track}/{slug}...")
            print(color(f"$ {' '.join(cmd)}", "90"))
            res = run_cmd(cmd, cwd=REPO_ROOT)
            if res.returncode != 0:
                err(f"Échec du téléchargement de {self.track}/{slug}.")
                return
            if not ex_dir.is_dir():
                warn(
                    f"Téléchargement terminé mais {ex_dir} introuvable. "
                    "Vérifiez `exercism workspace`."
                )
                return
            ok(f"Téléchargé : {self.track}/{slug}")
        else:
            ok(f"Sélectionné : {self.track}/{slug}")

        self.exercise = slug
        self.last_test_ok = None
        self.last_test_snapshot = None

        should_open = self.auto_open if open_in_editor is None else open_in_editor
        if should_open:
            self.open_editor(ex_dir)

    def cmd_test(self, args: list[str]) -> bool:
        if not self.track or not self.exercise or not self.exercise_dir:
            err("Aucun exercice actif.")
            return False
        passed = run_tests_for_exercise(self.track, self.exercise_dir, args)
        self.last_test_ok = passed
        self.last_test_snapshot = snapshot_mtimes(self.exercise_dir)
        if passed:
            ok("Tests réussis !")
        else:
            err("Tests en échec.")
        return passed

    def cmd_watch(self, args: list[str]) -> None:
        if not self.track or not self.exercise or not self.exercise_dir:
            err("Aucun exercice actif.")
            return
        info(f"Mode watch actif sur {self.track}/{self.exercise} (Ctrl+C pour arrêter)")
        prev = snapshot_mtimes(self.exercise_dir)
        self.cmd_test(args)
        try:
            while True:
                time.sleep(0.6)
                curr = snapshot_mtimes(self.exercise_dir)
                if curr != prev:
                    prev = curr
                    print(color("\n─── Modification détectée, relance des tests ───", "90"))
                    self.cmd_test(args)
        except KeyboardInterrupt:
            print()
            info("Mode watch arrêté.")

    def tests_fresh_and_passing(self) -> bool:
        if not self.last_test_ok or self.last_test_snapshot is None or not self.exercise_dir:
            return False
        return snapshot_mtimes(self.exercise_dir) == self.last_test_snapshot

    def git_commit_current(self, custom_msg: str | None = None) -> bool:
        if not self.track or not self.exercise:
            err("Aucun exercice actif.")
            return False
        rel_path = f"{self.track}/{self.exercise}"
        commit_msg = custom_msg or f"{self.track}: {self.exercise}"

        add_res = run_cmd(["git", "add", "--", rel_path], cwd=REPO_ROOT)
        if add_res.returncode != 0:
            err("Échec de `git add`.")
            return False

        diff_res = run_cmd(
            ["git", "diff", "--cached", "--quiet", "--", rel_path],
            cwd=REPO_ROOT,
        )
        if diff_res.returncode == 0:
            warn(f"Aucun changement à commiter pour {rel_path}.")
            return True

        commit_res = run_cmd(
            ["git", "commit", "-m", commit_msg, "--", rel_path],
            cwd=REPO_ROOT,
        )
        if commit_res.returncode != 0:
            err("Échec de `git commit`.")
            return False

        ok(f"Commit créé : {color(commit_msg, '32')}")
        return True

    def cmd_submit(self, args: list[str]) -> None:
        if not self.track or not self.exercise or not self.exercise_dir:
            err("Aucun exercice actif.")
            return

        force = False
        files: list[str] = []
        for a in args:
            if a in ("-f", "--force"):
                force = True
            else:
                files.append(a)

        if not force and not self.tests_fresh_and_passing():
            reason = (
                "Les derniers tests ont échoué."
                if self.last_test_ok is False
                else "Les tests n'ont pas été lancés depuis la dernière modification."
            )
            warn(reason)
            try:
                ans = input(
                    "Lancer les tests avant (t), submit quand même (o), ou annuler (n) ? [t/o/N] "
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                info("Submit annulé.")
                return
            if ans == "t":
                if not self.cmd_test([]):
                    warn("Submit annulé car les tests ont échoué (utilisez `submit -f` pour forcer).")
                    return
            elif ans not in ("o", "oui", "y", "yes"):
                info("Submit annulé.")
                return

        if not shutil.which("exercism"):
            err("CLI `exercism` introuvable dans le PATH.")
            return
        submit_cmd = ["exercism", "submit", *files]
        print(color(f"$ {' '.join(submit_cmd)}", "90"))
        res = run_cmd(submit_cmd, cwd=self.exercise_dir)
        if res.returncode != 0:
            err("Échec de `exercism submit`. L'exercice reste actif (utilisez `commit` si déjà soumis).")
            return
        ok(f"Soumis sur Exercism : {self.track}/{self.exercise}")

        if not self.git_commit_current():
            warn("L'exercice reste actif suite à l'erreur git.")
            return

        finished = f"{self.track}/{self.exercise}"
        self.exercise = None
        self.last_test_ok = None
        self.last_test_snapshot = None
        ok(f"Terminé : {finished}. Prêt pour le prochain exercice en {self.track} !")

    def cmd_commit(self, args: list[str]) -> None:
        if not self.track or not self.exercise:
            err("Aucun exercice actif.")
            return
        msg = " ".join(args).strip() or None
        if self.git_commit_current(msg):
            self.exercise = None
            self.last_test_ok = None
            self.last_test_snapshot = None

    def cmd_ls(self) -> None:
        dirty = dirty_exercises()
        if not self.track:
            self.cmd_tracks()
            return
        exs = local_exercises(self.track)
        if not exs:
            info(f"Aucun exercice téléchargé pour {self.track}.")
            return
        print(color(f"Exercices {self.track} ({len(exs)}) :", "1"))
        for ex in exs:
            marker = color("●", "32") if ex == self.exercise else " "
            flags = dirty.get((self.track, ex))
            suffix = f" {color('[modifié]', '33')}" if flags else ""
            print(f"  {marker} {ex}{suffix}")

    def cmd_tracks(self) -> None:
        tracks = local_tracks()
        dirty = dirty_exercises()
        if not tracks:
            info("Aucun track local trouvé.")
            return
        print(color("Tracks locaux :", "1"))
        for tr in tracks:
            count = len(local_exercises(tr))
            marker = color("●", "34") if tr == self.track else " "
            dirty_count = sum(1 for (t, _) in dirty if t == tr)
            extra = f" ({color(f'{dirty_count} en cours', '33')})" if dirty_count else ""
            label = "exercice" if count <= 1 else "exercices"
            print(f"  {marker} {tr:<18} {count:>2} {label}{extra}")

    def cmd_resume(self) -> None:
        dirty = sorted(dirty_exercises().keys())
        if not dirty:
            info("Aucun exercice non commité détecté.")
            return
        if len(dirty) == 1:
            tr, ex = dirty[0]
            self.select_or_download_exercise(ex, track=tr)
            return
        print(color("Exercices non commités :", "1"))
        for idx, (tr, ex) in enumerate(dirty, 1):
            print(f"  {idx}. {tr}/{ex}")
        try:
            choice = input("Numéro à reprendre (Entrée pour annuler) : ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if choice.isdigit() and 1 <= int(choice) <= len(dirty):
            tr, ex = dirty[int(choice) - 1]
            self.select_or_download_exercise(ex, track=tr)

    def cmd_show_doc(self, filename: str) -> None:
        if not self.exercise_dir:
            err("Aucun exercice actif.")
            return
        doc = self.exercise_dir / filename
        if not doc.is_file():
            warn(f"{filename} introuvable dans {self.track}/{self.exercise}.")
            return
        pager = shutil.which("bat") or shutil.which("less")
        if pager and sys.stdout.isatty():
            cmd = [pager, str(doc)] if pager.endswith("bat") else [pager, "-FRX", str(doc)]
            run_cmd(cmd, cwd=self.exercise_dir)
        else:
            print(doc.read_text(encoding="utf-8"))

    def cmd_status(self) -> None:
        if self.track and self.exercise:
            print(f"Actif   : {color(f'{self.track}/{self.exercise}', '36;1')}")
        elif self.track:
            print(f"Track   : {color(self.track, '34;1')} (aucun exercice actif)")
        else:
            print("Actif   : aucun track sélectionné")
        print(f"Dossier : {self.current_cwd}")
        res = run_cmd(["git", "status", "-s"], cwd=REPO_ROOT, capture=True)
        if res.stdout.strip():
            print(color("Git :", "1"))
            print(res.stdout.rstrip())
        else:
            ok("Git : dépôt propre")

    def cmd_help(self) -> None:
        print(
            f"""
{color('Utilisation rapide', '1')}
  {color('<track>', '34')}               Choisir un langage (ex: python, c, rust, js, cpp, asm...)
  {color('<exercice>', '36')}            Télécharger (si absent), activer et ouvrir dans {self.editor}
  {color('<track>/<exercice>', '36')}    Aller directement à un exercice (ex: python/lasagna)
  {color('exercism download ...', '90')} Coller directement la commande du site Exercism !

{color('Pendant un exercice', '1')}
  {color('test', '32')} (t) [args]      Lancer les tests (`test all` en Rust/C++, `test memcheck` en C)
  {color('watch', '32')} (w) [args]     Relancer les tests automatiquement à chaque sauvegarde
  {color('submit', '32')} (s) [-f]      `exercism submit` + `git add` + `git commit -m "track: ex"`
  {color('commit', '32')} [msg]         Commit seul sans re-submit (défaut: `<track>: <exercice>`)
  {color('open', '32')} (o)             Rouvrir le dossier dans {self.editor}
  {color('readme', '32')} (r) / {color('hints', '32')}   Afficher README.md ou HINTS.md
  {color('redownload', '32')}           Re-télécharger avec `--force`
  {color('go <ex>', '32')}              Changer d'exercice sans faire `back`

{color('Navigation & Git', '1')}
  {color('back', '33')} (..)            Quitter l'exercice actif (ou le track)
  {color('ls', '33')} / {color('tracks', '33')}          Lister les exercices du track / les tracks locaux
  {color('resume', '33')}               Reprendre un exercice non commité
  {color('status', '33')} (st)          État actuel + `git status -s`
  {color('push', '33')}                 `git push` depuis la racine du dépôt
  {color('!<cmd>', '33')}               Exécuter une commande shell dans le dossier courant
  {color('clear', '33')} / {color('exit', '33')} (q)     Effacer l'écran / Quitter (ou Ctrl+D)
""".strip()
        )

    def handle_line(self, raw_line: str) -> bool:
        """Traite une ligne saisie. Retourne False pour quitter le REPL."""
        line = raw_line.strip()
        if not line:
            return True

        # Commande shell directe : !ls, !git log, etc.
        if line.startswith("!"):
            shell_cmd = line[1:].strip()
            if shell_cmd:
                try:
                    subprocess.run(shell_cmd, shell=True, cwd=self.current_cwd)
                except KeyboardInterrupt:
                    print()
            return True

        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            err(f"Erreur de syntaxe : {exc}")
            return True

        if not tokens:
            return True

        cmd = tokens[0].lower()
        args = tokens[1:]

        # Commande `exercism download ...` collée depuis le site
        if cmd == "exercism" and args and args[0] in ("download", "d"):
            tr, ex, force = parse_exercism_download(tokens)
            if not tr or not ex:
                err("Format attendu : exercism download --track=<track> --exercise=<exercice>")
                return True
            self.select_or_download_exercise(ex, track=tr, force=force)
            return True

        # Commandes intégrées
        if cmd in ("exit", "quit", "q"):
            return False

        if cmd in ("help", "h", "?"):
            self.cmd_help()
            return True

        if cmd in ("clear", "cls"):
            os.system("clear")
            return True

        if cmd == "tracks":
            self.cmd_tracks()
            return True

        if cmd in ("ls", "list"):
            self.cmd_ls()
            return True

        if cmd == "resume":
            self.cmd_resume()
            return True

        if cmd in ("status", "st"):
            self.cmd_status()
            return True

        if cmd == "push":
            res = run_cmd(["git", "push", *args], cwd=REPO_ROOT)
            if res.returncode == 0:
                ok("git push réussi.")
            return True

        if cmd in ("open", "o"):
            self.open_editor()
            return True

        if cmd in ("readme", "r"):
            self.cmd_show_doc("README.md")
            return True

        if cmd == "hints":
            self.cmd_show_doc("HINTS.md")
            return True

        if cmd in ("back", ".."):
            if self.exercise:
                self.exercise = None
                self.last_test_ok = None
                self.last_test_snapshot = None
                info(f"Exercice désélectionné (track : {self.track}).")
            elif self.track:
                self.track = None
                info("Track désélectionné.")
            else:
                info("Déjà à la racine.")
            return True

        if cmd in ("use", "track", "cd"):
            if not args:
                self.track = None
                self.exercise = None
                info("Retour à la racine.")
                return True
            if args[0] == "..":
                return self.handle_line("back")
            if "/" in args[0]:
                tr_part, ex_part = args[0].split("/", 1)
                self.select_or_download_exercise(ex_part, track=tr_part)
                return True
            resolved = resolve_track(args[0])
            if not resolved:
                err(f"Track inconnu : '{args[0]}'.")
                return True
            if len(args) >= 2:
                self.select_or_download_exercise(args[1], track=resolved)
            else:
                self.set_track(resolved)
            return True

        if cmd in ("go", "ex", "get"):
            if not args:
                err("Usage : go <exercice> (ou go <track>/<exercice>)")
                return True
            target = args[0]
            if "/" in target:
                tr_part, ex_part = target.split("/", 1)
                self.select_or_download_exercise(ex_part, track=tr_part)
            else:
                self.select_or_download_exercise(target)
            return True

        if cmd == "redownload":
            if not self.track or not self.exercise:
                err("Aucun exercice actif.")
                return True
            self.select_or_download_exercise(self.exercise, track=self.track, force=True)
            return True

        if cmd in ("test", "t"):
            self.cmd_test(args)
            return True

        if cmd in ("watch", "w"):
            self.cmd_watch(args)
            return True

        if cmd in ("submit", "s"):
            self.cmd_submit(args)
            return True

        if cmd == "commit":
            self.cmd_commit(args)
            return True

        # Syntaxe directe `<track>/<exercice>`
        if "/" in tokens[0] and not args:
            tr_part, ex_part = tokens[0].split("/", 1)
            if tr_part and ex_part:
                resolved = resolve_track(tr_part)
                if resolved:
                    self.select_or_download_exercise(ex_part, track=resolved)
                    return True

        # Résolution contextuelle sans préfixe de commande
        if self.track is None:
            resolved = resolve_track(tokens[0])
            if resolved:
                if args:
                    self.select_or_download_exercise(args[0], track=resolved)
                else:
                    self.set_track(resolved)
                return True
            err(f"Track ou commande inconnu : '{tokens[0]}'. Tapez `tracks` ou `help`.")
            return True

        if self.exercise is None:
            # Si l'utilisateur tape un autre track (et pas un exercice local du track courant)
            resolved = resolve_track(tokens[0])
            if resolved and resolved != self.track and not (REPO_ROOT / self.track / tokens[0]).is_dir():
                if args:
                    self.select_or_download_exercise(args[0], track=resolved)
                else:
                    self.set_track(resolved)
                return True
            # Sinon, c'est un nom d'exercice dans le track actif !
            if args:
                err(f"Trop d'arguments : '{line}'. Tapez juste le nom de l'exercice ou `help`.")
                return True
            self.select_or_download_exercise(tokens[0])
            return True

        # Track + exercice déjà actifs : éviter les typos qui téléchargeraient un faux exercice
        err(
            f"Commande inconnue : '{tokens[0]}'. "
            "Tapez `help` (ou `back` / `go <exercice>` pour changer d'exercice)."
        )
        return True

    def print_banner(self) -> None:
        print(color("═══ Exercism Assistant ═══", "35;1"))
        print(color("Tapez `help` pour les commandes, Tab pour l'autocomplétion.", "90"))
        dirty = sorted(dirty_exercises().keys())
        if dirty and not self.exercise:
            items = ", ".join(f"{t}/{e}" for t, e in dirty)
            info(f"En cours (non commité) : {color(items, '33')}  (tapez `resume`)")

    def run(self, initial_track: str | None = None, initial_exercise: str | None = None) -> None:
        self.setup_readline()
        self.print_banner()

        if initial_track and "/" in initial_track and not initial_exercise:
            initial_track, initial_exercise = initial_track.split("/", 1)

        if initial_track:
            resolved = resolve_track(initial_track)
            if resolved:
                if initial_exercise:
                    self.select_or_download_exercise(initial_exercise, track=resolved)
                else:
                    self.set_track(resolved)
            else:
                err(f"Track inconnu : '{initial_track}'.")

        try:
            while True:
                try:
                    raw = input(self.prompt())
                except KeyboardInterrupt:
                    print()
                    continue
                except EOFError:
                    print()
                    break

                if not self.handle_line(raw):
                    break
        finally:
            self.save_history()


def parse_cli_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ex.py",
        description="Assistant interactif tout-en-un pour Exercism.",
    )
    parser.add_argument(
        "track",
        nargs="?",
        help="Track initial (ex: python, c, rust, ou python/lasagna)",
    )
    parser.add_argument(
        "exercise",
        nargs="?",
        help="Exercice initial à ouvrir ou télécharger",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Ne pas ouvrir automatiquement l'éditeur à la sélection d'un exercice",
    )
    parser.add_argument(
        "--editor",
        default=DEFAULT_EDITOR,
        help=f"Éditeur à lancer (défaut: {DEFAULT_EDITOR}, ou variable EX_EDITOR)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = parse_cli_args(sys.argv[1:] if argv is None else argv)
    repl = ExercismREPL(editor=ns.editor, auto_open=not ns.no_open)
    repl.run(initial_track=ns.track, initial_exercise=ns.exercise)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
