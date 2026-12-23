import json
import re
import string
import threading
import time
import unicodedata
from decimal import Decimal
from typing import List, Optional, Tuple
from urllib.parse import unquote, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import NewConnectionError
from urllib3.util.retry import Retry
from django.conf import settings
from django.utils import timezone

from project.utils.safe_fetch import fetch_budget
from project.utils.url import join_url
from rbx.exceptions import (
    InvalidMintPayload, InvalidNodePath, RBXException, UnsafeAssetFileName, UnsafeContractUid,
)
from rbx.mint_payload import build_mint_payload
from rbx.models import Nft
from shop.models import Bid
import logging
from shop.media import scp_up_url
from project.utils.encoders import DecimalEncoder
from project.utils.string import get_random_string


BASE_URL = settings.RBX_WALLET_ADDRESS
SHOP_BASE_URL = settings.RBX_SHOP_WALLET_ADDRESS
SHOP_CRAWLER_BASE_URL = settings.RBX_SHOP_CRAWLER_ADDRESS

_thread_local = threading.local()


def _node_headers(url: str) -> dict:
    """The apitoken header for a call to one of the team's nodes, else nothing.

    CLI 8.0 (security audit VX-03) keeps an "openapi" node on loopback unless
    it has an API token, and once it has one every route outside the CLI's
    short approved list demands the header. The wallet and crawler hosts
    share RBX_WALLET_API_TOKEN. The shop wallet node (SHOP_BASE_URL) is also
    a team node, upgraded with the others, and has its own token in
    RBX_SHOP_WALLET_API_TOKEN. Any other URL gets no header.
    """
    if url.startswith((BASE_URL, SHOP_CRAWLER_BASE_URL)):
        token = settings.RBX_WALLET_API_TOKEN
    elif url.startswith(SHOP_BASE_URL):
        token = settings.RBX_SHOP_WALLET_API_TOKEN
    else:
        return {}
    return {"apitoken": token} if token else {}


def _check_node_path(url: str) -> None:
    path = urlsplit(url).path
    for _ in range(5):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    else:
        if re.search(r"%[0-9a-fA-F]{2}", path):
            raise InvalidNodePath("Invalid node path.")
    if any(part in (".", "..") for part in path.replace("\\", "/").split("/")):
        raise InvalidNodePath("Invalid node path.")


class _NodeHttp:
    """requests.get/post that attach the node token (see _node_headers).

    Explicit headers passed by a caller win over the token entry. A call
    that sets no timeout gets NODE_TIMEOUT.
    """

    @staticmethod
    def _kwargs(url: str, kwargs: dict) -> dict:
        _check_node_path(url)
        token_headers = _node_headers(url)
        if token_headers:
            kwargs["headers"] = {**token_headers, **(kwargs.get("headers") or {})}
        kwargs.setdefault("timeout", NODE_TIMEOUT)
        return kwargs

    def get(self, url: str, **kwargs):
        return requests.get(url, **self._kwargs(url, kwargs))

    def post(self, url: str, **kwargs):
        return requests.post(url, **self._kwargs(url, kwargs))


_http = _NodeHttp()

# (connect, read) for a call that sets none. A web request must end inside
# gunicorn's 30 seconds, and the wallets hang up after 30 as well, so the
# longer limits of the web calls below stay under it too.
NODE_TIMEOUT = (3, 10)
# Work the node does before it answers: gathering coins, asking validators.
NODE_WORK_TIMEOUT = (3, 20)
# Calls whose result is lost, not undone, when the wait ends too soon
# (payments, beacon transfers), and the two that build a contract.
NODE_LONG_TIMEOUT = (3, 25)
# A mint's downloads, uploads and node call together. The node call gets what
# the files left of it, and at least MINT_NODE_MIN_SECONDS.
MINT_SECONDS = 28
MINT_NODE_MIN_SECONDS = 5
# Crawler calls run on the default worker only, where nothing kills a slow
# one: long enough for a shop to be reached, short enough that a node which
# never answers gives the worker back.
CRAWLER_TIMEOUT = (5, 30)
# (connect, read) timeout for CLI calls on the sync path. These run inline on
# the concurrency-1 blocks worker, so an unbounded call there stops block sync
# for as long as the CLI holds the socket open. The read half is generous
# because the CLI can take ~30s to answer while its validator registry loads
# after a restart.
CLI_TIMEOUT = (5, 30)
# The reads block sync and the sweep make for each watched vault: a hung
# node must not hold a block for vaults x 30s.
NODE_READ_TIMEOUT = (5, 5)
# The /raw/* proxies for wallets: gunicorn runs sync workers, so a node that
# holds these open takes the API down with it. A timeout raises
# requests.Timeout, a RequestException like the ConnectionError of a dead
# node, and fails through the same 500. Verify and send get a longer read
# so a healthy but slow node is not cut off while it accepts a transaction.
RAW_TX_TIMEOUT = (3, 5)
RAW_TX_SEND_TIMEOUT = (3, 15)


def _get_session() -> requests.Session:
    # One Session per thread: connections get reused across requests without
    # sharing a Session between the block-prefetch threads. The retry adapter
    # absorbs transient connection errors (e.g. a keep-alive socket the CLI
    # closed between calls) without retrying non-200 responses, which keep
    # raising RBXException as before.
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(_node_headers(BASE_URL))
        adapter = HTTPAdapter(max_retries=Retry(total=2, backoff_factor=0.5))
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        _thread_local.session = session
    return session


def _fix_amount(amount):
    if amount == 0:
        return 0.0

    return amount * 1.0


def _fix_decimals(transaction: dict) -> dict:
    """Write Amount and Fee as floats so a whole number keeps a decimal point.

    The wallet's JSON arrives through DRF, which keeps 1 as an integer, and
    the CLI refuses a non-zero Fee written without decimal places (NEW-23).
    """
    transaction["Amount"] = _fix_amount(transaction["Amount"])
    if "Fee" in transaction:
        transaction["Fee"] = _fix_amount(transaction["Fee"])
    return transaction


def get_status() -> str:
    url = join_url(BASE_URL, "api/V1/CheckStatus")
    response = _http.get(url)

    if response.status_code != 200:
        raise RBXException

    return response.text


def get_cli_version() -> Optional[str]:
    """The node's CLI version string, or None when the node does not answer."""
    url = join_url(BASE_URL, "api/V1/GetCLIVersion")
    try:
        response = _http.get(url, timeout=NODE_READ_TIMEOUT)
    except requests.RequestException as e:
        logging.getLogger(__name__).warning(f"GetCLIVersion failed: {e}")
        return None

    if response.status_code != 200:
        logging.getLogger(__name__).warning(f"GetCLIVersion answered {response.status_code}")
        return None

    return response.text.strip().strip('"') or None


def get_info() -> Optional[dict]:
    url = join_url(BASE_URL, "api/V1/GetWalletInfo")
    _check_node_path(url)
    response = _get_session().get(url, timeout=CLI_TIMEOUT)

    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()[0]
    except (json.JSONDecodeError, IndexError):
        return None


def get_master_nodes() -> List[dict]:
    url = join_url(BASE_URL, "api/V1/GetMasternodesSent")
    response = _http.get(url)

    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except json.JSONDecodeError:
        return []


def get_block(height: int) -> Optional[dict]:
    url = join_url(BASE_URL, f"api/V1/SendBlock/{height}")
    _check_node_path(url)
    response = _get_session().get(url, timeout=CLI_TIMEOUT)

    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def tx_get_fee(transaction: dict, *args) -> Tuple[dict, int]:
    url = join_url(BASE_URL, "txapi/txV1/GetRawTxFee")

    response = _http.post(url, json=transaction, timeout=RAW_TX_TIMEOUT)
    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def tx_get_hash(transaction: dict) -> Tuple[dict, int]:
    url = join_url(BASE_URL, "txapi/txV1/GetTxHash")
    data = _fix_decimals(transaction)

    response = _http.post(url, json=data, timeout=RAW_TX_TIMEOUT)
    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def tx_verify(transaction: dict) -> Tuple[dict, int]:
    url = join_url(BASE_URL, "txapi/txV1/VerifyRawTransaction")

    data = _fix_decimals(transaction)

    response = _http.post(url, json=data, timeout=RAW_TX_SEND_TIMEOUT)
    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def tx_send(transaction: dict) -> Tuple[dict, int]:
    url = join_url(BASE_URL, "txapi/txV1/SendRawTransaction")

    data = _fix_decimals(transaction)

    response = _http.post(url, json=data, timeout=RAW_TX_SEND_TIMEOUT)

    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def get_smart_contract(identifier: str) -> Optional[dict]:
    url = join_url(SHOP_BASE_URL, f"/scapi/scv1/GetSmartContractData/{identifier}")
    response = _http.get(url)

    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def is_safe_asset_file_name(file_name: str) -> bool:
    """The CLI's plain file name rule for NFT assets (VX-04, NEW-03).

    Mirrors NFTAssetFileUtility.IsSafeAssetFileName plus the HTTP beacon's
    refusal of a trailing space or dot.
    """
    if "/" in file_name or "\\" in file_name or ":" in file_name or ".." in file_name:
        return False
    if any(unicodedata.category(char) == "Cc" for char in file_name):
        return False
    return not file_name.endswith((" ", "."))


PLACEHOLDER_CONTRACT_UID = "00000000-0000-0000-0000-000000000000"


def is_new_mint_contract_uid(contract_uid) -> bool:
    """True when a mint leaves the UID to the node: absent, empty or the placeholder."""
    return contract_uid in (None, "", PLACEHOLDER_CONTRACT_UID)


def _asset_file_names(payload: dict) -> List[str]:
    """Every asset name nft_data forwards to GetSCMintDeployData."""
    def objects(items):
        if isinstance(items, list):
            yield from (item for item in items if isinstance(item, dict))

    names = []
    primary = payload.get("SmartContractAsset")
    if isinstance(primary, dict):
        names.append(primary.get("Name"))
    for feature in objects(payload.get("Features")):
        items = objects(feature.get("FeatureFeatures"))
        if feature.get("FeatureName") == 2:
            names.extend(asset.get("FileName") for asset in items)
        if feature.get("FeatureName") == 0:
            for phase in items:
                asset = phase.get("SmartContractAsset")
                if isinstance(asset, dict):
                    names.append(asset.get("Name"))
    return [name for name in names if isinstance(name, str) and name]


def nft_data(payload: dict, *args) -> Optional[dict]:
    """Validate the mint, upload its assets and request deploy data."""
    logger = logging.getLogger(__name__)
    url = join_url(SHOP_BASE_URL, f"txapi/txv1/GetSCMintDeployData/")

    if not isinstance(payload, dict):
        raise InvalidMintPayload("The mint payload must be an object.")
    for key, value in payload.items():
        if isinstance(key, str) and key.lower() == "smartcontractuid":
            if not is_new_mint_contract_uid(value):
                raise UnsafeContractUid(value)

    for file_name in _asset_file_names(payload):
        if not is_safe_asset_file_name(file_name):
            raise UnsafeAssetFileName(file_name)

    mint, uploads = build_mint_payload(payload)
    asset_urls = {}
    started = time.monotonic()
    with fetch_budget():
        for asset, name, source in uploads:
            asset["Location"] = scp_up_url(source)
            asset_urls[name] = source

    connect = NODE_LONG_TIMEOUT[0]
    left = MINT_SECONDS - connect - (time.monotonic() - started)
    response = _http.post(url, json=mint, timeout=(connect, max(MINT_NODE_MIN_SECONDS, left)))

    logger.debug(f"NFT data response: {response.text}")

    if response.status_code != 200:
        raise RBXException
    try:
        r = response.json()
        logger.debug(f"NFT data json: {r}")
        data = r[0]

        Nft.objects.create(
            identifier=data["ContractUID"],
            name="",
            minter_address="",
            owner_address="",
            primary_asset_name="",
            primary_asset_size=1,
            data="",
            is_published=False,
            on_chain=False,
            minted_at=timezone.now(),
            asset_urls=asset_urls,
        )

        return r

    except Exception as e:
        logger.error(f"NFT data error: {e}")
        return None


def compile_smart_contract(payload: dict) -> Optional[dict]:

    url = join_url(SHOP_BASE_URL, "scapi/scv1/CreateSmartContract")
    response = _http.post(url, json=payload)
    if response.status_code != 200:
        raise RBXException
    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def mint_smart_contract(id: str, *args) -> Tuple[dict, int]:
    url = join_url(SHOP_BASE_URL, f"scapi/scv1/MintSmartContract/{id}")
    response = _http.post(url)
    if response.status_code != 200:
        raise RBXException
    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def nft_transfer_data(id: str, address: str, locator: str, *args):

    url = join_url(
        SHOP_BASE_URL,
        f"txapi/txV1/GetNftTransferData/{id}/{address}/{locator}",
    )

    response = _http.get(url)

    if response.status_code != 200:
        raise RBXException
    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def nft_evolve_data(id: str, address: str, next_state: str, *args):

    url = join_url(
        SHOP_BASE_URL,
        f"txapi/txV1/GetNFTEvolveData/{id}/{address}/{next_state}",
    )

    response = _http.get(url)

    if response.status_code != 200:
        raise RBXException
    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def nft_burn_data(id: str, address: str, *args) -> Tuple[dict, int]:

    url = join_url(SHOP_BASE_URL, f"txapi/txV1/GetNFTBurnData/{id}/{address}/")
    response = _http.get(url)

    if response.status_code != 200:
        raise RBXException
    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def get_locators(id: str, *args) -> Tuple[dict, int]:
    url = join_url(SHOP_BASE_URL, f"scapi/scV1/GetLastKnownLocators/{id}")
    response = _http.get(url)

    if response.status_code != 200:
        raise RBXException
    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def get_beacon_assets(
    id: str, locators: str, address: str, signature: str, *args
) -> Tuple[bool, str]:
    """Ask the shop node to pull an NFT's assets from its beacon.

    Returns whether the node answered "Success", and the node's answer (its
    reason when it is anything else).
    """
    logger = logging.getLogger(__name__)
    url = join_url(
        SHOP_BASE_URL,
        f"bcapi/bcV1/GetBeaconAssets/{id}/{locators}/{address}/{signature}",
    )
    logger.debug(f"Beacon assets URL: {url}")

    response = _http.get(url, timeout=NODE_LONG_TIMEOUT)

    logger.debug(f"Beacon assets response: {response.text}")

    if response.status_code != 200:
        raise RBXException

    if response.text != "Success":
        logger.warning(f"Beacon assets for {id} refused by the node: {response.text[:500]}")
    return response.text == "Success", response.text


def beacon_upload_request(
    id: str, to_address: str, signature: str, *args
) -> Optional[str]:
    logger = logging.getLogger(__name__)
    url = join_url(
        SHOP_BASE_URL,
        f"txapi/txV1/CreateBeaconUploadRequest/{id}/{to_address}/{signature}",
    )

    try:
        response = _http.get(url, timeout=NODE_LONG_TIMEOUT)
    except requests.RequestException as e:
        logger.error(f"Beacon upload request failed: {e}")
        return None

    logger.error(f"Beacon upload URL: {url}")
    logger.error(f"Beacon upload status: {response.status_code}")
    logger.error(f"Beacon upload response: {response.text}")

    try:
        data = response.json()
        if data.get("Success"):
            return data.get("Locator")
        else:
            logger.error(f"Beacon upload not successful: {data}")
    except json.JSONDecodeError as e:
        logger.error(f"Beacon upload JSON decode error: {e} | raw: {response.text}")

    return None


# region Transactions


def get_timestamp() -> Optional[int]:
    url = join_url(BASE_URL, "/txapi/txV1/GetTimestamp")
    response = _http.get(url, timeout=RAW_TX_TIMEOUT)

    if response.status_code != 200:
        raise RBXException

    try:
        data = response.json()
        return data["Timestamp"] if data["Result"] == "Success" else None
    except (json.JSONDecodeError, KeyError):
        return None


def get_address_nonce(address: str) -> Optional[Decimal]:
    logger = logging.getLogger(__name__)
    url = join_url(BASE_URL, f"/txapi/txV1/GetAddressNonce/{address}")
    response = _http.get(url, timeout=RAW_TX_TIMEOUT)

    logger.debug(f"Address nonce response: {response.json()}")

    if response.status_code != 200:
        raise RBXException

    try:
        data = response.json()
        return data["Nonce"] if data["Result"] == "Success" else None
    except (json.JSONDecodeError, KeyError):
        return None


def get_raw_tx_fee(tx: dict) -> Optional[Decimal]:
    url = join_url(BASE_URL, "/txapi/txV1/GetRawTxFee")
    response = _http.post(url, data=tx)

    if response.status_code != 200:
        raise RBXException

    try:
        data = response.json()
        return data["Fee"] if data["Result"] == "Success" else None
    except (json.JSONDecodeError, KeyError):
        return None


def get_tx_hash(tx: dict) -> Optional[str]:
    url = join_url(BASE_URL, "/txapi/txV1/GetTxHash")
    response = _http.post(url, data=tx)

    if response.status_code != 200:
        raise RBXException

    try:
        data = response.json()
        return data["Hash"] if data["Result"] == "Success" else None
    except (json.JSONDecodeError, KeyError):
        return None


def handle_raw_transaction(tx: dict, execute: bool = False) -> bool:
    path = "SendRawTransaction" if execute else "VerifyRawTransaction"
    url = join_url(BASE_URL, f"/txapi/txV1/{path}")
    response = _http.post(url, data=tx)

    if response.status_code != 200:
        raise RBXException

    try:
        data = response.json()
        return data["Result"] == "Success"
    except (json.JSONDecodeError, KeyError):
        return False


# endregion


# region Nfts
def get_nft(id: str, attempt=0) -> Tuple[dict, int]:
    logger = logging.getLogger(__name__)
    attempt += 1

    if attempt > 5:
        logger.error("Could not get nft data after 5 tries")
        return None

    url = join_url(BASE_URL, f"/scapi/scv1/GetSmartContractData/{id}/")

    try:
        # This runs inside sync_block's per-block DB transaction — the
        # timeout bounds how long a hung CLI can hold that transaction open.
        response = _http.get(url, timeout=CLI_TIMEOUT)
    except InvalidNodePath:
        logger.error("Invalid node path for NFT %r", id)
        return None
    except Exception as e:
        logger.error(f"NFT get data exception: {e}")
        time.sleep(5)
        return get_nft(id, attempt)

    if response.status_code != 200:
        # The CLI answered and refused. Sleeping through five more attempts
        # would stall the single-slot blocks worker for 25s on a verdict that
        # will not change within the block; process_transaction records the
        # gap and the mint-recovery job retries it later.
        logger.error(
            f"NFT get data for {id} returned HTTP {response.status_code} "
            f"({len(response.content)} bytes)"
        )
        return None

    try:
        return response.json()
    except ValueError as e:
        logger.error(f"NFT get data could not parse response for {id}: {e}")
        time.sleep(5)
        return get_nft(id, attempt)


def verify_nft_ownership(sig: str) -> bool:
    logger = logging.getLogger(__name__)
    url = join_url(SHOP_BASE_URL, f"/scapi/scv1/VerifyOwnership/{sig}")

    response = _http.get(url)

    logger.debug(f"Verify NFT ownership URL: {url}")
    logger.debug(f"Verify NFT ownership response: {response.text}")

    try:
        data = response.json()
        if data["Success"] == True:
            return True
        return False
    except:
        return False


# endregion


# region Voting
def get_topics() -> Optional[dict]:
    url = join_url(BASE_URL, f"voapi/VOV1/GetAllTopics")
    response = _http.get(url, timeout=CLI_TIMEOUT)

    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except json.JSONDecodeError:
        return None


def get_network_metrics() -> Optional[dict]:
    url = join_url(BASE_URL, "api/V1/NetworkMetrics")
    response = _http.get(url)

    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except (json.JSONDecodeError, IndexError):
        return None


# endregion

# region Transactions


def has_valid_signature_shape(signature) -> bool:
    return isinstance(signature, str) and re.fullmatch(
        r"[A-Za-z0-9+/]+={0,2}\.[1-9A-HJ-NP-Za-km-z]+", signature
    ) is not None


def validate_signature(message: str, address: str, signature: str) -> bool:
    if not has_valid_signature_shape(signature):
        return False
    url = join_url(
        BASE_URL, f"txapi/TXV1/ValidateSignature/{message}/{address}/{signature}"
    )
    response = _http.get(url)

    if response.status_code != 200:
        raise RBXException

    try:
        data = response.json()
        return data["Result"] == "Success"
    except (json.JSONDecodeError, IndexError):
        return False


# endregion

# region Shop


def get_all_shops() -> Optional[list[dict]]:

    url = join_url(SHOP_CRAWLER_BASE_URL, "dstapi/DSTV1/GetDecShopStateTreiList")
    response = _http.get(url, timeout=CRAWLER_TIMEOUT)

    if response.status_code != 200:
        raise RBXException

    try:
        data = response.json()
        if data["Success"] == True:
            return data["DecShops"]
        return None
    except (json.JSONDecodeError, IndexError):
        return None


def get_shop(shop_url: str) -> Optional[dict]:
    url = join_url(
        SHOP_CRAWLER_BASE_URL, f"dstapi/DSTV1/GetNetworkDecShopInfo/{shop_url}"
    )
    response = _http.get(url, timeout=CRAWLER_TIMEOUT)

    if response.status_code != 200:
        raise RBXException

    try:
        return response.json()
    except (json.JSONDecodeError, IndexError):
        return None


def get_active_connections() -> list[dict]:
    url = join_url(SHOP_CRAWLER_BASE_URL, f"wsapi/WebShopV1/GetConnections")
    response = _http.get(url, timeout=CRAWLER_TIMEOUT)

    if response.status_code != 200:
        return False

    data = response.json()

    if "Success" not in data or data["Success"] != True:
        return False

    connected = data["Connected"] == True
    if connected:
        return data["MultiDecShop"] if "MultiDecShop" in data else []

    return []


def is_already_connected_to_shop(shop_url: str) -> bool:

    active_shops = get_active_connections()

    for shop in active_shops:
        if shop["DecShopURL"] == shop_url:
            return ping_check(shop_url)

    return False


def clear_pings():
    url = join_url(SHOP_CRAWLER_BASE_URL, f"wsapi/WebShopV1/ClearPingRequest")
    _http.get(url, timeout=CRAWLER_TIMEOUT)


def ping_check(shop_url: str, ping_id: str = None, attempt: int = 1) -> bool:

    if not ping_id:
        ping_id = get_random_string(string.ascii_letters + string.digits, 16)

    url = join_url(
        SHOP_CRAWLER_BASE_URL, f"wsapi/WebShopV1/PingShop/{ping_id}/{shop_url}"
    )
    response = _http.get(url, timeout=CRAWLER_TIMEOUT)

    data = response.json()

    if "Success" not in data or data["Success"] != True:
        logging.error("Error pinging shop")
        if attempt < 3:
            logging.info("Retrying...")
            time.sleep(1)
            return ping_check(shop_url, ping_id, attempt + 1)
        clear_pings()
        return False

    check_url = join_url(
        SHOP_CRAWLER_BASE_URL, f"wsapi/WebShopV1/CheckPingShop/{ping_id}"
    )
    check_response = _http.get(check_url, timeout=CRAWLER_TIMEOUT)

    check_data = check_response.json()
    if "Success" not in check_data or check_data["Success"] != True:
        logging.error("Error pinging shop")
        if attempt < 5:
            logging.info("Retrying...")
            time.sleep(1)
            return ping_check(shop_url, ping_id, attempt + 1)
        clear_pings()
        return False

    if check_data["Ping"]["Item1"] == True:
        logging.info("Ping successful")
        clear_pings()
        return True

    if attempt < 5:
        logging.info("Retrying...")
        time.sleep(1)
        return ping_check(shop_url, ping_id, attempt + 1)

    clear_pings()
    return False


def connect_to_shop(
    shop_url: str, attempt=1, max_attempts=5, force_new_connection=False
) -> Tuple[bool, bool]:  # [IsConnected, NewConnection]

    try:
        if not force_new_connection and is_already_connected_to_shop(shop_url):
            logging.info("Already connected to shop")
            return True, False

        address = settings.RBX_SHOP_CRAWLER_KEYPAIR_ADDRESS

        logging.info(f"Connecting to shop ({shop_url})...")

        url = join_url(
            SHOP_CRAWLER_BASE_URL, f"wsapi/WebShopV1/ConnectToDecShop/{address}/{shop_url}"
        )
        try:
            response = _http.get(url, timeout=CRAWLER_TIMEOUT)
        except requests.Timeout as e:
            logging.warning(f"No answer connecting to shop ({shop_url}): {e}")
            response = None

        if response is not None and response.text == "true":
            success = ping_check(shop_url)
            logging.info("Connected.")
            return success, True
    except InvalidNodePath:
        logging.error("Invalid shop URL %r", shop_url)
        return False, True

    if attempt < max_attempts:
        logging.info("Not connected. Trying again in 3 seconds")
        time.sleep(3)
        return connect_to_shop(
            shop_url,
            attempt + 1,
            max_attempts,
            force_new_connection=force_new_connection,
        )

    logging.error(f"Could not connect after {max_attempts}")
    return False, True


# def _get_shop_info(attempt=1, max_attempts=10) -> bool:

#     url = join_url(SHOP_BASE_URL, f"dstapi/DSTV1/GetShopInfo")
#     response = requests.get(url)

#     print(response.text)

#     if response.text == "true":
#         logging.info("Got shop info")
#         return True

#     if attempt < max_attempts:
#         logging.info("Could not get shop info. Trying again in 3 seconds")
#         time.sleep(3)
#         return _get_shop_info(attempt + 1, max_attempts)

#     logging.error(f"Could not get info after {max_attempts}")
#     return False


def _request_auction_data(listing_id: int, shop_url: str):
    logging.info(f"Requesting auction data for listing {listing_id}")

    _http.get(
        join_url(
            SHOP_CRAWLER_BASE_URL,
            f"wsapi/WebShopV1/GetShopSpecificAuction/{listing_id}/{settings.RBX_SHOP_CRAWLER_KEYPAIR_ADDRESS}/{shop_url}",
        ),
        timeout=CRAWLER_TIMEOUT,
    )

    time.sleep(0.25)
    _http.get(
        join_url(
            SHOP_CRAWLER_BASE_URL,
            f"wsapi/WebShopV1/GetShopListingBids/{listing_id}/{settings.RBX_SHOP_CRAWLER_KEYPAIR_ADDRESS}/{shop_url}",
        ),
        timeout=CRAWLER_TIMEOUT,
    )
    time.sleep(0.25)


# def request_nft_media(sc_uid: str):
#     logging.info(f"Requesting media download for {sc_uid}")
#     requests.get(join_url(SHOP_BASE_URL, f"dstapi/DSTV1/GetNFTAssets/{sc_uid}"))


def get_shop_data(shop_url: str) -> Optional[dict]:

    connected, new_connection = connect_to_shop(shop_url)

    if not connected:
        return None

    time.sleep(1)
    if new_connection:
        logging.info("Waiting 10 seconds before requesting shop data")
        time.sleep(9)

    return _finalize_data(shop_url)


def _finalize_data(shop_url: str, attempt=1):
    logging.info("Getting data")
    response = _http.get(
        join_url(SHOP_CRAWLER_BASE_URL, f"wsapi/WebShopV1/GetDecShopData"), timeout=CRAWLER_TIMEOUT
    )

    if response.status_code != 200:
        raise RBXException

    try:
        logging.info("Data retrieved")
        data = response.json()

        # print(json.dumps(data))

        if "Success" not in data or data["Success"] != True:
            logging.error(f"Success was not true. Message: {data['Message']}")
            return

        if "MultiDecShopData" not in data:
            logging.error("Key 'MultiDecShopData' not in data")
            return

        shop_dict = data["MultiDecShopData"]
        if shop_url not in shop_dict:
            logging.error(f"Could not find key {shop_url} in MultiDecShopData")
            return

        if "DecShop" not in shop_dict[shop_url]:
            logging.error(
                f"Could not find key DecShop in MultiDecShopData['{shop_url}']"
            )
            return

        d = shop_dict[shop_url]

        if "Listings" in d and d["Listings"] != None:
            for l in d["Listings"]:
                _request_auction_data(l["Id"], shop_url)

        time.sleep(1)

        try:
            updated_response = _http.get(
                join_url(SHOP_CRAWLER_BASE_URL, f"wsapi/WebShopV1/GetDecShopData"), timeout=CRAWLER_TIMEOUT
            )
            data = updated_response.json()
            updated_data = data["MultiDecShopData"][shop_url]
            d = updated_data
        except Exception as e:
            logging.error(e)
            pass

        return d

    except (json.JSONDecodeError, IndexError):
        return None


# endregion


# region Bidding


def send_raw_bid(bid: Bid) -> bool:

    if bid.is_processed:
        logging.error(f"Bid has already been processed")
        return

    if bid.status == Bid.BidStatus.ACCEPTED:
        logging.error(f"Bid has already been accepted")
        return

    if bid.status == Bid.BidStatus.REJECTED:
        logging.error(f"Bid has already been rejected")
        return

    shop = bid.listing.collection.shop
    if shop.is_third_party:
        logging.error(f"Shop is third party.")
        return

    # A shop only accepts a bid from a crawler that completed its "helo"
    # handshake since the shop last started (VX-10), and it keeps answering
    # pings without one, so an existing connection proves nothing. Each bid
    # therefore starts with a fresh handshake.
    connected, _ = connect_to_shop(shop.url, force_new_connection=True)

    if not connected:
        logging.error("Could not connect to shop")
        return

    time.sleep(2)

    time.sleep(1)

    payload = {
        "Id": bid.bid_id,
        "BidAddress": bid.address,
        "BidSignature": bid.signature,
        "BidAmount": bid.amount.normalize(),
        "MaxBidAmount": bid.amount.normalize(),
        "BidSendTime": bid.send_time,
        "IsBuyNow": bid.is_buy_now,
        "IsAutoBid": False,
        "IsProcessed": None,
        "ListingId": bid.listing.listing_id,
        "CollectionId": bid.listing.collection.collection_id,
        "PurchaseKey": bid.listing.purchase_key,
        "BidStatus": Bid.BidStatus.SENT,
        "BidSendReceive": Bid.BidSendReceive.SEND,
        "RawBid": True,
    }

    headers = {"Content-Type": "application/json"}
    json_payload = json.dumps(payload, cls=DecimalEncoder)

    logging.debug(f"Raw bid json payload: {json_payload}")

    shop_url = bid.listing.collection.shop.url

    url = join_url(
        SHOP_CRAWLER_BASE_URL,
        f"wsapi/WebShopV1/{'SendBuyNowBid' if  bid.is_buy_now else 'SendBid'}/{bid.address}/{shop_url}",
    )

    logging.info(f"Posting bid payload to {url}")

    response = _http.post(
        url,
        headers=headers,
        json=json_payload,
        timeout=CRAWLER_TIMEOUT,
    )

    if response.status_code != 200:
        raise RBXException

    try:
        data = response.json()

        success = data["Success"] == True
        if success:
            logging.info("Bid submitted successfully")

            bid.bid_id = data["BidId"]
            bid.status = data["Bid"]["BidStatus"]

            if bid.is_buy_now and bid.status == Bid.BidStatus.ACCEPTED:
                bid.listing.is_sale_complete = True
                bid.listing.save()

            bid.is_processed = True
            bid.save()

            time.sleep(3)
            _check_if_bid_is_received(bid)

    except (json.JSONDecodeError, IndexError):
        return False


def _check_if_bid_is_received(bid: Bid, attempt: int = 0):
    url = join_url(
        SHOP_CRAWLER_BASE_URL,
        f"dstapi/DSTV1/GetSingleBids/{bid.bid_id}",
    )

    logging.info(f"Checking status of bid {bid.bid_id}")

    response = _http.get(url, timeout=CRAWLER_TIMEOUT)
    try:
        data = response.json()
        success = data["Success"] == True

        if success:
            bid_status = data["Bid"]["BidStatus"]
            if bid_status is not None:
                bid.status = bid_status
                bid.save()

            success_statuses = [Bid.BidStatus.ACCEPTED, Bid.BidStatus.REJECTED]

            if bid.status in success_statuses:
                logging.info(f"Status is now {bid.status}. Returning.")
                return True

            if attempt < 10:
                logging.info(
                    f"Status is currently {bid.status}. Trying again in 3 seconds."
                )
                time.sleep(3)
                return _check_if_bid_is_received(bid, attempt + 1)

            logging.error("Could not get accepted/rejected bid in 10 tries.")

            return False

    except (json.JSONDecodeError, IndexError) as e:
        logging.error(e)

        if attempt < 10:
            logging.info("Trying again in 3 sec")
            time.sleep(3)
            return _check_if_bid_is_received(bid, attempt + 1)

        logging.error("Could not get accepted/rejected bid in 10 tries.")

        return False


# endregion

# region BTC


def get_vbtc_compile_data(rbx_address: str):

    url = join_url(BASE_URL, f"btcapi/BTCV2/GetTokenizationDetails/{rbx_address}")
    response = _http.get(url, timeout=NODE_WORK_TIMEOUT)
    data = response.json()
    if "Success" in data and data["Success"] == True:
        return {
            "SmartContractUID": data["SmartContractUID"],
            "DepositAddress": data["DepositAddress"],
            "PublicKeyProofs": data["ProofJson"],
        }

    return None


def get_default_vbtc_base64_image_data():
    url = join_url(BASE_URL, f"btcapi/BTCV2/GetDefaultImageBase")
    response = _http.get(url)
    data = response.json()
    if "Success" in data and data["Success"] == True:
        return data["ImageBase"]

    return None


# endregion


# region Testnet Faucet


def send_testnet_funds(from_address: str, to_address: str, amount: Decimal):

    if settings.FAUCET_ENABLED:
        # Strip trailing zeros (1.0 -> "1", 1.10000 -> "1.1") without the
        # scientific notation str(normalize()) produces for round numbers
        # (10 -> "1E+1"), which the CLI can't parse.
        amount_str = format(amount.normalize(), "f")
        url = join_url(
            BASE_URL, f"api/V1/SendTransaction/{from_address}/{to_address}/{amount_str}"
        )
        # The node may have paid even when its answer comes too late.
        response = _http.get(url, timeout=NODE_LONG_TIMEOUT)
        return parse_send_transaction(response.text)

    return None


def parse_send_transaction(text: str):
    """The hash from SendTransaction's answer, or None when it was refused.
    Core 9.0 answers {"Result", "Message", "Hash"}; earlier builds answered
    "Success! TxId: <hash>" or a bare error string."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        if data.get("Result") == "Success" and data.get("Hash"):
            return data["Hash"]
        return None
    if text.startswith("Success! TxId: "):
        return text[len("Success! TxId: "):].strip() or None
    return None


# endregion


def withdraw_btc(payload: dict):
    logger = logging.getLogger(__name__)

    logger.info("WITHDRAW_BTC")
    logger.info(f"PAYLOAD: {json.dumps(payload)}")

    url = join_url(BASE_URL, f"btcapi/btcv2/WithdrawalCoinRawTX")
    logger.info(f"URL: {url}")

    response = _http.post(url, json=payload, timeout=NODE_LONG_TIMEOUT)

    data = response.json()
    logger.info(f"RESPONSE: {json.dumps(data)}")
    return data


# region vBTC V2


def _never_left(error) -> bool:
    """True when a request failed before the node could have received it."""
    if isinstance(error, (requests.ConnectTimeout, InvalidNodePath)):
        return True
    cause = error.args[0] if error.args else None
    return isinstance(getattr(cause, "reason", None), NewConnectionError)


def _vbtc_v2_request(method, path, payload=None, timeout=NODE_WORK_TIMEOUT):
    """Shared helper for vBTC V2 CLI requests."""
    logger = logging.getLogger(__name__)
    url = join_url(BASE_URL, path)
    logger.info(f"VBTC_V2: {method.upper()} {url}")
    sends = path.startswith("vbtcapi/vbtc/SendRaw")
    try:
        if method == "get":
            response = _http.get(url, timeout=timeout)
        else:
            response = _http.post(url, json=payload, timeout=timeout)
        if not response.ok:
            # The node answers a refusal with HTTP 200; anything else is from
            # something in between (a proxy's error page), not an answer.
            # A 4xx turned the request away; after a 5xx it may have arrived.
            sends = sends and response.status_code >= 500
            raise ValueError(f"HTTP {response.status_code}")
        result = response.json()
        if sends and not isinstance(result, dict):
            raise ValueError("The node's answer could not be read.")
    except Exception as e:
        logger.error(f"Error in vBTC V2 request {path}: {e}")
        message = str(e)
        if sends and not _never_left(e):
            message = "The node gave no clear answer. The transaction may still have been sent."
        # No answer at all (a timeout, a refused connection, a body that is
        # not JSON), told apart from a refusal the node answered with.
        return {"Success": False, "Message": message, "Unreachable": True}

    # The CLI reports a refusal in the body with HTTP 200, and logs nothing of
    # its own on several of these paths. Unless the reason is recorded here it
    # reaches the caller once and is then gone, which leaves a failed
    # withdrawal with no account of why it failed.
    if isinstance(result, dict) and not result.get("Success", True):
        logger.error(
            f"vBTC V2 request {path} refused: {result.get('Message')}"
        )

    return result


def get_vbtc_v2_withdrawal_history(sc_uid: str):
    """A vault's withdrawals as the chain settled them: paid (WithdrawalHistory,
    with the Bitcoin txid and the report that completed each) and closed
    without payment (Refunded, with the refund and the closing block)."""
    return _vbtc_v2_request("get", f"vbtcapi/vbtc/GetWithdrawalHistory/{sc_uid}", timeout=NODE_READ_TIMEOUT)


def get_vbtc_v2_withdrawal_status(sc_uid: str):
    """A vault's withdrawal state and, for a watched vault, its Bitcoin as the
    chain records it (Bitcoin.HeldBtc, PaidOutForBridgeExitsSats, ...)."""
    return _vbtc_v2_request("get", f"vbtcapi/vbtc/GetWithdrawalStatus/{sc_uid}", timeout=NODE_READ_TIMEOUT)


def get_vbtc_v2_withdrawal_pin(sc_uid: str, request_ref: str):
    """One withdrawal (or exit part) of a watched vault, with its state."""
    from urllib.parse import quote

    return _vbtc_v2_request(
        "get", f"vbtcapi/vbtc/GetWithdrawalPin/{sc_uid}/{quote(request_ref, safe='')}", timeout=NODE_READ_TIMEOUT
    )


def get_vbtc_v2_bridge_exit(base_burn_tx_hash: str):
    """The bridge exit the chain holds for a Base burn, with each watched
    vault's part."""
    return _vbtc_v2_request("get", f"vbtcapi/vbtc/GetBridgeExit/{base_burn_tx_hash}", timeout=NODE_READ_TIMEOUT)


# MPC Ceremony (DKG)

def prepare_vbtc_v2_ceremony(owner_address: str):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/PrepareMPCCeremonyRaw",
        {"OwnerAddress": owner_address},
    )


def execute_vbtc_v2_ceremony(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/ExecuteMPCCeremonyRaw",
        payload,
    )


def get_vbtc_v2_ceremony_status(ceremony_id: str):
    path = f"vbtcapi/vbtc/GetCeremonyStatus/{ceremony_id}"
    _check_node_path(join_url(BASE_URL, path))
    return _vbtc_v2_request("get", path, timeout=10)


# Contract Creation

def get_raw_create_contract_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/GetRawCreateContractTxData",
        payload,
        timeout=NODE_LONG_TIMEOUT,
    )


def send_raw_create_contract_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/SendRawCreateContractTx",
        payload,
        timeout=NODE_LONG_TIMEOUT,
    )


# Transfer

def get_raw_transfer_vbtc_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/GetRawTransferVBTCData",
        payload,
    )


def send_raw_transfer_vbtc_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/SendRawTransferVBTCTx",
        payload,
        timeout=NODE_LONG_TIMEOUT,
    )


# Withdrawal Request

def get_raw_request_withdrawal_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/GetRawRequestWithdrawalTxData",
        payload,
    )


def get_raw_request_withdrawal_multi_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/GetRawRequestWithdrawalMultiTxData",
        payload,
    )


def send_raw_request_withdrawal_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/SendRawRequestWithdrawalTx",
        payload,
        timeout=NODE_LONG_TIMEOUT,
    )


# Withdrawal Complete (FROST)

def prepare_complete_withdrawal(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/PrepareCompleteWithdrawalRaw",
        payload,
        timeout=NODE_LONG_TIMEOUT,
    )


def execute_complete_withdrawal(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/ExecuteCompleteWithdrawalRaw",
        payload,
        timeout=180,
    )


# Withdrawal Complete TX (Type 28 — after BTC broadcast)

def get_raw_complete_withdrawal_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/GetRawCompleteWithdrawalTxData",
        payload,
    )


def send_raw_complete_withdrawal_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/SendRawCompleteWithdrawalTx",
        payload,
        timeout=NODE_LONG_TIMEOUT,
    )


# Withdrawal Cancel

def get_raw_cancel_withdrawal_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/GetRawCancelWithdrawalTxData",
        payload,
    )


def send_raw_cancel_withdrawal_tx(payload: dict):
    return _vbtc_v2_request(
        "post",
        "vbtcapi/vbtc/SendRawCancelWithdrawalTx",
        payload,
        timeout=NODE_LONG_TIMEOUT,
    )


# Ownership Transfer

def vbtc_v2_beacon_upload(sc_uid: str, to_address: str, signature: str):
    """Beacon upload via the V2 CLI (BASE_URL), not the shop CLI."""
    logger = logging.getLogger(__name__)
    url = join_url(
        BASE_URL,
        f"txapi/txV1/CreateBeaconUploadRequest/{sc_uid}/{to_address}/{signature}",
    )
    try:
        response = _http.get(url, timeout=15)
        data = response.json()
        if data.get("Success"):
            return {"success": True, "locator": data.get("Locator")}
        return {"success": False, "message": data.get("Message", "Beacon upload failed")}
    except InvalidNodePath:
        raise
    except Exception as e:
        logger.error(f"V2 beacon upload failed: {e}")
        return {"success": False, "message": str(e)}


def get_vbtc_v2_ownership_transfer_data(sc_uid: str, to_address: str, locator: str):
    path = f"vbtcapi/vbtc/GetVBTCOwnershipTransferData/{sc_uid}/{to_address}/{locator}"
    _check_node_path(join_url(BASE_URL, path))
    return _vbtc_v2_request("get", path)


# endregion


# region Names (ADNR)


def _name_lookup(path: str) -> dict:
    """GET a V2 name lookup. Core returns the JSON as a string body; a body
    that is itself a JSON string is decoded twice. Raises RBXException when
    the node does not answer, so an outage is never read as "no name"."""
    url = join_url(BASE_URL, path)
    _check_node_path(url)
    try:
        response = _get_session().get(url, timeout=NODE_READ_TIMEOUT)
    except requests.RequestException as e:
        raise RBXException(f"Name lookup {path} failed: {e}") from e
    if response.status_code != 200:
        raise RBXException(f"Name lookup {path} answered {response.status_code}")
    try:
        body = response.json()
        if isinstance(body, str):
            body = json.loads(body)
    except (json.JSONDecodeError, ValueError) as e:
        raise RBXException(f"Name lookup {path} answered something that is not JSON") from e
    if not isinstance(body, dict):
        raise RBXException(f"Name lookup {path} answered an unexpected shape")
    return body


def resolve_name(name: str) -> Optional[str]:
    """The node's answer for a name (V2/ResolveAdnr): the owner's VFX address
    for a .vfx or .rbx name, the Bitcoin address for a .btc name; None when
    the node holds no such name."""
    from urllib.parse import quote

    body = _name_lookup(f"api/V2/ResolveAdnr/{quote(name, safe='')}")
    return body.get("Address") if body.get("Success") else None


def resolve_address_name(address: str, asset: str) -> Optional[str]:
    """The name the node holds for an address (V2/ResolveAddressAdnr): asset
    "rbx" looks a VFX address up among VFX names, "btc" a Bitcoin address
    among BTC names. None when it holds none."""
    from urllib.parse import quote

    body = _name_lookup(f"api/V2/ResolveAddressAdnr/{quote(address, safe='')}/{asset}")
    return body.get("Adnr") if body.get("Success") else None


# endregion
