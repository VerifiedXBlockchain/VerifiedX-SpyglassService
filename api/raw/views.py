import logging
import requests
from rest_framework.generics import GenericAPIView
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework import status
from rest_framework.settings import api_settings
from typing import Tuple

import rbx.client as client
from api.raw.parsers import JSON_TEXT, TextKeepingJSONParser
from api.raw.serializers import RawTransactionSerializer
from api.slots import NODE_SLOTS, SEND_SLOTS, TRANSFER_SLOTS
from rbx.raw_json import member_spans
from project.utils.safe_fetch import FetchFailed, UnsafeUrl
from rbx.exceptions import InvalidMintPayload, RBXException, UnsafeAssetFileName, UnsafeContractUid
from shop.tasks import remote_nft_media_to_urls


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class TransactionView(GenericAPIView):
    """Hands the node the request's `transaction` as the client wrote it.

    The serializer validates a parsed copy; the forwarded text is cut out of
    the request body, so numbers, key order, spacing and escapes (in Data
    too) reach the node unchanged.
    """

    serializer_class = RawTransactionSerializer
    slots = NODE_SLOTS
    parser_classes = [
        TextKeepingJSONParser if parser is JSONParser else parser
        for parser in api_settings.DEFAULT_PARSER_CLASSES
    ]
    # The hash, verify and send routes refuse a transaction that is not an
    # object with a numeric Amount (and Fee, when present). It is the client's
    # input that is wrong, so the answer is a 400 that says so, not the 500
    # these routes gave before (a 500 reads as "try again" to the SDK).
    requires_numeric_amount = True
    numeric_amount_detail = "transaction must be a JSON object whose Amount (and Fee, when present) are JSON numbers"

    def process(self, transaction: str) -> Tuple[dict, int]:
        raise NotImplemented()

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if self.requires_numeric_amount and not self._has_numeric_amount(
            serializer.validated_data.get("transaction")
        ):
            return Response({"detail": self.numeric_amount_detail}, status=status.HTTP_400_BAD_REQUEST)

        transaction = self._transaction_text(request)
        with self.slots:
            data = self.process(transaction)
        if not data:
            return Response({}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response(data, status=status.HTTP_200_OK)

    @staticmethod
    def _has_numeric_amount(transaction) -> bool:
        return (
            isinstance(transaction, dict)
            and _is_number(transaction.get("Amount"))
            and ("Fee" not in transaction or _is_number(transaction["Fee"]))
        )

    @staticmethod
    def _transaction_text(request) -> str:
        json_text = request.parser_context.get(JSON_TEXT)
        if json_text is None:
            # A form post carries the transaction as a JSON string field.
            return request.data["transaction"]
        start, end = member_spans(json_text)["transaction"]
        return json_text[start:end]

    class Meta:
        abstract = True


class RetrieveTransactionFeeView(TransactionView):
    requires_numeric_amount = False

    def process(self, transaction) -> Tuple[dict, int]:
        return client.tx_get_fee(transaction)


class RetrieveTransactionHashView(TransactionView):
    def process(self, transaction) -> Tuple[dict, int]:
        return client.tx_get_hash(transaction)


class VerifyTransactionView(TransactionView):
    def process(self, transaction) -> Tuple[dict, int]:
        return client.tx_verify(transaction)


class SendTransactionView(TransactionView):
    slots = SEND_SLOTS

    def process(self, transaction) -> Tuple[dict, int]:
        return client.tx_send(transaction)


class RetrieveTimestampView(GenericAPIView):
    def post(self, request, *args, **kwargs):
        with NODE_SLOTS:
            data = client.get_timestamp()
        if not data:
            return Response({}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response(data, status=status.HTTP_200_OK)


class RetrieveAddressNonceView(GenericAPIView):
    def post(self, request, *args, **kwargs):
        with NODE_SLOTS:
            data = client.get_address_nonce(kwargs["address"])
        if data is None:
            return Response({}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response(data, status=status.HTTP_200_OK)


class ValidateSignatureView(GenericAPIView):
    def post(self, request, *args, **kwargs):
        with NODE_SLOTS:
            is_valid = client.validate_signature(
                kwargs["message"], kwargs["address"], kwargs["signature"]
            )
        if not is_valid:
            return Response(False, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response(True, status=status.HTTP_200_OK)


# class MintSmartContractView(GenericAPIView):
#     def post(self, request, *args, **kwargs):
#         data = client.mint_smart_contract(id=kwargs["id"])
#         if not data:
#             return Response({}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
#         return Response(data, status=status.HTTP_200_OK)


class SmartContractDataView(GenericAPIView):
    def post(self, request, *args, **kwargs):

        try:
            payload = request.data
            with TRANSFER_SLOTS:
                data = client.nft_data(payload=payload)
        except UnsafeContractUid as e:
            logging.getLogger(__name__).warning(
                "Refused mint naming its own SmartContractUID %r", e.contract_uid
            )
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except UnsafeAssetFileName as e:
            return Response(
                {"error": str(e), "file_name": e.file_name},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except InvalidMintPayload as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except UnsafeUrl as e:
            return Response(
                {"error": str(e), "reason": e.reason},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except FetchFailed as e:
            return Response(
                {"error": str(e), "reason": e.reason},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        if not data:
            return Response({}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response(data, status=status.HTTP_200_OK)


class NftTransferDataView(GenericAPIView):
    def post(self, request, *args, **kwargs):

        with NODE_SLOTS:
            data = client.nft_transfer_data(
                id=kwargs["id"], address=kwargs["address"], locator=kwargs["locator"]
            )

        if not data:
            return Response({}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response(data, status=status.HTTP_200_OK)


class NftEvolveDataView(GenericAPIView):
    def post(self, request, *args, **kwargs):

        with NODE_SLOTS:
            data = client.nft_evolve_data(
                id=kwargs["id"], address=kwargs["address"], next_state=kwargs["next_state"]
            )

        if not data:
            return Response({}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response(data, status=status.HTTP_200_OK)


class NftBurnDataView(GenericAPIView):
    def post(self, request, *args, **kwargs):
        with NODE_SLOTS:
            data = client.nft_burn_data(id=kwargs["id"], address=kwargs["address"])
        if not data:
            return Response({}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response(data, status=status.HTTP_200_OK)


class LocatorsView(GenericAPIView):
    def get(self, request, *args, **kwargs):
        with NODE_SLOTS:
            data = client.get_locators(id=kwargs["id"])
        if not data:
            return Response({}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response(data, status=status.HTTP_200_OK)


class BeaconUploadRequestView(GenericAPIView):
    def get(self, request, *args, **kwargs):

        with NODE_SLOTS:
            locator = client.beacon_upload_request(
                id=kwargs["id"],
                to_address=kwargs["to_address"],
                signature=kwargs["signature"],
            )

        if locator:
            return Response(
                {"success": True, "locator": locator}, status=status.HTTP_200_OK
            )

        return Response(
            {"success": False, "error": "Beacon upload request failed"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


class BeaconAssetsView(GenericAPIView):
    def get(self, request, *args, **kwargs):

        sc_id = kwargs["id"]

        try:
            with NODE_SLOTS:
                success, answer = client.get_beacon_assets(
                    id=sc_id,
                    locators=kwargs["locators"],
                    address=kwargs["address"],
                    signature=kwargs["signature"],
                )
        except (RBXException, requests.RequestException) as e:
            # Not str(e): a requests error names the shop node's address.
            return Response(
                {"success": False, "error": f"The node did not answer ({type(e).__name__})."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        if success:
            remote_nft_media_to_urls.apply_async(args=[sc_id], countdown=30)
            return Response({"success": True}, status=status.HTTP_200_OK)

        return Response(
            {"success": False, "error": answer[:500] or "The node gave no answer."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


class WithdrawVbtcView(GenericAPIView):

    def post(self, request, *args, **kwargs):
        data = request.data

        with SEND_SLOTS:
            result = client.withdraw_btc(data)

        if result:
            return Response(
                {"success": True, "result": result}, status=status.HTTP_200_OK
            )

        return Response(
            {"success": False, "result": None},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
