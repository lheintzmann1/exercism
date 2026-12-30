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
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

try:
    import readline
except ImportError:  # Windows sans pyreadline : tout marche, sans historique ni Tab
    readline = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_EDITOR = os.environ.get("EX_EDITOR", "subl")
HISTORY_FILE = Path.home() / ".local" / "state" / "ex_exercism_history"

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
USE_READLINE_PROMPT = USE_COLOR and sys.stdin.isatty() and readline is not None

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

KNOWN_TRACKS = frozenset(
    """
    awk bash c clojure coffeescript common-lisp cpp crystal csharp d dart elixir
    elm erlang fortran fsharp gleam go groovy haskell java javascript jq julia
    kotlin lua nim ocaml perl5 pharo-smalltalk php prolog purescript python r
    racket ruby rust scala scheme sml sqlite swift tcl typescript vlang wasm
    wren x86-64-assembly zig
    """.split()
)

IGNORED_DIRS = frozenset(
    ".git .exercism .pytest_cache .gradle __pycache__ node_modules target build "
    "bin obj CMakeFiles vendor".split()
)
IGNORED_SUFFIXES = (".out", ".o", ".pyc")

# Commandes proposées par Tab selon le contexte (début de ligne).
CMDS_EXERCISE = (
    "test watch submit commit open readme hints status push back go ls "
    "redownload help exit"
).split()
CMDS_TRACK = "ls tracks back open status push resume help exit".split()
CMDS_ROOT = "tracks ls resume status push help exit".split()

# Fichiers de documentation, du format Exercism actuel (.docs/) au format historique.
DOC_FILES: dict[str, tuple[str, ...]] = {
    "readme": (
        ".docs/introduction.md",
        ".docs/instructions.md",
        ".docs/instructions.append.md",
        "README.md",
    ),
    "hints": (".docs/hints.md", "HINTS.md"),
}


# ───────────────────────────── Affichage ─────────────────────────────


def color(text: str, code: str, *, for_prompt: bool = False) -> str:
    if not USE_COLOR:
        return text
    if for_prompt and USE_READLINE_PROMPT:
        return f"\001\033[{code}m\002{text}\001\033[0m\002"
    return f"\033[{code}m{text}\033[0m"


def plural(n: int, singular: str, plural_form: str | None = None) -> str:
    return f"{n} {singular if n <= 1 else (plural_form or singular + 's')}"


def _say(symbol: str, code: str, msg: str) -> None:
    print(f"{color(symbol, code)} {msg}")


def info(msg: str) -> None:
    _say("ℹ", "36", msg)


def ok(msg: str) -> None:
    _say("✓", "32;1", msg)


def warn(msg: str) -> None:
    _say("!", "33;1", msg)


def err(msg: str) -> None:
    _say("✗", "31;1", msg)


# ───────────────────────── Système de fichiers / git ─────────────────────────


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, cwd=cwd, text=True, errors="replace", capture_output=capture)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: commande introuvable")


@lru_cache(maxsize=1)
def local_tracks() -> tuple[str, ...]:
    """Tracks présents à la racine du dépôt (mis en cache jusqu'à `cache_clear()`)."""

    def is_track(entry: Path) -> bool:
        if entry.name in KNOWN_TRACKS:
            return True
        try:
            return any((sub / ".exercism").is_dir() for sub in entry.iterdir() if sub.is_dir())
        except OSError:
            return False

    return tuple(
        entry.name
        for entry in sorted(REPO_ROOT.iterdir())
        if entry.is_dir() and not entry.name.startswith(".") and is_track(entry)
    )


def all_tracks() -> frozenset[str]:
    return KNOWN_TRACKS | frozenset(local_tracks())


def resolve_track(name: str) -> str | None:
    key = name.strip().lower()
    mapped = TRACK_ALIASES.get(key, key)
    return mapped if mapped in KNOWN_TRACKS or mapped in local_tracks() else None


def local_exercises(track: str) -> list[str]:
    track_dir = REPO_ROOT / track
    if not track_dir.is_dir():
        return []
    return sorted(
        entry.name
        for entry in track_dir.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    )


def dirty_exercises() -> set[tuple[str, str]]:
    """Exercices `(track, exercice)` avec des modifications non commitées (git status)."""
    res = run_cmd(["git", "status", "--porcelain", "-z", "-uall"], cwd=REPO_ROOT, capture=True)
    if res.returncode != 0:
        return set()
    tracks = all_tracks()
    dirty: set[tuple[str, str]] = set()
    entries = iter(res.stdout.split("\0"))
    for entry in entries:  # format : "XY chemin" (sans guillemets grâce à -z)
        if len(entry) < 4:
            continue
        if entry[0] in "RC":  # renommage/copie : l'entrée suivante est le chemin d'origine
            next(entries, None)
        parts = Path(entry[3:]).parts
        if len(parts) >= 3 and parts[0] in tracks:
            dirty.add((parts[0], parts[1]))
    return dirty


def read_exercism_config(ex_dir: Path) -> dict:
    cfg = ex_dir / ".exercism" / "config.json"
    try:
        return json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def snapshot_mtimes(ex_dir: Path) -> dict[str, int]:
    snap: dict[str, int] = {}
    for root, dirs, files in os.walk(ex_dir):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".")]
        for fname in files:
            if fname.startswith(".") or fname.endswith(IGNORED_SUFFIXES):
                continue
            path = os.path.join(root, fname)
            try:
                snap[path] = os.stat(path).st_mtime_ns
            except OSError:
                pass
    return snap


def parse_exercism_download(tokens: list[str]) -> tuple[str | None, str | None, bool]:
    """Parse une commande collée depuis exercism.org : `exercism download --track=... --exercise=...`."""
    track: str | None = None
    exercise: str | None = None
    force = False
    rest = iter(tokens[2:])
    for tok in rest:
        flag, has_value, value = tok.partition("=")
        if flag in ("-t", "--track"):
            track = value if has_value else next(rest, None)
        elif flag in ("-e", "--exercise"):
            exercise = value if has_value else next(rest, None)
        elif tok in ("-F", "--force"):
            force = True
    return track, exercise, force


# ───────────────────────────── Lancement des tests ─────────────────────────────


def detect_js_runner(ex_dir: Path) -> list[str]:
    use_pnpm = (ex_dir / "pnpm-lock.yaml").is_file()
    if not use_pnpm:
        try:
            pkg = json.loads((ex_dir / "package.json").read_text(encoding="utf-8"))
            use_pnpm = "pnpm" in str(pkg.get("packageManager", ""))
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


def _run_tests(cmd: list[str], cwd: Path) -> bool:
    if not shutil.which(cmd[0]):
        err(f"Commande introuvable : {cmd[0]}")
        return False
    print(color(f"$ {shlex.join(cmd)}", "90"))
    try:
        return run_cmd(cmd, cwd=cwd).returncode == 0
    except KeyboardInterrupt:
        print()
        warn("Tests interrompus.")
        return False


def _test_files(ex_dir: Path, pattern: str) -> list[str]:
    """Fichiers de test déclarés dans .exercism/config.json, sinon détectés par motif."""
    declared = read_exercism_config(ex_dir).get("files", {}).get("test", [])
    files = [f for f in declared if (ex_dir / f).is_file()]
    return files or [p.name for p in sorted(ex_dir.glob(pattern))]


def _tests_python(d: Path, a: list[str]) -> bool:
    return _run_tests([sys.executable, "-m", "pytest", "-o", "markers=task", *a], d)


def _tests_c(d: Path, a: list[str]) -> bool:
    return _run_tests(["make", *(a or ["test"])], d)


_CPP_ALL_MARKERS = (
    "EXERCISM_RUN_ALL_TESTS:BOOL=ON",
    "EXERCISM_RUN_ALL_TESTS:UNINITIALIZED=ON",
    "EXERCISM_RUN_ALL_TESTS:UNINITIALIZED=1",
)


def _tests_cpp(d: Path, a: list[str]) -> bool:
    if (d / "CMakeCache.txt").is_file():  # build "in-tree"
        return _run_tests(["make", *a], d)
    run_all = a == ["all"]
    need_configure = True
    try:
        cache = (d / "build" / "CMakeCache.txt").read_text(encoding="utf-8", errors="ignore")
        need_configure = any(m in cache for m in _CPP_ALL_MARKERS) != run_all
    except OSError:
        pass
    if need_configure:
        flag = "ON" if run_all else "OFF"
        if not _run_tests(["cmake", "-B", "build", f"-DEXERCISM_RUN_ALL_TESTS={flag}"], d):
            return False
    return _run_tests(["cmake", "--build", "build", *([] if run_all else a)], d)


def _tests_gradle(d: Path, a: list[str]) -> bool:
    if (d / "gradlew").is_file():
        return _run_tests(["sh", "./gradlew", "test", *a], d)
    return _run_tests(["gradle", "test", *a], d)


def _tests_node(d: Path, a: list[str]) -> bool:
    runner = detect_js_runner(d)
    if not (d / "node_modules").is_dir():
        info("node_modules absent : installation des dépendances...")
        if not _run_tests([*runner, "install"], d):
            return False
    return _run_tests([*runner, "test", *a], d)


def _tests_ruby(d: Path, a: list[str]) -> bool:
    files = _test_files(d, "*_test.rb")
    if not files:
        err("Aucun fichier *_test.rb trouvé.")
        return False
    return all(_run_tests(["ruby", f, *a], d) for f in files)


def _tests_bash(d: Path, a: list[str]) -> bool:
    files = _test_files(d, "*.bats")
    if not files:
        err("Aucun fichier .bats trouvé.")
        return False
    return _run_tests(["bats", *files, *a], d)


def _tests_rust(d: Path, a: list[str]) -> bool:
    if a == ["all"]:
        return _run_tests(["cargo", "test", "--", "--include-ignored"], d)
    return _run_tests(["cargo", "test", *a], d)


def _tests_haskell(d: Path, a: list[str]) -> bool:
    if (d / "stack.yaml").is_file() and shutil.which("stack"):
        return _run_tests(["stack", "test", *a], d)
    return _run_tests(["cabal", "test", *a], d)


# Tracks dont la commande de test est fixe (les arguments utilisateur sont ajoutés à la fin).
SIMPLE_TEST_COMMANDS: dict[str, tuple[str, ...]] = {
    "csharp": ("dotnet", "test"),
    "lua": ("busted",),
    "x86-64-assembly": ("make",),
    "go": ("go", "test", "-v", "./..."),
    "zig": ("zig", "build", "test"),
    "elixir": ("mix", "test"),
    "scala": ("sbt", "test"),
    "php": ("phpunit",),
    "swift": ("swift", "test"),
    "ocaml": ("dune", "runtest"),
    "gleam": ("gleam", "test"),
    "perl5": ("prove",),
}

# Tracks nécessitant une logique dédiée : (dossier de l'exercice, arguments) -> succès.
TEST_RUNNERS: dict[str, Callable[[Path, list[str]], bool]] = {
    "python": _tests_python,
    "c": _tests_c,
    "cpp": _tests_cpp,
    "java": _tests_gradle,
    "kotlin": _tests_gradle,
    "javascript": _tests_node,
    "typescript": _tests_node,
    "ruby": _tests_ruby,
    "rust": _tests_rust,
    "bash": _tests_bash,
    "haskell": _tests_haskell,
}


def run_tests_for_exercise(track: str, ex_dir: Path, extra_args: list[str]) -> bool:
    """Exécute la commande de test adaptée au langage. Retourne True si les tests passent."""
    runner = TEST_RUNNERS.get(track)
    if runner:
        return runner(ex_dir, extra_args)

    simple = SIMPLE_TEST_COMMANDS.get(track)
    if simple:
        return _run_tests([*simple, *extra_args], ex_dir)

    # Auto-détection générique pour les autres tracks
    if (ex_dir / "Makefile").is_file() or (ex_dir / "makefile").is_file():
        return _run_tests(["make", *extra_args], ex_dir)
    if (ex_dir / "Cargo.toml").is_file():
        return _run_tests(["cargo", "test", *extra_args], ex_dir)
    if (ex_dir / "package.json").is_file():
        return _tests_node(ex_dir, extra_args)
    if (ex_dir / "go.mod").is_file():
        return _run_tests(["go", "test", "-v", "./...", *extra_args], ex_dir)

    err(
        f"Pas de commande de test configurée pour '{track}'. "
        "Consultez HELP.md ou lancez une commande avec !<commande>."
    )
    return False


# ───────────────────────────────── REPL ─────────────────────────────────


class ExercismREPL:
    def __init__(self, *, editor: str = DEFAULT_EDITOR, auto_open: bool = True) -> None:
        self.editor = editor
        self.auto_open = auto_open
        self.track: str | None = None
        self.exercise: str | None = None
        self.last_test_ok: bool | None = None
        self.last_test_snapshot: dict[str, int] | None = None
        self._matches: list[str] = []
        self.commands = self._build_commands()

    def _build_commands(self) -> dict[str, Callable[[list[str]], None]]:
        table: dict[str, Callable[[list[str]], None]] = {}
        groups: tuple[tuple[str, Callable[[list[str]], None]], ...] = (
            ("help h ?", lambda a: self.cmd_help()),
            ("clear cls", lambda a: self.cmd_clear()),
            ("tracks", lambda a: self.cmd_tracks()),
            ("ls list", lambda a: self.cmd_ls()),
            ("resume", lambda a: self.cmd_resume()),
            ("status st", lambda a: self.cmd_status()),
            ("push", self.cmd_push),
            ("open o", lambda a: self.open_editor()),
            ("readme r", lambda a: self.cmd_show_doc("readme")),
            ("hints", lambda a: self.cmd_show_doc("hints")),
            ("back ..", lambda a: self.cmd_back()),
            ("use track cd", self.cmd_use),
            ("go ex get", self.cmd_go),
            ("redownload", lambda a: self.cmd_redownload()),
            ("test t", self.cmd_test),
            ("watch w", self.cmd_watch),
            ("submit s", self.cmd_submit),
            ("commit", self.cmd_commit),
        )
        for names, fn in groups:
            for name in names.split():
                table[name] = fn
        return table

    # ── État ──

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

    def clear_exercise(self) -> None:
        self.exercise = None
        self.last_test_ok = None
        self.last_test_snapshot = None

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

    # ── readline ──

    def setup_readline(self) -> None:
        if readline is None:
            return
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
        if readline is None:
            return
        try:
            HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            readline.write_history_file(str(HISTORY_FILE))
        except OSError:
            pass

    def complete(self, text: str, state: int) -> str | None:
        # readline rappelle cette fonction pour state = 0, 1, 2... : on ne calcule qu'une fois.
        if state == 0:
            self._matches = self._candidates(text)
        return self._matches[state] if state < len(self._matches) else None

    def _candidates(self, text: str) -> list[str]:
        buf = readline.get_line_buffer()
        parts = buf.lstrip().split()
        completing_first = not parts or (len(parts) == 1 and not buf.endswith(" "))

        pool: list[str] | set[str] | frozenset[str]
        if completing_first:
            if "/" in text:
                tr_part, _, ex_part = text.partition("/")
                resolved = resolve_track(tr_part)
                if not resolved:
                    return []
                return [
                    f"{resolved}/{e}" for e in local_exercises(resolved) if e.startswith(ex_part)
                ]
            if self.track and self.exercise:
                pool = CMDS_EXERCISE
            elif self.track:
                pool = {*local_exercises(self.track), *CMDS_TRACK, *local_tracks()}
            else:
                pool = {*local_tracks(), *CMDS_ROOT, *KNOWN_TRACKS}
        else:
            cmd = parts[0].lower()
            if cmd in ("use", "track", "cd"):
                pool = all_tracks()
            elif cmd in ("go", "ex", "get") and self.track:
                pool = local_exercises(self.track)
            elif cmd in ("test", "t"):
                pool = ["all", "memcheck", "clean"] if self.track == "c" else ["all"]
            elif cmd in ("submit", "s"):
                pool = ["--force"]
            else:
                return []
        return sorted(c for c in pool if c.startswith(text))

    # ── Sélection de track / exercice ──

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
        self.clear_exercise()
        exs = local_exercises(track)
        dirty = sorted(e for (t, e) in dirty_exercises() if t == track)
        msg = f"Track : {color(track, '34;1')} ({plural(len(exs), 'exercice local', 'exercices locaux')})"
        if dirty:
            msg += f" — en cours : {color(', '.join(dirty), '33')}"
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
            self.track = resolve_track(track) or track.lower()
        if not self.track:
            err("Choisissez d'abord un track (ex: python).")
            return

        slug = exercise.strip().lower().replace("_", "-")
        if not slug:
            err("Nom d'exercice manquant.")
            return
        ex_dir = REPO_ROOT / self.track / slug

        if force or not ex_dir.is_dir():
            if not shutil.which("exercism"):
                err("CLI `exercism` introuvable dans le PATH.")
                return
            cmd = ["exercism", "download", f"--track={self.track}", f"--exercise={slug}"]
            if force:
                cmd.append("--force")
            info(f"Téléchargement de {self.track}/{slug}...")
            print(color(f"$ {shlex.join(cmd)}", "90"))
            if run_cmd(cmd, cwd=REPO_ROOT).returncode != 0:
                err(f"Échec du téléchargement de {self.track}/{slug}.")
                return
            if not ex_dir.is_dir():
                warn(
                    f"Téléchargement terminé mais {ex_dir} introuvable. "
                    "Vérifiez `exercism workspace`."
                )
                return
            local_tracks.cache_clear()
            ok(f"Téléchargé : {self.track}/{slug}")
        else:
            ok(f"Sélectionné : {self.track}/{slug}")

        self.clear_exercise()
        self.exercise = slug

        if self.auto_open if open_in_editor is None else open_in_editor:
            self.open_editor(ex_dir)

    def select_target(self, target: str) -> None:
        """`exercice` (track actif) ou `track/exercice`."""
        tr_part, sep, ex_part = target.partition("/")
        if sep:
            self.select_or_download_exercise(ex_part, track=tr_part)
        else:
            self.select_or_download_exercise(target)

    # ── Tests ──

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

    # ── Git / soumission ──

    def git_commit_current(self, custom_msg: str | None = None) -> bool:
        if not self.track or not self.exercise:
            err("Aucun exercice actif.")
            return False
        rel_path = f"{self.track}/{self.exercise}"
        commit_msg = custom_msg or f"{self.track}: {self.exercise}"

        if run_cmd(["git", "add", "--", rel_path], cwd=REPO_ROOT).returncode != 0:
            err("Échec de `git add`.")
            return False

        staged = run_cmd(["git", "diff", "--cached", "--quiet", "--", rel_path], cwd=REPO_ROOT)
        if staged.returncode == 0:
            warn(f"Aucun changement à commiter pour {rel_path}.")
            return True

        if run_cmd(["git", "commit", "-m", commit_msg, "--", rel_path], cwd=REPO_ROOT).returncode != 0:
            err("Échec de `git commit`.")
            return False

        ok(f"Commit créé : {color(commit_msg, '32')}")
        return True

    def cmd_submit(self, args: list[str]) -> None:
        if not self.track or not self.exercise or not self.exercise_dir:
            err("Aucun exercice actif.")
            return

        force = any(a in ("-f", "--force") for a in args)
        files = [a for a in args if a not in ("-f", "--force")]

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
        print(color(f"$ {shlex.join(submit_cmd)}", "90"))
        if run_cmd(submit_cmd, cwd=self.exercise_dir).returncode != 0:
            err("Échec de `exercism submit`. L'exercice reste actif (utilisez `commit` si déjà soumis).")
            return
        ok(f"Soumis sur Exercism : {self.track}/{self.exercise}")

        if not self.git_commit_current():
            warn("L'exercice reste actif suite à l'erreur git.")
            return

        finished = f"{self.track}/{self.exercise}"
        self.clear_exercise()
        ok(f"Terminé : {finished}. Prêt pour le prochain exercice en {self.track} !")

    def cmd_commit(self, args: list[str]) -> None:
        if self.git_commit_current(" ".join(args).strip() or None):
            self.clear_exercise()

    def cmd_push(self, args: list[str]) -> None:
        if run_cmd(["git", "push", *args], cwd=REPO_ROOT).returncode == 0:
            ok("git push réussi.")

    # ── Navigation / affichage ──

    def cmd_back(self) -> None:
        if self.exercise:
            self.clear_exercise()
            info(f"Exercice désélectionné (track : {self.track}).")
        elif self.track:
            self.track = None
            info("Track désélectionné.")
        else:
            info("Déjà à la racine.")

    def cmd_use(self, args: list[str]) -> None:
        if not args:
            self.track = None
            self.clear_exercise()
            info("Retour à la racine.")
        elif args[0] == "..":
            self.cmd_back()
        elif "/" in args[0]:
            self.select_target(args[0])
        elif not (resolved := resolve_track(args[0])):
            err(f"Track inconnu : '{args[0]}'.")
        elif len(args) >= 2:
            self.select_or_download_exercise(args[1], track=resolved)
        else:
            self.set_track(resolved)

    def cmd_go(self, args: list[str]) -> None:
        if not args:
            err("Usage : go <exercice> (ou go <track>/<exercice>)")
        else:
            self.select_target(args[0])

    def cmd_redownload(self) -> None:
        if not self.track or not self.exercise:
            err("Aucun exercice actif.")
            return
        self.select_or_download_exercise(self.exercise, track=self.track, force=True)

    def cmd_clear(self) -> None:
        if sys.stdout.isatty():
            print("\033[2J\033[3J\033[H", end="", flush=True)

    def cmd_ls(self) -> None:
        if not self.track:
            self.cmd_tracks()
            return
        exs = local_exercises(self.track)
        if not exs:
            info(f"Aucun exercice téléchargé pour {self.track}.")
            return
        dirty = dirty_exercises()
        print(color(f"Exercices {self.track} ({len(exs)}) :", "1"))
        for ex in exs:
            marker = color("●", "32") if ex == self.exercise else " "
            suffix = f" {color('[modifié]', '33')}" if (self.track, ex) in dirty else ""
            print(f"  {marker} {ex}{suffix}")

    def cmd_tracks(self) -> None:
        tracks = local_tracks()
        if not tracks:
            info("Aucun track local trouvé.")
            return
        dirty_per_track = Counter(t for t, _ in dirty_exercises())
        print(color("Tracks locaux :", "1"))
        for tr in tracks:
            count = len(local_exercises(tr))
            marker = color("●", "34") if tr == self.track else " "
            extra = (
                f" ({color(f'{dirty_per_track[tr]} en cours', '33')})" if dirty_per_track[tr] else ""
            )
            label = "exercice" if count <= 1 else "exercices"
            print(f"  {marker} {tr:<18} {count:>2} {label}{extra}")

    def cmd_resume(self) -> None:
        dirty = sorted(dirty_exercises())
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

    def cmd_show_doc(self, kind: str) -> None:
        """Affiche l'énoncé (`readme`) ou les indices (`hints`) de l'exercice actif."""
        if not self.exercise_dir:
            err("Aucun exercice actif.")
            return
        docs = [self.exercise_dir / n for n in DOC_FILES[kind]]
        docs = [d for d in docs if d.is_file()]
        if not docs:
            warn(f"Aucun fichier de {kind} trouvé dans {self.track}/{self.exercise}.")
            return
        text = "\n\n".join(d.read_text(encoding="utf-8") for d in docs)
        pager = shutil.which("bat") or shutil.which("batcat") or shutil.which("less")
        if pager and sys.stdout.isatty():
            is_bat = Path(pager).name in ("bat", "batcat")
            cmd = [pager, "-l", "md", "-p"] if is_bat else [pager, "-FRX"]
            subprocess.run(cmd, input=text, text=True, cwd=self.exercise_dir)
        else:
            print(text)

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
  {color('readme', '32')} (r) / {color('hints', '32')}   Afficher l'énoncé (.docs/) ou les indices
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

    # ── Interpréteur de ligne ──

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

        cmd, args = tokens[0].lower(), tokens[1:]

        # Commande `exercism download ...` collée depuis le site
        if cmd == "exercism" and args and args[0] in ("download", "d"):
            tr, ex, force = parse_exercism_download(tokens)
            if not tr or not ex:
                err("Format attendu : exercism download --track=<track> --exercise=<exercice>")
            else:
                self.select_or_download_exercise(ex, track=tr, force=force)
            return True

        if cmd in ("exit", "quit", "q"):
            return False

        # `r` et `go` sont à la fois des commandes et des tracks : sans argument ni
        # exercice actif, on les lit comme des tracks.
        handler = self.commands.get(cmd)
        if handler and not (cmd in KNOWN_TRACKS and not args and self.exercise is None):
            handler(args)
            return True

        # Syntaxe directe `<track>/<exercice>`
        if "/" in tokens[0] and not args:
            tr_part, _, ex_part = tokens[0].partition("/")
            resolved = resolve_track(tr_part) if tr_part and ex_part else None
            if resolved:
                self.select_or_download_exercise(ex_part, track=resolved)
                return True

        # Résolution contextuelle sans préfixe de commande
        if self.track is None:
            resolved = resolve_track(tokens[0])
            if not resolved:
                err(f"Track ou commande inconnu : '{tokens[0]}'. Tapez `tracks` ou `help`.")
            elif args:
                self.select_or_download_exercise(args[0], track=resolved)
            else:
                self.set_track(resolved)
            return True

        if self.exercise is None:
            # Un autre track (et pas un exercice local du track courant) ?
            resolved = resolve_track(tokens[0])
            if resolved and resolved != self.track and not (REPO_ROOT / self.track / tokens[0]).is_dir():
                if args:
                    self.select_or_download_exercise(args[0], track=resolved)
                else:
                    self.set_track(resolved)
            elif args:
                err(f"Trop d'arguments : '{line}'. Tapez juste le nom de l'exercice ou `help`.")
            else:
                self.select_or_download_exercise(tokens[0])  # nom d'exercice du track actif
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
        dirty = sorted(dirty_exercises())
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
            if not resolved:
                err(f"Track inconnu : '{initial_track}'.")
            elif initial_exercise:
                self.select_or_download_exercise(initial_exercise, track=resolved)
            else:
                self.set_track(resolved)

        try:
            while True:
                local_tracks.cache_clear()  # le contenu du disque a pu changer entre deux commandes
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