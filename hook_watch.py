"""Watch coding-agent hook documentation for changes.

    uv run hook_watch.py [--pages pages.toml] [--state state] [--only NAME ...] [--show-diff]

Each run scrapes every page in pages.toml to Markdown through Context.dev
(POST /v1/web/scrape, fresh fetch), compares it with the last snapshot, and
writes a unified diff for every page that changed.

Exit codes: 0 nothing changed, 1 at least one page changed, 2 a page could not
be checked (or bad config / no key), 3 both changes and errors.
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENV_VAR = "CONTEXT_DEV_API_KEY"
DEADLINE_MS = 30_000
HTTP_TIMEOUT_S = DEADLINE_MS / 1000 + 15
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class ConfigError(ValueError):
    pass


@dataclass
class Page:
    name: str
    url: str
    ignore: list[re.Pattern[str]] = field(default_factory=list)
    start: re.Pattern[str] | None = None
    end: re.Pattern[str] | None = None
    timeout_ms: int = DEADLINE_MS


@dataclass
class Result:
    name: str
    url: str
    status: str  # "baseline", "unchanged", "changed" or "error"
    added: int = 0
    removed: int = 0
    diff_path: Path | None = None
    diff: str = ""
    message: str = ""
    credits: int | None = None


# ---------------------------------------------------------------- config

def get_api_key(environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    key = (env.get(ENV_VAR) or "").strip()
    if not key:
        raise ConfigError(f"{ENV_VAR} is not set. See README.md, then open a new terminal.")
    return key


def make_client(api_key: str | None = None, **kwargs: Any):
    from context.dev import ContextDev

    return ContextDev(api_key=api_key or get_api_key(), timeout=HTTP_TIMEOUT_S, **kwargs)


def load_pages(path: Path) -> list[Page]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"no pages file at {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    pages, seen = [], set()
    for i, entry in enumerate(data.get("page", []), 1):
        name, url = entry.get("name", ""), entry.get("url", "")
        if not NAME_RE.match(name):
            raise ConfigError(f"page {i}: name must be lowercase letters, digits and hyphens, got {name!r}")
        if name in seen:
            raise ConfigError(f"page {i}: duplicate name {name!r}")
        if not url.startswith(("http://", "https://")):
            raise ConfigError(f"page {name}: url must be http(s), got {url!r}")
        try:
            ignore = [re.compile(p) for p in entry.get("ignore", [])]
            start = re.compile(entry["start"]) if entry.get("start") else None
            end = re.compile(entry["end"]) if entry.get("end") else None
        except re.error as exc:
            raise ConfigError(f"page {name}: bad pattern: {exc}") from None
        timeout_ms = entry.get("timeout_ms", DEADLINE_MS)
        if not isinstance(timeout_ms, int) or not 5_000 <= timeout_ms <= 300_000:
            raise ConfigError(f"page {name}: timeout_ms must be a whole number from 5000 to 300000")
        seen.add(name)
        pages.append(Page(name, url, ignore, start, end, timeout_ms))
    if not pages:
        raise ConfigError(f"{path} lists no [[page]] entries")
    return pages


# ---------------------------------------------------------------- core

def cut(markdown: str, start: re.Pattern[str] | None, end: re.Pattern[str] | None) -> str | None:
    """Keep the part from the first line matching start up to the first later line matching end.

    Returns None when start is set but no line matches it: the page layout changed.
    """
    lines = [ln.rstrip() for ln in markdown.replace("\r\n", "\n").split("\n")]
    first = 0
    if start is not None:
        first = next((i for i, ln in enumerate(lines) if start.search(ln)), -1)
        if first < 0:
            return None
    last = len(lines)
    if end is not None:
        last = next((i for i in range(first + 1, len(lines)) if end.search(lines[i])), len(lines))
    return "\n".join(lines[first:last])


def normalize(markdown: str, ignore: list[re.Pattern[str]] = ()) -> str:
    """Drop trailing spaces, ignored lines and runs of blank lines, so only real edits count."""
    lines = [ln.rstrip() for ln in markdown.replace("\r\n", "\n").split("\n")]
    lines = [ln for ln in lines if not any(p.search(ln) for p in ignore)]
    out: list[str] = []
    for ln in lines:
        if ln or (out and out[-1]):
            out.append(ln)
    return "\n".join(out).strip() + "\n"


def fetch(client: Any, url: str, timeout_ms: int = DEADLINE_MS) -> tuple[str | None, str, int | None]:
    """Return (markdown or None, error message, credits used)."""
    from context.dev import APIError, APIStatusError

    try:
        resp = client.web.scrape(
            url=url,
            formats={"markdown": True},
            max_age_ms=0,  # fresh fetch: a cached copy could hide a change for days
            timeout_opts={"milliseconds": timeout_ms},
            timeout=timeout_ms / 1000 + 15,  # the HTTP wait must outlast the API's own deadline
        )
    except APIStatusError as exc:
        return None, f"HTTP {exc.status_code}: {_first_line(exc)}", None
    except APIError as exc:
        return None, f"{type(exc).__name__}: {_first_line(exc)}", None

    km = getattr(resp, "key_metadata", None)
    credits = getattr(km, "credits_consumed", None)
    md = getattr(resp, "markdown", None)
    text = getattr(md, "data", None) if md is not None else None
    if md is None or getattr(md, "success", None) is False:
        code = getattr(md, "error_code", None) or "no markdown"
        return None, f"{code}: {getattr(md, 'message', None) or 'scrape failed'}", credits
    if getattr(resp, "is_partial", False):
        return None, "partial result (deadline passed); not compared", credits
    if not (text or "").strip():
        return None, "empty page; not compared", credits
    return text, "", credits


def check_page(client: Any, page: Page, state: Path, now: datetime) -> Result:
    snap = state / "snapshots" / f"{page.name}.md"
    text, error, credits = fetch(client, page.url, page.timeout_ms)
    if text is None:
        return Result(page.name, page.url, "error", message=error, credits=credits)
    section = cut(text, page.start, page.end)
    if section is None:
        return Result(page.name, page.url, "error", credits=credits,
                      message="start pattern not found: the page layout changed; check it by hand")

    new = normalize(section, page.ignore)
    snap.parent.mkdir(parents=True, exist_ok=True)
    if not snap.exists():
        _write(snap, new)
        return Result(page.name, page.url, "baseline", credits=credits)

    old = snap.read_text(encoding="utf-8")
    if old == new:
        return Result(page.name, page.url, "unchanged", credits=credits)

    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    diff_lines = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"{page.name} (previous)", tofile=f"{page.name} ({stamp})", lineterm="", n=2,
    ))
    diff = "\n".join(diff_lines) + "\n"
    diff_path = state / "changes" / f"{stamp}-{page.name}.diff"
    diff_path.parent.mkdir(parents=True, exist_ok=True)
    _write(diff_path, f"# {page.url}\n{diff}")
    _write(snap, new)
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    return Result(page.name, page.url, "changed", added, removed, diff_path, diff, credits=credits)


def _write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _first_line(exc: Exception) -> str:
    return str(exc).splitlines()[0][:300]


# ---------------------------------------------------------------- cli

def main(argv: list[str] | None = None, client: Any = None, now: datetime | None = None) -> int:
    ap = argparse.ArgumentParser(description="Watch coding-agent hook docs for changes (Context.dev)")
    ap.add_argument("--pages", type=Path, default=Path("pages.toml"))
    ap.add_argument("--state", type=Path, default=Path("state"))
    ap.add_argument("--only", nargs="+", metavar="NAME", help="check only these page names")
    ap.add_argument("--show-diff", action="store_true", help="print each diff")
    args = ap.parse_args(argv)

    try:
        pages = load_pages(args.pages)
        if args.only:
            unknown = set(args.only) - {p.name for p in pages}
            if unknown:
                raise ConfigError(f"not in {args.pages}: {', '.join(sorted(unknown))}")
            pages = [p for p in pages if p.name in args.only]
        client = client or make_client()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    now = now or datetime.now(timezone.utc)
    results = [check_page(client, p, args.state, now) for p in pages]
    for r in results:
        line = f"[{r.status.upper():9}] {r.name}"
        if r.status == "changed":
            line += f": +{r.added} -{r.removed} lines, diff in {r.diff_path}"
        elif r.status == "error":
            line += f": {r.message}"
        if r.credits is not None:
            line += f" (credits {r.credits})"
        print(line)
        if r.status == "changed" and args.show_diff:
            print(r.diff)

    changed = any(r.status == "changed" for r in results)
    errors = any(r.status == "error" for r in results)
    return (1 if changed else 0) + (2 if errors else 0)


if __name__ == "__main__":
    raise SystemExit(main())
