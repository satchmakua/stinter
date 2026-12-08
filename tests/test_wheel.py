"""What a wheel is built with: the Python binding, and no other feature of the tap.

The tap's `emulated` feature leaves one thread out of the single-thread check, for test
builds under qemu-user. A wheel built with it would patch a process that has a second
thread running (DESIGN.md §6.7), so these tests hold the three places a feature could
come in from.
"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_the_wheel_is_built_with_the_binding_and_nothing_else() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["maturin"]["features"] == ["extension"]


def test_the_tap_turns_no_feature_on_by_itself() -> None:
    crate = tomllib.loads((ROOT / "rust" / "tap" / "Cargo.toml").read_text(encoding="utf-8"))
    assert "default" not in crate["features"]


def test_the_release_workflow_passes_no_feature() -> None:
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "maturin build" in workflow
    for way_in in ("--features", "--all-features", "-F ", "MATURIN_PEP517_ARGS", "CARGO_FEATURE"):
        assert way_in not in workflow, way_in
