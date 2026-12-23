"""The circulation, metrics and stats routes serve what the beat schedule
stored: no node call and no sum over the transactions in a request."""

import re
from decimal import Decimal
from pathlib import Path
from unittest import mock

import requests
from celery.signals import beat_init
from django.conf import settings
from django.core.cache import cache
from django.db import OperationalError, connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from project import celery as schedule
from rbx.models import Circulation, NetworkMetrics, Transaction
from rbx.tests import make_block, make_tx

FIGURE_ROUTES = (
    "/api/circulation/",
    "/api/circulation/circulating/",
    "/api/circulation/lifetime/",
    "/api/network-metrics/",
    "/vfx/stats/",
)

NODE_METRICS = {
    "BlockDiffAvg": "12.25",
    "BlockLastReceived": "2026-01-02T03:04:05Z",
    "BlockLastDelay": "3",
    "TimeSinceLastBlockSeconds": "7",
    "BlocksAveraged": "144 / 3000",
}


def store_figures(updated_at=None):
    """Rows as a deployed service has them."""
    circulation = Circulation.load()
    circulation.balance = Decimal("199999000.5")
    circulation.lifetime_supply = Decimal("199999000.25")
    circulation.fees_burned_sum = Decimal("999.5")
    circulation.fees_burned = 999
    circulation.total_staked = Decimal("15000")
    circulation.active_master_nodes = 3
    circulation.total_master_nodes = 4
    circulation.total_addresses = 5
    circulation.total_transactions = 6
    circulation.save()
    metrics = NetworkMetrics.load()
    metrics.block_difference_average = Decimal("12.25")
    metrics.block_last_received = "2026-01-02T03:04:05Z"
    metrics.block_last_delay = 3
    metrics.time_since_last_block = 7
    metrics.blocks_averages = "144 / 3000"
    metrics.created_at = updated_at or timezone.now()
    metrics.save()
    if updated_at:
        Circulation.objects.update(updated_at=updated_at)


class PayloadTests(TestCase):
    """The exact bodies."""

    def setUp(self):
        cache.clear()
        cache.set("node-cli-version", "9.0.2", 60)
        store_figures()

    def test_circulation(self):
        response = self.client.get("/api/circulation/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.content.decode(),
            '{"balance":199999000.5,"lifetime_supply":199999000.25,"fees_burned_sum":999.5,'
            '"fees_burned":999,"total_staked":15000.0,"active_master_nodes":3,"total_master_nodes":4,'
            '"total_addresses":5,"total_transactions":6,"cli_version":"9.0.2"}',
        )

    def test_balance_and_lifetime_supply(self):
        balance = self.client.get("/api/circulation/circulating/")
        lifetime = self.client.get("/api/circulation/lifetime/")

        self.assertEqual((balance.status_code, balance.content), (200, b"199999000.5"))
        self.assertEqual((lifetime.status_code, lifetime.content), (200, b"199999000.25"))
        self.assertEqual(balance["Content-Type"], "text/plain")

    def test_network_metrics(self):
        response = self.client.get("/api/network-metrics/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.content.decode(),
            '{"block_difference_average":12.25,"block_last_received":"2026-01-02T03:04:05Z",'
            '"block_last_delay":3,"time_since_last_block":7,"blocks_averages":"144 / 3000",'
            '"vbtc_v2_rewind_hold":null}',
        )


class StoredFigureRouteTests(TestCase):
    """Whatever the age of the stored rows."""

    def setUp(self):
        cache.clear()

    def assert_only_reads(self, *paths):
        with mock.patch("requests.sessions.Session.request", side_effect=AssertionError("node call")) as node:
            with CaptureQueriesContext(connection) as queries:
                for path in paths:
                    self.assertEqual(self.client.get(path).status_code, 200, path)
        node.assert_not_called()
        table = f'FROM "{Transaction._meta.db_table}"'
        summed = [q["sql"] for q in queries if table in q["sql"] and re.search(r"SUM\(|COUNT\(|AVG\(", q["sql"])]
        self.assertEqual(summed, [])

    def test_old_rows_are_served_as_stored(self):
        store_figures(updated_at=timezone.now() - timezone.timedelta(hours=3))

        self.assert_only_reads(*FIGURE_ROUTES)
        self.assertEqual(self.client.get("/api/circulation/").json()["balance"], 199999000.5)
        self.assertEqual(self.client.get("/api/network-metrics/").json()["block_difference_average"], 12.25)

    def test_every_route_answers_before_the_first_refresh(self):
        self.assert_only_reads(*FIGURE_ROUTES)

        circulation = self.client.get("/api/circulation/").json()
        self.assertEqual(
            (circulation["lifetime_supply"], circulation["cli_version"]), (372000000, "5.0.1.xxx-beta")
        )
        self.assertIsNone(self.client.get("/api/network-metrics/").json()["block_last_received"])
        stats = self.client.get("/vfx/stats/")
        self.assertContains(stats, "Live Stats")
        self.assertNotIn("Cache-Control", stats)
        self.assertNotIn("Expires", stats)

    def test_stats_are_the_same_rows_for_every_query_string(self):
        make_tx(make_block(1), "a", Transaction.Type.TX)
        schedule.refresh_stats()

        self.assert_only_reads("/vfx/stats/", "/vfx/stats/?n=1", "/vfx/stats/?n=2")
        first = self.client.get("/vfx/stats/?n=1")
        self.assertEqual(first.content, self.client.get("/vfx/stats/?n=2").content)
        self.assertContains(first, "<td>Total TXs</td>\n        \n        <td>1</td>")
        self.assertIn(f"max-age={settings.CACHE_TIMEOUT_DEFAULT}", first["Cache-Control"])


class RefreshTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_the_first_refresh_fills_the_rows(self):
        make_tx(make_block(1), "a", Transaction.Type.TX)
        with mock.patch("rbx.utils.get_network_metrics", return_value=NODE_METRICS):
            schedule.refresh_network_metrics()
        with mock.patch("api.views.get_cli_version", return_value="9.0.2"):
            schedule.refresh_cli_version()
        schedule.refresh_circulation()

        metrics = self.client.get("/api/network-metrics/").json()
        self.assertEqual((metrics["block_difference_average"], metrics["block_last_delay"]), (12.25, 3))
        circulation = self.client.get("/api/circulation/").json()
        self.assertEqual(
            (circulation["balance"], circulation["total_transactions"], circulation["cli_version"]),
            (200000000, 1, "9.0.2"),
        )

    def test_a_node_that_does_not_answer_leaves_the_stored_figures(self):
        store_figures()
        cache.set("node-cli-version", "9.0.2", 60)
        before = self.client.get("/api/network-metrics/").content
        for failure in (
            {"side_effect": requests.ConnectionError()},
            {"side_effect": requests.ReadTimeout()},
            {"return_value": mock.Mock(status_code=500)},
            {"return_value": mock.Mock(status_code=200, text="", json=lambda: None)},
        ):
            with mock.patch("requests.sessions.Session.request", **failure) as node:
                schedule.refresh_network_metrics()
                schedule.refresh_cli_version()
            self.assertEqual(node.call_count, 2)
            self.assertEqual(self.client.get("/api/network-metrics/").content, before)
            self.assertEqual(self.client.get("/api/circulation/").json()["cli_version"], "9.0.2")

    def test_a_failed_calculation_leaves_the_stored_figures(self):
        store_figures()
        cache.set("stats-rows", [["Total TXs", 6]], 60)
        with mock.patch("rbx.forged_vfx_burn.total_burned", side_effect=RuntimeError):
            self.assertRaises(RuntimeError, schedule.refresh_circulation)
        with mock.patch("rbx.views.Adnr.objects.all", side_effect=RuntimeError):
            self.assertRaises(RuntimeError, schedule.refresh_stats)

        self.assertEqual(self.client.get("/api/circulation/").json()["balance"], 199999000.5)
        self.assertContains(self.client.get("/vfx/stats/"), "<td>6</td>")

    def test_a_run_is_skipped_while_the_previous_one_is_going(self):
        key = f"running:{schedule.refresh_circulation.name}"
        with mock.patch("rbx.management.commands.sync_circulation.sync_circulation") as sync:
            cache.set(key, True, 60)
            schedule.refresh_circulation()
            sync.assert_not_called()

            cache.delete(key)
            schedule.refresh_circulation()
            sync.side_effect = RuntimeError
            self.assertRaises(RuntimeError, schedule.refresh_circulation)
            self.assertEqual(sync.call_count, 2)
        self.assertIsNone(cache.get(key))

    def test_a_run_holds_the_lock_for_the_hard_time_limit(self):
        for task, refresh in (
            (schedule.refresh_network_metrics, "rbx.management.commands.sync_network_metrics.sync_network_metrics"),
            (schedule.refresh_circulation, "rbx.management.commands.sync_circulation.sync_circulation"),
            (schedule.refresh_stats, "rbx.views.refresh_stats_rows"),
            (schedule.refresh_cli_version, "api.views.refresh_cli_version"),
        ):
            key = f"running:{task.name}"
            left = []
            with mock.patch(refresh, side_effect=lambda: left.append(cache.ttl(key))):
                task()
            self.assertEqual(len(left), 1, task.name)
            self.assertGreaterEqual(left[0], task.time_limit - 2)
            self.assertLessEqual(left[0], task.time_limit)
            self.assertEqual(cache.ttl(key), 0)

    def test_missing_stats_rows_are_queued_with_the_circulation(self):
        with mock.patch.object(schedule.refresh_stats, "apply_async") as queue:
            schedule.refresh_circulation()
            queue.assert_called_once_with(expires=60)

            schedule.refresh_stats()
            schedule.refresh_circulation()
            queue.assert_called_once()


class QueryLimitTests(TransactionTestCase):
    SUMS = (
        (schedule.refresh_circulation, "rbx.management.commands.sync_circulation.sync_circulation"),
        (schedule.refresh_stats, "rbx.views.refresh_stats_rows"),
    )

    def setUp(self):
        cache.clear()

    def limit(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT setting::int FROM pg_settings WHERE name = 'statement_timeout'")
            return cursor.fetchone()[0]

    def test_the_sums_have_a_limit_that_ends_with_them(self):
        before = self.limit()
        for task, refresh in self.SUMS:
            seen = []
            with mock.patch(refresh, side_effect=lambda: seen.append(self.limit())):
                task()
            self.assertEqual(seen, [(task.soft_time_limit - 10) * 1000])
            self.assertEqual(self.limit(), before)

            with mock.patch(refresh, side_effect=RuntimeError):
                self.assertRaises(RuntimeError, task)
            self.assertEqual(self.limit(), before)

    def test_a_query_over_the_limit_is_cancelled_and_the_figures_stay(self):
        store_figures()
        before = self.limit()

        def slow():
            Circulation.objects.update(balance=0)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(5)")

        for task, refresh in self.SUMS:
            with mock.patch(refresh, side_effect=slow), mock.patch.object(task, "soft_time_limit", 10.05):
                with self.assertRaisesMessage(OperationalError, "statement timeout"):
                    task()
            self.assertEqual(self.limit(), before)
            self.assertEqual(Circulation.load().balance, Decimal("199999000.5"))
            self.assertIsNone(cache.get(f"running:{task.name}"))


class BeatStartTests(SimpleTestCase):
    TASKS = ("refresh_circulation", "refresh_stats", "refresh_cli_version")

    def start(self, **behaviour):
        patches = [mock.patch.object(getattr(schedule, name), "apply_async", **behaviour) for name in self.TASKS]
        queued = [patch.start() for patch in patches]
        self.addCleanup(lambda: [patch.stop() for patch in patches])
        beat_init.send(sender=None)
        return queued

    def test_the_figures_are_queued_when_beat_starts(self):
        for queue in self.start():
            queue.assert_called_once_with(expires=60)

    def test_a_broker_that_does_not_answer_is_logged(self):
        with self.assertLogs("root", level="ERROR") as logs:
            self.start(side_effect=ConnectionError)
        self.assertIn("first refreshes", logs.output[0])


class ScheduleTests(SimpleTestCase):
    REFRESHES = {
        "Refresh Network Metrics": 10,
        "Refresh Circulation": 30,
        "Refresh Stats": 300,
        "Refresh CLI Version": 60,
    }

    def entries(self):
        sender = mock.Mock()
        schedule.setup_periodic_tasks(sender)
        return {call.kwargs["name"]: call for call in sender.add_periodic_task.call_args_list}

    def test_the_refreshes_run_on_every_network(self):
        for devnet in (True, False):
            with override_settings(IS_DEVNET=devnet):
                entries = self.entries()
            for name, seconds in self.REFRESHES.items():
                self.assertEqual(entries[name].args[0], seconds)

    def test_late_runs_expire_and_long_ones_are_stopped(self):
        entries = self.entries()
        for name in self.REFRESHES:
            task = schedule.app.tasks[entries[name].args[1].task]
            self.assertEqual(entries[name].kwargs["expires"], 60)
            self.assertLess(task.soft_time_limit, task.time_limit)

    def test_a_deployed_worker_consumes_their_queue(self):
        porter = (Path(settings.BASE_DIR) / "porter.yaml").read_text()
        consumed = re.findall(r"--queues=(\S+)", porter)
        entries = self.entries()
        for name in self.REFRESHES:
            task = schedule.app.tasks[entries[name].args[1].task]
            self.assertIn(getattr(task, "queue", None) or schedule.app.conf.task_default_queue, consumed)


class BlockTransactionsTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_lists_the_blocks_own_transactions(self):
        make_tx(make_block(0), "genesis", Transaction.Type.TX)
        make_tx(make_block(7), "seven", Transaction.Type.TX)

        for height, hashes in ((0, ["genesis"]), (7, ["seven"]), (8, []), (99999999999, [])):
            response = self.client.get(f"/api/transaction/block/{height}/")
            self.assertEqual(response.status_code, 200)
            self.assertEqual([row["hash"] for row in response.json()["results"]], hashes)
            self.assertEqual(response.json()["count"], len(hashes))

    def test_block_zero_without_transactions_is_an_empty_page(self):
        response = self.client.get("/api/transaction/block/0/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"count": 0, "page": 1, "num_pages": 1, "results": []})


class CurrentPriceTests(TestCase):
    def test_the_price_call_has_a_timeout(self):
        with mock.patch("api.price.views.requests.get") as get:
            get.return_value.json.return_value = {"price": "0.5"}
            response = self.client.get("/api/price/current/")

        self.assertEqual((response.status_code, response.json()["price"]), (200, 0.5))
        self.assertEqual(get.call_args.kwargs["timeout"], (3, 5))
