"""Spyglass changes for the CLI 8.0 remediation release (Aaron's report 3)."""

from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from project.utils.url import join_url
from rbx import client


class ShopWalletApiTokenTests(TestCase):
    """The shop wallet node is a team node and needs its own apitoken."""

    @override_settings(RBX_WALLET_API_TOKEN="wallet", RBX_SHOP_WALLET_API_TOKEN="shop")
    def test_shop_node_gets_the_shop_token(self):
        url = join_url(client.SHOP_BASE_URL, "txapi/txv1/GetSCMintDeployData/")
        self.assertEqual(client._node_headers(url), {"apitoken": "shop"})

    @override_settings(RBX_WALLET_API_TOKEN="wallet", RBX_SHOP_WALLET_API_TOKEN="shop")
    def test_wallet_keeps_the_wallet_token(self):
        self.assertEqual(
            client._node_headers(join_url(client.BASE_URL, "api/V1/SendBlock/1")),
            {"apitoken": "wallet"},
        )

    @override_settings(RBX_WALLET_API_TOKEN="wallet", RBX_SHOP_WALLET_API_TOKEN="")
    def test_empty_shop_token_sends_no_header_to_the_shop(self):
        url = join_url(client.SHOP_BASE_URL, "scapi/scv1/VerifyOwnership/sig")
        self.assertEqual(client._node_headers(url), {})

    @override_settings(RBX_SHOP_WALLET_API_TOKEN="shop")
    def test_shop_request_carries_the_header(self):
        url = join_url(client.SHOP_BASE_URL, "scapi/scV1/GetLastKnownLocators/sc")
        with patch.object(client.requests, "get") as get:
            client._http.get(url)
        get.assert_called_once_with(url, headers={"apitoken": "shop"}, timeout=client.NODE_TIMEOUT)


class RawTransactionFeeDecimalsTests(TestCase):
    """The CLI refuses a whole-number Fee written without decimals (NEW-23)."""

    def _posted_body(self, send, transaction):
        response = MagicMock(status_code=200)
        response.json.return_value = {"Result": "Success"}
        with patch.object(client._http, "post", return_value=response) as post:
            send(transaction)
        return post.call_args.kwargs["data"].decode("utf-8")

    def test_whole_number_fee_is_sent_with_a_decimal_point(self):
        for send in (client.tx_get_hash, client.tx_verify, client.tx_send):
            with self.subTest(send=send.__name__):
                body = self._posted_body(send, '{"Amount": 5, "Fee": 1, "Nonce": 3}')
                self.assertEqual(body, '{"Amount": 5.0, "Fee": 1.0, "Nonce": 3}')

    def test_fractional_and_zero_fees_keep_their_spelling(self):
        body = self._posted_body(client.tx_send, '{"Amount": 0, "Fee": 0.00000602}')
        self.assertEqual(body, '{"Amount": 0.0, "Fee": 0.00000602}')
        body = self._posted_body(client.tx_send, '{"Amount":0,"Fee":0}')
        self.assertEqual(body, '{"Amount":0.0,"Fee":0.0}')

    def test_transaction_without_a_fee_is_left_alone(self):
        body = self._posted_body(client.tx_verify, '{"Amount": 2}')
        self.assertEqual(body, '{"Amount": 2.0}')

    def test_only_the_top_level_amount_and_fee_change(self):
        transaction = '{"Data": {"Amount": 1, "Fee": 2, "n": [3]}, "Fee" : 4 , "Amount":1e2, "Nonce": 5}'
        body = self._posted_body(client.tx_get_hash, transaction)
        self.assertEqual(body, '{"Data": {"Amount": 1, "Fee": 2, "n": [3]}, "Fee" : 4.0 , "Amount":1e2, "Nonce": 5}')

    def test_the_fee_route_sends_whole_numbers_as_written(self):
        body = self._posted_body(client.tx_get_fee, '{"Amount": 5, "Nonce": 3}')
        self.assertEqual(body, '{"Amount": 5, "Nonce": 3}')


class AssetFileNameValidationTests(TestCase):
    """Asset names must be plain file names before minting (VX-04, NEW-03)."""

    def _post(self, payload):
        from rest_framework.test import APIRequestFactory

        from api.raw.views import SmartContractDataView

        request = APIRequestFactory().post("/raw/smart-contract-data/", payload, format="json")
        return SmartContractDataView.as_view()(request)

    def _payload(self, primary="image.png", multi=("extra.png",), phase="evolve.png"):
        return {
            "SmartContractAsset": {"Name": primary, "Location": "default"},
            "Features": [
                {
                    "FeatureName": 2,
                    "FeatureFeatures": [
                        {"FileName": name, "Location": "default"} for name in multi
                    ],
                },
                {
                    "FeatureName": 0,
                    "FeatureFeatures": [
                        {"SmartContractAsset": {"Name": phase, "Location": "default"}}
                    ],
                },
            ],
        }

    def test_node_rule(self):
        for name in ("image.png", "my file (1).jpeg", "a.b.c", "日本.png"):
            with self.subTest(name=name):
                self.assertTrue(client.is_safe_asset_file_name(name))
        for name in (
            "dir/image.png", "dir\\image.png", "C:image.png", "..png", "a..b",
            "bad\x00.png", "tab\t.png", "del\x7f.png", "image.png ", "image.",
        ):
            with self.subTest(name=name):
                self.assertFalse(client.is_safe_asset_file_name(name))

    def test_each_asset_slot_is_checked_and_named_in_a_400(self):
        cases = (
            self._payload(primary="../image.png"),
            self._payload(multi=("ok.png", "sub/extra.png")),
            self._payload(phase="evolve.png."),
        )
        bad_names = ("../image.png", "sub/extra.png", "evolve.png.")
        for payload, bad_name in zip(cases, bad_names):
            with self.subTest(bad_name=bad_name), \
                    patch.object(client._http, "post") as post, \
                    patch.object(client, "scp_up_url") as scp:
                response = self._post(payload)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data["file_name"], bad_name)
            self.assertIn(bad_name, response.data["error"])
            post.assert_not_called()
            scp.assert_not_called()

    def test_plain_names_reach_the_node(self):
        node_response = MagicMock(status_code=200, text="[]")
        node_response.json.return_value = [{"ContractUID": "sc:new"}]
        with patch.object(client._http, "post", return_value=node_response) as post:
            response = self._post(self._payload())
        self.assertEqual(response.status_code, 200)
        self.assertIn("txapi/txv1/GetSCMintDeployData", post.call_args.args[0])


class MintContractUidTests(AssetFileNameValidationTests):
    """A mint must leave its contract UID to the node.

    The node names the asset folder after a caller's SmartContractUID without
    checking it; spyglass-2 was entered on 2026-12-06 with a UID that walked
    the asset copy into /home/ubuntu/.ssh.
    """

    def test_a_named_uid_is_refused_before_any_upload(self):
        payload = self._payload()
        payload["SmartContractAsset"]["Location"] = "https://example.com/ak.txt"
        cases = [
            ("SmartContractUID", "../../../../../home/ubuntu/.ssh"),
            ("SmartContractUID", "../../../../tmp"),
            ("SmartContractUID", "abc123:1796590203"),
            ("smartcontractuid", "../../../../../home/ubuntu/.ssh"),
            ("SMARTCONTRACTUID", "../../../../tmp"),
        ]
        for key, uid in cases:
            payload = self._payload()
            payload["SmartContractAsset"]["Location"] = "https://example.com/ak.txt"
            payload[key] = uid
            with self.subTest(key=key, uid=uid), \
                    patch.object(client._http, "post") as post, \
                    patch.object(client, "scp_up_url") as scp, \
                    self.assertLogs("api.raw.views", level="WARNING"):
                response = self._post(payload)
            self.assertEqual(response.status_code, 400)
            post.assert_not_called()
            scp.assert_not_called()

    def test_absent_empty_or_placeholder_uid_reaches_the_node(self):
        for i, uid in enumerate((None, "", client.PLACEHOLDER_CONTRACT_UID)):
            node_response = MagicMock(status_code=200, text="[]")
            node_response.json.return_value = [{"ContractUID": f"sc:new{i}"}]
            payload = self._payload()
            if uid is not None:
                payload["SmartContractUID"] = uid
            with self.subTest(uid=uid), \
                    patch.object(client._http, "post", return_value=node_response) as post:
                response = self._post(payload)
            self.assertEqual(response.status_code, 200)
            post.assert_called_once()
