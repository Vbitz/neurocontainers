#!/usr/bin/env python3
"""Neurodesk Builder — Cross-platform single-binary Neurocontainers build studio.

Runs inside a self-contained linuxemu container bundle while delegating container
builds, runs, and bundling natively to the host linuxemu engine via /.linuxemu/host-*.
"""

from __future__ import annotations

import argparse
import collections
import inspect
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich.text import Text

VERSION = "0.2.0"
DEFAULT_REPO_URL = "https://github.com/NeuroDesk/neurocontainers.git"
HOST_INFO_PATH = Path("/.linuxemu/info.json")
HOST_BUILD_BIN = "/.linuxemu/host-build"
HOST_RUN_BIN = "/.linuxemu/host-run"
HOST_BUNDLE_BIN = "/.linuxemu/host-bundle"
CACHE_ROOT = Path("/cache")
WORK_ROOT = Path("/work")


def load_host_info() -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "host_os": "linux",
        "host_arch": "amd64",
        "self_exe": "neurodesk-builder",
        "host_cwd": str(WORK_ROOT),
        "host_cache": str(CACHE_ROOT),
        "bundle_name": "neurodesk-builder",
        "is_tty": sys.stdout.isatty(),
        "rows": 24,
        "cols": 100,
    }
    try:
        if HOST_INFO_PATH.exists():
            data = json.loads(HOST_INFO_PATH.read_text(encoding="utf-8"))
            info.update(data)
    except Exception:
        pass
    return info


def fmt_duration(seconds: float) -> str:
    if seconds < 1.0:
        return f"{int(seconds * 1000)}ms"
    if seconds < 60.0:
        return f"{seconds:.1f}s"
    mins = int(seconds // 60)
    rem = seconds - mins * 60
    return f"{mins}m {rem:04.1f}s"


def fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KiB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MiB"
    return f"{n / (1024 * 1024 * 1024):.2f} GiB"


def to_host_display_path(guest_path: Path, host_info: Dict[str, Any]) -> str:
    s = str(guest_path)
    hcwd = host_info.get("host_cwd", "")
    sep = "\\" if host_info.get("host_os") == "windows" else "/"
    if hcwd and (s == "/work" or s.startswith("/work/")):
        rel = s[len("/work"):].lstrip("/")
        if not rel:
            return hcwd
        base = hcwd.rstrip("/\\")
        rel_os = rel.replace("/", sep)
        return f"{base}{sep}{rel_os}"
    return s


def make_console(host_info: Dict[str, Any], force_plain: bool = False) -> Console:
    is_tty = bool(host_info.get("is_tty", False)) and not force_plain and not os.environ.get("NO_COLOR")
    cols = int(host_info.get("cols", 100) or 100)
    rows = int(host_info.get("rows", 24) or 24)
    return Console(
        force_terminal=is_tty,
        color_system="truecolor" if is_tty else None,
        width=max(72, min(cols, 160)),
        height=max(20, rows),
        highlight=False,
    )


def render_banner(console: Console, host_info: Dict[str, Any], repo_meta: Optional[Dict[str, str]] = None) -> None:
    os_name = host_info.get("host_os", "linux")
    arch = host_info.get("host_arch", "amd64")
    engine_label = f"{os_name}/{arch} native JIT"

    title = Text()
    title.append("  NEURODESK ", style="bold bright_white on deep_sky_blue4")
    title.append(" BUILDER ", style="bold black on cyan")
    title.append(f"  v{VERSION}", style="bold cyan")
    title.append("   ·   ", style="dim")
    title.append(engine_label, style="bold green")

    sub = Text()
    sub.append("  Workdir: ", style="dim")
    sub.append(host_info.get("host_cwd", "/work"), style="white")
    if repo_meta:
        sub.append("   ·   Neurocontainers: ", style="dim")
        src_tag = " [local]" if repo_meta.get("is_local") == "1" else ""
        sub.append(f"{repo_meta.get('branch', 'main')} @ {repo_meta.get('sha', '?')}{src_tag}", style="bold yellow")
        if repo_meta.get("recipes"):
            sub.append(f" ({repo_meta['recipes']} recipes)", style="dim")

    body = Group(title, sub)
    console.print(Panel(body, border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def git_repo_info(repo_dir: Path, is_local: bool = False) -> Dict[str, str]:
    sha = "local"
    branch = "main"
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            sha = r.stdout.strip()
        b = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if b.returncode == 0 and b.stdout.strip():
            branch = b.stdout.strip()
    except Exception:
        pass
    recipes_dir = repo_dir / "recipes"
    n_recipes = 0
    if recipes_dir.is_dir():
        n_recipes = sum(1 for p in recipes_dir.iterdir() if p.is_dir() and (p / "build.yaml").exists())
    return {"sha": sha, "branch": branch, "recipes": str(n_recipes), "is_local": "1" if is_local else "0"}


def _is_neurocontainers_dir(d: Path) -> bool:
    return (d / "recipes").is_dir() and (d / "builder").is_dir()


def sync_neurocontainers(
    console: Console,
    repo_arg: Optional[str],
    ref_arg: Optional[str],
    no_update: bool,
    plain: bool,
) -> Tuple[Path, bool]:
    # 1. Explicit local directory override (either guest path or /work-relative host path).
    if repo_arg and not repo_arg.startswith(("http://", "https://", "git@")):
        cand = Path(repo_arg)
        if not cand.is_absolute():
            cand = (WORK_ROOT / cand).resolve()
        if _is_neurocontainers_dir(cand):
            return cand, True
        raise RuntimeError(f"Local Neurocontainers repo not found at {repo_arg}")

    # 2. Auto-detect when invoked inside a local Neurocontainers git checkout (/work)!
    if not repo_arg and not ref_arg and _is_neurocontainers_dir(WORK_ROOT):
        return WORK_ROOT, True

    repo_url = repo_arg or DEFAULT_REPO_URL
    repo_dir = CACHE_ROOT / "neurocontainers"
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)

    def _run_git(cmd: List[str], msg: str) -> subprocess.CompletedProcess:
        if plain:
            console.print(f"[sync] {msg}")
            return subprocess.run(cmd, capture_output=True, text=True)
        with console.status(f"[cyan]{msg}[/cyan]", spinner="dots"):
            return subprocess.run(cmd, capture_output=True, text=True)

    if (repo_dir / ".git").exists():
        if ref_arg:
            r = _run_git(
                ["git", "-C", str(repo_dir), "fetch", "--depth", "1", "origin", ref_arg],
                f"Fetching Neurocontainers ref '{ref_arg}'...",
            )
            if r.returncode == 0:
                subprocess.run(["git", "-C", str(repo_dir), "checkout", "--quiet", "FETCH_HEAD"], capture_output=True, text=True)
            else:
                console.print(f"[yellow]⚠ Could not fetch ref '{ref_arg}' ({r.stderr.strip() or 'using cached repo'})[/yellow]")
            return repo_dir, False
        if no_update:
            return repo_dir, False
        r = _run_git(
            ["git", "-C", str(repo_dir), "pull", "--ff-only", "--quiet"],
            "Pulling latest Neurocontainers recipes...",
        )
        if r.returncode != 0:
            console.print(f"[yellow]⚠ Offline or pull skipped ({r.stderr.strip() or 'using cached repo'})[/yellow]")
        return repo_dir, False

    clone_cmd = ["git", "clone", "--depth", "1"]
    if ref_arg:
        clone_cmd.extend(["--branch", ref_arg])
    clone_cmd.extend([repo_url, str(repo_dir)])
    r = _run_git(clone_cmd, f"Cloning Neurocontainers from {repo_url}...")
    if r.returncode != 0:
        raise RuntimeError(f"Failed cloning Neurocontainers: {r.stderr.strip() or r.stdout.strip()}")
    return repo_dir, False


def list_recipes(repo_dir: Path) -> List[Dict[str, Any]]:
    import yaml

    recipes_dir = repo_dir / "recipes"
    items: List[Dict[str, Any]] = []
    if not recipes_dir.is_dir():
        return items
    for d in sorted(recipes_dir.iterdir(), key=lambda p: p.name.lower()):
        by = d / "build.yaml"
        if not d.is_dir() or not by.exists():
            continue
        name = d.name
        version = ""
        archs: List[str] = []
        cats: List[str] = []
        try:
            # Fast shallow YAML parse of top metadata keys
            raw = by.read_text(encoding="utf-8", errors="ignore")
            data = yaml.safe_load(raw) or {}
            if isinstance(data, dict):
                name = str(data.get("name", name))
                version = str(data.get("version", ""))
                a = data.get("architectures", [])
                if isinstance(a, list):
                    archs = [str(x) for x in a]
                c = data.get("categories", [])
                if isinstance(c, list):
                    cats = [str(x) for x in c]
        except Exception:
            pass
        has_tests = (d / "fulltest.yaml").exists() or (d / "test.yaml").exists()
        items.append({
            "dir_name": d.name,
            "name": name,
            "version": version,
            "architectures": archs,
            "categories": cats,
            "has_tests": has_tests,
            "path": d,
        })
    return items


def print_recipe_table(console: Console, recipes: List[Dict[str, Any]], query: str = "", limit: int = 40) -> List[Dict[str, Any]]:
    q = query.strip().lower()
    filtered = [
        r for r in recipes
        if not q or q in r["dir_name"].lower() or q in r["name"].lower()
        or any(q in c.lower() for c in r["categories"])
    ]
    tbl = Table(
        box=box.SIMPLE_HEAVY,
        header_style="bold cyan",
        border_style="bright_black",
        expand=True,
        show_edge=False,
    )
    tbl.add_column("#", style="dim", width=4, justify="right")
    tbl.add_column("Recipe", style="bold white", min_width=18)
    tbl.add_column("Version", style="green", min_width=14)
    tbl.add_column("Categories", style="yellow")
    tbl.add_column("Tests", justify="center", width=6)

    shown = filtered[:limit]
    for i, r in enumerate(shown, 1):
        cats = ", ".join(r["categories"][:3]) if r["categories"] else "-"
        tmark = "[green]✓[/green]" if r["has_tests"] else "[dim]·[/dim]"
        tbl.add_row(str(i), r["dir_name"], r["version"] or "-", cats, tmark)

    title = f"Recipes ({len(filtered)} matching)" if q else f"Neurocontainers Recipes ({len(filtered)} total)"
    if len(filtered) > limit:
        title += f" — showing first {limit}"
    console.print(Panel(tbl, title=title, border_style="bright_black", box=box.ROUNDED))
    return shown


def interactive_wizard(
    console: Console,
    host_info: Dict[str, Any],
    repo_dir: Path,
) -> Optional[Tuple[str, bool, bool]]:
    recipes = list_recipes(repo_dir)
    if not recipes:
        console.print("[red]No recipes found in Neurocontainers repository.[/red]")
        return None
    query = ""
    while True:
        shown = print_recipe_table(console, recipes, query=query, limit=25)
        choice = Prompt.ask(
            "[bold cyan]Enter recipe name, number, or /search filter[/bold cyan] [dim](q to quit)[/dim]",
            default="niimath" if any(r["dir_name"] == "niimath" for r in recipes) else "1",
        ).strip()
        if not choice or choice.lower() in {"q", "quit", "exit"}:
            return None
        if choice.startswith("/"):
            query = choice[1:]
            continue
        selected: Optional[str] = None
        if choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(shown):
                selected = shown[idx]["dir_name"]
        else:
            for r in recipes:
                if r["dir_name"].lower() == choice.lower() or r["name"].lower() == choice.lower():
                    selected = r["dir_name"]
                    break
            if selected is None:
                # Treat unknown string as a search filter!
                query = choice
                continue
        if selected:
            run_tests = Confirm.ask(f"Run smoke/verification tests on [bold]{selected}[/bold] after build?", default=False)
            make_bundle = Confirm.ask(f"Also package [bold]{selected}[/bold] as a standalone executable?", default=False)
            return selected, run_tests, make_bundle


def resolve_recipe_path(repo_dir: Path, recipe_spec: str) -> Path:
    """Resolve either a recipe name (e.g. 'niimath') or a local path ('./recipes/niimath', './build.yaml')."""
    p = Path(recipe_spec)
    if not p.is_absolute() and ("/" in recipe_spec or recipe_spec.endswith(".yaml") or recipe_spec in {".", ".."}):
        cand = (WORK_ROOT / p).resolve()
        if cand.is_file() and cand.name == "build.yaml":
            return cand.parent
        if cand.is_dir() and (cand / "build.yaml").is_file():
            return cand
    if p.is_absolute():
        if p.is_file() and p.name == "build.yaml":
            return p.parent
        if p.is_dir() and (p / "build.yaml").is_file():
            return p
    cand = repo_dir / "recipes" / recipe_spec
    if cand.is_dir() and (cand / "build.yaml").is_file():
        return cand
    raise FileNotFoundError(f"Recipe not found: {recipe_spec}")


def extract_deploy_bins(recipe_dir: Path) -> List[str]:
    import yaml

    bins: List[str] = []
    by = recipe_dir / "build.yaml"
    if not by.exists():
        return bins
    try:
        data = yaml.safe_load(by.read_text(encoding="utf-8", errors="ignore")) or {}
        bsec = data.get("build", {})
        if isinstance(bsec, dict):
            for item in bsec.get("directives", []) or []:
                if isinstance(item, dict) and "deploy" in item and isinstance(item["deploy"], dict):
                    for b in item["deploy"].get("bins", []) or []:
                        bins.append(str(b))
    except Exception:
        pass
    return bins


def print_recipe_info(console: Console, recipe_dir: Path) -> None:
    import yaml

    by = recipe_dir / "build.yaml"
    data = yaml.safe_load(by.read_text(encoding="utf-8", errors="ignore")) or {}
    name = str(data.get("name", recipe_dir.name))
    version = str(data.get("version", ""))
    archs = ", ".join(str(x) for x in (data.get("architectures") or []))
    cats = ", ".join(str(x) for x in (data.get("categories") or []))
    doms = ", ".join(str(x) for x in (data.get("domains") or []))
    bins = extract_deploy_bins(recipe_dir)
    bsec = data.get("build", {}) if isinstance(data.get("build"), dict) else {}
    base_img = str(bsec.get("base-image", ""))
    sreadme = data.get("structured_readme", {}) if isinstance(data.get("structured_readme"), dict) else {}
    desc = str(sreadme.get("description", "")).strip()
    if len(desc) > 260:
        desc = desc[:257] + "..."
    licenses = []
    for c in (data.get("copyright") or []):
        if isinstance(c, dict) and c.get("license"):
            licenses.append(str(c["license"]))
    opts = list((data.get("options") or {}).keys()) if isinstance(data.get("options"), dict) else []
    variants = list((data.get("variants") or {}).keys()) if isinstance(data.get("variants"), dict) else []
    tests = []
    if (recipe_dir / "fulltest.yaml").exists():
        tests.append("fulltest.yaml")
    if (recipe_dir / "test.yaml").exists():
        tests.append("test.yaml")
    for item in (bsec.get("directives") or []):
        if isinstance(item, dict) and "test" in item:
            tests.append("build.yaml inline test")
            break

    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold cyan", justify="right")
    grid.add_column(style="white")
    grid.add_row("Recipe:", f"[bold green]{name}[/bold green]  [bold white]{version}[/bold white]")
    if base_img:
        grid.add_row("Base Image:", base_img)
    if archs:
        grid.add_row("Architectures:", archs)
    if bins:
        grid.add_row("Deploy Bins:", ", ".join(bins))
    if cats:
        grid.add_row("Categories:", cats)
    if doms:
        grid.add_row("Domains:", doms)
    if licenses:
        grid.add_row("License:", ", ".join(licenses))
    if opts:
        grid.add_row("Options:", ", ".join(opts))
    if variants:
        grid.add_row("Variants:", ", ".join(variants))
    grid.add_row("Tests:", ", ".join(tests) if tests else "[dim]none declared[/dim]")
    if desc:
        grid.add_row("Description:", f"[dim]{desc}[/dim]")
    grid.add_row("Build cmd:", f"[dim]neurodesk-builder {recipe_dir.name} --test[/dim]")
    console.print(Panel(grid, title=f"[bold cyan]Recipe Info · {name}[/bold cyan]", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def compile_recipe_files(
    repo_dir: Path,
    recipe_spec: str,
    architecture: str,
    options: List[str],
    work_out_root: Path,
    variant: Optional[str] = None,
    local_args: Optional[List[str]] = None,
    download: bool = True,
) -> Tuple[Path, Path, Path, str, str, str]:
    """Use Neurocontainers' native Python builder package to render Dockerfile + context."""
    if str(repo_dir) not in sys.path:
        sys.path.insert(0, str(repo_dir))
    from builder.cli import local_keys, option_overrides, write_build_files
    from builder.config import default_config
    from builder.recipe import compile_recipe

    cfg = default_config(repo_dir)
    recipe_dir = resolve_recipe_path(repo_dir, recipe_spec)
    kwargs: Dict[str, Any] = {
        "architecture": architecture,
        "ignore_architecture": True,
        "include_dirs": cfg.include_dirs,
        "option_overrides": option_overrides(options),
    }
    sig = inspect.signature(compile_recipe).parameters
    if "variant" in sig and variant:
        kwargs["variant"] = variant
    if "local_keys" in sig and local_args:
        kwargs["local_keys"] = local_keys(local_args)
    compiled = compile_recipe(recipe_dir, **kwargs)
    build_dir, dockerfile_path = write_build_files(
        repo_dir,
        compiled,
        work_out_root,
        recreate=True,
        stage=True,
        download=download,
    )
    base_img = ""
    try:
        for line in dockerfile_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s.upper().startswith("FROM "):
                base_img = s.split()[1]
                break
    except Exception:
        pass
    return recipe_dir, build_dir, dockerfile_path, compiled.name, compiled.version, base_img


class BuildDashboard:
    """Rich live BuildKit/Cargo-style dashboard driven by linuxemu --progress-json events."""

    def __init__(self, console: Console, recipe_label: str, base_img: str, out_display: str):
        self.console = console
        self.recipe_label = recipe_label
        self.base_img = base_img
        self.out_display = out_display
        self.t0 = time.monotonic()
        self.total_steps = 0
        self.completed_steps = 0
        self.steps: List[Dict[str, Any]] = []
        self.active_step: Optional[Dict[str, Any]] = None
        self.logs: Deque[Tuple[str, str]] = collections.deque(maxlen=10)
        self.all_last_logs: Deque[str] = collections.deque(maxlen=40)
        self.packing = False
        self.pack_t0 = 0.0
        self.pack_info: Optional[Dict[str, Any]] = None
        self.error_msg: Optional[str] = None
        self.frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        self.tick = 0

    def handle_event(self, ev: Dict[str, Any]) -> None:
        et = ev.get("type", "")
        if et == "build_start":
            self.total_steps = int(ev.get("total_steps", 0))
        elif et == "step_start":
            st = {
                "step": int(ev.get("step", 0)),
                "total": int(ev.get("total", self.total_steps)),
                "kind": str(ev.get("kind", "")),
                "summary": str(ev.get("summary", "")),
                "t0": time.monotonic(),
                "elapsed_ms": 0,
                "ok": None,
            }
            if st["total"] > self.total_steps:
                self.total_steps = st["total"]
            self.active_step = st
            self.steps.append(st)
            if st["kind"] == "RUN":
                self.logs.clear()
        elif et == "step_done":
            sno = int(ev.get("step", 0))
            ok = bool(ev.get("ok", True))
            ems = int(ev.get("elapsed_ms", 0))
            for st in reversed(self.steps):
                if st["step"] == sno:
                    st["ok"] = ok
                    st["elapsed_ms"] = ems
                    break
            if ok:
                self.completed_steps = max(self.completed_steps, sno)
            if self.active_step and self.active_step["step"] == sno:
                self.active_step = None
        elif et == "log":
            stream = str(ev.get("stream", "stdout"))
            txt = str(ev.get("text", "")).rstrip()
            if txt:
                self.logs.append((stream, txt))
                self.all_last_logs.append(txt)
        elif et == "pack_start":
            self.packing = True
            self.pack_t0 = time.monotonic()
            self.logs.clear()
            self.logs.append(("stdout", f"Compressing SquashFS + SIF container -> {self.out_display}"))
        elif et == "pack_done":
            self.packing = False
            self.pack_info = ev
        elif et == "error":
            self.error_msg = str(ev.get("message", "build failed"))

    def render(self) -> Group:
        self.tick = (self.tick + 1) % len(self.frames)
        spin = self.frames[self.tick]
        elapsed = time.monotonic() - self.t0
        max_w = max(56, self.console.width - 10)

        # 1. Top progress bar
        total = max(1, self.total_steps)
        done = self.total_steps if self.pack_info else self.completed_steps
        frac = min(1.0, done / total)
        bar_w = max(20, min(42, max_w - 44))
        filled = int(frac * bar_w)
        bar = Text()
        bar.append("  ")
        bar.append("━" * filled, style="bold cyan")
        bar.append("━" * (bar_w - filled), style="bright_black")
        bar.append(f"  {done}/{self.total_steps} steps", style="bold white")
        bar.append(f"  ·  {fmt_duration(elapsed)}", style="cyan")
        if self.packing:
            bar.append(f"  ·  {spin} Packing .simg", style="bold magenta")
        elif self.active_step:
            bar.append(f"  ·  {spin} {self.active_step['kind']}", style="bold yellow")
        elif self.pack_info:
            bar.append("  ·  ✓ Complete", style="bold green")

        # 2. Step timeline table (show meaningful steps + active step, compactly)
        tbl = Table(box=None, expand=True, show_header=False, pad_edge=False)
        tbl.add_column("Icon", width=3)
        tbl.add_column("Step", width=8, style="dim")
        tbl.add_column("Action", ratio=1)
        tbl.add_column("Time", width=9, justify="right")

        interesting = [
            st for st in self.steps
            if st["kind"] in {"FROM", "RUN", "COPY", "ADD"} or st is self.active_step or st["ok"] is False
        ]
        # Keep the last 10 rows so the Live frame fits comfortably in 24-row terminals
        hidden = max(0, len(interesting) - 10)
        if hidden > 0:
            tbl.add_row("[dim]·[/dim]", "", f"[dim]... {hidden} earlier steps completed ...[/dim]", "")
        for st in interesting[-10:]:
            summary = st["summary"].replace("\n", " ")
            avail = max(24, max_w - 28)
            if len(summary) > avail:
                summary = summary[: avail - 3] + "..."
            label = f"[bold]{st['kind']}[/bold] {summary}" if st["kind"] == "RUN" else f"{st['kind']} {summary}"
            if st["ok"] is True:
                dur = fmt_duration(st["elapsed_ms"] / 1000.0)
                tbl.add_row("[bold green]✓[/bold green]", f"[{st['step']}/{st['total']}]", f"[dim]{label}[/dim]", f"[green]{dur}[/green]")
            elif st["ok"] is False:
                dur = fmt_duration(st["elapsed_ms"] / 1000.0)
                tbl.add_row("[bold red]✗[/bold red]", f"[{st['step']}/{st['total']}]", f"[bold red]{label}[/bold red]", f"[red]{dur}[/red]")
            else:
                dur = fmt_duration(time.monotonic() - st["t0"])
                tbl.add_row(f"[bold cyan]{spin}[/bold cyan]", f"[{st['step']}/{st['total']}]", f"[white]{label}[/white]", f"[yellow]{dur}[/yellow]")

        if self.packing:
            pdur = fmt_duration(time.monotonic() - self.pack_t0)
            tbl.add_row(f"[bold magenta]{spin}[/bold magenta]", "[pack]", "[bold white]Writing compressed SIF/SquashFS (.simg)[/bold white]", f"[magenta]{pdur}[/magenta]")
        elif self.pack_info:
            pdur = fmt_duration(int(self.pack_info.get("pack_ms", 0)) / 1000.0)
            sz = fmt_bytes(int(self.pack_info.get("bytes", 0)))
            tbl.add_row("[bold green]✓[/bold green]", "[pack]", f"[green]Wrote .simg ({sz})[/green]", f"[green]{pdur}[/green]")
        elif self.total_steps > len(self.steps):
            rem = self.total_steps - len(self.steps)
            tbl.add_row("[dim]○[/dim]", "", f"[dim]+ {rem} remaining steps[/dim]", "")

        build_panel = Panel(
            Group(bar, Text(""), tbl),
            title=f"[bold cyan]Building {self.recipe_label}[/bold cyan] [dim](base: {self.base_img or 'auto'})[/dim]",
            border_style="cyan" if not self.error_msg else "red",
            box=box.ROUNDED,
            padding=(0, 1),
        )

        # 3. Rolling live log viewport
        if self.logs:
            log_lines = Text()
            for idx_l, (stream, txt) in enumerate(self.logs):
                if idx_l > 0:
                    log_lines.append("\n")
                clipped = txt[:max_w] + ("…" if len(txt) > max_w else "")
                style = "dim red" if stream == "stderr" and ("error" in txt.lower() or "fail" in txt.lower()) else "dim white"
                log_lines.append("  " + clipped, style=style)
            log_title = (
                f"Live Output · Step {self.active_step['step']}/{self.total_steps}"
                if self.active_step
                else ("Packing Output" if self.packing else "Recent Output")
            )
            log_panel = Panel(log_lines, title=f"[dim]{log_title}[/dim]", border_style="bright_black", box=box.ROUNDED, padding=(0, 0))
            return Group(build_panel, log_panel)
        return Group(build_panel)


def run_host_build(
    console: Console,
    host_info: Dict[str, Any],
    recipe_label: str,
    base_img: str,
    dockerfile_path: Path,
    context_dir: Path,
    out_simg: Path,
    base_simg: Optional[str],
    build_args: List[str],
    plain: bool,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    cmd: List[str] = [
        HOST_BUILD_BIN,
        "--progress-json",
        "-f", str(dockerfile_path),
        "-o", str(out_simg),
        "--cache-dir", str(CACHE_ROOT / "base-images"),
    ]
    if base_simg:
        cmd.extend(["--base-simg", base_simg])
    else:
        # Auto-pick cached base simg if present (e.g. /cache/base-images/ubuntu-22.04.simg)
        if base_img:
            safe = base_img.replace("/", "_").replace(":", "-")
            for cand in [
                CACHE_ROOT / "base-images" / f"{safe}.simg",
                CACHE_ROOT / f"{safe}.simg",
            ]:
                if cand.exists():
                    cmd.extend(["--base-simg", str(cand)])
                    break
    # Forward proxy env vars automatically if configured on the host
    has_http_proxy = any(a.startswith("http_proxy=") for a in build_args)
    if not has_http_proxy and os.environ.get("http_proxy"):
        cmd.extend(["--build-arg", f"http_proxy={os.environ['http_proxy']}"])
    if os.environ.get("https_proxy") and not any(a.startswith("https_proxy=") for a in build_args):
        cmd.extend(["--build-arg", f"https_proxy={os.environ['https_proxy']}"])
    for ba in build_args:
        cmd.extend(["--build-arg", ba])
    cmd.append(str(context_dir))

    out_display = to_host_display_path(out_simg, host_info)
    dash = BuildDashboard(console, recipe_label, base_img, out_display)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    stderr_lines: List[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            s = line.rstrip()
            if s:
                stderr_lines.append(s)
                dash.all_last_logs.append(s)

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    if plain or not console.is_terminal:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                console.print(line)
                continue
            et = ev.get("type", "")
            dash.handle_event(ev)
            if et == "step_start":
                console.print(f"[{ev.get('step')}/{ev.get('total')}] {ev.get('kind')} {ev.get('summary', '')}")
            elif et == "step_done" and ev.get("kind") != "ENV":
                status = "ok" if ev.get("ok") else "FAILED"
                if int(ev.get("elapsed_ms", 0)) >= 100 or not ev.get("ok"):
                    console.print(f"  -> {status} ({fmt_duration(int(ev.get('elapsed_ms', 0)) / 1000.0)})")
            elif et == "pack_done":
                console.print(
                    f"Wrote {out_display} ({fmt_bytes(int(ev.get('bytes', 0)))}) "
                    f"in {fmt_duration(int(ev.get('pack_ms', 0)) / 1000.0)} "
                    f"(total {fmt_duration(int(ev.get('total_ms', 0)) / 1000.0)})"
                )
            elif et == "error":
                console.print(f"ERROR: {ev.get('message')}")
        rc = proc.wait()
        err_thread.join(timeout=2)
    else:
        stop_evt = threading.Event()

        def _reader() -> None:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                    dash.handle_event(ev)
                except Exception:
                    dash.logs.append(("stdout", line))
            stop_evt.set()

        rd_thread = threading.Thread(target=_reader, daemon=True)
        rd_thread.start()
        with Live(dash.render(), console=console, refresh_per_second=12, transient=False) as live:
            while not stop_evt.is_set():
                live.update(dash.render())
                time.sleep(0.08)
            rc = proc.wait()
            rd_thread.join(timeout=2)
            err_thread.join(timeout=2)
            live.update(dash.render())

    if rc != 0:
        tail = "\n".join(list(dash.all_last_logs)[-25:]) or "\n".join(stderr_lines[-25:])
        console.print(Panel(
            f"[bold red]{dash.error_msg or f'Build exited with code {rc}'}[/bold red]\n\n[dim]{tail}[/dim]",
            title="Build Failed",
            border_style="red",
            box=box.ROUNDED,
        ))
        return False, None
    return True, dash.pack_info


def run_smoke_tests(
    console: Console,
    simg_path: Path,
    recipe_dir: Path,
    recipe_name: str,
) -> bool:
    import yaml

    # Each check is (name, shell_script, expected_substring_or_None)
    cmds: List[Tuple[str, str, Optional[str]]] = []

    # 1. Inline tests from build.yaml directives
    test_yaml = recipe_dir / "build.yaml"
    if test_yaml.exists():
        try:
            data = yaml.safe_load(test_yaml.read_text(encoding="utf-8", errors="ignore")) or {}
            build_sec = data.get("build", {})
            for grp in (build_sec.get("directives", []) if isinstance(build_sec, dict) else []):
                if isinstance(grp, dict) and "test" in grp:
                    t = grp["test"]
                    if isinstance(t, dict) and t.get("script"):
                        cmds.append((str(t.get("name", "build.yaml test")), str(t["script"]), None))
        except Exception:
            pass

    # 2. Self-contained checks from fulltest.yaml (tests that do not require external OpenNeuro ${...} datasets)
    ft_yaml = recipe_dir / "fulltest.yaml"
    if ft_yaml.exists():
        try:
            ft = yaml.safe_load(ft_yaml.read_text(encoding="utf-8", errors="ignore")) or {}
            for tc in (ft.get("tests") or []):
                if not isinstance(tc, dict):
                    continue
                cmd_s = str(tc.get("command", "")).strip()
                if not cmd_s or "${" in cmd_s or tc.get("validate"):
                    continue
                exp = tc.get("expected_output_contains")
                cmds.append((f"fulltest: {tc.get('name', 'check')}", cmd_s, str(exp) if exp else None))
        except Exception:
            pass

    # 3. Fallback: verify deploy.bins exist in PATH
    if not cmds:
        bins = extract_deploy_bins(recipe_dir) or [recipe_name]
        for b in bins[:5]:
            cmds.append((f"{b} on PATH", f"command -v {b} && ({b} --version || {b} -v || {b} --help || true)", None))

    tbl = Table(box=box.SIMPLE, expand=True, header_style="bold cyan")
    tbl.add_column("Status", width=10)
    tbl.add_column("Test", ratio=1)
    tbl.add_column("Time", width=9, justify="right")

    all_ok = True
    failures: List[str] = []
    for name, script, expect_sub in cmds:
        t0 = time.monotonic()
        r = subprocess.run(
            [HOST_RUN_BIN, "exec", str(simg_path), "/bin/sh", "-c", script],
            capture_output=True, text=True,
        )
        dt = time.monotonic() - t0
        combined = (r.stdout or "") + (r.stderr or "")
        ok = r.returncode == 0 and (expect_sub is None or expect_sub in combined)
        if not ok:
            all_ok = False
            reason = f"exit={r.returncode}" if r.returncode != 0 else f"missing {expect_sub!r}"
            failures.append(f"{name} ({reason}): {combined.strip()[:200]}")
        st = "[bold green]PASS[/bold green]" if ok else "[bold red]FAIL[/bold red]"
        tbl.add_row(st, name, fmt_duration(dt))

    console.print(Panel(
        tbl,
        title=f"[bold {'green' if all_ok else 'red'}]Container Verification ({len(cmds)} checks)[/bold {'green' if all_ok else 'red'}]",
        border_style="green" if all_ok else "red",
        box=box.ROUNDED,
    ))
    if failures:
        console.print(Panel("\n".join(failures), title="Failed Check Output", border_style="red", box=box.ROUNDED))
    return all_ok


def run_host_bundle(
    console: Console,
    host_info: Dict[str, Any],
    simg_path: Path,
    out_bin: Path,
    name: str,
    entrypoint: Optional[List[str]] = None,
) -> bool:
    cmd = [
        HOST_BUNDLE_BIN,
        "--simg", str(simg_path),
        "-o", str(out_bin),
        "--name", name,
        "--bind-cwd", "/work",
        "--workdir", "/work",
    ]
    if entrypoint:
        cmd.extend(["--entrypoint", entrypoint[0]])
        for a in entrypoint[1:]:
            cmd.extend(["--arg", a])
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        console.print(f"[red]Bundle failed: {r.stderr.strip() or r.stdout.strip()}[/red]")
        return False
    disp = to_host_display_path(out_bin, host_info)
    sz = fmt_bytes(out_bin.stat().st_size) if out_bin.exists() else "?"
    console.print(f"[bold green]✓ Bundled standalone executable:[/bold green] {disp} [dim]({sz})[/dim]")
    return True


def print_summary_card(
    console: Console,
    host_info: Dict[str, Any],
    recipe_name: str,
    version: str,
    out_simg: Path,
    pack_info: Optional[Dict[str, Any]],
    bundled_bin: Optional[Path] = None,
) -> None:
    disp = to_host_display_path(out_simg, host_info)
    sz = fmt_bytes(int(pack_info.get("bytes", out_simg.stat().st_size if out_simg.exists() else 0))) if pack_info else "?"
    tot = fmt_duration(int(pack_info.get("total_ms", 0)) / 1000.0) if pack_info else "?"
    pack_t = fmt_duration(int(pack_info.get("pack_ms", 0)) / 1000.0) if pack_info else "?"

    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold cyan", justify="right")
    grid.add_column(style="white")
    grid.add_row("Container:", f"[bold green]{recipe_name}:{version}[/bold green]")
    grid.add_row("Image (.simg):", f"[bold white]{disp}[/bold white]  [dim]({sz})[/dim]")
    grid.add_row("Build Time:", f"[bold]{tot}[/bold]  [dim](SIF pack: {pack_t})[/dim]")
    if bundled_bin is not None:
        grid.add_row("Standalone Bin:", f"[bold yellow]{to_host_display_path(bundled_bin, host_info)}[/bold yellow]")
    grid.add_row("Run with:", f"[dim]apptainer exec {out_simg.name} {recipe_name} --help[/dim]")
    grid.add_row("Or directly:", f"[dim]neurodesk-builder run {out_simg.name} -- {recipe_name} --help[/dim]")

    console.print(Panel(grid, title="[bold green]Build Complete[/bold green]", border_style="green", box=box.ROUNDED, padding=(0, 1)))


def parse_args(argv: List[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="neurodesk-builder",
        description="Neurodesk Builder — single-binary cross-platform Neurocontainers studio & runner.",
    )
    p.add_argument(
        "positionals",
        nargs="*",
        help="Recipe name/path (e.g. niimath) or subcommand: list [QUERY], info <recipe>, generate <recipe>, update, build <recipe>, run, exec, shell, bundle",
    )
    p.add_argument("-o", "--output", default="", help="Output .simg path (or directory for generate)")
    p.add_argument("--repo", default="", help="Neurocontainers Git URL or local directory (auto-detects local checkout in CWD)")
    p.add_argument("--ref", default="", help="Git branch, tag, or commit to fetch from Neurocontainers")
    p.add_argument("--no-update", action="store_true", help="Skip git pull if Neurocontainers is already cached")
    p.add_argument("--base-simg", default="", help="Local base .simg file for FROM")
    p.add_argument("--architecture", default="x86_64", help="Target container architecture (default: x86_64)")
    p.add_argument("--variant", default="", help="Named Neurocontainers recipe variant")
    p.add_argument("--local", action="append", default=[], help="Named local context KEY=PATH")
    p.add_argument("--option", action="append", default=[], help="Recipe option override KEY=VALUE")
    p.add_argument("--build-arg", action="append", default=[], help="Dockerfile ARG override KEY=VALUE")
    p.add_argument("--entrypoint", default="", help="Optional entrypoint override when bundling (--bundle)")
    p.add_argument("--test", action="store_true", help="Run container verification checks after build")
    p.add_argument("--bundle", action="store_true", help="Also package built container as a standalone executable")
    p.add_argument("--plain", action="store_true", help="Disable live TUI animations (CI/pipe friendly)")
    p.add_argument("--version", action="store_true", help="Print version and exit")
    return p.parse_args(argv)


def _resolve_work_path(raw: str) -> str:
    p = Path(raw)
    return str(p if p.is_absolute() else (WORK_ROOT / p))


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    host_info = load_host_info()

    # Pass-through generalized container runtime verbs (run / exec / shell / bundle)
    # directly to the native host linuxemu engine before argparse consumes guest flags!
    if raw_argv and raw_argv[0] == "run":
        if len(raw_argv) < 2:
            print("usage: neurodesk-builder run <image.simg> [args...]", file=sys.stderr)
            return 2
        img_p = _resolve_work_path(raw_argv[1])
        rest = raw_argv[2:]
        if rest and rest[0] == "--":
            # Backwards-compatible explicit command form: `run img -- cmd args`
            rest = rest[1:]
            if not rest:
                return subprocess.call([HOST_RUN_BIN, "run", "--network", "-B", f"{WORK_ROOT}:/work", "--pwd", "/work", img_p])
            return subprocess.call([HOST_RUN_BIN, "exec", "--network", "-B", f"{WORK_ROOT}:/work", "--pwd", "/work", img_p] + rest)
        return subprocess.call([HOST_RUN_BIN, "run", "--network", "-B", f"{WORK_ROOT}:/work", "--pwd", "/work", img_p] + rest)

    if raw_argv and raw_argv[0] == "exec":
        if len(raw_argv) < 3:
            print("usage: neurodesk-builder exec <image.simg> <cmd> [args...]", file=sys.stderr)
            return 2
        img_p = _resolve_work_path(raw_argv[1])
        rest = raw_argv[2:]
        if rest and rest[0] == "--":
            rest = rest[1:]
        return subprocess.call([HOST_RUN_BIN, "exec", "--network", "-B", f"{WORK_ROOT}:/work", "--pwd", "/work", img_p] + rest)

    if raw_argv and raw_argv[0] == "shell":
        if len(raw_argv) < 2:
            print("usage: neurodesk-builder shell <image.simg>", file=sys.stderr)
            return 2
        img_p = _resolve_work_path(raw_argv[1])
        return subprocess.call([HOST_RUN_BIN, "shell", "--network", "-B", f"{WORK_ROOT}:/work", "--pwd", "/work", img_p])

    if raw_argv and raw_argv[0] == "bundle":
        bargs = list(raw_argv[1:])
        # Translate relative paths after --simg/-o/--runner to /work/... so host bridge maps them cleanly.
        out_bargs: List[str] = []
        bi = 0
        while bi < len(bargs):
            tok = bargs[bi]
            out_bargs.append(tok)
            if tok in {"--simg", "--sif", "-o", "--output", "--runner"} and bi + 1 < len(bargs):
                bi += 1
                out_bargs.append(_resolve_work_path(bargs[bi]))
            bi += 1
        return subprocess.call([HOST_BUNDLE_BIN] + out_bargs)

    # Normalize shorthand: `neurodesk-builder build niimath ...` -> `neurodesk-builder niimath ...`
    if raw_argv and raw_argv[0] == "build":
        raw_argv = raw_argv[1:]

    args = parse_args(raw_argv)
    if args.version:
        print(f"neurodesk-builder {VERSION} ({host_info.get('host_os')}/{host_info.get('host_arch')})")
        return 0

    pos = list(args.positionals)
    target = pos[0] if pos else ""
    rest_pos = pos[1:] if len(pos) > 1 else []

    console = make_console(host_info, force_plain=args.plain)

    try:
        repo_dir, is_local_repo = sync_neurocontainers(
            console, args.repo or None, args.ref or None, args.no_update, args.plain or not console.is_terminal
        )
    except Exception as exc:
        render_banner(console, host_info)
        console.print(Panel(f"[bold red]{exc}[/bold red]", title="Repository Sync Failed", border_style="red"))
        return 1

    repo_meta = git_repo_info(repo_dir, is_local=is_local_repo)
    render_banner(console, host_info, repo_meta)

    if target == "update":
        console.print(f"[bold green]✓ Neurocontainers is up to date[/bold green] ({repo_meta['branch']} @ {repo_meta['sha']}, {repo_meta['recipes']} recipes)")
        return 0

    if target == "list":
        q = rest_pos[0] if rest_pos else ""
        print_recipe_table(console, list_recipes(repo_dir), query=q, limit=200)
        return 0

    if target == "info":
        if not rest_pos:
            console.print("[yellow]Usage: neurodesk-builder info <recipe>[/yellow]")
            return 2
        try:
            rdir = resolve_recipe_path(repo_dir, rest_pos[0])
            print_recipe_info(console, rdir)
            return 0
        except Exception as exc:
            console.print(Panel(f"[bold red]{exc}[/bold red]", title="Recipe Not Found", border_style="red"))
            return 1

    if target == "generate":
        if not rest_pos:
            console.print("[yellow]Usage: neurodesk-builder generate <recipe> [-o DIR][/yellow]")
            return 2
        out_root = Path(_resolve_work_path(args.output)) if args.output else (WORK_ROOT / "build")
        out_root.mkdir(parents=True, exist_ok=True)
        try:
            rdir, bdir, dfp, cname, cver, base_img = compile_recipe_files(
                repo_dir, rest_pos[0], args.architecture, args.option, out_root,
                variant=args.variant or None, local_args=args.local, download=True,
            )
            console.print(Panel(
                f"[bold green]✓ Generated build context for {cname}:{cver}[/bold green]\n"
                f"  Dockerfile: [bold]{to_host_display_path(dfp, host_info)}[/bold]\n"
                f"  Build dir:  [dim]{to_host_display_path(bdir, host_info)}[/dim]\n"
                f"  Base image: [dim]{base_img or 'auto'}[/dim]",
                title="Generate Complete",
                border_style="green",
                box=box.ROUNDED,
            ))
            return 0
        except Exception as exc:
            console.print(Panel(f"[bold red]{exc}[/bold red]", title=f"Generate Failed: {rest_pos[0]}", border_style="red"))
            return 1

    recipe_name = target
    run_tests = args.test
    make_bundle = args.bundle

    if not recipe_name:
        if not console.is_terminal or args.plain:
            console.print("[yellow]No recipe specified. Run `neurodesk-builder list` or `neurodesk-builder <recipe>`.[/yellow]")
            return 2
        picked = interactive_wizard(console, host_info, repo_dir)
        if not picked:
            return 0
        recipe_name, run_tests, make_bundle = picked

    # Compile recipe YAML -> Dockerfile + build context inside /cache/build-context/<recipe>
    work_out_root = CACHE_ROOT / "build-context"
    work_out_root.mkdir(parents=True, exist_ok=True)
    try:
        if console.is_terminal and not args.plain:
            with console.status(f"[cyan]Compiling Neurocontainers recipe '{recipe_name}'...[/cyan]", spinner="dots"):
                recipe_dir, build_dir, dockerfile_path, cname, cver, base_img = compile_recipe_files(
                    repo_dir, recipe_name, args.architecture, args.option, work_out_root,
                    variant=args.variant or None, local_args=args.local,
                )
        else:
            console.print(f"[compile] Rendering Dockerfile for {recipe_name}...")
            recipe_dir, build_dir, dockerfile_path, cname, cver, base_img = compile_recipe_files(
                repo_dir, recipe_name, args.architecture, args.option, work_out_root,
                variant=args.variant or None, local_args=args.local,
            )
    except Exception as exc:
        console.print(Panel(f"[bold red]{exc}[/bold red]", title=f"Recipe Compile Failed: {recipe_name}", border_style="red"))
        return 1

    safe_ver = cver.replace(":", "_").replace("/", "_")
    if args.output:
        out_simg = Path(_resolve_work_path(args.output))
    else:
        out_simg = WORK_ROOT / f"{cname}_{safe_ver}.simg"
    out_simg.parent.mkdir(parents=True, exist_ok=True)

    base_simg_arg: Optional[str] = _resolve_work_path(args.base_simg) if args.base_simg else None

    ok, pack_info = run_host_build(
        console=console,
        host_info=host_info,
        recipe_label=f"{cname}:{cver}",
        base_img=base_img,
        dockerfile_path=dockerfile_path,
        context_dir=build_dir,
        out_simg=out_simg,
        base_simg=base_simg_arg,
        build_args=args.build_arg,
        plain=args.plain,
    )
    if not ok:
        return 1

    bundled_bin: Optional[Path] = None
    if make_bundle:
        ext = ".exe" if host_info.get("host_os") == "windows" else ""
        bundled_bin = out_simg.with_suffix("") if ext == "" else out_simg.with_suffix(".exe")
        ep_override: Optional[List[str]] = None
        if args.entrypoint:
            ep_override = [args.entrypoint]
        else:
            dbins = extract_deploy_bins(recipe_dir)
            if len(dbins) == 1:
                ep_override = [dbins[0]]
        if not run_host_bundle(console, host_info, out_simg, bundled_bin, cname, ep_override):
            return 1

    print_summary_card(console, host_info, cname, cver, out_simg, pack_info, bundled_bin)

    if run_tests:
        if not run_smoke_tests(console, out_simg, recipe_dir, cname):
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
