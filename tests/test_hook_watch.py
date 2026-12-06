"""Offline tests: the real SDK client talks to an httpx MockTransport, never the network."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

import hook_watch as hw

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
FAKE_KEY = "test-key-not-real"


def body(markdown="# Hooks\n\nPreToolUse runs before a tool call.\n", success=True, partial=False):
    b = {
        "request_id": "req_1",
        "markdown": {"requested": True, "success": success, "data": markdown,
                     "error_code": None if success else "BLOCKED",
                     "message": None if success else "could not scrape"},
        "key_metadata": {"credits_consumed": 1, "credits_remaining": 99},
    }
    if partial:
        b["isPartial"] = True
    return b


def client_for(*responses, seen=None):
    queue = list(responses)

    def handler(request: httpx.Request):
        if seen is not None:
            seen.append(json.loads(request.content))
        r = queue.pop(0) if len(queue) > 1 else queue[0]
        return r if isinstance(r, httpx.Response) else httpx.Response(200, json=r)

    return hw.make_client(api_key=FAKE_KEY, max_retries=0,
                          http_client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.fixture
def pages(tmp_path):
    p = tmp_path / "pages.toml"
    p.write_text('[[page]]\nname = "demo-hooks"\nurl = "https://example.com/hooks"\n'
                 'ignore = ["^Last updated"]\n', encoding="utf-8")
    return p


def run(pages, tmp_path, client, *extra):
    return hw.main(["--pages", str(pages), "--state", str(tmp_path / "state"), *extra],
                   client=client, now=NOW)


def test_request_is_a_fresh_markdown_scrape(pages, tmp_path):
    seen = []
    assert run(pages, tmp_path, client_for(body(), seen=seen)) == 0
    assert seen[0] == {"url": "https://example.com/hooks", "formats": {"markdown": True},
                       "maxAgeMs": 0, "timeoutOpts": {"milliseconds": 30000}}


def test_baseline_then_unchanged(pages, tmp_path, capsys):
    assert run(pages, tmp_path, client_for(body())) == 0
    assert "[BASELINE " in capsys.readouterr().out
    assert run(pages, tmp_path, client_for(body())) == 0
    assert "[UNCHANGED]" in capsys.readouterr().out
    assert not (tmp_path / "state" / "changes").exists()


def test_change_writes_a_diff_and_updates_the_snapshot(pages, tmp_path, capsys):
    run(pages, tmp_path, client_for(body()))
    new = "# Hooks\n\nPreToolUse runs before a tool call.\nPostToolUse runs after it.\n"
    assert run(pages, tmp_path, client_for(body(new)), "--show-diff") == 1
    out = capsys.readouterr().out
    assert "[CHANGED  ] demo-hooks: +1 -0 lines" in out and "+PostToolUse runs after it." in out
    diffs = list((tmp_path / "state" / "changes").glob("*-demo-hooks.diff"))
    assert len(diffs) == 1 and diffs[0].name.startswith("20261206T120000Z")
    assert diffs[0].read_text(encoding="utf-8").startswith("# https://example.com/hooks\n")
    snap = (tmp_path / "state" / "snapshots" / "demo-hooks.md").read_text(encoding="utf-8")
    assert "PostToolUse" in snap


def test_whitespace_and_ignored_lines_do_not_count(pages, tmp_path):
    run(pages, tmp_path, client_for(body("# Hooks\nLast updated 1 Dec\n\nText.\n")))
    noisy = "# Hooks   \r\nLast updated 6 Dec\n\n\n\nText.\n\n"
    assert run(pages, tmp_path, client_for(body(noisy))) == 0


@pytest.mark.parametrize("response, why", [
    (httpx.Response(500, json={"message": "boom"}), "HTTP 500"),
    (body(markdown=None, success=False), "BLOCKED"),
    (body(partial=True), "partial"),
    (body(markdown="   "), "empty"),
])
def test_failed_checks_keep_the_old_snapshot(pages, tmp_path, capsys, response, why):
    run(pages, tmp_path, client_for(body()))
    before = (tmp_path / "state" / "snapshots" / "demo-hooks.md").read_text(encoding="utf-8")
    capsys.readouterr()
    assert run(pages, tmp_path, client_for(response)) == 2
    assert why in capsys.readouterr().out
    after = (tmp_path / "state" / "snapshots" / "demo-hooks.md").read_text(encoding="utf-8")
    assert after == before


def test_changes_and_errors_together_exit_3(tmp_path):
    p = tmp_path / "pages.toml"
    p.write_text('[[page]]\nname = "a"\nurl = "https://a.test"\n'
                 '[[page]]\nname = "b"\nurl = "https://b.test"\n', encoding="utf-8")
    run(p, tmp_path, client_for(body("one\n")))
    changed_then_error = client_for(body("two\n"), httpx.Response(503, json={}))
    assert run(p, tmp_path, changed_then_error) == 3


@pytest.mark.parametrize("toml, msg", [
    ('[[page]]\nname = "Bad Name"\nurl = "https://x.test"\n', "lowercase"),
    ('[[page]]\nname = "a"\nurl = "https://x.test"\n[[page]]\nname = "a"\nurl = "https://y.test"\n', "duplicate"),
    ('[[page]]\nname = "a"\nurl = "ftp://x.test"\n', "http(s)"),
    ('[[page]]\nname = "a"\nurl = "https://x.test"\nignore = ["("]\n', "bad pattern"),
    ("", "no [[page]]"),
])
def test_bad_config_is_rejected(tmp_path, toml, msg):
    p = tmp_path / "pages.toml"
    p.write_text(toml, encoding="utf-8")
    with pytest.raises(hw.ConfigError, match=re.escape(msg)):
        hw.load_pages(p)


def test_missing_key_exits_2(pages, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(hw.ENV_VAR, raising=False)
    assert hw.main(["--pages", str(pages), "--state", str(tmp_path / "s")]) == 2
    assert hw.ENV_VAR in capsys.readouterr().err


def test_shipped_pages_file_is_valid():
    pages = hw.load_pages(Path(__file__).parent.parent / "pages.toml")
    assert len(pages) == 10 and all(p.url.startswith("https://") for p in pages)


def test_start_and_end_keep_only_the_section(tmp_path):
    p = tmp_path / "pages.toml"
    p.write_text('[[page]]\nname = "a"\nurl = "https://a.test"\nstart = "^# Hooks$"\nend = "^## Footer"\n',
                 encoding="utf-8")
    page = "Menu\n- 12-03 Product Update\n# Hooks   \nBody.\n## Footer\n(c) 2026\n"
    run(p, tmp_path, client_for(body(page)))
    snap = (tmp_path / "state" / "snapshots" / "a.md").read_text(encoding="utf-8")
    assert snap == "# Hooks\nBody.\n"
    menu_changed = page.replace("12-03", "12-10").replace("2026", "2027")
    assert run(p, tmp_path, client_for(body(menu_changed))) == 0


def test_missing_start_heading_is_an_error_and_keeps_the_snapshot(tmp_path, capsys):
    p = tmp_path / "pages.toml"
    p.write_text('[[page]]\nname = "a"\nurl = "https://a.test"\nstart = "^# Hooks$"\n', encoding="utf-8")
    run(p, tmp_path, client_for(body("# Hooks\nBody.\n")))
    capsys.readouterr()
    assert run(p, tmp_path, client_for(body("# Lifecycle events\nBody.\n"))) == 2
    assert "start pattern not found" in capsys.readouterr().out
    assert (tmp_path / "state" / "snapshots" / "a.md").read_text(encoding="utf-8") == "# Hooks\nBody.\n"


def test_page_timeout_reaches_the_request(tmp_path):
    p = tmp_path / "pages.toml"
    p.write_text('[[page]]\nname = "a"\nurl = "https://a.test"\ntimeout_ms = 90000\n', encoding="utf-8")
    seen = []
    run(p, tmp_path, client_for(body(), seen=seen))
    assert seen[0]["timeoutOpts"] == {"milliseconds": 90000}


@pytest.mark.parametrize("value", ["1000", "999999", '"60s"'])
def test_bad_timeout_is_rejected(tmp_path, value):
    p = tmp_path / "pages.toml"
    p.write_text(f'[[page]]\nname = "a"\nurl = "https://a.test"\ntimeout_ms = {value}\n', encoding="utf-8")
    with pytest.raises(hw.ConfigError, match="timeout_ms"):
        hw.load_pages(p)
