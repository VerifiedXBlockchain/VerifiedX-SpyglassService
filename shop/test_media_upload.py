"""Copying a file to the shop wallet over SSH, against a server on this machine."""

import os
import socket
import tempfile
import threading
import time
import warnings
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    import paramiko

from project.utils.safe_fetch import FetchFailed, active_budget, fetch_budget
from shop import media


class _Auth(paramiko.ServerInterface):
    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_SUCCESSFUL

    def get_allowed_auths(self, username):
        return "publickey"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED


class _File(paramiko.SFTPHandle):
    def __init__(self, server, name):
        super().__init__()
        self.server, self.name = server, name

    def write(self, offset, data):
        if self.server.stall:
            self.server.ended.wait(5)
            return paramiko.SFTP_FAILURE
        self.server.files[self.name] = self.server.files.get(self.name, b"") + data
        return paramiko.SFTP_OK


class _Files(paramiko.SFTPServerInterface):
    def __init__(self, auth, server, *args, **kwargs):
        super().__init__(auth, *args, **kwargs)
        self.server = server

    def open(self, path, flags, attr):
        return _File(self.server, path)

    def stat(self, path):
        attributes = paramiko.SFTPAttributes()
        attributes.st_size = len(self.server.files[path])
        return attributes


class ShopHost:
    """An SSH server that keeps what it is sent, stops answering while a file
    is written (`stall`), or never says anything (`silent`)."""

    def __init__(self, stall=False, silent=False):
        self.stall, self.silent = stall, silent
        self.files, self.ended, self.clients = {}, threading.Event(), []
        self._key = paramiko.ECDSAKey.generate()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self.clients.append(connection)
            if self.silent:
                continue
            transport = paramiko.Transport(connection)
            transport.add_server_key(self._key)
            transport.set_subsystem_handler("sftp", paramiko.SFTPServer, _Files, self)
            transport.start_server(server=_Auth())

    def close(self):
        self.ended.set()
        self._listener.close()
        for connection in self.clients:
            connection.close()


class ScpUpFileTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.key = os.path.join(folder.name, "key")
        paramiko.ECDSAKey.generate().write_private_key_file(self.key)
        self.file = os.path.join(folder.name, "a.png")
        with open(self.file, "wb") as file:
            file.write(b"image" * 20000)

    def copy(self, port, seconds=None):
        started = time.monotonic()
        with patch.object(media, "SSH_PORT", port), override_settings(
            RBX_SHOP_WALLET_IP="127.0.0.1", RBX_SHOP_WALLET_USERNAME="u", RBX_WALLET_SSH_KEY_PATH=self.key
        ):
            try:
                if seconds is None:
                    media.scp_up_file(self.file, "/tmp/a.png")
                else:
                    with fetch_budget(seconds):
                        media.scp_up_file(self.file, "/tmp/a.png")
            finally:
                self.elapsed = time.monotonic() - started

    def host(self, **kwargs):
        host = ShopHost(**kwargs)
        self.addCleanup(host.close)
        return host

    def assert_closed(self):
        deadline = time.monotonic() + 2
        while [t for t in threading.enumerate() if isinstance(t, paramiko.Transport) and not t.server_mode]:
            self.assertLess(time.monotonic(), deadline, "a connection was left open")
            time.sleep(0.01)

    def test_copies_the_file_and_closes_the_connection(self):
        host = self.host()
        self.copy(host.port, 5)
        self.assertEqual(host.files, {"/tmp/a.png": b"image" * 20000})
        self.assert_closed()

    def test_works_outside_a_budget(self):
        host = self.host()
        self.copy(host.port)
        self.assertEqual(len(host.files["/tmp/a.png"]), 100000)
        self.assertIsNone(active_budget())

    def test_a_host_that_stops_answering_ends_with_the_budget(self):
        for kwargs in ({"stall": True}, {"silent": True}):
            with self.subTest(kwargs), self.assertRaises(FetchFailed) as caught:
                self.copy(self.host(**kwargs).port, 0.6)
            self.assertEqual(caught.exception.reason, "timeout")
            self.assertLess(self.elapsed, 1.5)
            self.assert_closed()

    def test_a_stalled_copy_outside_a_budget_ends_too(self):
        with patch.object(media, "SSH_ANSWER_TIMEOUT", 0.3), self.assertRaises(OSError):
            self.copy(self.host(stall=True).port)
        self.assertLess(self.elapsed, 2)
        with patch.object(media, "SSH_COPY_TIMEOUT", 0.5), self.assertRaises(FetchFailed):
            self.copy(self.host(silent=True).port)
        self.assertLess(self.elapsed, 1.5)

    def test_a_refused_connection_is_an_error(self):
        with self.assertRaises(ConnectionRefusedError):
            self.copy(1, 5)

    def test_nothing_starts_once_the_time_is_up(self):
        host = self.host()
        with fetch_budget(0.01):
            time.sleep(0.03)
            with patch.object(media, "SSH_PORT", host.port), self.assertRaises(FetchFailed):
                media.scp_up_file(self.file, "/tmp/a.png")
        self.assertEqual(host.clients, [])
