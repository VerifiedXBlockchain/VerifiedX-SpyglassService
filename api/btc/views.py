import logging
import math
import re
import requests
from decimal import Decimal
from datetime import datetime
from django.utils import timezone
from django.core.cache import cache
from django.db import connection
from django.db.models import Case, F, Max, Q, Value, When
from rest_framework.exceptions import Throttled
from rest_framework.response import Response
from rest_framework.generics import GenericAPIView, RetrieveAPIView
from api.btc.constants import FALLBACK_VBTC_IMAGE_DATA
from rbx.vbtc_dispatch import refresh_watched_backing
from api.btc.serializers import (
    VbtcTokenSerializer,
    VbtcV2TokenSerializer,
    VbtcV2TokenTransferSerializer,
    VbtcV2WalletTokenSerializer,
    VbtcV2WithdrawalRequestSerializer,
    vbtc_v2_token_serializer_class,
)
from api.pagination import StandardPagination
from api.prefetch import prefetch_nft_listings
from api.slots import LOOKUP_SLOTS, NODE_SLOTS, SEND_SLOTS
from rbx.client import (
    get_default_vbtc_base64_image_data,
    get_vbtc_compile_data,
    prepare_vbtc_v2_ceremony,
    execute_vbtc_v2_ceremony,
    get_vbtc_v2_ceremony_status,
    get_raw_create_contract_tx,
    send_raw_create_contract_tx,
    get_raw_transfer_vbtc_tx,
    send_raw_transfer_vbtc_tx,
    get_raw_request_withdrawal_tx,
    get_raw_request_withdrawal_multi_tx,
    send_raw_request_withdrawal_tx,
    prepare_complete_withdrawal,
    execute_complete_withdrawal,
    get_raw_complete_withdrawal_tx,
    send_raw_complete_withdrawal_tx,
    get_raw_cancel_withdrawal_tx,
    send_raw_cancel_withdrawal_tx,
    vbtc_v2_beacon_upload,
    get_vbtc_v2_ownership_transfer_data,
)
from rbx.models import (
    Block,
    Price,
    VbtcToken,
    VbtcTokenAmountTransfer,
    VbtcV2Token,
    VbtcV2TokenTransfer,
    VbtcV2WithdrawalRequest,
)
from rbx.vbtc_gates import bitcoin_attestation_height, bitcoin_attestation_record_height, served_height
from btc.btc_client import BtcClient
from btc.client import (
    BtcAddressNotFound,
    BtcExplorerClient,
    BtcOffsetUnsupported,
    BtcProviderUnavailable,
)
from api.decorators import cache_request
from django.utils.decorators import method_decorator
from django.conf import settings


@method_decorator(cache_request(settings.CACHE_TIMEOUT_LONG), name="get")
class BtcAddressView(GenericAPIView):

    def get(self, request, *args, **kwargs):

        address = kwargs.get("address", None)
        offset = request.query_params.get("offset", 0)

        if not address:
            return Response({"message": "address required"}, status=400)

        try:
            offset = int(offset)
        except (TypeError, ValueError):
            return Response({"message": "offset must be an integer"}, status=400)

        try:
            with LOOKUP_SLOTS:
                data = BtcExplorerClient().get_address(address, offset)
        except BtcOffsetUnsupported as e:
            return Response({"message": str(e)}, status=400)
        except BtcAddressNotFound:
            return Response({"message": "Invalid Bitcoin address for this network"}, status=400)
        except BtcProviderUnavailable:
            return Response(
                {"message": "Bitcoin address data is unavailable, try again later"},
                status=503,
            )

        return Response(data, status=200)


class VbtcCompileDataView(GenericAPIView):

    def get(self, request, *args, **kwargs):

        address = kwargs["address"]

        # Asked once: a client that wants to wait for the node asks again.
        with LOOKUP_SLOTS:
            data = get_vbtc_compile_data(address)
        if data:
            return Response(data, status=200)

        return Response(
            {"error": "could not resolve data after 5 attempts"}, status=500
        )


class VbtcDefaultImageView(GenericAPIView):

    def get(self, request, *args, **kwargs):

        with LOOKUP_SLOTS:
            data = get_default_vbtc_base64_image_data()
        if data:
            return Response({"data": data}, status=200)

        return Response({"data": FALLBACK_VBTC_IMAGE_DATA})


class VbtcListView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        vfx_address = self.kwargs["vfx_address"]

        transfers = VbtcTokenAmountTransfer.objects.filter(address=vfx_address)

        sc_identifiers = []
        for transfer in transfers:
            sc_identifiers.append(transfer.token.sc_identifier)

        for token in (
            VbtcToken.objects.filter(owner_address=vfx_address)
            .exclude(sc_identifier="2442522a3fd34270b77a64b07eb34b7f:1736792655")
            .exclude(sc_identifier="320c5271fc04465cb24c4f1cd48affd4:1736625395")
        ):
            sc_identifiers.append(token.sc_identifier)

        tokens = (
            VbtcToken.objects.filter(sc_identifier__in=sc_identifiers)
            .exclude(sc_identifier="2442522a3fd34270b77a64b07eb34b7f:1736792655")
            .exclude(sc_identifier="320c5271fc04465cb24c4f1cd48affd4:1736625395")
            .order_by('-created_at')
        )

        results = VbtcTokenSerializer(tokens, many=True).data

        return Response({"results": results}, status=200)


class VbtcListAllView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        tokens = (
            VbtcToken.objects.all()
            .exclude(sc_identifier="2442522a3fd34270b77a64b07eb34b7f:1736792655")
            .exclude(sc_identifier="320c5271fc04465cb24c4f1cd48affd4:1736625395")
        )

        transfers = VbtcTokenAmountTransfer.objects.all()
        sc_identifiers = []
        for transfer in transfers:
            sc_identifiers.append(transfer.token.sc_identifier)

        for token in (
            VbtcToken.objects.all()
            .exclude(sc_identifier="2442522a3fd34270b77a64b07eb34b7f:1736792655")
            .exclude(sc_identifier="320c5271fc04465cb24c4f1cd48affd4:1736625395")
        ):
            sc_identifiers.append(token.sc_identifier)

        tokens = VbtcToken.objects.filter(sc_identifier__in=sc_identifiers).order_by('-created_at')

        results = VbtcTokenSerializer(tokens, many=True).data

        return Response({"results": results}, status=200)


class VbtcDetailView(RetrieveAPIView):
    serializer_class = VbtcTokenSerializer
    queryset = (
        VbtcToken.objects.all()
        .exclude(sc_identifier="2442522a3fd34270b77a64b07eb34b7f:1736792655")
        .exclude(sc_identifier="320c5271fc04465cb24c4f1cd48affd4:1736625395")
    )

    lookup_field = "sc_identifier"

    def get(self, request, *args, **kwargs):
        return self.retrieve(request, *args, **kwargs)


class VbtcV2ListAllView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        tokens = VbtcV2Token.objects.select_related("nft__mint_transaction").order_by("-created_at")
        serializer_class = vbtc_v2_token_serializer_class(request)
        # Unpaginated unless the caller opts in with `view=wallet` and sends
        # `page` or `limit`; then the standard page envelope (count, page,
        # num_pages, results). The explorer app already sends `page` without
        # `view` and reads every vault from the one response.
        wants_page = "page" in request.query_params or "limit" in request.query_params
        if serializer_class is VbtcV2WalletTokenSerializer and wants_page:
            # Vaults minted in one block share created_at: a unique
            # tie-break keeps each vault on one page between requests.
            paginator = StandardPagination()
            page = paginator.paginate_queryset(tokens.order_by("-created_at", "-sc_identifier"), request, view=self)
            return paginator.get_paginated_response(serializer_class(page, many=True).data)
        results = serializer_class(tokens, many=True).data
        return Response({"results": results}, status=200)


class VbtcV2ListView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        vfx_address = self.kwargs["vfx_address"]

        # The contracts of every transfer to or from the address, read in
        # one query instead of one per transfer.
        sc_identifiers = set(
            VbtcV2TokenTransfer.objects.filter(
                Q(to_address=vfx_address) | Q(from_address=vfx_address)
            ).values_list("token__sc_identifier", flat=True)
        )

        owned = VbtcV2Token.objects.filter(
            Q(owner_address=vfx_address) | Q(pending_owner_address=vfx_address)
        ).select_related("pending_owner_transaction")
        for token in owned:
            if token.current_owner() == vfx_address:
                sc_identifiers.add(token.sc_identifier)

        tokens = list(
            VbtcV2Token.objects.filter(sc_identifier__in=sc_identifiers)
            .select_related("nft__mint_transaction", "pending_owner_transaction")
            .order_by("-created_at")
        )
        prefetch_nft_listings([token.nft for token in tokens])

        results = vbtc_v2_token_serializer_class(request)(tokens, many=True).data
        return Response({"results": results}, status=200)


class VbtcV2DetailView(RetrieveAPIView):
    # Serves the row as indexed. The deposit balance comes from the 10-minute
    # update_vbtc_balances sweep, not a live provider call: that call ran
    # inside the request, and a slow provider ladder held gunicorn workers
    # past their timeout, so wallets polling this endpoint never got an answer.
    serializer_class = VbtcV2TokenSerializer
    queryset = VbtcV2Token.objects.select_related("nft__mint_transaction")
    lookup_field = "sc_identifier"

    def get(self, request, *args, **kwargs):
        token = self.get_object()
        # A watched vault's backing is the node's figure, so the view asks the
        # node (short timeouts), throttled per token so wallet polling is not
        # one node call per request. A legacy vault never makes the provider
        # call here: it held gunicorn workers on mainnet; the sweep covers it.
        throttle_key = f"vbtcv2:balance_refresh:{token.sc_identifier}"
        if token.is_watched and cache.add(throttle_key, 1, timeout=15):
            try:
                with NODE_SLOTS:
                    refresh_watched_backing(token)
                token.refresh_from_db()
            except Throttled:
                pass  # The stored figure answers; the next refresh is seconds away.
        return Response(self.get_serializer(token).data)

    def get_serializer_class(self):
        return vbtc_v2_token_serializer_class(self.request)


class VbtcV2HeightsView(GenericAPIView):
    """The vBTC attestation heights of this network: from record_height a new
    vault is watched; from enforcement_height older vaults are frozen. Null
    while Core has not set a height (mainnet before the 9.0 release)."""

    def get(self, request, *args, **kwargs):
        return Response(
            {
                "record_height": served_height(bitcoin_attestation_record_height()),
                "enforcement_height": served_height(bitcoin_attestation_height()),
                "latest_block_height": Block.objects.aggregate(v=Max("height"))["v"],
            },
            status=200,
        )


class VbtcV2TransfersView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        sc_identifier = self.kwargs["sc_identifier"]
        transfers = VbtcV2TokenTransfer.objects.filter(
            token__sc_identifier=sc_identifier
        ).order_by("-created_at")
        results = VbtcV2TokenTransferSerializer(transfers, many=True).data
        return Response({"results": results}, status=200)


class VbtcV2WithdrawalsView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        sc_identifier = self.kwargs["sc_identifier"]
        withdrawals = VbtcV2WithdrawalRequest.objects.filter(
            token__sc_identifier=sc_identifier
        ).order_by("-created_at")
        results = VbtcV2WithdrawalRequestSerializer(withdrawals, many=True).data
        return Response({"results": results}, status=200)


def _node_message(result):
    """The reason the node gave for refusing, or None when it did not answer
    (a timeout, a refused connection, a body that is not JSON), so a wallet
    can show the node's own words and tell a refusal from an outage."""
    if result.get("Unreachable"):
        return None
    return result.get("Message") or None


def _vbtc_v2_proxy(cli_func, payload, error_msg="Operation failed", slots=NODE_SLOTS):
    """Shared proxy helper — calls CLI, normalizes response."""
    with slots:
        result = cli_func(payload) if payload is not None else cli_func()
    success = result.get("Success", False)
    if success:
        return Response({"success": True, **{k: v for k, v in result.items() if k != "Success"}})
    return Response(
        {
            "success": False,
            "message": result.get("Message", error_msg),
            "raw": result,
            "node_message": _node_message(result),
        },
        status=500,
    )


def _require_fields(data, fields):
    """Validate required fields, return error Response or None."""
    for field in fields:
        if not data.get(field):
            return Response({"success": False, "message": f"{field} required"}, status=400)
    return None


# --- MPC Ceremony ---


class VbtcV2CeremonyPrepareView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["owner_address"])
        if err:
            return err

        owner_address = request.data["owner_address"]
        with NODE_SLOTS:
            result = prepare_vbtc_v2_ceremony(owner_address)
        success = result.get("Success", False)

        if success:
            _remember_rerun_uids(result)
            return Response({
                "success": True,
                "ceremony_id": result.get("CeremonyId"),
                "session_id": result.get("SessionId"),
                "messages_to_sign": {
                    "start_message": result.get("StartMessage"),
                    "start_timestamp": result.get("StartTimestamp"),
                    "share_distribution_message": result.get("ShareDistributionMessage"),
                    "share_distribution_timestamp": result.get("ShareDistributionTimestamp"),
                },
                "sessions": _ceremony_sessions(result),
                "validator_count": result.get("ValidatorCount"),
                "threshold": result.get("Threshold"),
            })

        return Response(
            {
                "success": False,
                "message": result.get("Message", "Ceremony preparation failed"),
                "node_message": _node_message(result),
            },
            status=500,
        )


class VbtcV2CeremonyExecuteView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        if request.data.get("sessions") is not None:
            return self._post_sessions(request)

        err = _require_fields(request.data, [
            "ceremony_id", "session_id", "owner_address",
            "start_signature", "start_timestamp",
            "share_distribution_signature", "share_distribution_timestamp",
        ])
        if err:
            return err

        payload = {
            "CeremonyId": request.data["ceremony_id"],
            "SessionId": request.data["session_id"],
            "OwnerAddress": request.data["owner_address"],
            "StartSignature": request.data["start_signature"],
            "StartTimestamp": request.data["start_timestamp"],
            "ShareDistributionSignature": request.data["share_distribution_signature"],
            "ShareDistributionTimestamp": request.data["share_distribution_timestamp"],
        }
        return _vbtc_v2_proxy(execute_vbtc_v2_ceremony, payload, "Ceremony execution failed", SEND_SLOTS)

    def _post_sessions(self, request):
        """Every text of every session signed, as `sessions` from the prepare response came back with signatures.
        The first session is the ceremony's own run, the others its reruns, in the order prepare gave them."""
        err = _require_fields(request.data, ["ceremony_id", "session_id", "owner_address"])
        if err:
            return err
        sessions = request.data["sessions"]
        if not isinstance(sessions, list) or not 1 <= len(sessions) <= _MAX_CEREMONY_SESSIONS:
            return _bad_request(f"sessions must be a list of 1 to {_MAX_CEREMONY_SESSIONS} sessions")

        rerun_uids = cache.get(f"{_CEREMONY_UIDS_PREFIX}{request.data['ceremony_id']}") or {}
        signed = []
        for index, session in enumerate(sessions):
            fields, error = _ceremony_session_fields(session)
            if error:
                return _bad_request(error)
            if index > 0:
                uid = session.get("contract_uid") or rerun_uids.get(fields["SessionId"])
                if uid is not None and (not isinstance(uid, str) or not uid):
                    return _bad_request(f"contract_uid of session {fields['SessionId']} must be text")
                if uid:
                    fields["ContractUid"] = uid
            signed.append(fields)
        if signed[0]["SessionId"] != request.data["session_id"]:
            return _bad_request("the first session must be session_id")
        if len({fields["SessionId"] for fields in signed}) != len(signed):
            return _bad_request("each session may appear once")

        payload = {
            "CeremonyId": request.data["ceremony_id"],
            "OwnerAddress": request.data["owner_address"],
            **signed[0],
        }
        if len(signed) > 1:
            payload["RetrySessions"] = signed[1:]
        return _vbtc_v2_proxy(execute_vbtc_v2_ceremony, payload, "Ceremony execution failed", SEND_SLOTS)


# A ceremony session's texts to sign, as Core names them: `<Name>Message`, with `<Name>Timestamp` beside it when the
# text carries a time, and the owner's signature going back as `<Name>Signature` (and the time as `<Name>Timestamp`).
# Clients get each text under the snake_case of <Name> ("start", "share_distribution"), sign every one in the order
# given and return the signatures under the same key, so a text Core adds reaches them with no change here or there.
_CEREMONY_TEXT_FIELD = re.compile(r"^([A-Z][A-Za-z0-9]*)Message$")
_CEREMONY_TEXT_KEY = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
# A delegated ceremony is offered 32 sessions (Core FrostMPCService.MaxDelegatedDkgAttempts, 044e4ef6), one signed by the
# owner alone 6; twice the larger, room to grow, still bounded.
_MAX_CEREMONY_SESSIONS = 64
_MAX_CEREMONY_TEXTS = 8


def _bad_request(message):
    return Response({"success": False, "message": message}, status=400)


def _ceremony_texts(session):
    texts = []
    for field, value in session.items():
        match = _CEREMONY_TEXT_FIELD.match(field)
        if not match or not isinstance(value, str):
            continue
        name = match.group(1)
        text = {"key": re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower(), "message": value}
        if isinstance(session.get(f"{name}Timestamp"), int):
            text["timestamp"] = session[f"{name}Timestamp"]
        texts.append(text)
    return texts


def _ceremony_sessions(result):
    """The ceremony's own session, then each rerun session, with every text the owner signs."""
    sessions = [{"session_id": result.get("SessionId"), "messages": _ceremony_texts(result)}]
    for retry in result.get("RetrySessions") or []:
        if isinstance(retry, dict):
            session = {"session_id": retry.get("SessionId"), "messages": _ceremony_texts(retry)}
            if isinstance(retry.get("ContractUid"), str) and retry["ContractUid"]:
                session["contract_uid"] = retry["ContractUid"]
            sessions.append(session)
    return sessions


# Each rerun runs under its own vault UID, which Core hands out at prepare and needs back at execute beside the owner's
# delegation for that UID. Spyglass keeps them for as long as Core keeps the ceremony's coordinator key (an hour), so
# clients that only return signatures still work; a client that sends `contract_uid` back is taken at its word.
_CEREMONY_UIDS_PREFIX = "vbtc_ceremony_uids:"
_CEREMONY_UIDS_TTL = 60 * 60


def _remember_rerun_uids(result):
    uids = {
        retry["SessionId"]: retry["ContractUid"]
        for retry in result.get("RetrySessions") or []
        if isinstance(retry, dict)
        and isinstance(retry.get("SessionId"), str)
        and isinstance(retry.get("ContractUid"), str)
        and retry["ContractUid"]
    }
    if uids and result.get("CeremonyId"):
        cache.set(f"{_CEREMONY_UIDS_PREFIX}{result['CeremonyId']}", uids, _CEREMONY_UIDS_TTL)


def _ceremony_session_fields(session):
    """One signed session as Core's field names, or an error."""
    if not isinstance(session, dict) or not isinstance(session.get("session_id"), str) or not session["session_id"]:
        return None, "each session needs a session_id"
    signatures = session.get("signatures")
    if not isinstance(signatures, list) or not 1 <= len(signatures) <= _MAX_CEREMONY_TEXTS:
        return None, f"each session needs 1 to {_MAX_CEREMONY_TEXTS} signatures"
    fields = {"SessionId": session["session_id"]}
    for signature in signatures:
        key = signature.get("key") if isinstance(signature, dict) else None
        if not isinstance(key, str) or not _CEREMONY_TEXT_KEY.match(key):
            return None, "each signature needs a key from the prepare response"
        if not isinstance(signature.get("signature"), str) or not signature["signature"]:
            return None, f"signature {key} is empty"
        name = "".join(part.capitalize() for part in key.split("_"))
        if f"{name}Signature" in fields:
            return None, f"signature {key} appears twice in one session"
        fields[f"{name}Signature"] = signature["signature"]
        timestamp = signature.get("timestamp")
        if timestamp is not None:
            if not isinstance(timestamp, int) or isinstance(timestamp, bool):
                return None, f"timestamp of {key} must be an integer"
            fields[f"{name}Timestamp"] = timestamp
    return fields, None


class VbtcV2CeremonyStatusView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        ceremony_id = self.kwargs["ceremony_id"]
        with SEND_SLOTS:
            result = get_vbtc_v2_ceremony_status(ceremony_id)
        success = result.get("Success", False)

        if success:
            return Response({
                "success": True,
                "status": result.get("Status"),
                "progress": result.get("ProgressPercentage", 0),
                "message": result.get("Message", ""),
                "raw": result,
            })

        message = result.get("Message") or "Could not get ceremony status"
        if result.get("Unreachable"):
            status_code = 503
        elif message.startswith("Ceremony not found"):
            status_code = 404
        else:
            status_code = 500

        return Response(
            {"success": False, "message": message, "raw": result},
            status=status_code,
        )


# --- Contract Creation ---


class VbtcV2CreateContractPrepareView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, [
            "owner_address", "name", "description", "ticker", "ceremony_id",
            "timestamp", "unique_id", "owner_signature",
        ])
        if err:
            return err

        payload = {
            "OwnerAddress": request.data["owner_address"],
            "Name": request.data["name"],
            "Description": request.data["description"],
            "Ticker": request.data["ticker"],
            "CeremonyId": request.data["ceremony_id"],
            "Timestamp": request.data["timestamp"],
            "UniqueId": request.data["unique_id"],
            "OwnerSignature": request.data["owner_signature"],
        }
        return _vbtc_v2_proxy(get_raw_create_contract_tx, payload, "Contract TX preparation failed")


class VbtcV2CreateContractSendView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["hash", "signature", "public_key"])
        if err:
            return err

        payload = {
            "Hash": request.data["hash"],
            "Signature": request.data["signature"],
            "PublicKey": request.data["public_key"],
        }
        return _vbtc_v2_proxy(send_raw_create_contract_tx, payload, "Contract TX send failed", SEND_SLOTS)


# --- Transfer ---


class VbtcV2TransferPrepareView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["sc_identifier", "from_address", "to_address", "amount"])
        if err:
            return err

        payload = {
            "SmartContractUID": request.data["sc_identifier"],
            "FromAddress": request.data["from_address"],
            "ToAddress": request.data["to_address"],
            "Amount": request.data["amount"],
        }
        return _vbtc_v2_proxy(get_raw_transfer_vbtc_tx, payload, "Transfer TX preparation failed")


class VbtcV2TransferSendView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["hash", "signature", "public_key"])
        if err:
            return err

        payload = {
            "Hash": request.data["hash"],
            "Signature": request.data["signature"],
            "PublicKey": request.data["public_key"],
        }
        return _vbtc_v2_proxy(send_raw_transfer_vbtc_tx, payload, "Transfer TX send failed", SEND_SLOTS)


# --- Withdrawal Request ---


class VbtcV2WithdrawRequestPrepareView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["sc_identifier", "requestor_address", "btc_address", "amount", "fee_rate"])
        if err:
            return err

        payload = {
            "SmartContractUID": request.data["sc_identifier"],
            "RequestorAddress": request.data["requestor_address"],
            "BTCAddress": request.data["btc_address"],
            "Amount": request.data["amount"],
            "FeeRate": request.data["fee_rate"],
        }
        return _vbtc_v2_proxy(get_raw_request_withdrawal_tx, payload, "Withdrawal request TX preparation failed")


def _valid_withdrawal_input(entry):
    """One `inputs` entry as Core reads it: a non-empty string vault id and a
    positive, finite JSON number. Anything else (a list or object id, a
    numeric string, a bool) is refused here rather than forwarded."""
    if not isinstance(entry, dict):
        return False
    sc_identifier = entry.get("sc_identifier")
    amount = entry.get("amount")
    if not isinstance(sc_identifier, str) or not sc_identifier.strip():
        return False
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return False
    try:
        return math.isfinite(amount) and amount > 0
    except OverflowError:  # a JSON integer past the float range
        return False


class VbtcV2WithdrawRequestMultiPrepareView(GenericAPIView):
    """One withdrawal request drawn from several vaults: a proxy for Core's
    GetRawRequestWithdrawalMultiTxData, with its input and answer (Hash,
    HashPreimage, Data, Allocations, ...) unchanged. `inputs` is optional:
    a wallet that names its shares gets them checked against the state trei
    (balance, the per-share fee floor, at most 10 vaults, the destination);
    without it Core allocates from chain state, largest first. Core answers
    with the single-vault shape when one vault covers the total. The signed
    hash goes through withdraw/request/send/.
    """

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["requestor_address", "btc_address", "total_amount", "fee_rate"])
        if err:
            return err

        payload = {
            "RequestorAddress": request.data["requestor_address"],
            "BTCAddress": request.data["btc_address"],
            "TotalAmount": request.data["total_amount"],
            "FeeRate": request.data["fee_rate"],
        }

        inputs = request.data.get("inputs")
        if inputs is not None:
            if not isinstance(inputs, list) or not inputs or not all(_valid_withdrawal_input(i) for i in inputs):
                return Response(
                    {"success": False, "message": "inputs must be a list of {sc_identifier, amount}"},
                    status=400,
                )
            payload["Inputs"] = [{"SCUID": i["sc_identifier"], "Amount": i["amount"]} for i in inputs]

        if request.data.get("unique_id"):
            payload["UniqueId"] = request.data["unique_id"]

        return _vbtc_v2_proxy(
            get_raw_request_withdrawal_multi_tx, payload, "Multi-vault withdrawal request TX preparation failed"
        )


class VbtcV2WithdrawRequestSendView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["hash", "signature", "public_key"])
        if err:
            return err

        payload = {
            "Hash": request.data["hash"],
            "Signature": request.data["signature"],
            "PublicKey": request.data["public_key"],
        }
        return _vbtc_v2_proxy(send_raw_request_withdrawal_tx, payload, "Withdrawal request TX send failed", SEND_SLOTS)


# --- Withdrawal Complete (FROST) ---


class VbtcV2WithdrawCompletePrepareView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["sc_identifier", "withdrawal_request_hash", "owner_address"])
        if err:
            return err

        payload = {
            "SmartContractUID": request.data["sc_identifier"],
            "WithdrawalRequestHash": request.data["withdrawal_request_hash"],
            "OwnerAddress": request.data["owner_address"],
        }
        return _vbtc_v2_proxy(prepare_complete_withdrawal, payload, "Withdrawal complete preparation failed")


import json as _json
import threading
import time
import uuid

from django.core.cache import cache as _cache

FROST_JOB_PREFIX = "frost_job:"
# Pending: must outlive the LONGEST possible ceremony, not the average one —
# slow ElectrumX pushed real ceremonies past 4 minutes (2026-08-13), and a
# pending entry that expires mid-run reports "Job not found" for a job that is
# still working.
FROST_JOB_TTL = 60 * 60
# Terminal results — success AND failure — must outlive the polling client by
# a wide margin. A failure's message is the only account of why a withdrawal
# did not go through. A SUCCESS result is more critical still: its
# signed_btc_tx_hex is the only recovery artifact for a signed Bitcoin
# transaction the client failed to broadcast — at the original 300s TTL a
# wallet timeout turned a fully signed withdrawal into "contact support"
# (2026-08-13, Issue #3).
FROST_JOB_RESULT_TTL = 24 * 60 * 60
# Seconds to wait before each further attempt to store a finished job.
FROST_JOB_STORE_PAUSES = (0.5, 1, 2, 4)


def _store_frost_result(job_id, job):
    """Keep a finished job for the status route, trying again when the cache
    does not take it. Never raises: a job that cannot be stored stays pending,
    and the status route finds a signed one through its withdrawal row."""
    value = _json.dumps(job)
    for pause in (*FROST_JOB_STORE_PAUSES, None):
        try:
            _cache.set(f"{FROST_JOB_PREFIX}{job_id}", value, FROST_JOB_RESULT_TTL)
            return
        except Exception as e:
            logging.warning(f"Could not store FROST job {job_id}: {e}")
        if pause is not None:
            time.sleep(pause)
    logging.error(f"FROST job {job_id} finished as {job['status']} but could not be stored")


def _signed_frost_result(job):
    """The result of a job still marked pending whose signing is recorded on
    its withdrawal, or None. Only a signing after the job started counts: an
    earlier one belongs to an earlier job."""
    if not job.get("started_at"):
        return None
    try:
        withdrawal = (
            VbtcV2WithdrawalRequest.objects.filter(
                request_transaction__hash=job["withdrawal_request_hash"],
                token__sc_identifier=job["sc_identifier"],
                signed_at__gte=datetime.fromisoformat(job["started_at"]),
            )
            .exclude(signed_btc_tx_hex="")
            .first()
        )
    except Exception as e:
        logging.warning(f"Could not look up the signing of a pending FROST job: {e}")
        return None
    if withdrawal is None:
        return None
    return {
        "Success": True,
        "SignedBTCTxHex": withdrawal.signed_btc_tx_hex,
        "SmartContractUID": job["sc_identifier"],
        "WithdrawalRequestHash": job["withdrawal_request_hash"],
    }


def _mark_withdrawal_signed(withdrawal_request_hash, signed_btc_tx_hex, sc_identifier=None):
    """Record that a FROST ceremony produced a signed Bitcoin transaction.

    Nothing else records this. btc_transaction_hash is only written when the
    Type 28 completion lands, so between signing and that completion a
    withdrawal whose Bitcoin transaction is on the wire looks exactly like one
    that was never signed at all. That difference is the whole retry decision:
    retrying re-runs the ceremony and can put a SECOND Bitcoin transaction on
    the network, paying the destination twice.
    """

    # Scoped to the contract when the caller names one: a multi-contract
    # request has one row per contract under the same request hash, and the
    # ceremony signs exactly one of them.
    rows = VbtcV2WithdrawalRequest.objects.filter(
        request_transaction__hash=withdrawal_request_hash
    )
    if sc_identifier:
        rows = rows.filter(token__sc_identifier=sc_identifier)

    try:
        # One statement, evaluated against whatever is committed at the time
        # the UPDATE runs. Reading the row, deciding, and saving would leave a
        # window in which the Type 28 completion — indexed by the sync worker,
        # a different process entirely — commits between the read and the
        # write, and this would then overwrite COMPLETED with PENDING_BTC. That
        # withdrawal is finished and its BTC has left, but PENDING_BTC is a
        # fund-committing status, so it would re-reserve the amount and block
        # the next withdrawal.
        #
        # The signing evidence is written unconditionally: a signed, spendable
        # transaction exists whatever the row says about it. Only the status is
        # conditional, and a status the chain has already settled wins.
        updated = rows.update(
            signed_btc_tx_hex=signed_btc_tx_hex,
            signed_at=timezone.now(),
            status=Case(
                When(
                    status__in=VbtcV2WithdrawalRequest.TERMINAL_STATUSES
                    + (VbtcV2WithdrawalRequest.Status.CANCELLATION_REQUESTED,),
                    then=F("status"),
                ),
                default=Value(VbtcV2WithdrawalRequest.Status.PENDING_BTC),
            ),
        )
    except Exception as e:
        logging.error(
            f"Could not record FROST signing for withdrawal request "
            f"{withdrawal_request_hash}: {e}"
        )
        return

    if not updated:
        # Signing succeeded for something the explorer never indexed. Loud,
        # because the signature exists whether or not there is a row for it.
        logging.error(
            f"FROST signed withdrawal request {withdrawal_request_hash} but no "
            f"indexed withdrawal matches it — a signed BTC transaction exists "
            f"with no record in the explorer."
        )
        return

    try:
        withdrawal = rows.select_related("token").first()
        withdrawal.token.recompute_pending_withdrawal()
    except Exception as e:
        logging.error(
            f"Recorded FROST signing for withdrawal request "
            f"{withdrawal_request_hash} but could not recompute the token's "
            f"pending flag: {e}"
        )


class VbtcV2WithdrawCompleteExecuteView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, [
            "sc_identifier", "withdrawal_request_hash", "owner_address",
            "session_id", "start_signature", "start_timestamp",
            "share_distribution_signature", "share_distribution_timestamp",
            # The CLI falls back to these when the withdrawal request is not
            # in its own DB (VBTCService.CompleteWithdrawal), and it treats
            # amount 0 or an empty destination as "no delegated params" —
            # so a caller that omits them gets "withdrawal request not found"
            # rather than anything naming the field it left out.
            "amount", "btc_destination",
        ])
        if err:
            return err

        payload = {
            "OwnerAddress": request.data["owner_address"],
            "SmartContractUID": request.data["sc_identifier"],
            "WithdrawalRequestHash": request.data["withdrawal_request_hash"],
            "SessionId": request.data["session_id"],
            "StartTimestamp": request.data["start_timestamp"],
            "StartSignature": request.data["start_signature"],
            "ShareDistributionTimestamp": request.data["share_distribution_timestamp"],
            "ShareDistributionSignature": request.data["share_distribution_signature"],
            "Amount": request.data["amount"],
            "BTCDestination": request.data["btc_destination"],
            # fee_rate stays optional: the CLI substitutes its own default
            # when this is 0 (delegatedFeeRate ?? 10).
            "FeeRate": request.data.get("fee_rate", 0),
        }

        # Multi-input ceremonies: one signature per StartMessages[k] for
        # k >= 1. Input 0 stays in the top-level start_signature — the CLI
        # requires it there and ignores index-0 entries in this array.
        # Omitted entirely for single-input withdrawals.
        start_signatures = request.data.get("start_signatures") or []
        if start_signatures:
            try:
                payload["StartSignatures"] = [
                    {
                        "InputIndex": int(entry["input_index"]),
                        "Signature": entry["signature"],
                    }
                    for entry in start_signatures
                ]
            except (TypeError, KeyError, ValueError):
                return Response(
                    {
                        "success": False,
                        "message": "each start_signatures entry needs input_index and signature",
                    },
                    status=400,
                )

        job_id = str(uuid.uuid4())
        _cache.set(
            f"{FROST_JOB_PREFIX}{job_id}",
            _json.dumps({
                "status": "pending",
                "started_at": timezone.now().isoformat(),
                "sc_identifier": payload["SmartContractUID"],
                "withdrawal_request_hash": payload["WithdrawalRequestHash"],
            }),
            FROST_JOB_TTL,
        )

        def _run_frost():
            try:
                result = execute_complete_withdrawal(payload)
                success = result.get("Success", False)
                if success:
                    _mark_withdrawal_signed(
                        payload["WithdrawalRequestHash"],
                        result.get("SignedBTCTxHex") or "",
                        payload.get("SmartContractUID"),
                    )
                    _store_frost_result(job_id, {"status": "complete", "result": result})
                else:
                    message = result.get("Message", "FROST signing failed")
                    logging.error(
                        f"FROST job {job_id} failed for "
                        f"{payload['SmartContractUID']} "
                        f"(request {payload['WithdrawalRequestHash']}): {message} "
                        f"[failure_code={result.get('FailureCode')} "
                        f"session_id={result.get('SessionId')} "
                        f"retryable={result.get('Retryable')}]"
                    )
                    # The whole result is kept so the status view can serve the
                    # CLI's structured diagnostics (FailureCode, Retryable,
                    # ValidatorFailures, ...) — null on pre-ceremony failures.
                    _store_frost_result(job_id, {"status": "failed", "message": message, "result": result})
            except Exception as e:
                logging.error(
                    f"FROST job {job_id} raised for "
                    f"{payload['SmartContractUID']} "
                    f"(request {payload['WithdrawalRequestHash']}): {e}"
                )
                _store_frost_result(job_id, {"status": "failed", "message": str(e)})
            finally:
                # This thread opens its own connection when the withdrawal is
                # marked; nothing else will ever close it. Closed outright:
                # close_old_connections() keeps one younger than CONN_MAX_AGE.
                connection.close()

        threading.Thread(target=_run_frost, daemon=True).start()

        return Response({
            "success": True,
            "job_id": job_id,
            "message": "FROST signing started. Poll /withdraw/complete/status/{job_id}/ for result.",
        })


class VbtcV2WithdrawCompleteStatusView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        job_id = self.kwargs["job_id"]
        raw = _cache.get(f"{FROST_JOB_PREFIX}{job_id}")

        if raw is None:
            return Response(
                {"success": False, "message": "Job not found"}, status=404
            )

        job = _json.loads(raw)

        if job["status"] == "pending":
            result = _signed_frost_result(job)
            if result is None:
                return Response({"success": True, "status": "pending"})
            job = {"status": "complete", "result": result}

        # Neither terminal state is deleted on read. Deleting turned a second
        # poll into a 404 the client could not tell apart from an expired or
        # bogus job — it hid the failure reason after a single read, and on
        # success it could strand a signed BTC transaction the caller never
        # managed to receive. Both now stand until their TTL.
        if job["status"] == "complete":
            result = job["result"]
            return Response({
                "success": True,
                "status": "complete",
                "signed_btc_tx_hex": result.get("SignedBTCTxHex"),
                "sc_identifier": result.get("SmartContractUID"),
                "withdrawal_request_hash": result.get("WithdrawalRequestHash"),
            })

        # failed
        result = job.get("result") or {}
        return Response(
            {
                "success": False,
                "status": "failed",
                "message": job.get("message", "FROST signing failed"),
                # Structured diagnostics from the CLI. Only genuine FROST
                # ceremony failures carry them — pre-ceremony failures
                # (contract not found, balance, validation) serve nulls, so
                # clients must fall back to message. retryable == True means
                # transient: wait ~60s (validator-side cooldown), then run a
                # full fresh Prepare → sign → Execute cycle.
                "failure_code": result.get("FailureCode"),
                "retryable": result.get("Retryable"),
                "session_id": result.get("SessionId"),
                "input_index": result.get("InputIndex"),
                "validator_failures": [
                    {
                        "validator_address": failure.get("ValidatorAddress"),
                        "http_status": failure.get("HttpStatus"),
                        "message": failure.get("Message"),
                    }
                    for failure in (result.get("ValidatorFailures") or [])
                ],
            },
            status=500,
        )


# --- Withdrawal Complete TX (Step 4 — after BTC broadcast) ---


class VbtcV2WithdrawCompleteTxPrepareView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, [
            "sc_identifier", "from_address", "withdrawal_request_hash",
            "btc_transaction_hash", "amount", "btc_destination",
        ])
        if err:
            return err

        payload = {
            "SmartContractUID": request.data["sc_identifier"],
            "FromAddress": request.data["from_address"],
            "WithdrawalRequestHash": request.data["withdrawal_request_hash"],
            "BTCTransactionHash": request.data["btc_transaction_hash"],
            "Amount": request.data["amount"],
            "BTCDestination": request.data["btc_destination"],
        }
        return _vbtc_v2_proxy(get_raw_complete_withdrawal_tx, payload, "Withdrawal complete TX preparation failed")


class VbtcV2WithdrawCompleteTxSendView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["hash", "signature", "public_key"])
        if err:
            return err

        payload = {
            "Hash": request.data["hash"],
            "Signature": request.data["signature"],
            "PublicKey": request.data["public_key"],
        }
        return _vbtc_v2_proxy(send_raw_complete_withdrawal_tx, payload, "Withdrawal complete TX send failed", SEND_SLOTS)


# --- Withdrawal Cancel ---


class VbtcV2WithdrawCancelPrepareView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["sc_identifier", "owner_address", "withdrawal_request_hash"])
        if err:
            return err

        payload = {
            "SmartContractUID": request.data["sc_identifier"],
            "RequestorAddress": request.data["owner_address"],
            "WithdrawalRequestHash": request.data["withdrawal_request_hash"],
        }
        return _vbtc_v2_proxy(get_raw_cancel_withdrawal_tx, payload, "Cancel TX preparation failed")


class VbtcV2WithdrawCancelSendView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        err = _require_fields(request.data, ["hash", "signature", "public_key"])
        if err:
            return err

        payload = {
            "Hash": request.data["hash"],
            "Signature": request.data["signature"],
            "PublicKey": request.data["public_key"],
        }
        return _vbtc_v2_proxy(send_raw_cancel_withdrawal_tx, payload, "Cancel TX send failed", SEND_SLOTS)


# --- Ownership Transfer ---


class VbtcV2BeaconUploadView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        sc_identifier = self.kwargs["sc_identifier"]
        to_address = self.kwargs["to_address"]
        signature = self.kwargs["signature"]

        with LOOKUP_SLOTS:
            result = vbtc_v2_beacon_upload(sc_identifier, to_address, signature)

        if result.get("success"):
            return Response(result)

        return Response(
            {"success": False, "message": result.get("message", "Beacon upload failed")},
            status=500,
        )


class VbtcV2OwnershipTransferDataView(GenericAPIView):

    def get(self, request, *args, **kwargs):
        sc_identifier = self.kwargs["sc_identifier"]
        to_address = self.kwargs["to_address"]
        locator = self.kwargs["locator"]

        with NODE_SLOTS:
            result = get_vbtc_v2_ownership_transfer_data(sc_identifier, to_address, locator)

        # The CLI returns the TX data array directly on success, or {Success: false, Message} on error
        if isinstance(result, list):
            return Response({"success": True, "tx_data": result})

        if isinstance(result, dict) and result.get("Success") is False:
            return Response(
                {"success": False, "message": result.get("Message", "Failed to get transfer data")},
                status=500,
            )

        return Response(result)


# --- BTC Broadcast ---


class BtcBroadcastView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        raw_tx_hex = request.data.get("raw_tx_hex")
        if not raw_tx_hex:
            return Response(
                {"success": False, "message": "raw_tx_hex required"}, status=400
            )

        client = BtcClient()
        with SEND_SLOTS:
            result = client.broadcast_transaction(raw_tx_hex)

        if result.get("success"):
            return Response({
                "success": True,
                "txid": result.get("txid"),
            })

        return Response(
            {"success": False, "message": result.get("message", "BTC broadcast failed")},
            status=500,
        )
