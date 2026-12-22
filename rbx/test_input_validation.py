import json
import threading
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import call, patch
from urllib.parse import quote, unquote
from uuid import uuid4

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from api.raw.views import SmartContractDataView
from rbx import client, tasks
from rbx.exceptions import InvalidMintPayload, InvalidNodePath, RBXException, UnsafeAssetFileName
from rbx.models import Nft, Transaction, UnindexedMint
from rbx.tests import make_block, make_tx
from shop.models import Shop


class _Node(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, None))
        self._reply({"Result": "Success", "Success": True, "Nonce": 1})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.path, json.loads(body) if body else None))
        self._reply([{"ContractUID": f"sc:{len(self.server.calls)}"}])

    def _reply(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


@override_settings(API_THROTTLE_ENABLED=False)
class _NodeTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Node)
        cls.addClassCleanup(cls.server.server_close)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)
        base = f"http://127.0.0.1:{cls.server.server_port}"
        nodes = patch.multiple(client, BASE_URL=base, SHOP_BASE_URL=base, SHOP_CRAWLER_BASE_URL=base)
        nodes.start()
        cls.addClassCleanup(nodes.stop)

    def setUp(self):
        self.server.calls = []


SIGNATURE = (
    "MEUCIQDab//cd+ef/ghjV9C82XzQnG/8FK6CcygEzlc9yS0CwAIg"
    "YvNqHs9q+x+U7cb2dU31qmO8jX4y9os1j0FNQkZG/TA=.3CdP8bK7GQxYwh1etT"
)
DOT_PARTS = (
    ".", "..", "%2e", "%2E%2e", ".%2e", "%2E.", "%252e%252E", "%25252E",
    "a%2f.%2e%2Fb", r"a\..\b", "a%5C%2e.%5cb",
)


class NodeInputTests(_NodeTestCase):
    def sign_in(self, address="xOwner", signature=SIGNATURE):
        return self.client.post(
            "/api/auth/sign-token/",
            {"address": address, "message": uuid4().hex, "signature": signature},
            content_type="application/json",
        )

    def test_dot_segments_are_refused_by_the_client(self):
        self.assertFalse(issubclass(InvalidNodePath, RBXException))
        for part in DOT_PARTS:
            for request in (client._http.get, client._http.post):
                with self.subTest(part=part, method=request.__name__), self.assertRaises(InvalidNodePath):
                    request(f"{client.BASE_URL}/a/{part}/b?key=value")
        for lookup in (client.resolve_name, client.get_block):
            with self.subTest(lookup=lookup.__name__), self.assertRaises(InvalidNodePath):
                lookup("a/%252E./b")
        self.assertEqual(self.server.calls, [])

    def test_large_nested_value_is_refused_within_five_decodes(self):
        value = "%" + "25" * (1024 * 1024) + "41"

        def decode(path):
            self.assertLessEqual(decode_path.call_count, 5)
            return unquote(path)

        with patch.object(client, "unquote", side_effect=decode) as decode_path:
            with self.assertRaises(InvalidNodePath):
                client._http.get(f"{client.BASE_URL}/a/{value}")
        self.assertEqual(self.server.calls, [])

    def test_quoted_names_are_sent_unchanged(self):
        name = "a/b c.vfx"
        once = quote(name, safe="")
        twice = quote(once, safe="")
        client.resolve_name(name)
        client.resolve_name(once)
        self.assertEqual(self.server.calls, [
            (f"/api/V2/ResolveAdnr/{once}", None),
            (f"/api/V2/ResolveAdnr/{twice}", None),
        ])

    def test_invalid_nft_path_returns_none_once(self):
        with patch.object(client.time, "sleep") as sleep, self.assertLogs("rbx.client", "ERROR") as logs:
            self.assertIsNone(client.get_nft("a/%252E./b"))
        self.assertEqual(len(logs.records), 1)
        sleep.assert_not_called()
        self.assertEqual(self.server.calls, [])

    def test_mint_with_invalid_path_uses_the_unavailable_contract_fallback(self):
        identifier = "a/../b"
        tx = make_tx(
            make_block(), "mint", Transaction.Type.VBTC_V2_MINT, from_address="MINTER",
            data=[{"Function": "Mint()", "ContractUID": identifier}],
        )
        with patch.object(tasks, "smart_contract_from_chain", return_value=None) as fallback, \
                self.assertLogs(level="ERROR"):
            tasks.process_transaction(tx)
        fallback.assert_called_once_with(tx)
        marker = UnindexedMint.objects.get(transaction=tx, sc_identifier=identifier)
        self.assertEqual(marker.status, UnindexedMint.Status.PENDING)
        self.assertEqual(marker.attempts, 1)
        self.assertEqual(self.server.calls, [])

    def test_withdrawal_status_reports_an_unreachable_path(self):
        with self.assertLogs("rbx.client", "ERROR"):
            result = client.get_vbtc_v2_withdrawal_status("a/../b")
        self.assertEqual(result, {"Success": False, "Message": "Invalid node path.", "Unreachable": True})
        self.assertEqual(self.server.calls, [])

    def test_dot_segments_answer_400_on_each_route(self):
        for part in DOT_PARTS:
            escaped = quote(part, safe="")
            with self.subTest(part=part):
                responses = (
                    self.sign_in(address=f"x/{part}/owner"),
                    self.client.post(f"/api/raw/nonce/{escaped}/"),
                    self.client.get(f"/api/btc/vbtc-v2/ceremony/{escaped}/"),
                    self.client.get(f"/api/btc/vbtc-v2/ownership-transfer/sc:1/xOwner/{escaped}/"),
                )
                for response in responses:
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertEqual(response.json(), {"error": "Invalid node path."})
                self.assertEqual(self.server.calls, [])

    def test_beacon_and_ownership_routes_answer_400(self):
        responses = (
            self.client.get("/api/btc/vbtc-v2/beacon-upload/sc:1/xOwner/a/../b/"),
            self.client.get("/api/raw/beacon/upload/sc:1/xOwner/a/../b/"),
            self.client.get("/api/raw/beacon-assets/sc:1/loc/xOwner/a/../b/"),
            self.client.post("/api/nft/verify-ownership/", {"signature": "a/../b"}),
        )
        for response in responses:
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), {"error": "Invalid node path."})
        self.assertEqual(self.server.calls, [])

    def test_malformed_signatures_are_refused_locally(self):
        for signature in (1.2, "a.key\n", " a.key"):
            self.assertIs(client.validate_signature("m", "xOwner", signature), False)
        for signature in (
            None, True, [], {}, "", "sig", ".key", "a.", "a=b.key", "a===.key",
            "ab?.key", "a.b.c", "a.0", "a.O", "a.I", "a.l", "a/../b",
        ):
            with self.subTest(signature=signature):
                self.assertIs(client.validate_signature("m", "xOwner", signature), False)
                self.assertEqual(self.sign_in(signature=signature).status_code, 400)
        response = self.client.post("/api/raw/validate-signature/m/xOwner/bad/")
        self.assertEqual(response.status_code, 500)
        self.assertIs(response.json(), False)
        self.assertEqual(self.server.calls, [])

    def test_sign_in_trims_surrounding_whitespace(self):
        response = self.sign_in(signature=f" {SIGNATURE}\t\n")
        self.assertEqual(response.status_code, 201, response.content)
        message = response.json()["message"]
        self.assertEqual(response.json()["signature"], SIGNATURE)
        self.assertEqual(self.server.calls, [
            (f"/txapi/TXV1/ValidateSignature/{message}/xOwner/{SIGNATURE}", None),
        ])

    def test_signature_reaches_the_node_unchanged(self):
        response = self.sign_in()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(response.json()["token"]), 64)
        message = response.json()["message"]
        raw = self.client.post(f"/api/raw/validate-signature/m/xOwner/{SIGNATURE}/")
        self.assertIs(raw.json(), True)
        self.assertEqual(self.server.calls, [
            (f"/txapi/TXV1/ValidateSignature/{message}/xOwner/{SIGNATURE}", None),
            (f"/txapi/TXV1/ValidateSignature/m/xOwner/{SIGNATURE}", None),
        ])

    def test_locator_shop_and_query_are_unchanged(self):
        locator = "eyJwIjoi//9x+z0ifQ=="
        client.get_vbtc_v2_ownership_transfer_data("sc:1", "xOwner", locator)
        client.get_shop("rbx://name")
        client._http.get(f"{client.BASE_URL}/a..b/.name?value=/../x")
        self.assertEqual(self.server.calls, [
            (f"/vbtcapi/vbtc/GetVBTCOwnershipTransferData/sc:1/xOwner/{locator}", None),
            ("/dstapi/DSTV1/GetNetworkDecShopInfo/rbx://name", None),
            ("/a..b/.name?value=/../x", None),
        ])


class ShopCrawlerTests(_NodeTestCase):
    def setUp(self):
        super().setUp()
        self.first = Shop.objects.create(
            shop_id=1, unique_id="first", url="rbx://a/../b", last_crawled=timezone.now(),
        )
        self.second = Shop.objects.create(shop_id=2, unique_id="second", url="rbx://ordinary")

    def test_invalid_shop_is_offline_and_the_next_shop_is_updated(self):
        self.second.offline_at = timezone.now()
        self.second.save()
        with patch.object(client.requests, "get") as get, patch.object(client, "ping_check", return_value=True):
            get.return_value.status_code = 200
            get.return_value.json.return_value = {"Success": True, "Connected": False}
            get.return_value.text = "true"
            call_command("shop_online_crawler", "--all")
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertIsNotNone(self.first.offline_at)
        self.assertIsNone(self.second.offline_at)

    def test_synchronous_crawl_continues_after_an_invalid_shop(self):
        with patch.object(client.requests, "get") as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = {"Success": False, "Message": "Offline"}
            call_command("crawl_online_shops")
        self.second.refresh_from_db()
        self.assertIsNotNone(self.second.last_crawled)
        get.assert_called_once()
        self.assertTrue(get.call_args.args[0].endswith("/rbx://ordinary"))


def feature(kind, value):
    return {"FeatureName": kind, "FeatureFeatures": value}


IMAGE = {
    "AssetId": "a1", "Name": "image.png", "AssetAuthorName": "Artist",
    "Location": "https://media.example/main.png", "Extension": ".png", "FileSize": 512,
}
SDK = {
    "Name": "Art", "MinterName": "Artist", "Description": "A picture",
    "SmartContractAsset": IMAGE, "IsPublic": False, "Features": [],
    "MinterAddress": "xOwner", "IsMinter": True, "Properties": {"Color": "Blue"}, "SCVersion": 1,
}
NO_MEDIA = {
    **SDK, "SmartContractAsset": {
        **IMAGE, "Name": "default", "Location": "default", "Extension": "", "FileSize": 0,
    },
}
ROYALTY = feature(1, {"RoyaltyAmount": 0.05, "RoyaltyPayToAddress": "xArtist", "RoyaltyType": 1})


class MintPayloadTests(_NodeTestCase):
    def assert_mint(self, payload, expected, urls=None):
        before = deepcopy(payload)
        urls = urls or {}
        count = len(self.server.calls)
        with patch.object(client, "scp_up_url", side_effect=lambda url: "/node/" + url.split("/")[-1]) as upload:
            result = client.nft_data(payload)
        self.assertEqual(payload, before)
        self.assertEqual(upload.call_args_list, [call(url) for url in urls.values()])
        self.assertEqual(len(self.server.calls), count + 1)
        path, received = self.server.calls[-1]
        self.assertEqual(path, "/txapi/txv1/GetSCMintDeployData")
        self.assertEqual(json.dumps(received, sort_keys=True), json.dumps(expected, sort_keys=True))
        self.assertEqual(Nft.objects.get(pk=result[0]["ContractUID"]).asset_urls, urls)

    def test_sdk_with_and_without_media(self):
        expected = {**SDK, "SmartContractAsset": {**IMAGE, "Location": "/node/main.png"}}
        self.assert_mint(SDK, expected, {"image.png": IMAGE["Location"]})
        self.assert_mint(NO_MEDIA, NO_MEDIA)

    def test_royalty_evolving_and_multi_asset(self):
        phase = {**IMAGE, "Name": "phase.png", "Location": "https://media.example/phase.png"}
        phases = [
            {"Name": "First", "Description": "One", "IsDynamic": False, "EvolutionState": 1,
             "IsCurrentState": True, "SmartContractAsset": phase, "EvolveDate": None,
             "EvolveBlockHeight": None, "Properties": {"Size": 4, "size": 4.5}},
            {"SmartContractAsset": None, "EvolveDate": "2026-12-10T12:00:00Z", "EvolveBlockHeight": 99},
        ]
        extra = {
            "AssetId": "a2", "FileName": "extra.png", "AssetAuthorName": "Artist",
            "Location": "https://media.example/extra.png", "Extension": ".png", "FileSize": 100,
        }
        payload = {**SDK, "Features": [ROYALTY, feature(0, phases), feature(2, [extra])]}
        expected = deepcopy(payload)
        expected["SmartContractAsset"]["Location"] = "/node/main.png"
        expected["Features"][1]["FeatureFeatures"][0]["SmartContractAsset"]["Location"] = "/node/phase.png"
        expected["Features"][2]["FeatureFeatures"][0]["Location"] = "/node/extra.png"
        urls = {"image.png": IMAGE["Location"], "phase.png": phase["Location"], "extra.png": extra["Location"]}
        self.assert_mint(payload, expected, urls)

        for wallet in (payload, expected):
            del wallet["Properties"]
            del wallet["Features"][1]["FeatureFeatures"][0]["Properties"]
        self.assert_mint(payload, expected, urls)

    def test_token_and_vbtc(self):
        for supply in (1000, 1000.0):
            token = {
                "TokenName": "Example", "TokenTicker": "EX", "TokenDecimalPlaces": 2,
                "TokenSupply": supply, "TokenBurnable": False, "TokenVoting": True,
                "TokenMintable": True, "TokenImageURL": None, "TokenImageBase": "UE5H",
            }
            payload = {**NO_MEDIA, "Features": [feature(13, token)]}
            self.assert_mint(payload, payload)
        vbtc = {
            "AssetName": "Bitcoin", "AssetTicker": "vBTC", "DepositAddress": "bc1address",
            "PublicKeyProofs": "proof", "ImageBase": "UE5H",
        }
        payload = {**NO_MEDIA, "Features": [feature(3, vbtc)]}
        self.assert_mint(payload, payload)

    def test_optional_fields_and_placeholder_uids(self):
        self.assert_mint({}, {})
        for uid in (None, "", client.PLACEHOLDER_CONTRACT_UID):
            self.assert_mint({"SmartContractUID": uid}, {})
        cases = (
            {"SmartContractAsset": None, "Features": None, "Properties": None},
            {"Features": [feature(0, None), feature(2, None)]},
            {"Properties": {"a": True, "A": "yes", "b": 1, "c": None, "d": 0.1}},
            {"SmartContractAsset": {"Location": "default"}},
            {"SmartContractAsset": {"Name": None, "Location": "default"},
             "Features": [feature(2, [{"FileName": "", "Location": "default"}])]},
        )
        for payload in cases:
            self.assert_mint(payload, payload)

    def post(self, payload):
        request = APIRequestFactory().generic(
            "POST", "/api/raw/smart-contract-data/", json.dumps(payload), content_type="application/json"
        )
        return SmartContractDataView.as_view()(request)

    def assert_refused(self, payload, field):
        with self.subTest(payload=payload), patch.object(client, "scp_up_url") as upload:
            response = self.post(payload)
            self.assertEqual(response.status_code, 400, response.data)
            self.assertEqual(set(response.data), {"error"})
            self.assertIn(field, response.data["error"])
            upload.assert_not_called()
            self.assertEqual(self.server.calls, [])

    def test_payload_keys_and_scalar_fields(self):
        for value in ([], None, 1, "name", True):
            self.assert_refused(value, "object")
        for key, value in (
            ("Unknown", 1), ("name", "alias"), ("smartcontractuid", None),
            ("Name", []), ("IsPublic", {}), ("Features", {}), ("Properties", []),
            ("Properties", {"Color": []}), ("Properties", {"Color": {}}),
        ):
            self.assert_refused({**SDK, key: value}, key)
        with self.assertRaises(InvalidMintPayload):
            client.nft_data({"Properties": {1: "blue"}})

    def test_feature_shapes_and_keys(self):
        for item in (None, [], {}, {"FeatureName": 0}, {"FeatureFeatures": []}):
            self.assert_refused({**SDK, "Features": [item]}, "Feature")
        self.assert_refused({**SDK, "Features": [{**ROYALTY, "extra": 0}]}, "extra")
        for kind in (True, False, "0", 1.0, None, 4, 14, [], {}):
            self.assert_refused({**SDK, "Features": [feature(kind, {})]}, "FeatureName")
        for kind, values in (
            (0, ({}, [None], [{"name": "a"}], [{"Description": {}}], [{"Properties": {"a": []}}])),
            (1, (None, [], {"royaltyType": 0}, {"RoyaltyAmount": []})),
            (2, ({}, [None], [{"Location": "default", "Name": "a"}], [{"Location": "default", "FileSize": {}}])),
            (3, (None, [], {"assetName": "a"}, {"PublicKeyProofs": []})),
            (13, (None, [], {"TokenTicker": "a", "tokenTicker": "b"}, {"TokenSupply": {}})),
        ):
            for value in values:
                self.assert_refused({**SDK, "Features": [feature(kind, value)]}, "FeatureFeatures")

    def test_asset_shapes_locations_and_names(self):
        for asset in ([], 0, "", {}, {"Location": None}, {"Location": False}, {"Location": 1},
                      {"Location": []}, {**IMAGE, "location": "default"}, {**IMAGE, "Extension": {}}):
            self.assert_refused({"SmartContractAsset": asset}, "SmartContractAsset")
            phase = feature(0, [{"SmartContractAsset": asset}])
            self.assert_refused({**SDK, "Features": [phase]}, "SmartContractAsset")
        for name in (0, True, [], {}):
            self.assert_refused({"SmartContractAsset": {**IMAGE, "Name": name}}, "Name")
            multi = feature(2, [{"FileName": name, "Location": "default"}])
            self.assert_refused({**SDK, "Features": [multi]}, "FileName")
        for asset in ({}, {"Location": None}, {"Location": 0}, {"Location": {}}):
            self.assert_refused({**SDK, "Features": [feature(2, [asset])]}, "Location")

    def test_uid_and_file_name_errors_are_first(self):
        payload = {**SDK, "other": None, "Features": [feature(2, [{"FileName": "a/b"}])]}
        with patch.object(client, "scp_up_url") as upload:
            self.assert_refused({**payload, "sMartContractUID": "sc:1"}, "SmartContractUID")
            response = self.post(payload)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data, {"error": str(UnsafeAssetFileName("a/b")), "file_name": "a/b"})
            upload.assert_not_called()
            self.assertEqual(self.server.calls, [])
