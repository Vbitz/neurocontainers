from __future__ import annotations

import importlib.util
from pathlib import Path

from rich.console import Console


def _load_app_module():
    repo_root = Path(__file__).resolve().parents[2]
    app_path = repo_root / "tools" / "neurodesk_builder" / "app.py"
    spec = importlib.util.spec_from_file_location("neurodesk_builder_app", app_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_args_and_paths():
    app = _load_app_module()
    ns = app.parse_args(
        [
            "niimath",
            "--variant",
            "cpu",
            "--option",
            "foo=true",
            "--local",
            "src=/tmp/src",
            "--test",
            "--bundle",
            "--plain",
        ]
    )
    assert ns.positionals == ["niimath"]
    assert ns.variant == "cpu"
    assert ns.option == ["foo=true"]
    assert ns.local == ["src=/tmp/src"]
    assert ns.test is True
    assert ns.bundle is True
    assert ns.plain is True

    assert (
        app.to_host_display_path(
            Path("/work/out/niimath.simg"),
            {"host_os": "linux", "host_cwd": "/home/user/proj"},
        )
        == "/home/user/proj/out/niimath.simg"
    )
    assert (
        app.to_host_display_path(
            Path("/work/out/niimath.simg"),
            {"host_os": "windows", "host_cwd": "C:\\Users\\dev"},
        )
        == "C:\\Users\\dev\\out\\niimath.simg"
    )


def test_build_dashboard_progress_events():
    app = _load_app_module()
    console = Console(force_terminal=False, width=100, height=30)
    dash = app.BuildDashboard(console, "niimath:1.0", "ubuntu:22.04", "/work/niimath.simg")
    dash.handle_event({"type": "build_start", "total_steps": 3})
    dash.handle_event(
        {"type": "step_start", "step": 1, "total": 3, "kind": "FROM", "summary": "ubuntu:22.04"}
    )
    dash.handle_event({"type": "step_done", "step": 1, "elapsed_ms": 120, "ok": True})
    dash.handle_event(
        {"type": "step_start", "step": 2, "total": 3, "kind": "RUN", "summary": "make -j4"}
    )
    dash.handle_event({"type": "log", "stream": "stdout", "text": "compiling niimath.c"})
    dash.handle_event({"type": "step_done", "step": 2, "elapsed_ms": 2500, "ok": True})
    dash.handle_event({"type": "pack_start", "output": "/work/niimath.simg"})
    dash.handle_event(
        {
            "type": "pack_done",
            "output": "/work/niimath.simg",
            "bytes": 1024 * 1024,
            "pack_ms": 400,
            "total_ms": 3020,
        }
    )

    assert dash.total_steps == 3
    assert dash.completed_steps == 2
    assert dash.packing is False
    assert dash.pack_info is not None
    assert dash.pack_info["bytes"] == 1024 * 1024
    # Rendering must succeed cleanly without errors
    with console.capture() as cap:
        console.print(dash.render())
    out = cap.get()
    assert "niimath:1.0" in out
    assert "Wrote .simg" in out


def test_extract_deploy_bins_and_resolve_recipe():
    app = _load_app_module()
    repo_root = Path(__file__).resolve().parents[2]
    recipe_dir = app.resolve_recipe_path(repo_root, "niimath")
    assert recipe_dir == repo_root / "recipes" / "niimath"
    bins = app.extract_deploy_bins(recipe_dir)
    assert "niimath" in bins
