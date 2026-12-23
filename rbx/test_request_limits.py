"""Every wait has a limit, and slow requests leave room for the others."""

import inspect
import io
import itertools
import json
import socket
import threading
import time
from contextlib import ExitStack
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import requests
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import Throttled

from api.media.views import S3_CONFIG
from api.slots import LOOKUP_SLOTS, NODE_SLOTS, SEND_SLOTS, TRANSFER_SLOTS, Slots
from project.utils import safe_fetch
from project.utils.safe_fetch import FetchFailed, fetch_budget, fetch_to_file
from rbx import client
from rbx.models import Transaction, VbtcV2WithdrawalRequest
from rbx.tests import _InlineThread, add_withdrawal, make_block, make_token, make_tx

GUNICORN_TIMEOUT = 30

# Node calls that only Celery workers and commands make.
WORKER_CALLS = {
    "get_info", "get_block", "get_nft", "get_topics", "get_all_shops", "get_shop",
    "get_active_connections", "is_already_connected_to_shop", "clear_pings", "ping_check",
    "connect_to_shop", "get_shop_data", "send_raw_bid",
}
# Runs in a thread of its own, after the request has been answered.
BACKGROUND_CALLS = {"execute_complete_withdrawal"}


def _bid():
    bid = MagicMock(is_processed=False, status=None, amount=Decimal(1), is_buy_now=False)
    bid.listing.collection.shop.is_third_party = False
    return bid


class ClientTimeoutTests(SimpleTestCase):
    ARGUMENTS = {
        "payload": {"Name": "x"},
        "transaction": {"Amount": 1, "Fee": 1},
        "tx": {},
        "height": 1,
        "amount": Decimal(1),
        "signature": "c2ln.key",
    }

    def _timeouts(self, function):
        """The timeout of each request `function` makes, with a node that answers nothing."""
        seen = []

        def send(url, **kwargs):
            seen.append(kwargs.get("timeout"))
            raise requests.ConnectionError("down")

        arguments = [
            _bid() if name == "bid" else self.ARGUMENTS.get(name, "x")
            for name, parameter in inspect.signature(function).parameters.items()
            if parameter.default is parameter.empty and parameter.kind != parameter.VAR_POSITIONAL
        ]
        with ExitStack() as stack:
            for method in ("get", "post"):
                stack.enter_context(patch.object(client.requests, method, side_effect=send))
            stack.enter_context(patch.object(client, "_get_session", return_value=SimpleNamespace(get=send)))
            stack.enter_context(patch.object(client.time, "sleep"))
            stack.enter_context(override_settings(FAUCET_ENABLED=True))
            try:
                function(*arguments)
            except Exception:
                pass
        return seen

    def _node_calls(self):
        for name, function in inspect.getmembers(client, inspect.isfunction):
            if function.__module__ == client.__name__ and not name.startswith("_"):
                timeouts = self._timeouts(function)
                if timeouts:
                    yield name, timeouts

    def test_every_call_has_a_limit(self):
        calls = dict(self._node_calls())
        self.assertGreater(len(calls), 55)
        self.assertLessEqual(WORKER_CALLS | BACKGROUND_CALLS, set(calls))
        for name, timeouts in calls.items():
            for timeout in timeouts:
                with self.subTest(name=name):
                    self.assertIsNotNone(timeout)
                    if name not in WORKER_CALLS | BACKGROUND_CALLS:
                        self.assertLess(sum(timeout) if isinstance(timeout, tuple) else 2 * timeout, GUNICORN_TIMEOUT + 1)

    def test_worker_calls_keep_a_longer_limit(self):
        calls = dict(self._node_calls())
        for name in WORKER_CALLS:
            with self.subTest(name=name):
                self.assertEqual(set(calls[name]), {(5, 30)})
        self.assertEqual(calls["execute_complete_withdrawal"], [180])

    def test_a_bid_without_an_answer_keeps_its_state(self):
        bid = _bid()
        with patch.object(client, "connect_to_shop", return_value=(True, True)), \
                patch.object(client.time, "sleep"), patch.object(client.json, "dumps", return_value="{}"), \
                patch.object(client.requests, "post", side_effect=requests.ReadTimeout("slow")) as post:
            with self.assertRaises(requests.ReadTimeout):
                client.send_raw_bid(bid)
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["timeout"], client.CRAWLER_TIMEOUT)
        self.assertFalse(bid.is_processed)
        bid.save.assert_not_called()

    def test_the_default_gives_way_to_a_callers_own(self):
        with patch.object(client.requests, "get") as get:
            client._http.get("http://node.invalid/a")
            client._http.get("http://node.invalid/a", timeout=7)
        self.assertEqual([call.kwargs["timeout"] for call in get.call_args_list], [client.NODE_TIMEOUT, 7])

    def test_a_mint_ends_within_its_limit_whatever_its_files_took(self):
        for spent, expected in ((0, 25), (12, 13), (20, 5), (40, 5)):
            clock = itertools.chain([100.0], itertools.repeat(100.0 + spent))
            with self.subTest(spent=spent), \
                    patch.object(client, "build_mint_payload", return_value=({}, [])), \
                    patch.object(client, "fetch_budget"), \
                    patch.object(client, "time", SimpleNamespace(monotonic=lambda: next(clock))), \
                    patch.object(client._http, "post", return_value=MagicMock(status_code=500)) as post:
                with self.assertRaises(client.RBXException):
                    client.nft_data({})
                self.assertEqual(post.call_args.kwargs["timeout"], (3, expected))

    def test_a_send_without_an_answer_is_not_called_failed(self):
        with self.assertLogs(level="ERROR"), \
                patch.object(client.requests, "post", side_effect=requests.ReadTimeout("read timed out")):
            sent = client.send_raw_transfer_vbtc_tx({})
            prepared = client.get_raw_transfer_vbtc_tx({})
        self.assertIn(self.UNKNOWN, sent["Message"])
        self.assertTrue(sent["Unreachable"])
        self.assertEqual(prepared, {"Success": False, "Message": "read timed out", "Unreachable": True})

    UNKNOWN = "may still have been sent"

    def _send(self, talk=None):
        port = 1
        if talk:
            server = _Server(talk)
            self.addCleanup(server.close)
            port = server.port
        post = requests.post
        with self.assertLogs(level="ERROR"), \
                patch.object(client, "BASE_URL", f"http://127.0.0.1:{port}"), \
                patch.object(client.requests, "post", lambda url, timeout, **kw: post(url, timeout=0.2, **kw)):
            return client.send_raw_transfer_vbtc_tx({"Hash": "h"})["Message"]

    def test_a_send_that_may_have_arrived_says_so(self):
        def answer(status, body, length=None):
            head = f"HTTP/1.1 {status} X\r\nConnection: close\r\nContent-Length: {length or len(body)}\r\n\r\n"
            return lambda connection: connection.sendall(head.encode() + body) or connection.shutdown(socket.SHUT_RDWR)

        def stall(connection):
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{")
            time.sleep(1)

        for name, talk in {
            "dropped": lambda connection: connection.shutdown(socket.SHUT_RDWR),
            "no answer": lambda connection: time.sleep(1),
            "stalled body": stall,
            "cut body": answer(200, b"{", length=50),
            "bad gateway": answer(502, b"<html>"),
            "gateway timeout": answer(504, b""),
            "not JSON": answer(200, b"<html>"),
            "not an object": answer(200, b'"ok"'),
        }.items():
            with self.subTest(name):
                self.assertIn(self.UNKNOWN, self._send(talk))
        refusal = b'{"Success": false, "Message": "Nonce too low"}'
        self.assertEqual(self._send(answer(200, refusal)), "Nonce too low")
        self.assertEqual(self._send(answer(403, b"")), "HTTP 403")

    def test_a_send_that_never_left_does_not(self):
        self.assertNotIn(self.UNKNOWN, self._send())  # nothing listens on port 1
        with self.assertLogs(level="ERROR"), \
                patch.object(client.requests, "post", side_effect=requests.ConnectTimeout("slow")):
            self.assertEqual(client.send_raw_transfer_vbtc_tx({})["Message"], "slow")

    def test_a_shop_that_does_not_answer_is_not_connected(self):
        with patch.object(client.time, "sleep"), \
                patch.object(client, "is_already_connected_to_shop", return_value=False), \
                patch.object(client, "ping_check", return_value=True), \
                patch.object(client.requests, "get") as get:
            get.side_effect = requests.ReadTimeout("slow")
            self.assertEqual(client.connect_to_shop("vfx://slow", 1, 1), (False, True))
            get.reset_mock()
            get.side_effect = [requests.ReadTimeout("slow"), MagicMock(text="true")]
            self.assertEqual(client.connect_to_shop("vfx://slow"), (True, True))
            self.assertEqual(get.call_count, 2)
            get.side_effect = requests.ConnectionError("down")
            with self.assertRaises(requests.ConnectionError):
                client.connect_to_shop("vfx://slow")


class _Server:
    """A TCP server that hands each connection to `talk` in a thread."""

    def __init__(self, talk):
        self._talk = talk
        self._open = []
        self._listener = socket.create_server(("127.0.0.1", 0), backlog=32)
        self.port = self._listener.getsockname()[1]
        self.requests = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self._open.append(connection)
            threading.Thread(target=self._answer, args=(connection,), daemon=True).start()

    def _answer(self, connection):
        try:
            connection.recv(65536)
            self.requests += 1
            self._talk(connection)
        except OSError:
            pass

    def close(self):
        self._listener.close()
        for connection in self._open:
            connection.close()


def _slowly(head, pieces, pause):
    def talk(connection):
        connection.sendall(head)
        for piece in pieces:
            time.sleep(pause)
            connection.sendall(piece)
        connection.shutdown(socket.SHUT_RDWR)
    return talk


def _never(connection):
    time.sleep(5)


SIZED = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\n"
LONG = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n"
UNSIZED = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"


class _LoopbackTestCase(SimpleTestCase):
    def setUp(self):
        public = safe_fetch.is_public_address
        patcher = patch.object(safe_fetch, "is_public_address", lambda a: a == "127.0.0.1" or public(a))
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, talk):
        server = _Server(talk)
        self.addCleanup(server.close)
        return server


class FetchBudgetTests(_LoopbackTestCase):
    LIMIT = 0.4

    def assert_cut_off(self, url):
        started = time.monotonic()
        with self.assertRaises(FetchFailed) as caught, fetch_budget(self.LIMIT):
            fetch_to_file(url, io.BytesIO())
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertLess(time.monotonic() - started, self.LIMIT + 0.4)

    def test_a_download_is_cut_off_wherever_it_is(self):
        drip = itertools.repeat(b"x", 100)
        cases = {
            "body": _slowly(LONG, drip, 0.05),
            "body without a length": _slowly(UNSIZED, itertools.repeat(b"x", 100), 0.05),
            "headers": _slowly(b"HTTP/1.1 200 OK\r\nX-Pad: ", itertools.repeat(b"x", 100), 0.05),
            "no answer": _never,
        }
        for name, talk in cases.items():
            with self.subTest(name):
                self.assert_cut_off(f"http://127.0.0.1:{self.serve(talk).port}/a.png")

    def test_tls_counts(self):
        def talk(connection):  # a handshake record that never ends
            connection.sendall(b"\x16\x03\x03\x40\x00")
            for _ in range(100):
                time.sleep(0.05)
                connection.sendall(b"\x00")

        self.assert_cut_off(f"https://127.0.0.1:{self.serve(talk).port}/a.png")

    def test_redirects_count(self):
        def talk(connection):
            time.sleep(0.15)
            connection.sendall(b"HTTP/1.1 302 Found\r\nLocation: /b.png\r\nContent-Length: 0\r\n\r\n")

        self.assert_cut_off(f"http://127.0.0.1:{self.serve(talk).port}/a.png")

    def test_looking_up_the_host_counts(self):
        with patch.object(safe_fetch.socket, "getaddrinfo", side_effect=lambda *a, **k: time.sleep(1.5)):
            self.assert_cut_off("http://slow.example/a.png")

    def test_connecting_counts(self):
        class Unanswered(socket.socket):
            def connect(self, address):
                time.sleep(self.gettimeout())
                raise socket.timeout("timed out")

        with patch.object(safe_fetch.socket, "socket", Unanswered):
            self.assert_cut_off("http://127.0.0.1:9/a.png")

    def test_all_files_share_one_limit(self):
        server = self.serve(_slowly(SIZED, [b"12345"], 0.15))
        url = f"http://127.0.0.1:{server.port}/a.png"
        done = 0
        started = time.monotonic()
        with self.assertRaises(FetchFailed) as caught, fetch_budget(self.LIMIT):
            for _ in range(10):
                fetch_to_file(url, io.BytesIO())
                done += 1
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertIn(done, (1, 2))
        self.assertLess(time.monotonic() - started, self.LIMIT + 0.4)

    def test_a_fetch_on_its_own_has_the_limit_too(self):
        server = self.serve(_never)
        started = time.monotonic()
        with patch.object(safe_fetch, "TOTAL_TIMEOUT", 0.2), self.assertRaises(FetchFailed):
            fetch_to_file(f"http://127.0.0.1:{server.port}/a.png", io.BytesIO())
        self.assertLess(time.monotonic() - started, 0.8)

    def test_a_fetch_in_time_is_complete_and_leaves_nothing_behind(self):
        server = self.serve(_slowly(SIZED, [b"12", b"345"], 0.01))
        out = io.BytesIO()
        with fetch_budget(5) as budget:
            self.assertEqual(fetch_to_file(f"http://127.0.0.1:{server.port}/a.png", out), 5)
            self.assertEqual(budget._sockets, [])
        budget._timer.join(1)
        self.assertFalse(budget._timer.is_alive())
        self.assertIsNone(safe_fetch._active.budget)
        self.assertEqual(out.getvalue(), b"12345")

    def test_other_threads_keep_their_own_limit(self):
        server = self.serve(_slowly(SIZED, [b"12345"], 0.3))
        url = f"http://127.0.0.1:{server.port}/a.png"
        results = {}

        def fetch(name, seconds):
            try:
                with fetch_budget(seconds):
                    results[name] = fetch_to_file(url, io.BytesIO())
            except FetchFailed as e:
                results[name] = e.reason

        threads = [threading.Thread(target=fetch, args=a) for a in (("short", 0.1), ("long", 5))]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(results, {"short": "timeout", "long": 5})


class SlotsTests(SimpleTestCase):
    def test_no_more_than_the_limit_at_once_and_all_given_back(self):
        slots, lock = Slots(3), threading.Lock()
        now, most, refused = 0, 0, 0
        start = threading.Barrier(24)

        def work():
            nonlocal now, most, refused
            start.wait()
            for _ in range(20):
                try:
                    with slots:
                        with lock:
                            now += 1
                            most = max(most, now)
                        time.sleep(0.001)
                        with lock:
                            now -= 1
                except Throttled:
                    with lock:
                        refused += 1

        threads = [threading.Thread(target=work) for _ in range(24)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((most, now), (3, 0))
        self.assertGreater(refused, 0)
        with slots, slots, slots:
            with self.assertRaises(Throttled):
                slots.__enter__()

    def test_a_short_queue_waits_and_the_rest_are_refused(self):
        slots, answers = Slots(1, queue=2, wait=5), []

        def work():
            try:
                with slots:
                    answers.append("served")
            except Throttled:
                answers.append("refused")

        threads = [threading.Thread(target=work) for _ in range(6)]
        with slots:
            [t.start() for t in threads]
            deadline = time.monotonic() + 3
            while len(answers) < 4 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(answers, ["refused"] * 4)
        [t.join() for t in threads]
        self.assertEqual(sorted(answers), ["refused"] * 4 + ["served"] * 2)

    def test_a_wait_that_ends_in_vain_gives_its_place_back(self):
        slots = Slots(1, queue=1, wait=0.01)
        with slots:
            for _ in range(4):
                with self.assertRaises(Throttled):
                    slots.__enter__()
        with slots:
            pass

    def test_an_error_gives_the_slot_back(self):
        slots = Slots(1)
        for _ in range(3):
            with self.assertRaises(ValueError), slots:
                raise ValueError
        with slots:
            pass


class BusyViewTests(TestCase):
    SIGNED = {"hash": "h", "signature": "s", "public_key": "p"}
    TRANSACTION = {
        "transaction": {
            "Hash": "h", "ToAddress": "b", "FromAddress": "a", "Amount": 1, "Nonce": 0, "Fee": 1,
            "Timestamp": 1, "TransactionType": 0,
        }
    }
    CEREMONY = {
        key: "x" for key in (
            "ceremony_id", "session_id", "owner_address", "start_signature", "start_timestamp",
            "share_distribution_signature", "share_distribution_timestamp",
        )
    }
    COMPLETE = {key: "x" for key in ("sc_identifier", "withdrawal_request_hash", "owner_address")}
    # The slots, how many there are, and the routes that take one (a body: POST).
    ROUTES = [
        (SEND_SLOTS, 5, [
            ("/api/raw/timestamp/", {}),
            ("/api/raw/nonce/xA/", {}),
            ("/api/raw/fee/", TRANSACTION),
            ("/api/raw/hash/", TRANSACTION),
            ("/api/raw/validate-signature/m/xA/sig/", {}),
            ("/api/auth/sign-token/", {"message": "a" * 32, "address": "xA", "signature": "s"}),
            ("/api/raw/verify/", TRANSACTION),
            ("/api/raw/send/", TRANSACTION),
            ("/api/raw/withdraw-vbtc/", {}),
            ("/api/btc/broadcast/", {"raw_tx_hex": "00"}),
            ("/api/btc/vbtc-v2/ceremony/c1/", None),
            ("/api/btc/vbtc-v2/ceremony/execute/", CEREMONY),
            ("/api/btc/vbtc-v2/create/send/", SIGNED),
            ("/api/btc/vbtc-v2/transfer/send/", SIGNED),
            ("/api/btc/vbtc-v2/withdraw/request/send/", SIGNED),
            ("/api/btc/vbtc-v2/withdraw/complete/tx/send/", SIGNED),
            ("/api/btc/vbtc-v2/withdraw/cancel/send/", SIGNED),
        ]),
        (LOOKUP_SLOTS, 2, [
            ("/api/btc/address/bc1qbusy/", None),
            ("/api/btc/vbtc-compile-data/xA/", None),
            ("/api/btc/vbtc-image-data/", None),
            ("/api/galxe/verify/", {"address": "bc1qbusy"}),
            ("/api/raw/beacon/upload/sc:1/xB/sig/", None),
            ("/api/raw/beacon-assets/sc:1/loc/xA/sig/", None),
            ("/api/btc/vbtc-v2/beacon-upload/sc:1/xB/sig/", None),
        ]),
        (NODE_SLOTS, 3, [
            ("/api/raw/locators/sc:1/", None),
            ("/api/btc/vbtc-v2/ceremony/prepare/", {"owner_address": "xA"}),
            ("/api/btc/vbtc-v2/withdraw/complete/prepare/", COMPLETE),
            ("/api/nft/verify-ownership/", {"signature": "s"}),
        ]),
    ]
    MINT = {"Name": "x", "SmartContractAsset": {"Name": "a.png", "Location": "http://127.0.0.1:9/a.png"}}

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        no_wait = patch.object(SEND_SLOTS, "_wait", 0)
        no_wait.start()
        self.addCleanup(no_wait.stop)

    def fill(self, slots, count):
        stack = ExitStack()
        self.addCleanup(stack.close)
        for _ in range(count):
            stack.enter_context(slots)

    def assert_busy(self, response):
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 0)
        self.assertEqual(set(response.json()), {"detail"})

    def _post(self, url, body=None):
        return self.client.post(url, body or {}, content_type="application/json")

    def test_node_routes_answer_429_when_their_slots_are_taken(self):
        for slots, size, routes in self.ROUTES:
            stack = ExitStack()
            for _ in range(size):
                stack.enter_context(slots)
            with stack, patch.object(client.requests, "get") as get, patch.object(client.requests, "post") as post:
                for url, body in routes:
                    with self.subTest(url):
                        self.assert_busy(self.client.get(url) if body is None else self._post(url, body))
            get.assert_not_called()
            post.assert_not_called()

    def test_each_kind_leaves_the_others_alone(self):
        self.client.raise_request_exception = False
        for full, size, _ in self.ROUTES + [(TRANSFER_SLOTS, 2, [])]:
            stack = ExitStack()
            for _ in range(size):
                stack.enter_context(full)
            answer = MagicMock(status_code=200, text="", json=lambda: {"Success": False, "Message": "no"})
            with stack, patch.object(client.requests, "get", return_value=answer), \
                    patch.object(client.requests, "post", return_value=answer):
                for slots, _, routes in self.ROUTES:
                    for url, body in routes if slots is not full else ():
                        with self.subTest(url):
                            response = self.client.get(url) if body is None else self._post(url, body)
                            self.assertNotEqual(response.status_code, 429)

    def test_transfers_leave_node_routes_alone(self):
        self.fill(TRANSFER_SLOTS, 2)
        self.assert_busy(self._post("/api/raw/smart-contract-data/", self.MINT))
        with patch.object(client.requests, "post", return_value=MagicMock(status_code=200, json=lambda: {"Result": "Success"})):
            self.assertEqual(self._post("/api/raw/send/", self.TRANSACTION).status_code, 200)

    def test_a_watched_vault_answers_with_its_stored_figure_when_busy(self):
        make_token(sc_identifier="sc:busy")
        self.fill(NODE_SLOTS, 3)
        with patch.object(client.requests, "get") as get, \
                patch("rbx.models.VbtcV2Token.is_watched", new_callable=PropertyMock, return_value=True):
            self.assertEqual(self.client.get("/api/btc/vbtc-v2/detail/sc:busy/").status_code, 200)
        get.assert_not_called()

    def test_workers_do_not_need_a_slot(self):
        self.fill(NODE_SLOTS, 3)
        with patch.object(client.requests, "get", return_value=MagicMock(status_code=200, json=lambda: {"a": 1})):
            self.assertEqual(client.get_topics(), {"a": 1})

    def test_slots_come_back_after_an_error(self):
        for _ in range(6):
            with patch.object(client.requests, "get", side_effect=requests.ReadTimeout("slow")), \
                    self.assertLogs(level="ERROR"):
                self.client.raise_request_exception = False
                self.assertEqual(self.client.get("/api/btc/vbtc-compile-data/xA/").status_code, 500)
            with patch.object(client, "scp_up_url", side_effect=FetchFailed("timeout", "slow")):
                response = self._post("/api/raw/smart-contract-data/", self.MINT)
                self.assertEqual((response.status_code, response.json()["reason"]), (500, "timeout"))

    @override_settings(AWS_ACCESS_KEY="a", AWS_SECRET_KEY="b", AWS_BUCKET_NFT_ASSETS="bucket")
    def test_uploads_share_the_transfer_slots(self):
        upload = lambda: self.client.post("/api/media/", {"file": SimpleUploadedFile("a.png", b"png")})
        with patch("api.media.views.boto3.session.Session") as session:
            s3 = session.return_value.client
            self.assertEqual(upload().status_code, 200)
            self.fill(TRANSFER_SLOTS, 2)
            self.assert_busy(upload())
        s3.return_value.upload_fileobj.assert_called_once()
        self.assertIs(s3.call_args.kwargs["config"], S3_CONFIG)
        attempts = S3_CONFIG.retries["total_max_attempts"]
        self.assertLess(attempts * (S3_CONFIG.connect_timeout + S3_CONFIG.read_timeout), GUNICORN_TIMEOUT)


class SignedWithdrawalJobTests(TestCase):
    """A finished signing reaches the wallet even when the cache does not take it."""

    URL = "/api/btc/vbtc-v2/withdraw/complete/"
    PAYLOAD = {
        "sc_identifier": "sc:signed", "withdrawal_request_hash": "w-req", "owner_address": "O",
        "session_id": "s", "start_signature": "s", "start_timestamp": 1,
        "share_distribution_signature": "s", "share_distribution_timestamp": 1,
        "amount": "0.0001", "btc_destination": "bc1p",
    }
    RESULT = {
        "Success": True, "SignedBTCTxHex": "0200", "SmartContractUID": "sc:signed", "WithdrawalRequestHash": "w-req",
    }
    COMPLETE = {
        "success": True, "status": "complete", "signed_btc_tx_hex": "0200",
        "sc_identifier": "sc:signed", "withdrawal_request_hash": "w-req",
    }
    PENDING = {"success": True, "status": "pending"}

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.withdrawal = add_withdrawal(
            make_token(sc_identifier="sc:signed"),
            make_tx(make_block(height=1000), "w-req", Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST),
            "O", "0.0001", VbtcV2WithdrawalRequest.Status.REQUESTED,
        )

    def _execute(self, failures=0, result=RESULT):
        """Run a job to its end, with a cache that refuses its first `failures` results.

        Returns the job id, what the cache was asked to store and the pauses between."""
        stored, real = [], cache.set

        def store(key, value, ttl):
            status = json.loads(value)["status"]
            if status != "pending":
                stored.append(status)
                if len(stored) <= failures:
                    raise ConnectionError("cache down")
            return real(key, value, ttl)

        with patch("api.btc.views.threading.Thread", _InlineThread), patch("api.btc.views.connection"), \
                patch("api.btc.views.execute_complete_withdrawal", return_value=result), \
                patch("api.btc.views._cache", SimpleNamespace(set=store)), \
                patch("api.btc.views.time.sleep") as sleep:
            response = self.client.post(f"{self.URL}execute/", self.PAYLOAD, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        return response.json()["job_id"], stored, sleep.call_count

    def _status(self, job_id):
        response = self.client.get(f"{self.URL}status/{job_id}/")
        return response.status_code, response.json()

    def test_a_result_the_cache_refuses_once_is_stored_again(self):
        with self.assertLogs(level="WARNING"):
            job_id, stored, pauses = self._execute(failures=1)
        self.assertEqual((stored, pauses), (["complete", "complete"], 1))
        VbtcV2WithdrawalRequest.objects.update(signed_btc_tx_hex="")
        self.assertEqual(self._status(job_id), (200, self.COMPLETE))

    def test_a_result_the_cache_never_takes_comes_from_the_withdrawal(self):
        with self.assertLogs(level="ERROR") as logs:
            job_id, stored, pauses = self._execute(failures=1000)
        self.assertEqual((set(stored), pauses), ({"complete"}, len(stored) - 1))
        self.assertIn("could not be stored", logs.output[-1])
        self.assertEqual(self._status(job_id), (200, self.COMPLETE))

    def test_a_signing_from_before_the_job_is_not_its_result(self):
        self.withdrawal.signed_btc_tx_hex = "0100"
        self.withdrawal.signed_at = timezone.now()
        self.withdrawal.save()
        with self.assertLogs(level="ERROR"):
            job_id, _, _ = self._execute(failures=1000, result={"Success": False, "Message": "no"})
        self.assertEqual(self._status(job_id), (200, self.PENDING))

    def test_a_pending_job_without_a_start_time_stays_pending(self):
        cache.set("frost_job:old", json.dumps({"status": "pending"}), 60)
        self.assertEqual(self._status("old"), (200, self.PENDING))

    def test_a_failed_signing_answers_as_before(self):
        with self.assertLogs(level="ERROR"):
            job_id, stored, _ = self._execute(result={"Success": False, "Message": "no"})
        status, body = self._status(job_id)
        self.assertEqual((stored, status, body["status"], body["message"]), (["failed"], 500, "failed", "no"))


class CompileDataTests(TestCase):
    URL = "/api/btc/vbtc-compile-data/xA/"

    def _get(self, answer):
        with patch.object(client.requests, "get", return_value=MagicMock(json=lambda: answer)) as get:
            return self.client.get(self.URL), get

    def test_a_refusal_is_asked_once_and_answers_as_before(self):
        started = time.monotonic()
        response, get = self._get({"Success": False})
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"error": "could not resolve data after 5 attempts"})

    def test_an_answer_is_unchanged(self):
        response, _ = self._get(
            {"Success": True, "SmartContractUID": "sc:1", "DepositAddress": "bc1", "ProofJson": "p"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"SmartContractUID": "sc:1", "DepositAddress": "bc1", "PublicKeyProofs": "p"}
        )


class SilentNodeTests(_LoopbackTestCase, TestCase):
    """A node that takes the connection and never answers."""

    def test_views_give_up_in_time(self):
        node = f"http://127.0.0.1:{self.serve(_never).port}"
        real = {"get": requests.get, "post": requests.post}

        def hurried(method):
            # A hundredth of each limit, so the test does not wait for it.
            return lambda url, timeout, **kwargs: real[method](
                url, timeout=(timeout[0], timeout[1] / 100), **kwargs
            )

        self.client.raise_request_exception = False
        signed = BusyViewTests.SIGNED
        with patch.object(client, "BASE_URL", node), patch.object(client, "SHOP_BASE_URL", node), \
                patch.object(client.requests, "get", side_effect=hurried("get")), \
                patch.object(client.requests, "post", side_effect=hurried("post")), \
                self.assertLogs(level="ERROR"):
            for method, url, body in (
                ("get", "/api/btc/vbtc-compile-data/xA/", None),
                ("get", "/api/btc/vbtc-image-data/", None),
                ("get", "/api/raw/locators/sc:1/", None),
                ("post", "/api/raw/timestamp/", {}),
                ("post", "/api/raw/smart-contract-data/", {"Name": "x"}),
                ("post", "/api/btc/vbtc-v2/transfer/send/", signed),
            ):
                with self.subTest(url):
                    started = time.monotonic()
                    kwargs = {"content_type": "application/json"} if body is not None else {}
                    response = getattr(self.client, method)(url, body, **kwargs)
                    self.assertEqual(response.status_code, 500)
                    self.assertLess(time.monotonic() - started, 1)
