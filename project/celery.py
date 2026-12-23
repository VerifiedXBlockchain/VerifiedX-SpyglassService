import logging
import os
import subprocess


from celery import Celery
from celery.signals import beat_init

from project import __name__

from django.conf import settings

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "project.settings")
app = Celery(__name__)
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

app.conf.task_default_queue = "default"


@app.on_after_configure.connect
def setup_periodic_tasks(sender, **kwargs):

    # expires: a catch-up run can hold the blocks worker for hours; drop the
    # ticks that pile up behind it instead of replaying them all afterward.
    # Generous enough that runner/worker clock skew can't expire live ticks.
    sender.add_periodic_task(10, sync_the_blocks.s(), name="Sync Blocks", expires=120)

    # The figures the API serves as stored (api.views, rbx.views).
    sender.add_periodic_task(
        10, refresh_network_metrics.s(), name="Refresh Network Metrics", expires=60
    )
    sender.add_periodic_task(
        30, refresh_circulation.s(), name="Refresh Circulation", expires=60
    )
    sender.add_periodic_task(
        300, refresh_stats.s(), name="Refresh Stats", expires=60
    )
    sender.add_periodic_task(
        60, refresh_cli_version.s(), name="Refresh CLI Version", expires=60
    )

    if settings.IS_DEVNET:
        return

    sender.add_periodic_task(5 * 60, update_cmc_prices.s(), name="Update CMC Prices")
    sender.add_periodic_task(10 * 60, sync_master_nodes.s(), name="Sync Master Nodes")
    sender.add_periodic_task(
        10 * 60, update_vbtc_balances.s(), name="Update VBTC Balances"
    )

    sender.add_periodic_task(
        15 * 60, retry_unindexed_mints.s(), name="Retry Unindexed Mints"
    )
    sender.add_periodic_task(
        10 * 60, expire_stale_withdrawals.s(), name="Expire Stale Withdrawals"
    )

    if settings.HEALTH_CHECK_ENABLED:
        sender.add_periodic_task(3 * 60, health_check.s(), name="Health Check")

    if not settings.MINIMAL_CRON_JOBS:
        sender.add_periodic_task(
            10 * 60, shop_online_crawler.s(False), name="Online Shop Crawler (ALL)"
        )
        sender.add_periodic_task(
            60 * 60, shop_online_crawler.s(True), name="Online Shop Crawler (FAVORED)"
        )

        sender.add_periodic_task(
            5 * 60, crawl_online_shops.s(), name="Crawl Online Shops"
        )


@beat_init.connect
def queue_first_refreshes(**kwargs):
    """Beat waits a full interval before the first run of an entry; the
    stored figures should not wait that long after a deploy. The schedule
    starts whether or not these could be queued."""
    try:
        for task in (refresh_circulation, refresh_stats, refresh_cli_version):
            task.apply_async(expires=60)
    except Exception:
        logging.exception("Queueing the first refreshes failed; the schedule runs them")


@app.task(queue="blocks_queue")
def sync_the_blocks():
    from django.core import management

    management.call_command("sync_blocks")


def _one_at_a_time(task, refresh):
    """Run the refresh unless the previous run of the same task is still
    going. The lock outlives the task's hard time limit, so a run that was
    killed holds the next ones back only that long."""
    from django.core.cache import cache

    key = f"running:{task.name}"
    if not cache.add(key, True, task.time_limit):
        return
    try:
        refresh()
    finally:
        cache.delete(key)


def _with_query_limit(task, refresh):
    """Run the refresh in a transaction whose queries Postgres cancels a
    little before the task's soft time limit, which cannot interrupt a query
    that is running. The setting ends with the transaction."""
    from django.db import connection, transaction

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = %s", [(task.soft_time_limit - 10) * 1000])
        refresh()


@app.task(bind=True, soft_time_limit=8, time_limit=20)
def refresh_network_metrics(self):
    from django.core import management

    _one_at_a_time(self, lambda: management.call_command("sync_network_metrics"))


@app.task(bind=True, soft_time_limit=120, time_limit=150)
def refresh_circulation(self):
    from django.core import management

    from rbx.views import stats_rows_missing

    _one_at_a_time(
        self, lambda: _with_query_limit(self, lambda: management.call_command("sync_circulation"))
    )
    # The stats rows are only in the cache: when it was emptied, they do not
    # wait for their own, longer interval.
    if stats_rows_missing():
        refresh_stats.apply_async(expires=60)


@app.task(bind=True, soft_time_limit=120, time_limit=150)
def refresh_stats(self):
    from rbx.views import refresh_stats_rows

    _one_at_a_time(self, lambda: _with_query_limit(self, refresh_stats_rows))


@app.task(bind=True, soft_time_limit=30, time_limit=45)
def refresh_cli_version(self):
    from api.views import refresh_cli_version

    _one_at_a_time(self, refresh_cli_version)


@app.task(soft_time_limit=60, time_limit=90)
def health_check():
    from django.core import management

    management.call_command("health_check")


@app.task
def fetch_price():
    from django.core import management

    management.call_command("fetch_price")


@app.task
def sync_master_nodes():
    from django.core import management

    management.call_command("sync_master_nodes", "--async")


@app.task
def shop_online_crawler(all: bool = False):
    from django.core import management

    if all:
        management.call_command("shop_online_crawler", "--all")
    else:
        management.call_command("shop_online_crawler")


@app.task
def crawl_online_shops():
    from django.core import management

    management.call_command("crawl_online_shops", "--async")


@app.task
def update_cmc_prices():
    from django.core import management

    management.call_command("fetch_cmc_prices")


@app.task
def retry_unindexed_mints():
    from django.core import management

    management.call_command("retry_unindexed_mints")


@app.task
def expire_stale_withdrawals():
    from django.core import management

    management.call_command("expire_stale_withdrawals")


@app.task(queue="vbtc_queue")
def update_vbtc_balances():
    from django.core import management

    management.call_command("update_vbtc_balances")
