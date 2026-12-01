"""Tests for the nightly triage replay (routing to bins and GIF rendering)."""
import importlib.util
import os
import sys

HERE = os.path.join(os.path.dirname(__file__), "..", "cloud-run", "triage-replay")
sys.path.insert(0, HERE)
from render import render_gif  # noqa: E402


def _main():
    spec = importlib.util.spec_from_file_location("triage_main", os.path.join(HERE, "main.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_route_bin():
    m = _main()
    assert m.route_bin("decisions-keep", "other") == 0
    assert m.route_bin("decisions-archive", "marketing") == 3
    assert m.route_bin("opus55", "other") == 1
    assert m.route_bin("opus55", "recruiting") == 1
    assert m.route_bin("opus55", "noti") == 2
    assert m.route_bin("opus55 (decisions failed: boom)", "noti") == 2
    assert m.route_bin("", "other") is None


def test_render_gif_is_animated():
    gif = render_gif([0, 3, 3, 1, 2, 0, 3], "today")
    assert gif[:6] == b"GIF89a"
    assert len(gif) > 1000


def test_render_gif_many_emails():
    assert render_gif([3] * 500 + [0] * 300, "today")[:6] == b"GIF89a"
