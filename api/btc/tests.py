from unittest import mock

import requests

from django.test import TestCase, override_settings
from django.core.cache import cache

from rbx.models import VbtcV2Token
from rbx.tests import make_token


class VbtcV2DetailViewTests(TestCase):
    def test_serves_the_indexed_balance_without_a_provider_call(self):
        make_token(owner="OWNER", global_balance="0.5", sc_identifier="sc:1")

        with mock.patch("btc.btc_client.BtcClient.get_balance") as get_balance:
            response = self.client.get("/api/btc/vbtc-v2/detail/sc:1/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["sc_identifier"], "sc:1")
        self.assertEqual(float(response.json()["global_balance"]), 0.5)
        get_balance.assert_not_called()

    def test_unknown_token_is_404(self):
        response = self.client.get("/api/btc/vbtc-v2/detail/missing:1/")

        self.assertEqual(response.status_code, 404)


class VbtcV2WithdrawRequestMultiPrepareViewTests(TestCase):
    URL = "/api/btc/vbtc-v2/withdraw/multi/prepare/"

    def _body(self, **overrides):
        body = {
            "requestor_address": "xREQ",
            "btc_address": "tb1qdest",
            "total_amount": 0.00007,
            "fee_rate": 3,
            "inputs": [
                {"sc_identifier": "sc:big", "amount": 0.00005},
                {"sc_identifier": "sc:small", "amount": 0.00002},
            ],
        }
        body.update(overrides)
        return body

    def test_forwards_the_wallets_inputs_to_core(self):
        core_answer = {"Success": True, "Hash": "abc", "IsMultiContract": True, "BitcoinTransactions": 2}
        with mock.patch(
            "api.btc.views.get_raw_request_withdrawal_multi_tx", return_value=core_answer
        ) as prepare:
            response = self.client.post(self.URL, self._body(), content_type="application/json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"success": True, "Hash": "abc", "IsMultiContract": True, "BitcoinTransactions": 2},
        )
        prepare.assert_called_once_with(
            {
                "RequestorAddress": "xREQ",
                "BTCAddress": "tb1qdest",
                "TotalAmount": 0.00007,
                "FeeRate": 3,
                "Inputs": [
                    {"SCUID": "sc:big", "Amount": 0.00005},
                    {"SCUID": "sc:small", "Amount": 0.00002},
                ],
            }
        )

    def test_passes_cores_refusal_through(self):
        refusal = {"Success": False, "Message": "Withdrawal share from contract sc:small: below the fee floor"}
        with mock.patch("api.btc.views.get_raw_request_withdrawal_multi_tx", return_value=refusal):
            response = self.client.post(self.URL, self._body(), content_type="application/json")

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["message"], refusal["Message"])

    def test_without_inputs_core_allocates(self):
        body = self._body(unique_id="u-1")
        del body["inputs"]
        with mock.patch(
            "api.btc.views.get_raw_request_withdrawal_multi_tx", return_value={"Success": True, "Hash": "abc"}
        ) as prepare:
            response = self.client.post(self.URL, body, content_type="application/json")

        self.assertEqual(response.status_code, 200)
        prepare.assert_called_once_with(
            {
                "RequestorAddress": "xREQ",
                "BTCAddress": "tb1qdest",
                "TotalAmount": 0.00007,
                "FeeRate": 3,
                "UniqueId": "u-1",
            }
        )

    def test_requires_every_field(self):
        for field in ["requestor_address", "btc_address", "total_amount", "fee_rate"]:
            body = self._body()
            del body[field]
            with mock.patch("api.btc.views.get_raw_request_withdrawal_multi_tx") as prepare:
                response = self.client.post(self.URL, body, content_type="application/json")

            self.assertEqual(response.status_code, 400, field)
            self.assertEqual(response.json()["message"], f"{field} required")
            prepare.assert_not_called()

    def test_refuses_malformed_inputs_without_asking_core(self):
        for inputs in [
            "sc:big",
            [],
            [{"sc_identifier": "sc:big"}],
            [{"amount": 0.1}],
            ["sc:big"],
            [{"sc_identifier": ["sc:big"], "amount": 0.00005}],
            [{"sc_identifier": {"id": "sc:big"}, "amount": 0.00005}],
            [{"sc_identifier": "  ", "amount": 0.00005}],
            [{"sc_identifier": "sc:big", "amount": {"value": 0.00005}}],
            [{"sc_identifier": "sc:big", "amount": "0.00005"}],
            [{"sc_identifier": "sc:big", "amount": True}],
            [{"sc_identifier": "sc:big", "amount": 0}],
            [{"sc_identifier": "sc:big", "amount": -0.1}],
            [{"sc_identifier": "sc:big", "amount": 10**400}],
            [{"sc_identifier": "sc:big", "amount": 0.1}, {"sc_identifier": "sc:small", "amount": [0.1]}],
        ]:
            with mock.patch("api.btc.views.get_raw_request_withdrawal_multi_tx") as prepare:
                response = self.client.post(
                    self.URL, self._body(inputs=inputs), content_type="application/json"
                )

            self.assertEqual(response.status_code, 400, inputs)
            prepare.assert_not_called()


def _esplora(routes):
    """A requests.get stand-in that answers Esplora paths from `routes`."""

    def get(url, timeout=None, **kwargs):
        for suffix, (status, body) in routes.items():
            if url.endswith(suffix):
                response = mock.MagicMock()
                response.status_code = status
                response.text = str(body)
                response.json.return_value = body
                if status >= 400:
                    import requests

                    response.raise_for_status.side_effect = requests.HTTPError(str(status))
                return response
        raise AssertionError(f"unexpected url {url}")

    return get


ADDRESS_STATS = {"chain_stats": {"funded_txo_sum": 150000, "spent_txo_sum": 50000, "tx_count": 2}}
TXS = [
    {
        "txid": "t2",
        "status": {"confirmed": True, "block_time": 1730000100},
        "fee": 141,
        "vin": [{"prevout": {"scriptpubkey_address": "addr", "value": 50141}}],
        "vout": [{"scriptpubkey_address": "other", "value": 50000}],
    },
    {
        "txid": "t1",
        "status": {"confirmed": True, "block_time": 1730000000},
        "fee": 200,
        "vin": [{"prevout": {"scriptpubkey_address": "src", "value": 150200}}],
        "vout": [{"scriptpubkey_address": "addr", "value": 150000}],
    },
]
UTXOS = [{"txid": "t1", "vout": 0, "value": 100000, "status": {"confirmed": True, "block_height": 5, "block_time": 1730000000}}]


class BtcAddressViewTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()

    @override_settings(ENVIRONMENT="testnet", BTC_TESTNET_ESPLORA_URL="https://signet.example/api")
    def test_testnet_reads_the_signet_esplora(self):
        routes = {
            "signet.example/api/address/tb1qaddr": (200, ADDRESS_STATS),
            "signet.example/api/address/tb1qaddr/txs/chain": (200, TXS),
            "signet.example/api/address/tb1qaddr/utxo": (200, UTXOS),
        }
        with mock.patch("btc.client.requests.get", side_effect=_esplora(routes)):
            response = self.client.get("/api/btc/address/tb1qaddr/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["balance"], "0.001")
        self.assertEqual(body["transactions"]["total"], 2)
        first = body["transactions"]["results"][0]
        self.assertEqual(first["hash"], "t2")
        self.assertEqual(first["timestamp"], 1730000100)
        self.assertEqual(first["fee"], "0.00000141")
        self.assertEqual(first["senders"], [{"address": "addr", "amount": "0.00050141"}])
        self.assertEqual(body["utxos"]["total"], 1)
        self.assertEqual(body["utxos"]["results"][0]["transaction_id"], "t1")
        self.assertEqual(body["utxos"]["results"][0]["amount"], "0.001")

    @override_settings(ENVIRONMENT="mainnet")
    def test_mainnet_falls_back_to_the_next_esplora(self):
        routes = {
            "mempool.space/api/address/bc1qaddr": (502, {}),
            "blockstream.info/api/address/bc1qaddr": (200, ADDRESS_STATS),
            "blockstream.info/api/address/bc1qaddr/txs/chain": (200, TXS),
            "blockstream.info/api/address/bc1qaddr/utxo": (200, UTXOS),
        }
        with mock.patch("btc.client.requests.get", side_effect=_esplora(routes)):
            response = self.client.get("/api/btc/address/bc1qaddr/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["transactions"]["total"], 2)

    @override_settings(ENVIRONMENT="mainnet")
    def test_every_provider_down_is_503(self):
        routes = {
            "mempool.space/api/address/bc1qdown": (502, {}),
            "blockstream.info/api/address/bc1qdown": (500, {}),
        }
        with mock.patch("btc.client.requests.get", side_effect=_esplora(routes)):
            response = self.client.get("/api/btc/address/bc1qdown/")

        self.assertEqual(response.status_code, 503)
        self.assertIn("message", response.json())

    @override_settings(ENVIRONMENT="mainnet")
    def test_an_address_the_provider_refuses_is_400(self):
        routes = {"mempool.space/api/address/notanaddress": (400, "Invalid Bitcoin address")}
        with mock.patch("btc.client.requests.get", side_effect=_esplora(routes)):
            response = self.client.get("/api/btc/address/notanaddress/")

        self.assertEqual(response.status_code, 400)

    @override_settings(ENVIRONMENT="mainnet")
    def test_a_refused_utxo_list_leaves_the_rest_of_the_answer(self):
        routes = {
            "mempool.space/api/address/bc1qbusy": (200, ADDRESS_STATS),
            "mempool.space/api/address/bc1qbusy/txs/chain": (200, TXS),
            "mempool.space/api/address/bc1qbusy/utxo": (400, "Too many unspent transaction outputs (>500)."),
        }
        with mock.patch("btc.client.requests.get", side_effect=_esplora(routes)):
            response = self.client.get("/api/btc/address/bc1qbusy/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["utxos"], {"total": None, "results": []})
        self.assertEqual(response.json()["balance"], "0.001")

    @override_settings(ENVIRONMENT="mainnet")
    def test_an_offset_past_the_cap_is_400_without_a_provider_call(self):
        with mock.patch("btc.client.requests.get") as get:
            response = self.client.get("/api/btc/address/bc1qaddr/", {"offset": 150})
            negative = self.client.get("/api/btc/address/bc1qaddr/", {"offset": -1})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(negative.status_code, 400)
        get.assert_not_called()

    @override_settings(ENVIRONMENT="testnet", BTC_TESTNET_ESPLORA_URL="https://signet.example/api")
    def test_an_offset_walks_the_history_pages(self):
        def tx(i):
            return {"txid": f"t{i:03d}", "status": {"block_time": i}, "fee": 1, "vin": [], "vout": []}

        history = [tx(i) for i in range(120)]

        def get(url, timeout=None, **kwargs):
            response = mock.MagicMock()
            response.status_code = 200
            if url.endswith("/address/tb1qbig"):
                response.json.return_value = {"chain_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0, "tx_count": 120}}
            elif url.endswith("/utxo"):
                response.json.return_value = []
            else:
                after = url.rsplit("/txs/chain", 1)[1].lstrip("/")
                start = 0 if not after else int(after[1:]) + 1
                response.json.return_value = history[start: start + 25]
            return response

        with mock.patch("btc.client.requests.get", side_effect=get):
            response = self.client.get("/api/btc/address/tb1qbig/", {"offset": 100})

        hashes = [row["hash"] for row in response.json()["transactions"]["results"]]
        self.assertEqual(hashes, [f"t{i:03d}" for i in range(100, 120)])

    @override_settings(ENVIRONMENT="mainnet")
    def test_a_lookup_past_its_time_budget_is_503_without_the_fallback(self):
        clock = iter([0.0, 0.0, 0.0, 19.5, 19.5, 19.5])
        routes = {
            "mempool.space/api/address/bc1qslow": (200, ADDRESS_STATS),
            "mempool.space/api/address/bc1qslow/txs/chain": (200, TXS),
        }
        with mock.patch("btc.client.time.monotonic", side_effect=lambda: next(clock)), \
                mock.patch("btc.client.requests.get", side_effect=_esplora(routes)) as get:
            response = self.client.get("/api/btc/address/bc1qslow/")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(get.call_count, 1)
        self.assertTrue(all("blockstream" not in c.args[0] for c in get.call_args_list))


class VbtcV2CeremonyStatusViewTests(TestCase):
    URL = "/api/btc/vbtc-v2/ceremony/abc/"

    def test_unknown_ceremony_is_404(self):
        with mock.patch(
            "api.btc.views.get_vbtc_v2_ceremony_status",
            return_value={"Success": False, "Message": "Ceremony not found"},
        ):
            response = self.client.get(self.URL)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["message"], "Ceremony not found")

    def test_node_unreachable_is_503(self):
        with mock.patch(
            "api.btc.views.get_vbtc_v2_ceremony_status",
            return_value={"Success": False, "Message": "timed out", "Unreachable": True},
        ):
            response = self.client.get(self.URL)

        self.assertEqual(response.status_code, 503)

    def test_known_ceremony_is_200(self):
        with mock.patch(
            "api.btc.views.get_vbtc_v2_ceremony_status",
            return_value={"Success": True, "Status": "Completed", "ProgressPercentage": 100},
        ):
            response = self.client.get(self.URL)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "Completed")


class VbtcV2WalletViewTests(TestCase):
    FULL_NFT_KEYS = {
        "identifier",
        "name",
        "description",
        "minter_address",
        "owner_address",
        "minter_name",
        "smart_contract_data",
        "primary_asset_name",
        "primary_asset_size",
        "minted_at",
        "mint_transaction",
        "burn_transaction",
        "is_burned",
        "data",
        "asset_urls",
        "is_listed",
    }
    WALLET_NFT_KEYS = {"identifier", "name", "minted_at", "mint_transaction"}

    def setUp(self):
        make_token(owner="xOWNER", sc_identifier="sc:1")
        make_token(owner="xOWNER", sc_identifier="sc:2")

    def _routes(self):
        return [
            ("/api/btc/vbtc-v2/", lambda body: body["results"]),
            ("/api/btc/vbtc-v2/xOWNER/", lambda body: body["results"]),
            ("/api/btc/vbtc-v2/detail/sc:1/", lambda body: [body]),
        ]

    def test_without_the_param_every_route_keeps_the_full_nft(self):
        for url, rows in self._routes():
            with self.subTest(url=url):
                body = self.client.get(url).json()
                for row in rows(body):
                    self.assertEqual(set(row["nft"]), self.FULL_NFT_KEYS)

    def test_an_unknown_view_value_keeps_the_full_shape(self):
        full = self.client.get("/api/btc/vbtc-v2/xOWNER/").json()
        other = self.client.get("/api/btc/vbtc-v2/xOWNER/?view=explorer").json()

        self.assertEqual(other, full)

    def test_wallet_view_slims_only_the_nft(self):
        for url, rows in self._routes():
            with self.subTest(url=url):
                full_rows = rows(self.client.get(url).json())
                wallet_rows = rows(self.client.get(f"{url}?view=wallet").json())
                self.assertEqual(len(wallet_rows), len(full_rows))
                for full, wallet in zip(full_rows, wallet_rows):
                    self.assertEqual(set(wallet["nft"]), self.WALLET_NFT_KEYS)
                    self.assertEqual(
                        wallet["nft"], {key: full["nft"][key] for key in self.WALLET_NFT_KEYS}
                    )
                    self.assertEqual(
                        {k: v for k, v in wallet.items() if k != "nft"},
                        {k: v for k, v in full.items() if k != "nft"},
                    )

    def test_list_all_is_unpaginated_without_page_or_limit(self):
        body = self.client.get("/api/btc/vbtc-v2/").json()

        self.assertEqual(set(body), {"results"})
        self.assertEqual(len(body["results"]), 2)

    def test_list_all_ignores_page_and_limit_without_the_wallet_view(self):
        # The explorer app sends ?page= today and reads every vault from it.
        full = self.client.get("/api/btc/vbtc-v2/").json()
        for query in ("?page=1", "?page=2", "?limit=1", "?page=2&limit=1", "?view=explorer&limit=1"):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(f"/api/btc/vbtc-v2/{query}").json(), full)

    def test_wallet_pages_keep_vaults_with_one_mint_time_apart(self):
        same_time = VbtcV2Token.objects.first().created_at
        for i in range(3, 8):
            make_token(owner="xOWNER", sc_identifier=f"sc:{i}")
        VbtcV2Token.objects.update(created_at=same_time)

        seen = []
        for page in (1, 2, 3, 4):
            body = self.client.get(f"/api/btc/vbtc-v2/?view=wallet&limit=2&page={page}").json()
            seen += [row["sc_identifier"] for row in body["results"]]

        self.assertEqual(sorted(seen), sorted(VbtcV2Token.objects.values_list("sc_identifier", flat=True)))

    def test_list_all_pages_when_asked(self):
        first = self.client.get("/api/btc/vbtc-v2/?limit=1&view=wallet").json()
        second = self.client.get("/api/btc/vbtc-v2/?limit=1&page=2&view=wallet").json()

        self.assertEqual(set(first), {"count", "page", "num_pages", "results"})
        self.assertEqual((first["count"], first["page"], first["num_pages"]), (2, 1, 2))
        self.assertEqual(len(first["results"]), 1)
        self.assertEqual(second["page"], 2)
        self.assertEqual(set(second["results"][0]["nft"]), self.WALLET_NFT_KEYS)
        self.assertNotEqual(
            first["results"][0]["sc_identifier"], second["results"][0]["sc_identifier"]
        )


class VbtcV2NodeMessageTests(TestCase):
    """A node refusal keeps its 500 and every field it had, and adds the
    node's reason as node_message; an unreachable node gives null there."""

    TRANSFER = {"sc_identifier": "sc:1", "from_address": "xA", "to_address": "xB", "amount": 0.001}
    SIGNED = {"hash": "h", "signature": "s", "public_key": "p"}
    ROUTES = [
        ("/api/btc/vbtc-v2/transfer/prepare/", TRANSFER),
        ("/api/btc/vbtc-v2/transfer/send/", SIGNED),
        ("/api/btc/vbtc-v2/withdraw/request/send/", SIGNED),
        ("/api/btc/vbtc-v2/withdraw/cancel/send/", SIGNED),
    ]

    def node_answers(self, body=None, error=None):
        response = mock.MagicMock(ok=True, status_code=200)
        response.json.return_value = body
        return mock.patch("rbx.client._http.post", return_value=response, side_effect=error)

    def test_a_refusal_adds_the_node_reason(self):
        refusal = {"Success": False, "Message": "Insufficient vBTC balance"}
        for url, body in self.ROUTES:
            with self.subTest(url=url):
                with self.assertLogs(level="ERROR"), self.node_answers(refusal):
                    response = self.client.post(url, body, content_type="application/json")
                self.assertEqual(response.status_code, 500)
                self.assertEqual(
                    response.json(),
                    {
                        "success": False,
                        "message": "Insufficient vBTC balance",
                        "raw": refusal,
                        "node_message": "Insufficient vBTC balance",
                    },
                )

    def test_an_unreachable_node_has_no_node_message(self):
        with self.assertLogs(level="ERROR"), self.node_answers(error=requests.ConnectTimeout("slow")):
            response = self.client.post(
                "/api/btc/vbtc-v2/transfer/send/", self.SIGNED, content_type="application/json"
            )

        self.assertEqual(response.status_code, 500)
        body = response.json()
        self.assertEqual(body["message"], "slow")
        self.assertTrue(body["raw"]["Unreachable"])
        self.assertIsNone(body["node_message"])

    def test_success_is_unchanged(self):
        with self.node_answers({"Success": True, "Hash": "abc"}):
            response = self.client.post(
                "/api/btc/vbtc-v2/transfer/send/", self.SIGNED, content_type="application/json"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"success": True, "Hash": "abc"})

    def test_ceremony_prepare_refusal_adds_the_node_reason(self):
        refusal = {"Success": False, "Message": "Not enough validators"}
        with mock.patch("api.btc.views.prepare_vbtc_v2_ceremony", return_value=refusal):
            response = self.client.post(
                "/api/btc/vbtc-v2/ceremony/prepare/", {"owner_address": "xA"}, content_type="application/json"
            )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.json(),
            {"success": False, "message": "Not enough validators", "node_message": "Not enough validators"},
        )


class VbtcV2CeremonySessionsTests(TestCase):
    """Prepare hands clients every text of every session; execute takes the signatures back by key, so a text Core
    adds (here `StartBodyMessage`) reaches Core with no change to Spyglass or the clients."""

    PREPARED = {
        "Success": True,
        "Message": "Sign both LeaderAuthMessages ...",
        "CeremonyId": "cer-1",
        "SessionId": "s-1",
        "OwnerAddress": "xA",
        "ValidatorCount": 5,
        "Threshold": 51,
        "StartMessage": "s-1.xA.100",
        "StartTimestamp": 100,
        "ShareDistributionMessage": "s-1.xA.101",
        "ShareDistributionTimestamp": 101,
        "StartBodyMessage": "body-of-s-1",
        "RetrySessions": [
            {
                "SessionId": "s-2",
                "StartMessage": "s-2.xA.102",
                "StartTimestamp": 102,
                "ShareDistributionMessage": "s-2.xA.103",
                "ShareDistributionTimestamp": 103,
                "StartBodyMessage": "body-of-s-2",
            }
        ],
    }

    def _prepare(self, prepared):
        with mock.patch("api.btc.views.prepare_vbtc_v2_ceremony", return_value=prepared):
            return self.client.post(
                "/api/btc/vbtc-v2/ceremony/prepare/", {"owner_address": "xA"}, content_type="application/json"
            )

    def _execute(self, body):
        with mock.patch(
            "api.btc.views.execute_vbtc_v2_ceremony", return_value={"Success": True, "CeremonyId": "cer-1"}
        ) as execute:
            response = self.client.post("/api/btc/vbtc-v2/ceremony/execute/", body, content_type="application/json")
        return response, execute

    def test_prepare_lists_every_text_of_every_session_in_order(self):
        response = self._prepare(self.PREPARED)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["sessions"],
            [
                {
                    "session_id": "s-1",
                    "messages": [
                        {"key": "start", "message": "s-1.xA.100", "timestamp": 100},
                        {"key": "share_distribution", "message": "s-1.xA.101", "timestamp": 101},
                        {"key": "start_body", "message": "body-of-s-1"},
                    ],
                },
                {
                    "session_id": "s-2",
                    "messages": [
                        {"key": "start", "message": "s-2.xA.102", "timestamp": 102},
                        {"key": "share_distribution", "message": "s-2.xA.103", "timestamp": 103},
                        {"key": "start_body", "message": "body-of-s-2"},
                    ],
                },
            ],
        )

    def test_prepare_keeps_the_fields_older_clients_read(self):
        response = self._prepare(self.PREPARED)

        self.assertEqual(
            response.json()["messages_to_sign"],
            {
                "start_message": "s-1.xA.100",
                "start_timestamp": 100,
                "share_distribution_message": "s-1.xA.101",
                "share_distribution_timestamp": 101,
            },
        )

    def test_today_core_gives_two_texts_and_no_reruns(self):
        prepared = {k: v for k, v in self.PREPARED.items() if k not in ("StartBodyMessage", "RetrySessions")}

        sessions = self._prepare(prepared).json()["sessions"]

        self.assertEqual([m["key"] for m in sessions[0]["messages"]], ["start", "share_distribution"])
        self.assertEqual(len(sessions), 1)

    def test_execute_passes_every_signature_to_core_by_name(self):
        response, execute = self._execute(
            {
                "ceremony_id": "cer-1",
                "session_id": "s-1",
                "owner_address": "xA",
                "sessions": [
                    {
                        "session_id": "s-1",
                        "signatures": [
                            {"key": "start", "signature": "sig-a", "timestamp": 100},
                            {"key": "share_distribution", "signature": "sig-b", "timestamp": 101},
                            {"key": "start_body", "signature": "sig-c"},
                        ],
                    },
                    {
                        "session_id": "s-2",
                        "signatures": [
                            {"key": "start", "signature": "sig-d", "timestamp": 102},
                            {"key": "share_distribution", "signature": "sig-e", "timestamp": 103},
                            {"key": "start_body", "signature": "sig-f"},
                        ],
                    },
                ],
            }
        )

        self.assertEqual(response.status_code, 200)
        execute.assert_called_once_with(
            {
                "CeremonyId": "cer-1",
                "OwnerAddress": "xA",
                "SessionId": "s-1",
                "StartSignature": "sig-a",
                "StartTimestamp": 100,
                "ShareDistributionSignature": "sig-b",
                "ShareDistributionTimestamp": 101,
                "StartBodySignature": "sig-c",
                "RetrySessions": [
                    {
                        "SessionId": "s-2",
                        "StartSignature": "sig-d",
                        "StartTimestamp": 102,
                        "ShareDistributionSignature": "sig-e",
                        "ShareDistributionTimestamp": 103,
                        "StartBodySignature": "sig-f",
                    }
                ],
            }
        )

    def test_execute_without_sessions_is_unchanged(self):
        response, execute = self._execute(
            {
                "ceremony_id": "cer-1",
                "session_id": "s-1",
                "owner_address": "xA",
                "start_signature": "sig-a",
                "start_timestamp": 100,
                "share_distribution_signature": "sig-b",
                "share_distribution_timestamp": 101,
            }
        )

        self.assertEqual(response.status_code, 200)
        execute.assert_called_once_with(
            {
                "CeremonyId": "cer-1",
                "SessionId": "s-1",
                "OwnerAddress": "xA",
                "StartSignature": "sig-a",
                "StartTimestamp": 100,
                "ShareDistributionSignature": "sig-b",
                "ShareDistributionTimestamp": 101,
            }
        )

    DELEGATED = {
        **{k: v for k, v in PREPARED.items() if k not in ("StartBodyMessage", "RetrySessions")},
        "DelegationMessage": "DKG-DELEGATE|testnet|cer-1|xCoord",
        "RetrySessions": [
            {
                "SessionId": "s-2",
                "StartMessage": "s-2.xA.102",
                "StartTimestamp": 102,
                "ShareDistributionMessage": "s-2.xA.103",
                "ShareDistributionTimestamp": 103,
                "ContractUid": "uid-2",
                "DelegationMessage": "DKG-DELEGATE|testnet|uid-2|xCoord",
            }
        ],
    }

    def _signed_reruns(self, rerun):
        return {
            "ceremony_id": "cer-1",
            "session_id": "s-1",
            "owner_address": "xA",
            "sessions": [
                {
                    "session_id": "s-1",
                    "signatures": [
                        {"key": "start", "signature": "sig-a", "timestamp": 100},
                        {"key": "share_distribution", "signature": "sig-b", "timestamp": 101},
                        {"key": "delegation", "signature": "sig-del-1"},
                    ],
                },
                {
                    "session_id": "s-2",
                    "signatures": [
                        {"key": "start", "signature": "sig-d", "timestamp": 102},
                        {"key": "share_distribution", "signature": "sig-e", "timestamp": 103},
                        {"key": "delegation", "signature": "sig-del-2"},
                    ],
                    **rerun,
                },
            ],
        }

    def setUp(self):
        cache.delete("vbtc_ceremony_uids:cer-1")

    def test_prepare_shows_each_reruns_vault_uid(self):
        sessions = self._prepare(self.DELEGATED).json()["sessions"]

        self.assertNotIn("contract_uid", sessions[0])
        self.assertEqual(sessions[1]["contract_uid"], "uid-2")
        self.assertIn({"key": "delegation", "message": "DKG-DELEGATE|testnet|uid-2|xCoord"}, sessions[1]["messages"])

    def test_execute_gives_core_each_reruns_vault_uid_when_the_client_sends_only_signatures(self):
        self._prepare(self.DELEGATED)

        response, execute = self._execute(self._signed_reruns({}))

        self.assertEqual(response.status_code, 200)
        payload = execute.call_args.args[0]
        self.assertEqual(payload["DelegationSignature"], "sig-del-1")
        self.assertNotIn("ContractUid", payload)
        self.assertEqual(
            payload["RetrySessions"],
            [
                {
                    "SessionId": "s-2",
                    "StartSignature": "sig-d",
                    "StartTimestamp": 102,
                    "ShareDistributionSignature": "sig-e",
                    "ShareDistributionTimestamp": 103,
                    "DelegationSignature": "sig-del-2",
                    "ContractUid": "uid-2",
                }
            ],
        )

    def test_execute_takes_the_uid_a_client_sends_back(self):
        response, execute = self._execute(self._signed_reruns({"contract_uid": "uid-2"}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(execute.call_args.args[0]["RetrySessions"][0]["ContractUid"], "uid-2")

    def test_execute_refuses_a_uid_that_is_not_text(self):
        response, execute = self._execute(self._signed_reruns({"contract_uid": 7}))

        self.assertEqual(response.status_code, 400)
        execute.assert_not_called()

    def test_before_the_signed_start_rule_no_uid_is_sent(self):
        self._prepare(self.PREPARED)

        response, execute = self._execute(self._signed_reruns({}))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("ContractUid", execute.call_args.args[0]["RetrySessions"][0])

    def test_execute_takes_the_32_sessions_of_a_delegated_ceremony(self):
        def session(i):
            return {"session_id": f"s-{i}", "signatures": [{"key": "start", "signature": f"sig-{i}", "timestamp": 100 + i}]}

        response, execute = self._execute(
            {"ceremony_id": "cer-1", "session_id": "s-1", "owner_address": "xA", "sessions": [session(i) for i in range(1, 33)]}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(execute.call_args.args[0]["RetrySessions"]), 31)

    def test_execute_refuses_more_sessions_than_any_node_offers(self):
        sessions = [{"session_id": f"s-{i}", "signatures": [{"key": "start", "signature": "sig"}]} for i in range(1, 66)]

        response, execute = self._execute({"ceremony_id": "cer-1", "session_id": "s-1", "owner_address": "xA", "sessions": sessions})

        self.assertEqual(response.status_code, 400)
        execute.assert_not_called()

    def test_execute_refuses_malformed_sessions_before_core(self):
        base = {"ceremony_id": "cer-1", "session_id": "s-1", "owner_address": "xA"}
        good = {"key": "start", "signature": "sig-a", "timestamp": 100}
        cases = {
            "not a list": {"sessions": "s-1"},
            "empty": {"sessions": []},
            "first is not session_id": {"sessions": [{"session_id": "s-2", "signatures": [good]}]},
            "repeated session": {
                "sessions": [{"session_id": "s-1", "signatures": [good]}, {"session_id": "s-1", "signatures": [good]}]
            },
            "no signatures": {"sessions": [{"session_id": "s-1", "signatures": []}]},
            "bad key": {"sessions": [{"session_id": "s-1", "signatures": [{**good, "key": "Start"}]}]},
            "empty signature": {"sessions": [{"session_id": "s-1", "signatures": [{**good, "signature": ""}]}]},
            "text timestamp": {"sessions": [{"session_id": "s-1", "signatures": [{**good, "timestamp": "100"}]}]},
            "key twice": {"sessions": [{"session_id": "s-1", "signatures": [good, good]}]},
        }
        for name, extra in cases.items():
            with self.subTest(name):
                response, execute = self._execute({**base, **extra})
                self.assertEqual(response.status_code, 400)
                execute.assert_not_called()
