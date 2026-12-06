# agent-hook-watch

Know the day a coding agent changes its hook documentation.

Tools that integrate with Claude Code, Codex, Cursor and other coding agents
through their hooks depend on event names, payload fields and settings that
the vendor can change at any time. When something changes on the agent's
side, events can stop without any error. This script checks the hook
documentation pages on a schedule and writes a diff for every page that
changed, so you can check your integration the same day.

I built it for [Agentmetry](https://github.com/blitzcrieg1/agentmetry), an
open-source recorder for AI coding agents. Agentmetry itself stays local and
does not call Context.dev; this is a separate tool.

## How it works

1. `pages.toml` lists the pages to watch. It ships with the hook docs of ten
   agents: Claude Code, Codex, Cursor, GitHub Copilot, VS Code agent mode,
   Antigravity, Qwen Code, Kimi Code, Qoder and CodeBuddy.
2. Each run scrapes every page to Markdown with
   [Context.dev](https://www.context.dev)'s scrape endpoint
   (`POST /v1/web/scrape`), with the cache off so a change shows up on the
   next run.
3. The Markdown is cut to the documentation itself (from each page's main
   heading, skipping the site's menus), normalised (trailing spaces,
   blank-line runs and any `ignore` patterns removed) and compared with the
   last snapshot in `state/snapshots/`.
4. A changed page gets a unified diff in `state/changes/`, named
   `<UTC time>-<page>.diff`, and the snapshot is updated. A page that fails,
   comes back empty or partial is reported and its snapshot is left alone.

The first run records a baseline for every page.

## Set up

Requires [uv](https://docs.astral.sh/uv/) and a Context.dev API key.

Set the key as an environment variable. On Windows (PowerShell), paste it at
the prompt:

```powershell
[Environment]::SetEnvironmentVariable("CONTEXT_DEV_API_KEY", (Read-Host "Context.dev key"), "User")
```

On macOS or Linux, add `export CONTEXT_DEV_API_KEY=...` to your shell profile.
Open a new terminal afterwards. Never put the key in a file in this folder.

## Run

```bash
uv run hook_watch.py                         # check every page
uv run hook_watch.py --show-diff             # and print the diffs
uv run hook_watch.py --only codex-hooks      # check some pages only
```

The first run on 6 December 2026, which records a baseline for each page:

```text
[BASELINE ] claude-code-hooks (credits 1)
[BASELINE ] codex-hooks (credits 1)
[BASELINE ] cursor-hooks (credits 1)
[BASELINE ] copilot-hooks-reference (credits 1)
[BASELINE ] vscode-agent-hooks (credits 1)
[BASELINE ] antigravity-hooks (credits 1)
[BASELINE ] qwen-code-hooks (credits 1)
[BASELINE ] kimi-code-hooks (credits 1)
[BASELINE ] qoder-hooks (credits 1)
[ERROR    ] codebuddy-hooks: REQUEST_TIMEOUT: This output was not ready before the deadline. Raise timeoutOpts.milliseconds or retry. (credits 0)
```

The timeout is why `pages.toml` now gives that page 90 seconds. Later runs
print `[UNCHANGED]`, or `[CHANGED  ]` with the number of lines added and
removed and the path of the diff.

Exit codes, for schedulers and CI: `0` nothing changed, `1` at least one page
changed, `2` a page could not be checked (or the config or key is missing),
`3` both.

Each page is one scrape request per run. The script prints the credits each
request used; your Context.dev dashboard shows the total.

## Schedule it

Windows, daily at 09:00:

```powershell
schtasks /Create /SC DAILY /ST 09:00 /TN "agent-hook-watch" /TR "uv run --directory C:\path\to\agent-hook-watch hook_watch.py"
```

macOS or Linux, with cron:

```text
0 9 * * * cd /path/to/agent-hook-watch && uv run hook_watch.py >> watch.log 2>&1
```

## What the first run found

The Cursor entry points at `https://cursor.com/docs/hooks`, the address
Agentmetry's documentation links to. On 6 December 2026 that address answered
with a permanent redirect (HTTP 308) to
`https://docs.grok.com/build/agents-window/hooks`, a page titled "Agents
Window hooks". Context.dev followed the redirect, so the snapshot holds the
page at its new home. Check it yourself:

```bash
curl -sI https://cursor.com/docs/hooks
```

## Add your own pages

Add a `[[page]]` entry to `pages.toml`:

```toml
[[page]]
name = "my-agent-hooks"
url = "https://example.com/docs/hooks"
start = "^# Hooks$"         # compare from the page's main heading, skipping menus
ignore = ["^Last updated"]  # drop lines that change on every visit
timeout_ms = 60000          # give a slow page more time (default 30000)
```

`start` matters most. Documentation sites put menus, blog links and release
notes above the content, and those change for reasons that have nothing to do
with hooks. If the `start` heading disappears, the run reports an error rather
than a change, because the page has been restructured and needs a look. `end`
cuts the page at the first later line that matches it.

## Limits

- It compares the page as Markdown, so a change that only affects layout or
  scripts is not seen, and a page rebuilt with different formatting can show
  as a change.
- It tells you a page changed, not whether the change breaks your
  integration. Read the diff.
- Context.dev also offers hosted monitors that send a signed webhook when a
  page changes. They suit a server with a public URL; this script suits a
  laptop or a CI job.

## Tests

```bash
uv run pytest -q
```

The tests run offline: the SDK client is pointed at a mock transport, so
nothing reaches the API.

## Disclosure

Context.dev provides my API credits through its ambassador program.

## License

Apache-2.0
