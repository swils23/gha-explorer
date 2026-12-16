# GHA Explorer

A terminal UI for exploring GitHub Actions workflow timing data. Fetches successful workflow runs from any repo you have access to straight from the GitHub API, caches everything locally in SQLite, and shows interactive trend charts of pipeline and job durations.

![Pipeline duration chart and longest jobs for a sample project](docs/images/trends.svg)

## Features

- **Incremental sync** — on launch, cached data displays instantly, then new runs fetch in the background. No re-fetching what you already have.
- **Multi-repo support** — switch between any repo you own or have access to. All data lives in a single local cache DB.
- **Dynamic discovery** — workflows, jobs, and matrix shards all auto-detected from your actual run history. Nothing hardcoded.
- **Trend charts** — view per-job and pipeline durations with rolling averages, median, P95 and the longest jobs ranked by median duration. P95 uses the nearest rank.
- **Step timings** — select a job to see steps averaging over five seconds, with a labeled bar, mean time and run count for each step.
- **Run inspector** — press `/` to search the filtered runs and Enter to inspect a run’s successful jobs and steps from the cache.
- **Job groups** — combine matrix shards (`Tests (1)`, `Tests (2)`) or a renamed job into one entry; grouped jobs get a per-member breakdown chart.
- **Per-repo settings** — full-screen Settings page (`,` or `⚙ Settings`): job groups (create, edit, rename — exclusions and notes follow a rename), and include/exclude tables for workflows, jobs and branches with Include all / Exclude all. Workflows and jobs are opt-out (everything included until you exclude it); branches are opt-in (a repo starts with its long-lived branches — main, develop… — and newly seen branches stay excluded until you include them, since branches are created constantly). Excluding a workflow removes its runs, and therefore its jobs.
- **Outlier filter** — optional Hampel filter (rolling median + MAD) hides transient spikes — a stuck queue, a flaky runner — from the trend charts while keeping lasting duration changes visible. Tune sensitivity and window in Settings → General.
- **Filters** — by workflow, branch (top branches discovered from the data, multi-select), time range (1d / 1m / 3m / 6m / 1y / all, or a **Custom** from/through date range).
- **Drag to zoom** — click and drag across the trend chart to zoom to that period; it becomes the Custom range (whole days, never finer) and is saved with your filters.
- **Notes** — pin a note to a date/time ("switched runners", "enabled test cache"). It's drawn as a red vertical line on the trend charts with a clickable ⓘ that pops the note in a bubble, so you can eyeball before/after. A note applies to the job you're viewing by default, or to several jobs, or to all jobs (including ones that don't exist yet). Notes on jobs that later get grouped show on the group's chart prefixed with the source job. Each note has a colour (red by default). Manage them via `ⓘ Notes` at the right of the stats line or `n`; a note's bubble has Edit and Delete (with confirmation).
- **Sticky state** — repo, active tab, sidebar collapsed, and per-repo filter selections (workflow, job, branches, time range, y-axis) are saved in the database and restored next launch.
- **Status tab** — live sync phase and progress, GitHub API rate-limit gauge, call/error counters, cache stats, and a streaming log.
- **Resilient** — walks past the API's 1000-result cap per query, backs off on rate limits, and backfill resumes next launch.
- **No `gh` required** — talks to the GitHub REST API directly. If you have the `gh` CLI signed in it reuses that login silently; otherwise a one-time in-app sign-in (browser device flow, or paste a token).
- **Dark lavender theme** — plus `--theme` to use any built-in Textual theme (charts recolor to match).

## Requirements

- [`uv`](https://github.com/astral-sh/uv) runs the checkout on Python 3.15 and installs its dependencies. The package supports Python 3.11 and later.
- Charts use [plotext 6](https://pypi.org/project/plotext/), which ships compiled wheels for macOS (Intel/Apple silicon), Linux (x86_64/aarch64) and Windows x86_64; other platforms need a C compiler to build it
- A GitHub account. The [`gh`](https://cli.github.com/) CLI is optional — see [Signing in](#signing-in).
- On Windows, use Windows Terminal (or another modern terminal) for colours, glyphs and mouse support.

## Run

No clone needed — it's on PyPI:

```bash
uvx gha-explorer
uvx gha-explorer --repo owner/name   # skip the picker
```

Or install it as a tool so `gha-explorer` is on your PATH:

```bash
uv tool install gha-explorer
gha-explorer --theme catppuccin-mocha   # any built-in Textual theme
uv tool upgrade gha-explorer            # pick up new releases
```

To run the latest unreleased code straight from `main`, point `uvx` at the repo instead:

```bash
uvx --from git+https://github.com/swils23/gha-explorer gha-explorer
```

From a checkout, the single file still runs directly (it carries inline script metadata):

```bash
./gha_explorer.py            # or: uv run --script gha_explorer.py
```

Run it inside a git checkout whose `origin` is on GitHub and it opens that repository. Otherwise the first launch shows a repo picker listing every repo you have access to; pick one and it starts fetching. Your last choice — plus filters, active tab and sidebar state — is remembered for launches outside a checkout. `s` switches repo at any time.

### Offline use and backups

From a checkout you can use the existing SQLite cache without signing in or contacting GitHub.

```bash
uv run --locked gha-explorer --offline
uv run --locked gha-explorer --backup ~/gha-explorer-snapshot.db
```

Offline mode still saves settings and notes. Press `s` to pick a cached repository or `r` to reload from disk. To open the installed app’s cache from a checkout that has its own database, set `GHA_EXPLORER_HOME` to the installed app’s data directory.

`--backup FILE` includes committed writes from the SQLite write-ahead log. It checks the result, refuses to overwrite a file and leaves the active database path unchanged. The snapshot includes private repository metadata, settings and notes. The login file is separate. To try a restore, set `GHA_EXPLORER_DB` to a working copy of the snapshot and launch with `--offline`.

### Terminal integration

The repository and run timestamps are terminal hyperlinks (OSC 8). The run inspector can also open the run in a browser or send its URL to the terminal clipboard (OSC 52). Clipboard access depends on your terminal settings.

Ghostty, WezTerm and Windows Terminal can show native sync progress (OSC 9;4). Set `--progress always` to opt in on another compatible terminal or `--progress never` to disable it. Automatic detection skips tmux and screen. The Status tab works independently.

### API usage

The top bar separates this session’s REST request attempts from the remaining core quota reported by GitHub. Attempts include retries, redirects, pagination, verification and conditional requests. Browser sign-in exchanges use separate OAuth endpoints. Status shows the last sample’s age, reset countdown, retries, unchanged responses and remaining job allowance. The manual refresh button checks the quota with a conditional request. Automatic checks run when the sample is stale.

GitHub’s quota can include other applications. An authenticated [conditional request](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests) that returns 304 counts as an attempt here and normally costs no primary quota.

Ordinary syncs reserve half of the remaining quota for job requests when first observing a quota window. Each job page and retry draws from that allowance. The queue survives restarts and resumes after reset. Shift+R rechecks the entire history without the local allowance, while still respecting GitHub’s limits.

### Signing in

Credentials are looked up in this order, and you're only asked if none apply:

1. `GH_TOKEN` / `GITHUB_TOKEN` in the environment.
2. The `gh` CLI's login (`gh auth token`), when `gh` is installed and signed in — the default for gh users, so nothing changes for you.
3. The built-in sign-in, saved from a previous launch.
4. Otherwise a sign-in dialog: authorize in your browser with a one-time code (GitHub's device flow, the same mechanism `gh auth login` uses), or paste a personal access token (classic: `repo` scope; fine-grained: *Actions: read* + *Metadata: read*). The token is saved in `auth.json` in the data directory, readable only by you.

Settings → General → **GitHub access** switches between the `gh` login and the built-in sign-in (the `gh` option is disabled, with an explanation, when `gh` isn't available), and has Sign in / Sign out buttons. `gha-explorer --logout` forgets the built-in login from the command line.

### Where data lives

Everything — the runs cache, settings and notes — lives in one SQLite file, `gha-explorer.db`, alongside the log and the saved login (`auth.json`) in a per-user directory: `~/.local/share/gha-explorer` (or `$XDG_DATA_HOME/gha-explorer`; `%LOCALAPPDATA%\gha-explorer` on Windows). Set `GHA_EXPLORER_HOME` to put the directory somewhere else, and `gha-explorer --data-dir` prints the resolved path. A checkout that already has a database next to the script keeps using it, and a `cache.db` from before the first release is renamed on first launch.

Settings → General has a **Database** section: change the file's path (to rename or move it — the current database is copied to the new location if nothing is there yet), or **Reveal in Finder / Explorer**. A custom path is remembered in `paths.json` in the data directory; `GHA_EXPLORER_DB` overrides it.

## Keybindings

| Key | Action |
| --- | --- |
| `q` | Quit |
| `r` | Refresh (incremental sync) |
| `R` | Full rescan (re-walk history back to repo creation) |
| `s` | Switch repo (open picker) |
| `f` | Collapse / expand the filter sidebar (or the `<` / `>` buttons at its foot) |
| `n` | Open the notes manager (add / delete notes) |
| `,` | Open Settings for the current repo (`Esc` / Close to return) |
| `Esc` | Close an open note bubble |
| `1` | Trends tab |
| `2` | Runs tab |
| `/` | Search runs by title, workflow, branch or run ID |
| `Enter` | Focus search results, then inspect the selected run |
| `c` / `o` | Copy the run URL or open GitHub from the inspector |
| `3` | Status tab (sync progress, API rate limit, log) |

## Architecture

The script is a single file (`gha_explorer.py`) — also packaged as the `gha-explorer` console script via `pyproject.toml` — with four layers:

1. **SQLite** stores raw run and job data, pending job requests, sync metadata, notes and settings. Successful writes remove their queue entry in the same transaction.
2. **GitHub REST client** uses `urllib`, follows same-origin pagination, retries transient failures and reads quota headers from responses. Incremental sync overlaps the previous day to catch late completions and conditionally rechecks single-page listings. A full search walks backward from the oldest timestamp when GitHub caps a result set.
3. **Aggregation** applies the repo’s branch, workflow and job settings before computing summaries. Group members contribute a single mean timing per run. Missing members are omitted from their own rolling averages.
4. **Textual and plotext** render the active tab. The time axis uses elapsed days, shared by the plot, annotation markers and drag-to-zoom. Background sync shares counters with the UI through `SyncStats`.

## Development

Run the regression suite with `uv run --locked python -m unittest discover -s tests`. It uses temporary SQLite files, mocked HTTP responses and Textual’s headless pilot. Build locally with `uv build`.

## License

MIT
