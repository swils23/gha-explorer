"""Regression tests. Never use a developer's local database or GitHub credentials."""

import asyncio
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

HOME = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {"GHA_EXPLORER_HOME": HOME.name, "GHA_EXPLORER_DB": ""}):
    import gha_explorer as g

REPO = "demo/project"
URL = g.GITHUB_API + "/user"


def raw(i):
    return dict(
        databaseId=i,
        headBranch="main",
        workflowName="Test [ci]",
        workflowId=1,
        displayTitle=f"change {i}",
        createdAt=f"2026-09-01T00:00:{i:02d}Z",
    )


def job(name="test [linux]"):
    return dict(
        name=name,
        started_at="2026-09-01T00:01:01Z",
        completed_at="2026-09-01T00:02:01Z",
        conclusion="success",
        steps=[],
    )


def headers(left=24, offset=1000):
    return {
        "X-RateLimit-Limit": "60",
        "X-RateLimit-Remaining": str(left),
        "X-RateLimit-Reset": str(int(time.time()) + offset),
        "X-RateLimit-Used": str(60 - left),
    }


def error(status, **extra):
    return urllib.error.HTTPError(URL, status, "error", headers() | extra, io.BytesIO(b"{}"))


def response(data, **extra):
    stream = io.BytesIO(json.dumps(data).encode())
    stream.headers = headers() | extra
    return stream


class Isolated:
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.enterContext(
            patch.multiple(
                g,
                CACHE_DB=self.path / "cache.db",
                PATHS_FILE=self.path / "paths.json",
                AUTH_FILE=self.path / "auth.json",
                STATS=g.SyncStats(),
                AUTH=g.AuthState(),
                _db_local=threading.local(),
                _workflow_names={},
            )
        )
        self.client = self.enterContext(
            patch.object(g._api_client, "open", side_effect=AssertionError("Network"))
        )
        self.addCleanup(lambda: g._cache_conn().close())


class Database(Isolated, unittest.TestCase):
    def test_snapshot_includes_wal_and_notes_and_cannot_overwrite(self):
        g.cache_put_jobs(REPO, 1, raw(1), [job()])
        g.notes_add(REPO, datetime.now(timezone.utc), "Migration")
        dest = self.path / "snapshot.db"
        g.backup_database(dest)
        with closing(sqlite3.connect(dest.as_uri() + "?immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("select text from notes").fetchone(), ("Migration",))
            self.assertEqual(db.execute("select count(*) from run_jobs").fetchone(), (1,))
        with self.assertRaises(FileExistsError):
            g.backup_database(dest)
        self.assertFalse(g.PATHS_FILE.exists())

    def test_reject_unrelated_database_before_switch(self):
        path = self.path / "other.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute("create table other(value)")
        old = g.CACHE_DB
        with self.assertRaises(sqlite3.DatabaseError):
            g.switch_db(path)
        self.assertEqual(g.CACHE_DB, old)
        self.assertFalse(g.PATHS_FILE.exists())

    def test_malformed_row_does_not_break_dashboard(self):
        db = g._cache_conn()
        with db:
            db.execute("insert into run_jobs values (1, ?, 'bad', '[]', '')", (REPO,))
        self.assertEqual(g.cache_load_all(REPO), [])
        self.assertEqual(g.cache_summary(REPO)["oldest"], "")

    def test_private_login_replacement(self):
        g.save_token("old")
        with patch.object(Path, "replace", side_effect=OSError("busy")), self.assertRaises(OSError):
            g.save_token("new")
        self.assertEqual(g._read_auth_file()["token"], "old")
        if os.name == "posix":
            self.assertEqual(g.AUTH_FILE.stat().st_mode & 0o777, 0o600)


class GitHub(Isolated, unittest.TestCase):
    def test_retry_and_conditional_probe_count_actual_requests(self):
        self.client.side_effect = [error(503), response({"login": "sam"}, ETag='"v1"'), error(304)]
        with patch.object(g, "_sleep_unless_stopped"):
            g.probe_api_budget()
            g.probe_api_budget()
            g.probe_api_budget()
        self.assertEqual(g.STATS.api_calls, 3)
        self.assertEqual(g.STATS.api_unchanged, 1)
        self.assertEqual(g.STATS.api_errors, 1)
        self.assertEqual(self.client.call_args.args[0].get_header("If-none-match"), '"v1"')

    def test_origin_checked_before_following_redirect_or_pagination(self):
        bad = "https://example.org/user"
        self.client.side_effect = [error(302, Location=bad), response([{}], Link=f'<{bad}>; rel="next"')]
        with self.assertRaises(g.GitHubAPIError):
            g.api_get("user")
        with self.assertRaises(g.GitHubAPIError):
            g.api_get_all("user/repos")
        self.assertEqual(self.client.call_count, 2)

    def test_same_origin_redirect_and_retry_counted(self):
        self.client.side_effect = [error(301, Location="/new"), error(502), response({"login": "sam"})]
        with patch.object(g, "_sleep_unless_stopped"):
            self.assertEqual(g.verify_token("temporary"), "sam")
        self.assertEqual(g.STATS.api_calls, 3)
        self.assertEqual(g.STATS.api_retries, 1)

    def test_conditional_listing_reuses_only_same_complete_window(self):
        payload = {"workflow_runs": [{"id": 1, "name": "CI", "created_at": raw(1)["createdAt"]}]}
        self.client.side_effect = [response(payload, ETag='"v1"'), error(304), response(payload)]
        first = g.fetch_run_list_complete(REPO, since_date="2026-08-01", report_progress=True)
        second = g.fetch_run_list_complete(REPO, since_date="2026-08-01", report_progress=True)
        self.assertEqual(first, second)
        self.assertEqual(self.client.call_args.args[0].get_header("If-none-match"), '"v1"')
        g.fetch_run_list_complete(REPO, since_date="2026-08-02", report_progress=True)
        self.assertFalse(self.client.call_args.args[0].has_header("If-none-match"))

    def test_partial_page_is_never_cached(self):
        self.client.side_effect = [response({"jobs": [job()], "total_count": 2})]
        with self.assertRaises(g.GitHubAPIError):
            g._fetch_and_build(REPO, raw(1))
        self.assertFalse(g.cache_load_all(REPO))

    def test_account_change_invalidates_quota(self):
        g.AUTH.set_login("first", "env")
        g._note_rate_limit_headers(headers(5), token="first")
        self.assertEqual(g.STATS.rate_limit["remaining"], 5)
        g.AUTH.set_login("new", "saved login")
        g._note_rate_limit_headers(headers(2), token="first")
        self.assertIsNone(g.STATS.rate_limit)

    def test_out_of_order_headers_and_reset(self):
        with patch.object(g.time, "time", return_value=100):
            for remaining in (30, 27, 29):
                g._note_rate_limit_headers(headers(remaining))
            self.assertEqual(g.STATS.rate_limit["used"], 33)
        with patch.object(g.time, "time", return_value=1101):
            self.assertIsNone(g.rate_limit_view(g.STATS.snapshot()))
            g._note_rate_limit_headers(headers(58))
            self.assertEqual(g.STATS.rate_limit["remaining"], 58)

    def test_bad_reset_does_not_loop(self):
        self.client.side_effect = error(403, **{"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "invalid"})
        with self.assertRaises(g.RateLimitError):
            g.api_get("user")
        self.assertEqual(self.client.call_count, 1)

    def test_busy_day_overlaps_second_and_deduplicates(self):
        with (
            patch.object(g, "RUN_LIST_LIMIT", 3),
            patch.object(
                g, "fetch_run_list", side_effect=[[raw(4), raw(3), raw(2)], [raw(2), raw(1)]]
            ) as fetch,
        ):
            runs = g.fetch_run_list_complete(REPO)
        self.assertEqual(fetch.call_args.args[2], raw(2)["createdAt"])
        self.assertEqual([r["databaseId"] for r in runs], [4, 3, 2, 1])

    def test_malformed_and_repeated_pages_fail_closed(self):
        self.client.side_effect = [response({}), response([{}], Link=f'<{URL}>; rel="next"')]
        with self.assertRaises(g.GitHubAPIError):
            g.api_get_all("user", list_key="jobs")
        with self.assertRaises(g.GitHubAPIError):
            g.api_get_all("user")

    def test_parallel_allowance_is_charged_once_per_attempt(self):
        g._note_rate_limit_headers(headers(10))
        g._set_details_budget(False)
        self.client.side_effect = lambda *args, **kw: response({"jobs": [job()]})

        def attempt(i):
            try:
                g.fetch_run_jobs(REPO, i)
                return 1
            except g.DetailDeferred:
                return 0
            finally:
                g.close_cache()

        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sum(pool.map(attempt, range(15))), 5)
        self.assertEqual(g.STATS.api_calls, 5)
        g._set_details_budget(False)
        self.assertEqual(g.STATS.detail_budget_left, 0)

    def test_pagination_budget_exhaustion_and_resume(self):
        g._note_rate_limit_headers(headers(2))
        next_page = f"{g.GITHUB_API}/repos/{REPO}/actions/runs/2/jobs?page=2"
        self.client.side_effect = [response({"jobs": [job()]}, Link=f'<{next_page}>; rel="next"')]
        with patch.object(g, "fetch_run_list_complete", return_value=[raw(2), raw(1)]):
            self.assertEqual(g.fetch_incremental(REPO), [])
        self.assertEqual(g.STATS.api_calls, 1)
        self.assertEqual(len(g.pending_runs(REPO)), 2)
        self.assertFalse(g.meta_get_backfill_complete(REPO))
        g.STATS.reset_for_sync()
        g._note_rate_limit_headers(headers(40, offset=2000))
        self.client.side_effect = lambda *a, **kw: response({"jobs": [job()]})
        with (
            patch.object(g, "fetch_run_list_complete", return_value=[]) as listing,
            patch.object(g, "fetch_repo_created_at", return_value=None),
        ):
            self.assertEqual(len(g.fetch_incremental(REPO)), 2)
            self.assertIsNotNone(listing.call_args_list[0].kwargs["since_date"])
        self.assertEqual(g.pending_runs(REPO), [])

    def test_failed_job_retries_only_missing_run(self):
        self.client.side_effect = [error(404)]
        with patch.object(g, "fetch_run_list_complete", return_value=[raw(1)]):
            self.assertFalse(g.fetch_incremental(REPO))
        self.assertEqual(g.STATS.phase, "error")
        self.assertEqual(g.pending_runs(REPO), [raw(1)])

    def test_force_rescan_find_short_gap_and_reuse_cache(self):
        for i in (1, 3):
            g.cache_put_jobs(REPO, i, raw(i), [job()])
        self.client.side_effect = [response({"jobs": [job()]})]
        with patch.object(g, "fetch_run_list_complete", return_value=[raw(3), raw(2), raw(1)]) as fetch:
            runs = g.fetch_incremental(REPO, force_backfill=True)
        self.assertIsNone(fetch.call_args.kwargs["since_date"])
        self.assertEqual([r.run_id for r in runs], [1, 2, 3])
        self.assertEqual(self.client.call_count, 1)


class Terminal(Isolated, unittest.IsolatedAsyncioTestCase):
    async def test_filter_controls_at_80_columns(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("NO_COLOR", None)
        for i in range(1, 7):
            run = raw(i) | {"headBranch": "main" if i < 3 else "develop", "workflowName": f"CI {i}"}
            g.cache_put_jobs(REPO, i, run, [job(f"Build {i}")])
        app = g.GHAExplorerApp(initial_repo=REPO, offline=True, theme_name="ansi-light")
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause(0.25)
            sidebar = app.query_one("#trends FilterSidebar")
            branches = sidebar.query_one(".branch-select")
            toggle = sidebar.query_one(".y-from-zero")
            self.assertEqual(sidebar.max_scroll_y, 0)
            self.assertEqual(sidebar.query_one(".time-range-bar").size.height, 3)
            self.assertEqual(branches.highlighted, 0)
            self.assertIn("[ ] Start Y-axis at zero", toggle.render().plain)
            self.assertTrue(branches.render_line(0).text.startswith("[✓] develop"))
            self.assertTrue(await pilot.click(branches, offset=(1, 0)))
            await pilot.pause()
            self.assertEqual(app._selected_branches, {"main"})
            self.assertEqual(len(app._plot_run_dates), 2)
            self.assertTrue(branches.render_line(0).text.startswith("[ ] develop"))
            self.assertEqual(branches.render_line(0).text.index("4"), branches.render_line(1).text.index("2"))
            await pilot.press("space")
            self.assertEqual(app._selected_branches, {"main", "develop"})
            await pilot.click(toggle)
            await pilot.pause()
            self.assertTrue(app._y_from_zero)
            self.assertIn("[✓]", toggle.render().plain)
            app._apply_custom_range(g.date(2026, 9, 1), g.date(2026, 10, 1))
            await pilot.pause()
            for theme in ("ansi-light", "ansi-dark", "gha-lavender"):
                app.theme = theme
                await pilot.pause()
                lines = [line.text for line in app.screen._compositor.render_strips()]
                self.assertTrue(any("2026-09-01 → 2026-10-01" in line for line in lines))
                self.assertTrue(any("[✓] Start Y-axis at zero" in line for line in lines))
                self.assertFalse(any("▐X▌" in line for line in lines))
            await pilot.press("2")
            await pilot.pause()
            self.assertTrue(app.query_one("#runs-tab .y-from-zero").value)
        self.client.assert_not_called()

    async def test_overlapping_chart_notes_keep_their_click_targets(self):
        for i in (1, 2, 3):
            g.cache_put_jobs(REPO, i, raw(i) | {"createdAt": f"2026-09-0{i}T12:00:00Z"}, [job()])
        ids = [g.notes_add(REPO, datetime(2026, 9, day, hour, tzinfo=timezone.utc), str(hour))
               for day, hour in [(2, 0), (2, 0), (3, 0)]]
        app = g.GHAExplorerApp(initial_repo=REPO, offline=True)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause(0.25)
            chart = app.query_one("#trends-body")._parts[0]
            markers = [(i, chart.get_style_at_offset(app.console, i).meta["note"])
                       for i, char in enumerate(chart.plain) if char == g.NOTE_MARKER]
            self.assertCountEqual([note_id for _, note_id in markers], ids)
            for index, note_id in markers:
                prefix = chart.plain[:index]
                x, y = len(prefix.split("\n")[-1]) + 1, prefix.count("\n")
                await pilot.click("#trends-body", offset=(x, y))
                await pilot.pause()
                self.assertEqual(app.query_one(g.NoteBubble).note.id, note_id)
                await pilot.press("escape")

    def test_step_bars_keep_labels_counts_and_values_together(self):
        app = g.GHAExplorerApp(initial_repo=REPO, offline=True)
        rows = [(32.1, "Install Node Packages", 1234), (9.7, "Lint Javascript", 41),
                (6.4, "Test 日本語 " * 6, 5)]
        for width in (32, 47, 80, 110):
            chart = g.duration_bars(rows, width, app.palette, steps=True)
            lines = chart.split("\n")
            self.assertEqual(len(lines), 4)
            self.assertTrue(all(line.cell_len == width for line in lines))
            self.assertTrue(lines[1].plain.endswith("32.1s  1,234"))
            if width >= 80:
                self.assertIn("Install Node Packages", lines[1].plain)

    def test_group_legend_wraps_before_drag_geometry_is_measured(self):
        palette = g.GHAExplorerApp(initial_repo=REPO, offline=True).palette

        def plot(chart):
            chart.title("Group members")
            for index in range(5):
                chart.plot([0, 1], [index, index + 1], palette.series[index], f"Test group {index}")

        chart = g.render_plot(plot, 47, 12, palette)
        geom = g.chart_geometry(chart)
        self.assertGreater(geom.top, 2)
        self.assertTrue(all(line.cell_len <= 47 for line in chart.split("\n")))
        for index in range(5):
            self.assertIn(f"Test group {index}", chart.plain)

    async def test_ansi_picker_keeps_controls_visible_in_monochrome(self):
        self.enterContext(patch.dict(os.environ, {"NO_COLOR": "1"}))
        for i in range(1, 5):
            g.cache_put_jobs(REPO, i, raw(i), [job()])
        app = g.GHAExplorerApp(initial_repo=REPO, offline=True)
        async with app.run_test(size=(110, 46)) as pilot:
            await pilot.pause(0.25)
            app.search_themes()
            await pilot.pause()
            await pilot.press(*"ansi-light", "enter")
            await pilot.pause(0.25)
            self.assertEqual(app.theme, "ansi-light")
            for theme in ("ansi-light", "ansi-dark"):
                app.theme = theme
                await pilot.pause()
                # Check the final styles after Textual applies its line filters.
                lines = app.screen._compositor.render_strips()
                for label in ("GHA EXPLORER", "Trends", "WORKFLOW", "Add note"):
                    style = next(seg.style for line in lines for seg in line if label in seg.text)
                    self.assertNotEqual(style.color, style.bgcolor, (theme, label))
            self.assertTrue(app.no_color)
        self.client.assert_not_called()

    async def test_theme_switch_recolors_plot_without_reloading(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("NO_COLOR", None)
        for i in range(1, 5):
            g.cache_put_jobs(REPO, i, raw(i), [job()])
        app = g.GHAExplorerApp(initial_repo=REPO, offline=True)
        async with app.run_test(size=(110, 46)) as pilot:
            await pilot.pause(0.25)
            for theme in ("ansi-light", "ansi-dark", "nord", "gha-lavender"):
                app.theme = theme
                await pilot.pause()
                self.assertEqual(app.native_ansi_color, app.current_theme.ansi)
                chart = app.query_one("#trends-body")._parts[0]
                style = chart.get_style_at_offset(app.console, chart.plain.index("duration"))
                self.assertEqual(style.color.get_truecolor(app.ansi_theme), app.palette.series[0])
                self.assertEqual(style.color.number is not None, app.native_ansi_color)
                self.assertNotEqual(app.palette.series[0], app.palette.series[1])
                self.assertEqual(len(app._plot_run_dates), 4)
        self.client.assert_not_called()

    def test_progress_states(self):
        self.assertEqual(g.progress_sequence(None), "\x1b]9;4;0;0\x1b\\")
        self.assertIn(";3;0", g.progress_sequence({"total": 0}))
        self.assertIn(";1;50", g.progress_sequence({"done": 2, "total": 4}))
        self.assertIn(";4;0", g.progress_sequence({"rate_limit_wait_until": 1}))

    async def test_online_refresh_updates_header_and_reuses_jobs(self):
        self.client.side_effect = [
            response(
                {
                    "workflow_runs": [
                        {"id": 1, "name": "CI", "created_at": raw(1)["createdAt"], "head_branch": "main"}
                    ]
                }
            ),
            response({"jobs": [job()]}, **headers(23)),
            response({"workflow_runs": []}, **headers(22)),
        ]
        g.AUTH.set_login("test", "env")
        self.enterContext(patch.object(g, "resolve_token"))
        self.enterContext(patch.object(g, "probe_api_budget"))
        app = g.GHAExplorerApp(initial_repo=REPO)
        async with app.run_test(size=(120, 36)) as pilot:
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
            await pilot.pause(0.35)
            self.assertEqual(len(app.runs), 1)
            self.assertIn("23/60", str(app.query_one("#api-counter").content))
            await pilot.press("r")
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
            await pilot.pause(0.35)
            self.assertIn("22/60", str(app.query_one("#api-counter").content))
            self.assertIn("3 requests", str(app.query_one("#api-counter").content))
            self.assertEqual(len(app.runs), 1)
        self.assertEqual(self.client.call_count, 3)

    async def test_offline_resize_search_details_and_navigation(self):
        for i in range(1, 5):
            g.cache_put_jobs(REPO, i, raw(i), [job()])
        app = g.GHAExplorerApp(initial_repo=REPO, offline=True)
        async with app.run_test(size=(115, 35)) as pilot:
            await pilot.pause(0.25)
            self.assertEqual(len(app._plot_run_dates), 4)
            self.assertTrue(app.query_one("#trends-body")._charts)
            await pilot.resize_terminal(80, 24)
            await pilot.pause(0.25)
            self.assertEqual(app.query_one("#trends").size.width, 80)
            await pilot.press("slash", "3")
            await pilot.pause(0.25)
            self.assertEqual([r.run_id for r in app._displayed_runs], [3])
            await pilot.press("enter", "enter")
            self.assertIsInstance(app.screen, g.RunScreen)
            await pilot.press("c")
            self.assertEqual(app.clipboard, "https://github.com/demo/project/actions/runs/3")
            await pilot.press("escape", "3", "1", "comma")
            self.assertIsInstance(app.screen, g.SettingsScreen)
            await pilot.press("escape", "n")
            self.assertIsInstance(app.screen, g.NotesScreen)
            await pilot.press("escape")
        self.client.assert_not_called()
