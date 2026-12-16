"""The node's name lookups (rbx.client.resolve_name, resolve_address_name):
how Core's answers are read, and that a node which does not answer is an
error, never "no name"."""

import json
from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase

from rbx import client
from rbx.exceptions import RBXException


def answer(status=200, body=None, text=None):
    response = MagicMock(status_code=status)
    if text is not None:
        response.json.side_effect = json.JSONDecodeError("not json", text, 0)
    else:
        response.json.return_value = body
    return response


def node(*responses, error=None):
    session = MagicMock()
    session.get.side_effect = error or list(responses)
    return patch("rbx.client._get_session", return_value=session), session


class ResolveNameTests(SimpleTestCase):
    def test_core_answers_its_json_as_a_string_body(self):
        body = json.dumps({"Success": True, "Message": "ADNR Resolved", "Address": "xOwner"})
        patcher, session = node(answer(body=body))
        with patcher:
            self.assertEqual(client.resolve_name("alice.vfx"), "xOwner")
        self.assertTrue(session.get.call_args.args[0].endswith("api/V2/ResolveAdnr/alice.vfx"))

    def test_a_json_object_body_reads_the_same(self):
        patcher, _ = node(answer(body={"Success": True, "Address": "tb1qowner"}))
        with patcher:
            self.assertEqual(client.resolve_name("bob.btc"), "tb1qowner")

    def test_no_such_name_is_none(self):
        patcher, _ = node(answer(body=json.dumps({"Success": False, "Message": "ADNR Could not be resolved for VFX"})))
        with patcher:
            self.assertIsNone(client.resolve_name("nobody.vfx"))

    def test_the_name_is_quoted_into_the_path(self):
        patcher, session = node(answer(body={"Success": False}))
        with patcher:
            client.resolve_name("a/b c.vfx")
        self.assertTrue(session.get.call_args.args[0].endswith("api/V2/ResolveAdnr/a%2Fb%20c.vfx"))

    def test_a_node_that_does_not_answer_raises(self):
        cases = [
            ("refused", node(error=requests.ConnectionError("refused"))[0]),
            ("status", node(answer(status=503, body={}))[0]),
            ("not json", node(answer(text="<html>"))[0]),
            ("not an object", node(answer(body=json.dumps(["x"])))[0]),
        ]
        for label, patcher in cases:
            with self.subTest(label), patcher:
                with self.assertRaises(RBXException):
                    client.resolve_name("alice.vfx")


class ResolveAddressNameTests(SimpleTestCase):
    def test_the_name_an_address_holds(self):
        patcher, session = node(answer(body=json.dumps({"Success": True, "Message": "Address Resolved", "Adnr": "alice.vfx"})))
        with patcher:
            self.assertEqual(client.resolve_address_name("xOwner", "rbx"), "alice.vfx")
        self.assertTrue(session.get.call_args.args[0].endswith("api/V2/ResolveAddressAdnr/xOwner/rbx"))

    def test_an_address_with_no_name_is_none(self):
        patcher, _ = node(answer(body=json.dumps({"Success": False, "Message": "Address Could not be resolved for BTC"})))
        with patcher:
            self.assertIsNone(client.resolve_address_name("tb1qnone", "btc"))

    def test_a_node_that_does_not_answer_raises(self):
        patcher, _ = node(error=requests.Timeout("slow"))
        with patcher, self.assertRaises(RBXException):
            client.resolve_address_name("xOwner", "rbx")
