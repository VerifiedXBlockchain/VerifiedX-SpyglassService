import base64
import gzip
import json
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone

from unittest.mock import patch

from rbx.models import (
    WITHDRAWAL_EXPIRY_BLOCKS,
    Block,
    Nft,
    Transaction,
    UnindexedMint,
    VbtcV2Token,
    VbtcV2TokenTransfer,
    VbtcV2WithdrawalRequest,
)
from rest_framework.test import APIRequestFactory, force_authenticate

from access.models import User
from api.btc.serializers import VbtcV2WithdrawalRequestSerializer
from api.btc.views import (
    VbtcV2ListView,
    VbtcV2TransfersView,
    VbtcV2WithdrawCompleteExecuteView,
    VbtcV2WithdrawCompleteStatusView,
    _mark_withdrawal_signed,
)
from rbx.chain_contract import smart_contract_from_chain
from rbx.tasks import (
    expire_stale_withdrawals,
    process_transaction,
    retry_unindexed_mints,
)
from rbx.vbtc_dispatch import replaying


def make_block(height=1):
    return Block.objects.create(
        height=height,
        hash=f"block-{height}",
        previous_hash="",
        validator_address="",
        validator_signature="",
        validator_answer="",
        chain_ref_id="",
        merkle_root="",
        state_root="",
        date_crafted=timezone.now(),
    )


def make_tx(block, tx_hash, tx_type, from_address="", to_address="", data=None):
    return Transaction.objects.create(
        hash=tx_hash,
        block=block,
        height=block.height,
        type=tx_type,
        to_address=to_address,
        from_address=from_address,
        data=json.dumps(data) if data is not None else None,
        date_crafted=timezone.now(),
    )


def make_token(owner="OWNER", global_balance="0", sc_identifier="sc:1"):
    nft = Nft.objects.create(
        identifier=sc_identifier,
        name="",
        minter_address=owner,
        owner_address=owner,
        minter_name="",
        primary_asset_name="",
        primary_asset_size=0,
        data="",
        smart_contract_data="",
        minted_at=timezone.now(),
        is_published=True,
    )
    return VbtcV2Token.objects.create(
        sc_identifier=sc_identifier,
        nft=nft,
        owner_address=owner,
        image_base64="default",
        deposit_address="btc-deposit",
        global_balance=Decimal(global_balance),
        created_at=timezone.now(),
    )


def add_transfer(token, tx, from_address, to_address, amount):
    return VbtcV2TokenTransfer.objects.create(
        token=token,
        transaction=tx,
        from_address=from_address,
        to_address=to_address,
        amount=Decimal(amount),
        created_at=timezone.now(),
    )


def add_withdrawal(token, tx, requestor, amount, status):
    return VbtcV2WithdrawalRequest.objects.create(
        token=token,
        request_transaction=tx,
        requestor_address=requestor,
        btc_address="btc-payout-addr",
        amount=Decimal(amount),
        fee_rate=Decimal(1),
        status=status,
        created_at=timezone.now(),
    )


class AddressesTests(TestCase):
    def setUp(self):
        self.block = make_block()

    def test_static_owner_accounting(self):
        # Deposit 0.001; owner sends 0.0001 to U; U withdraws 0.00005.
        token = make_token(owner="O", global_balance="0.00095")
        t1 = make_tx(self.block, "t1", Transaction.Type.VBTC_V2_TRANSFER)
        add_transfer(token, t1, "O", "U", "0.0001")
        w1 = make_tx(self.block, "w1", Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST)
        add_withdrawal(token, w1, "U", "0.00005",
                       VbtcV2WithdrawalRequest.Status.COMPLETED)

        addresses = token.addresses
        self.assertEqual(addresses["O"], Decimal("0.0009"))
        self.assertEqual(addresses["U"], Decimal("0.00005"))
        # Total claims always equal the BTC backing.
        self.assertEqual(sum(addresses.values()), token.global_balance)

    def test_other_users_withdrawal_does_not_affect_owner(self):
        token = make_token(owner="O", global_balance="0.001")
        t1 = make_tx(self.block, "t1", Transaction.Type.VBTC_V2_TRANSFER)
        add_transfer(token, t1, "O", "U", "0.0001")
        owner_before = token.addresses["O"]

        # U withdraws 0.00005: BTC leaves the deposit address.
        w1 = make_tx(self.block, "w1", Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST)
        add_withdrawal(token, w1, "U", "0.00005",
                       VbtcV2WithdrawalRequest.Status.COMPLETED)
        token.global_balance = Decimal("0.00095")
        token.save(update_fields=["global_balance"])

        self.assertEqual(token.addresses["O"], owner_before)

    def test_negative_entries_hidden_and_warned(self):
        # U sends more than they ever received — corrupt ledger.
        token = make_token(owner="O", global_balance="0.001")
        t1 = make_tx(self.block, "t1", Transaction.Type.VBTC_V2_TRANSFER)
        add_transfer(token, t1, "U", "V", "0.0002")

        with self.assertLogs(level="WARNING") as logs:
            addresses = token.addresses

        self.assertNotIn("U", addresses)
        self.assertTrue(any("hiding negative" in m for m in logs.output))


@override_settings(VBTC_NETWORK="testnet")
class MultiTransferTests(TestCase):
    """TransferVBTCMultiV2(): one type-26 transaction debiting the sender on
    several contracts. The node applies one ledger pair per input, all from
    the transaction's sender to its recipient; the indexer must do the same.
    """

    def setUp(self):
        self.block = make_block()
        self.a = make_token(owner="O", global_balance="0.01", sc_identifier="sc:a")
        self.b = make_token(owner="O", global_balance="0.02", sc_identifier="sc:b")
        self.c = make_token(owner="O", global_balance="0.03", sc_identifier="sc:c")

    def multi_tx(self, tx_hash, inputs, sender="O", recipient="R", extra=None):
        # Amounts are floats on purpose: that is what json.loads hands the
        # indexer for a payload the node serialised from decimals.
        data = {
            "Function": "TransferVBTCMultiV2()",
            "FromAddress": sender,
            "ToAddress": recipient,
            "TotalAmount": float(sum(Decimal(str(a)) for _, a in inputs)),
            "Inputs": [{"SCUID": sc, "Amount": amt} for sc, amt in inputs],
        }
        data.update(extra or {})
        return make_tx(
            self.block,
            tx_hash,
            Transaction.Type.VBTC_V2_TRANSFER,
            from_address=sender,
            to_address=recipient,
            data=data,
        )

    def test_one_row_per_input(self):
        tx = self.multi_tx("m1", [("sc:a", 0.001), ("sc:b", 0.002), ("sc:c", 0.003)])

        process_transaction(tx)

        rows = {
            r.token.sc_identifier: r
            for r in VbtcV2TokenTransfer.objects.filter(transaction=tx)
        }
        self.assertEqual(set(rows), {"sc:a", "sc:b", "sc:c"})
        self.assertEqual(rows["sc:a"].amount, Decimal("0.001"))
        self.assertEqual(rows["sc:b"].amount, Decimal("0.002"))
        self.assertEqual(rows["sc:c"].amount, Decimal("0.003"))
        for row in rows.values():
            self.assertEqual(row.from_address, "O")
            self.assertEqual(row.to_address, "R")
            self.assertTrue(row.is_multi)
            self.assertEqual(row.created_at, tx.date_crafted)

    def test_unknown_contract_is_skipped_and_the_rest_still_index(self):
        tx = self.multi_tx(
            "m1", [("sc:a", 0.001), ("sc:missing", 0.002), ("sc:c", 0.003)]
        )

        with self.assertLogs(level="ERROR") as logs:
            process_transaction(tx)

        indexed = set(
            VbtcV2TokenTransfer.objects.filter(transaction=tx).values_list(
                "token__sc_identifier", flat=True
            )
        )
        self.assertEqual(indexed, {"sc:a", "sc:c"})
        self.assertTrue(any("sc:missing" in m for m in logs.output))

    def test_reprocessing_creates_no_duplicates(self):
        tx = self.multi_tx("m1", [("sc:a", 0.001), ("sc:b", 0.002), ("sc:c", 0.003)])

        process_transaction(tx)
        process_transaction(tx)

        self.assertEqual(VbtcV2TokenTransfer.objects.filter(transaction=tx).count(), 3)

    def test_addresses_move_on_every_input_contract(self):
        tx = self.multi_tx("m1", [("sc:a", 0.001), ("sc:b", 0.002), ("sc:c", 0.003)])

        process_transaction(tx)

        for token, amount in ((self.a, "0.001"), (self.b, "0.002"), (self.c, "0.003")):
            addresses = token.addresses
            self.assertEqual(addresses["R"], Decimal(amount), token.sc_identifier)
            self.assertEqual(
                addresses["O"], token.global_balance - Decimal(amount), token.sc_identifier
            )
            # Claims on each contract still sum to its BTC backing.
            self.assertEqual(sum(addresses.values()), token.global_balance)

    def test_non_owner_sender_is_debited_per_contract(self):
        # O hands U balance on two contracts; U then sends part of each on.
        for token, h in ((self.a, "s1"), (self.b, "s2")):
            add_transfer(token, make_tx(self.block, h, Transaction.Type.VBTC_V2_TRANSFER), "O", "U", "0.005")
        tx = self.multi_tx("m1", [("sc:a", 0.004), ("sc:b", 0.001)], sender="U", recipient="R")

        process_transaction(tx)

        self.assertEqual(self.a.addresses["U"], Decimal("0.001"))
        self.assertEqual(self.a.addresses["R"], Decimal("0.004"))
        self.assertEqual(self.b.addresses["U"], Decimal("0.004"))
        self.assertEqual(self.b.addresses["R"], Decimal("0.001"))
        # A contract not in the inputs is untouched.
        self.assertNotIn("R", self.c.addresses)

    def test_single_shape_still_indexes_as_before(self):
        tx = make_tx(
            self.block,
            "s1",
            Transaction.Type.VBTC_V2_TRANSFER,
            from_address="O",
            to_address="R",
            data={
                "Function": "TransferVBTCV2()",
                "ContractUID": "sc:a",
                "FromAddress": "O",
                "ToAddress": "R",
                "Amount": 0.001,
            },
        )

        process_transaction(tx)

        row = VbtcV2TokenTransfer.objects.get(transaction=tx)
        self.assertEqual(row.token, self.a)
        self.assertEqual(row.amount, Decimal("0.001"))
        self.assertFalse(row.is_multi)

    def test_hybrid_payload_follows_the_node_dispatch(self):
        # The node's apply keys on Function plus the multi gate alone
        # (StateData.cs:497): at or past the gate a multi Function applies
        # every input, whatever else the payload carries. Consensus refuses
        # a hybrid post-gate, so this only pins the apply order; below the
        # gate the same payload applies as a single transfer.
        tx = self.multi_tx(
            "h1", [("sc:a", 0.001), ("sc:b", 0.002)], extra={"ContractUID": "sc:a", "Amount": 0.001}
        )

        process_transaction(tx)

        rows = {r.token.sc_identifier: r.amount for r in VbtcV2TokenTransfer.objects.filter(transaction=tx)}
        self.assertEqual(rows, {"sc:a": Decimal("0.001"), "sc:b": Decimal("0.002")})

    def test_recipient_lists_every_input_contract(self):
        tx = self.multi_tx("m1", [("sc:a", 0.001), ("sc:c", 0.003)])
        process_transaction(tx)

        request = APIRequestFactory().get("/api/btc/vbtc-v2/R/")
        force_authenticate(request, user=User.objects.create_user(email="u@example.com", password="x"))
        response = VbtcV2ListView.as_view()(request, vfx_address="R")

        listed = {t["sc_identifier"] for t in response.data["results"]}
        self.assertEqual(listed, {"sc:a", "sc:c"})

    def test_transfers_feed_labels_multi_rows(self):
        tx = self.multi_tx("m1", [("sc:a", 0.001), ("sc:b", 0.002)])
        process_transaction(tx)

        request = APIRequestFactory().get("/api/btc/vbtc-v2/transfers/sc:a/")
        force_authenticate(request, user=User.objects.create_user(email="u@example.com", password="x"))
        response = VbtcV2TransfersView.as_view()(request, sc_identifier="sc:a")

        (row,) = response.data["results"]
        self.assertEqual(row["transaction_hash"], "m1")
        self.assertTrue(row["is_multi"])


class AvailableBalancesTests(TestCase):
    """available_balances nets open withdrawal requests out of `addresses`,
    mirroring the desktop wallet's GetIncompleteWithdrawalAmount guard,
    window included.
    """

    def setUp(self):
        self.block = make_block(height=1000)
        self.token = make_token(owner="O", global_balance="0.01")
        t1 = make_tx(self.block, "t1", Transaction.Type.VBTC_V2_TRANSFER)
        add_transfer(self.token, t1, "O", "U", "0.004")

    def request(self, tx_hash, requestor, amount, status, height=1000):
        block = self.block if height == 1000 else make_block(height=height)
        tx = make_tx(block, tx_hash, Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST)
        return add_withdrawal(self.token, tx, requestor, amount, status)

    def test_open_request_is_reserved(self):
        self.request("w1", "U", "0.001", VbtcV2WithdrawalRequest.Status.REQUESTED)

        available = self.token.available_balances(current_height=1000)

        self.assertEqual(available["U"], Decimal("0.003"))
        self.assertEqual(available["O"], Decimal("0.006"))
        # The gross ledger is untouched.
        self.assertEqual(self.token.addresses["U"], Decimal("0.004"))

    def test_pending_btc_is_still_reserved(self):
        self.request("w1", "U", "0.001", VbtcV2WithdrawalRequest.Status.PENDING_BTC)

        self.assertEqual(
            self.token.available_balances(current_height=1000)["U"], Decimal("0.003")
        )

    def test_settled_requests_are_not_reserved(self):
        # Completed already debited the ledger; cancelled never will.
        self.request("w1", "U", "0.001", VbtcV2WithdrawalRequest.Status.COMPLETED)
        self.request("w2", "U", "0.001", VbtcV2WithdrawalRequest.Status.CANCELLED)

        available = self.token.available_balances(current_height=1000)

        self.assertEqual(available["U"], Decimal("0.003"))
        self.assertEqual(available["U"], self.token.addresses["U"])

    def test_multiple_open_requests_add_up(self):
        self.request("w1", "U", "0.001", VbtcV2WithdrawalRequest.Status.REQUESTED)
        self.request("w2", "U", "0.002", VbtcV2WithdrawalRequest.Status.PENDING_BTC)

        self.assertEqual(
            self.token.available_balances(current_height=1000)["U"], Decimal("0.001")
        )

    def test_floors_at_zero_and_keeps_the_entry(self):
        self.request("w1", "U", "0.009", VbtcV2WithdrawalRequest.Status.REQUESTED)

        available = self.token.available_balances(current_height=1000)

        self.assertEqual(available["U"], Decimal("0"))
        self.assertIn("U", available)

    def test_owner_request_reserves_against_the_owner_anchor(self):
        self.request("w1", "O", "0.002", VbtcV2WithdrawalRequest.Status.REQUESTED)

        available = self.token.available_balances(current_height=1000)

        self.assertEqual(available["O"], Decimal("0.004"))
        self.assertEqual(available["U"], Decimal("0.004"))

    def test_expired_request_stops_reserving(self):
        self.request("w1", "U", "0.001", VbtcV2WithdrawalRequest.Status.REQUESTED)

        self.assertEqual(
            self.token.available_balances(
                current_height=1000 + WITHDRAWAL_EXPIRY_BLOCKS + 1
            )["U"],
            Decimal("0.004"),
        )

    def test_boundary_block_still_reserves(self):
        self.request("w1", "U", "0.001", VbtcV2WithdrawalRequest.Status.REQUESTED)

        self.assertEqual(
            self.token.available_balances(
                current_height=1000 + WITHDRAWAL_EXPIRY_BLOCKS
            )["U"],
            Decimal("0.003"),
        )

    def test_unknown_height_keeps_reserving(self):
        # Same fail-safe direction as recompute_pending_withdrawal.
        self.request("w1", "U", "0.001", VbtcV2WithdrawalRequest.Status.REQUESTED)

        self.assertEqual(
            self.token.available_balances(current_height=0)["U"], Decimal("0.003")
        )

    def test_defaults_to_the_synced_chain_tip(self):
        self.request("w1", "U", "0.001", VbtcV2WithdrawalRequest.Status.REQUESTED)
        make_block(height=1000 + WITHDRAWAL_EXPIRY_BLOCKS + 1)

        self.assertEqual(self.token.available_balances()["U"], Decimal("0.004"))

    def test_api_exposes_both_maps(self):
        self.request("w1", "U", "0.001", VbtcV2WithdrawalRequest.Status.REQUESTED)

        request = APIRequestFactory().get("/api/btc/vbtc-v2/U/")
        force_authenticate(request, user=User.objects.create_user(email="u@example.com", password="x"))
        response = VbtcV2ListView.as_view()(request, vfx_address="U")

        (token,) = response.data["results"]
        self.assertEqual(token["addresses"]["U"], Decimal("0.004"))
        self.assertEqual(token["available_balances"]["U"], Decimal("0.003"))
        self.assertEqual(token["available_balances"]["O"], Decimal("0.006"))


class OwnershipTransferSettlementTests(TestCase):
    def setUp(self):
        self.block = make_block()

    def make_ownership_transfer_tx(self, token, tx_hash, from_address, to_address):
        return make_tx(
            self.block,
            tx_hash,
            Transaction.Type.TKNZ_TX,
            from_address=from_address,
            to_address=to_address,
            data={"Function": "Transfer()", "ContractUID": token.sc_identifier},
        )

    def test_settlement_amount_zero_for_fresh_token(self):
        token = make_token(owner="O", global_balance="0.001")
        self.assertEqual(token.settlement_amount_for("O"), Decimal(0))

    def test_ownership_transfer_with_no_activity_creates_no_row(self):
        token = make_token(owner="O", global_balance="0.001")
        tx = self.make_ownership_transfer_tx(token, "ot1", "O", "P")
        process_transaction(tx)

        token.refresh_from_db()
        self.assertEqual(token.owner_address, "P")
        self.assertEqual(VbtcV2TokenTransfer.objects.count(), 0)
        self.assertEqual(token.addresses, {"P": Decimal("0.001")})

    def test_ownership_transfer_settles_history(self):
        # Mainnet token 7 scenario: deposit 0.00098859; O sends 0.0001 to P;
        # O withdraws 0.0002 (completed); O has 0.0003 still requested;
        # then O transfers ownership to P.
        token = make_token(owner="O", global_balance="0.00078859")
        t1 = make_tx(self.block, "t1", Transaction.Type.VBTC_V2_TRANSFER)
        add_transfer(token, t1, "O", "P", "0.0001")
        w1 = make_tx(self.block, "w1", Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST)
        add_withdrawal(token, w1, "O", "0.0002",
                       VbtcV2WithdrawalRequest.Status.COMPLETED)
        w2 = make_tx(self.block, "w2", Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST)
        pending = add_withdrawal(token, w2, "O", "0.0003",
                                 VbtcV2WithdrawalRequest.Status.REQUESTED)

        tx = self.make_ownership_transfer_tx(token, "ot1", "O", "P")
        process_transaction(tx)

        token.refresh_from_db()
        self.assertEqual(token.owner_address, "P")
        self.assertEqual(token.nft.owner_address, "P")

        # O's debits (0.0001 transfer + 0.0002 withdrawal) are assumed by P,
        # but O keeps 0.0003 to cover the still-open withdrawal.
        settlement = VbtcV2TokenTransfer.objects.get(token=token, transaction=tx)
        self.assertEqual(settlement.from_address, "P")
        self.assertEqual(settlement.to_address, "O")
        self.assertEqual(settlement.amount, Decimal("0.0006"))

        addresses = token.addresses
        self.assertEqual(addresses["O"], Decimal("0.0003"))
        self.assertEqual(addresses["P"], Decimal("0.00048859"))
        self.assertEqual(sum(addresses.values()), token.global_balance)

        # When the pending withdrawal completes, O drops to zero and P is
        # unaffected (BTC sync reduces global_balance).
        pending.status = VbtcV2WithdrawalRequest.Status.COMPLETED
        pending.save(update_fields=["status"])
        token.global_balance = Decimal("0.00048859")
        token.save(update_fields=["global_balance"])

        addresses = token.addresses
        self.assertNotIn("O", addresses)
        self.assertEqual(addresses["P"], Decimal("0.00048859"))

    def test_ownership_transfer_is_idempotent(self):
        token = make_token(owner="O", global_balance="0.001")
        t1 = make_tx(self.block, "t1", Transaction.Type.VBTC_V2_TRANSFER)
        add_transfer(token, t1, "O", "P", "0.0001")

        tx = self.make_ownership_transfer_tx(token, "ot1", "O", "P")
        process_transaction(tx)
        process_transaction(tx)  # reprocess (e.g. block re-sync)

        settlements = VbtcV2TokenTransfer.objects.filter(token=token, transaction=tx)
        self.assertEqual(settlements.count(), 1)


# The heights below are under the mainnet escrow gate, whatever network the
# environment names.
@override_settings(VBTC_NETWORK="mainnet", VBTC_WITHDRAWAL_ESCROW_HEIGHT=None)
class OwnershipTransferReplayTests(TestCase):
    """A backfill replays an ownership transfer with every later row of the
    contract already in the table. The settlement has to come from the ledger
    as the chain had it at that transaction, or the former owner's present
    balance is handed to the new owner (mainnet 3de79275, 6fc51819 and
    b8f0d376 on 2026-09-28)."""

    KEPT = "is not stored; the settlement is left as it is stored"

    def setUp(self):
        self.genesis = timezone.now() - timedelta(days=1)

    def block_time(self, height):
        return self.genesis + timedelta(minutes=height)

    def tx(self, height, tx_hash, tx_type, **fields):
        """A transaction as sync_block stores it: stamped with its block's
        time, so nothing records the order inside the block."""
        block = Block.objects.filter(height=height).first() or make_block(height)
        tx = make_tx(block, tx_hash, tx_type, **fields)
        tx.date_crafted = self.block_time(height)
        tx.save(update_fields=["date_crafted"])
        return tx

    def transfer(self, token, height, tx_hash, from_address, to_address, amount):
        tx = self.tx(height, tx_hash, Transaction.Type.VBTC_V2_TRANSFER)
        return add_transfer(token, tx, from_address, to_address, amount)

    def request(self, token, height, tx_hash, requestor, amount, status):
        tx = self.tx(height, tx_hash, Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST)
        return add_withdrawal(token, tx, requestor, amount, status)

    def handover(self, token, height, tx_hash, from_address, to_address):
        return self.tx(
            height,
            tx_hash,
            Transaction.Type.TKNZ_TX,
            from_address=from_address,
            to_address=to_address,
            data={"Function": "Transfer()", "ContractUID": token.sc_identifier},
        )

    def replay(self, *txs):
        with replaying():
            for tx in txs:
                process_transaction(tx)

    def settlements(self, token):
        return sorted(
            (t.transaction_id, t.from_address, t.to_address, t.amount)
            for t in VbtcV2TokenTransfer.objects.filter(
                token=token, transaction__type=Transaction.Type.TKNZ_TX
            )
        )

    def assertKept(self, logs, count=1):
        kept = [line for line in logs.output if self.KEPT in line]
        self.assertEqual(len(kept), count, logs.output)

    def test_later_receipts_are_not_settled(self):
        # The minter M hands the fresh contract to U, then receives vBTC on it.
        token = make_token(owner="U", global_balance="0.001")
        handover = self.handover(token, 10, "h1", "M", "U")
        self.transfer(token, 20, "t1", "U", "M", "0.0001")

        self.replay(handover)

        self.assertEqual(self.settlements(token), [])
        token.refresh_from_db()
        self.assertEqual(
            token.addresses, {"U": Decimal("0.0009"), "M": Decimal("0.0001")}
        )

    def test_second_pass_outside_a_backfill_settles_the_same(self):
        token = make_token(owner="U", global_balance="0.001")
        handover = self.handover(token, 10, "h1", "M", "U")
        self.transfer(token, 20, "t1", "U", "M", "0.0001")

        process_transaction(handover)

        self.assertEqual(self.settlements(token), [])

    def test_settlement_the_chain_never_made_is_removed(self):
        token = make_token(owner="U", global_balance="0.001")
        handover = self.handover(token, 10, "h1", "M", "U")
        self.transfer(token, 20, "t1", "U", "M", "0.0001")
        add_transfer(token, handover, "M", "U", "0.0001")

        self.replay(handover)

        self.assertEqual(self.settlements(token), [])
        token.refresh_from_db()
        self.assertEqual(
            token.addresses, {"U": Decimal("0.0009"), "M": Decimal("0.0001")}
        )

    def test_settlement_made_at_the_time_survives_later_activity(self):
        token = make_token(owner="O", global_balance="0.001")
        self.transfer(token, 5, "t1", "O", "P", "0.0001")
        handover = self.handover(token, 10, "h1", "O", "P")
        process_transaction(handover)
        self.transfer(token, 20, "t2", "P", "O", "0.0003")

        self.replay(handover)

        self.assertEqual(
            self.settlements(token), [("h1", "P", "O", Decimal("0.0001"))]
        )

    def test_wrong_settlement_amount_is_corrected(self):
        token = make_token(owner="P", global_balance="0.001")
        self.transfer(token, 5, "t1", "O", "P", "0.0001")
        handover = self.handover(token, 10, "h1", "O", "P")
        add_transfer(token, handover, "O", "P", "0.0005")

        self.replay(handover)

        self.assertEqual(
            self.settlements(token), [("h1", "P", "O", Decimal("0.0001"))]
        )

    def test_two_handovers_replay_to_the_rows_they_wrote(self):
        token = make_token(owner="A", global_balance="0.001")
        self.transfer(token, 5, "t1", "A", "X", "0.0001")
        first = self.handover(token, 10, "h1", "A", "B")
        process_transaction(first)
        self.transfer(token, 15, "t2", "B", "Y", "0.0002")
        second = self.handover(token, 20, "h2", "B", "C")
        process_transaction(second)
        self.transfer(token, 30, "t3", "X", "A", "0.00005")
        indexed = self.settlements(token)
        self.assertEqual(
            indexed,
            [("h1", "B", "A", Decimal("0.0001")), ("h2", "C", "B", Decimal("0.0003"))],
        )

        self.replay(first, second)

        self.assertEqual(self.settlements(token), indexed)
        token.refresh_from_db()
        self.assertEqual(token.owner_address, "C")

    def test_completion_afterwards_settles_like_an_open_request(self):
        # Below the escrow gate the old owner keeps what its open request
        # will burn. Completed since or still open, that is the same amount.
        token = make_token(owner="O", global_balance="0.001")
        request = self.request(
            token, 5, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.REQUESTED
        )
        handover = self.handover(token, 10, "h1", "O", "P")
        self.assertEqual(
            token.settlement_amount_for("O", before=handover), Decimal("-0.0003")
        )

        completion = self.tx(20, "c1", Transaction.Type.VBTC_V2_WITHDRAWAL_COMPLETE)
        request.status = VbtcV2WithdrawalRequest.Status.COMPLETED
        request.completion_transaction = completion
        request.completed_at = completion.date_crafted
        request.save()

        self.assertEqual(
            token.settlement_amount_for("O", before=handover), Decimal("-0.0003")
        )

    @override_settings(VBTC_WITHDRAWAL_ESCROW_HEIGHT=1)
    def test_escrow_refunded_afterwards_was_still_held(self):
        # An escrowed request is a debit until a vote refunds it. The owner's
        # own escrow refunded after the handover is not the new owner's to
        # cover, so the handover settles without it.
        token = make_token(owner="O", global_balance="0.001")
        request = self.request(
            token, 5, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.CANCELLED
        )
        request.cancelled_at = self.block_time(20)
        request.save(update_fields=["cancelled_at"])
        handover = self.handover(token, 10, "h1", "O", "P")

        self.assertEqual(token.ledger_entries(before=handover)["O"], Decimal("-0.0003"))
        self.assertEqual(token.settlement_amount_for("O", before=handover), Decimal(0))
        self.assertEqual(token.settlement_amount_for("O"), Decimal(0))

    @override_settings(VBTC_WITHDRAWAL_ESCROW_HEIGHT=1)
    def test_escrow_placed_before_becoming_owner_is_still_settled(self):
        # The requestor held vBTC, not the vault, when it escrowed; it became
        # owner later and handed the vault on before the refund.
        token = make_token(owner="O", global_balance="0.001")
        request = self.request(
            token, 5, "w1", "U", "0.0003", VbtcV2WithdrawalRequest.Status.CANCELLED
        )
        request.cancelled_at = self.block_time(20)
        request.save(update_fields=["cancelled_at"])
        self.handover(token, 7, "h0", "O", "U")
        handover = self.handover(token, 10, "h1", "U", "P")

        self.assertEqual(
            token.settlement_amount_for("U", before=handover), Decimal("-0.0003")
        )

    def test_legacy_request_refunded_afterwards_was_still_open(self):
        token = make_token(owner="O", global_balance="0.001")
        request = self.request(
            token, 5, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.CANCELLED
        )
        request.cancelled_at = self.block_time(20)
        request.save(update_fields=["cancelled_at"])
        handover = self.handover(token, 10, "h1", "O", "P")

        self.assertEqual(
            token.settlement_amount_for("O", before=handover), Decimal("-0.0003")
        )
        self.assertEqual(token.settlement_amount_for("O"), Decimal(0))

    @override_settings(VBTC_WITHDRAWAL_ESCROW_HEIGHT=1)
    def test_refund_before_the_handover_stays_refunded(self):
        token = make_token(owner="O", global_balance="0.001")
        request = self.request(
            token, 5, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.CANCELLED
        )
        request.cancelled_at = self.block_time(7)
        request.save(update_fields=["cancelled_at"])
        handover = self.handover(token, 10, "h1", "O", "P")

        self.assertEqual(token.settlement_amount_for("O", before=handover), Decimal(0))

    def test_reserve_send_still_locked_at_the_handover_is_not_settled(self):
        token = make_token(owner="O", global_balance="0.001")
        send = self.transfer(token, 5, "r1", "xRBXreserve", "O", "0.0002")
        send.transaction.unlock_time = self.block_time(20)
        send.transaction.save(update_fields=["unlock_time"])
        handover = self.handover(token, 10, "h1", "O", "P")

        self.assertEqual(token.settlement_amount_for("O", before=handover), Decimal(0))
        self.assertEqual(token.settlement_amount_for("O"), Decimal("0.0002"))

    def test_transfer_earlier_in_the_block_is_settled_at_the_tip(self):
        # sync_block applies a block in order, so what is in the table when
        # the handover arrives was applied before it.
        token = make_token(owner="O", global_balance="0.001")
        self.transfer(token, 100, "ff", "O", "P", "0.0004")
        handover = self.handover(token, 100, "aa", "O", "Q")

        process_transaction(handover)

        self.assertEqual(
            self.settlements(token), [("aa", "Q", "O", Decimal("0.0004"))]
        )
        token.refresh_from_db()
        self.assertEqual(
            token.addresses, {"Q": Decimal("0.0006"), "P": Decimal("0.0004")}
        )

    def test_replay_keeps_the_settlement_of_a_shared_block(self):
        # Block 100 holds the handover and then a transfer back to O. Nothing
        # stored says which came first, so the replay keeps the indexed row.
        token = make_token(owner="O", global_balance="0.001")
        self.transfer(token, 99, "t1", "O", "P", "0.0004")
        handover = self.handover(token, 100, "ff", "O", "Q")
        process_transaction(handover)
        self.transfer(token, 100, "aa", "P", "O", "0.0002")
        indexed = self.settlements(token)
        self.assertEqual(indexed, [("ff", "Q", "O", Decimal("0.0004"))])

        with self.assertLogs(level="WARNING") as logs:
            self.replay(handover)

        self.assertKept(logs)
        self.assertEqual(self.settlements(token), indexed)
        token.refresh_from_db()
        self.assertEqual(
            token.addresses,
            {"O": Decimal("0.0002"), "P": Decimal("0.0002"), "Q": Decimal("0.0006")},
        )

    def test_second_pass_keeps_the_settlement_of_a_shared_block(self):
        token = make_token(owner="O", global_balance="0.001")
        self.transfer(token, 99, "t1", "O", "P", "0.0004")
        handover = self.handover(token, 100, "ff", "O", "Q")
        process_transaction(handover)
        self.transfer(token, 100, "aa", "P", "O", "0.0002")

        with self.assertLogs(level="WARNING") as logs:
            process_transaction(handover)

        self.assertKept(logs)
        self.assertEqual(
            self.settlements(token), [("ff", "Q", "O", Decimal("0.0004"))]
        )

    def test_replay_writes_no_settlement_into_a_shared_block(self):
        token = make_token(owner="U", global_balance="0.001")
        handover = self.handover(token, 10, "h1", "M", "U")
        self.transfer(token, 10, "t1", "U", "M", "0.0001")

        with self.assertLogs(level="WARNING") as logs:
            self.replay(handover)

        self.assertKept(logs)
        self.assertEqual(self.settlements(token), [])

    @override_settings(VBTC_WITHDRAWAL_ESCROW_HEIGHT=1)
    def test_replay_keeps_the_settlement_when_the_refund_shares_its_block(self):
        token = make_token(owner="O", global_balance="0.001")
        request = self.request(
            token, 5, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.REQUESTED
        )
        handover = self.handover(token, 10, "h1", "O", "Q")
        process_transaction(handover)
        indexed = self.settlements(token)
        self.assertEqual(indexed, [("h1", "Q", "O", Decimal("0.0003"))])
        request.status = VbtcV2WithdrawalRequest.Status.CANCELLED
        request.cancelled_at = handover.date_crafted
        request.save(update_fields=["status", "cancelled_at"])

        with self.assertLogs(level="WARNING") as logs:
            self.replay(handover)

        self.assertKept(logs)
        self.assertEqual(self.settlements(token), indexed)

    def test_request_mined_after_the_handover_is_left_out(self):
        token = make_token(owner="P", global_balance="0.001")
        handover = self.handover(token, 10, "h1", "O", "P")
        self.request(
            token, 20, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.REQUESTED
        )

        self.assertEqual(token.settlement_amount_for("O", before=handover), Decimal(0))
        self.assertEqual(token.settlement_amount_for("O"), Decimal("-0.0003"))

    def test_refund_in_the_block_of_the_handover_is_not_after_it(self):
        token = make_token(owner="O", global_balance="0.001")
        request = self.request(
            token, 5, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.CANCELLED
        )
        handover = self.handover(token, 10, "h1", "O", "P")

        request.cancelled_at = self.block_time(10)
        self.assertFalse(request.refunded_after(handover))
        request.cancelled_at = self.block_time(11)
        self.assertTrue(request.refunded_after(handover))

    def test_replay_writes_no_settlement_when_a_request_shares_its_block(self):
        # Block 10 holds the handover and then O's request. A replay that
        # took the request as the earlier of the two would settle it.
        token = make_token(owner="O", global_balance="0.001")
        handover = self.handover(token, 10, "h1", "O", "P")
        process_transaction(handover)
        self.request(
            token, 10, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.REQUESTED
        )

        with self.assertLogs(level="WARNING") as logs:
            self.replay(handover)

        self.assertKept(logs)
        self.assertEqual(self.settlements(token), [])

    def test_replay_keeps_the_settlement_when_a_refund_has_no_time(self):
        token = make_token(owner="O", global_balance="0.001")
        request = self.request(
            token, 5, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.REQUESTED
        )
        handover = self.handover(token, 10, "h1", "O", "Q")
        process_transaction(handover)
        indexed = self.settlements(token)
        self.assertEqual(indexed, [("h1", "Q", "O", Decimal("0.0003"))])
        request.status = VbtcV2WithdrawalRequest.Status.CANCELLED
        request.save(update_fields=["status"])

        with self.assertLogs(level="WARNING") as logs:
            self.replay(handover)

        self.assertKept(logs)
        self.assertEqual(self.settlements(token), indexed)

    def reserve_send(self, token, unlocks_at):
        send = self.transfer(token, 5, "r1", "xRBXreserve", "O", "0.0002")
        send.transaction.unlock_time = unlocks_at
        send.transaction.save(update_fields=["unlock_time"])
        make_block(9)
        Block.objects.filter(height=9).update(date_crafted=self.block_time(9))
        return send

    def test_replay_settles_a_reserve_send_unlocking_at_the_handovers_block_time(self):
        # A block stamped at the unlock time does not apply the send; the
        # next one does, after the handover. The order is known.
        token = make_token(owner="O", global_balance="0.001")
        self.reserve_send(token, self.block_time(10))
        handover = self.handover(token, 10, "h1", "O", "P")
        process_transaction(handover)
        indexed = self.settlements(token)

        self.assertFalse(token.has_unordered_activity(handover))
        self.replay(handover)

        self.assertEqual(self.settlements(token), indexed)

    def test_replay_keeps_the_settlement_when_a_reserve_send_unlocked_since_the_last_block(self):
        # The node applies the send at the end of the first block stamped
        # after the unlock, which is the handover's own block.
        token = make_token(owner="O", global_balance="0.001")
        self.reserve_send(token, self.block_time(10) - timedelta(seconds=5))
        handover = self.handover(token, 10, "h1", "O", "P")
        process_transaction(handover)
        indexed = self.settlements(token)

        with self.assertLogs(level="WARNING") as logs:
            self.replay(handover)

        self.assertKept(logs)
        self.assertEqual(self.settlements(token), indexed)

    def test_replay_settles_a_reserve_send_that_unlocked_blocks_earlier(self):
        token = make_token(owner="O", global_balance="0.001")
        self.reserve_send(token, self.block_time(7))
        handover = self.handover(token, 10, "h1", "O", "P")
        add_transfer(token, handover, "O", "P", "0.0009")

        self.replay(handover)

        self.assertEqual(
            self.settlements(token), [("h1", "O", "P", Decimal("0.0002"))]
        )

    def test_replay_keeps_the_settlement_when_a_row_in_its_block_names_other_parties(self):
        # Block 10 holds O paying Y and then the handover. An older indexer
        # stored the payment as X paying Y. A backfill corrects that row, and
        # reaches the handover first when its hash sorts first.
        token = make_token(owner="O", global_balance="0.001")
        self.transfer(token, 5, "t0", "O", "Z", "0.0003")
        payment = self.tx(
            10, "ff", Transaction.Type.VBTC_V2_TRANSFER, from_address="O",
            to_address="Y",
            data={"Function": "TransferVBTCV2()", "ContractUID": token.sc_identifier,
                  "Amount": 0.0002},
        )
        add_transfer(token, payment, "X", "Y", "0.0002")
        handover = self.handover(token, 10, "aa", "O", "P")
        add_transfer(token, handover, "P", "O", "0.0005")

        with self.assertLogs(level="WARNING") as logs:
            self.replay(handover, payment)

        self.assertKept(logs)
        self.assertEqual(
            self.settlements(token), [("aa", "P", "O", Decimal("0.0005"))]
        )
        corrected = VbtcV2TokenTransfer.objects.get(transaction=payment)
        self.assertEqual(corrected.from_address, "O")
        token.refresh_from_db()
        self.assertEqual(token.ledger_entries().get("O", Decimal(0)), Decimal(0))

    def test_replay_keeps_the_settlement_when_another_holder_requests_in_the_block(self):
        token = make_token(owner="U", global_balance="0.001")
        handover = self.handover(token, 10, "h1", "M", "U")
        self.request(
            token, 10, "w1", "X", "0.0001", VbtcV2WithdrawalRequest.Status.REQUESTED
        )
        add_transfer(token, handover, "M", "U", "0.0003")

        with self.assertLogs(level="WARNING") as logs:
            self.replay(handover)

        self.assertKept(logs)
        self.assertEqual(
            self.settlements(token), [("h1", "M", "U", Decimal("0.0003"))]
        )

    def test_replay_corrects_a_settlement_when_a_completion_shares_the_block(self):
        token = make_token(owner="O", global_balance="0.001")
        request = self.request(
            token, 5, "w1", "O", "0.0003", VbtcV2WithdrawalRequest.Status.COMPLETED
        )
        completion = self.tx(10, "c1", Transaction.Type.VBTC_V2_WITHDRAWAL_COMPLETE)
        request.completion_transaction = completion
        request.completed_at = completion.date_crafted
        request.save(update_fields=["completion_transaction", "completed_at"])
        handover = self.handover(token, 10, "h1", "O", "P")
        add_transfer(token, handover, "P", "O", "0.0009")

        self.replay(handover)

        self.assertEqual(
            self.settlements(token), [("h1", "P", "O", Decimal("0.0003"))]
        )

    def test_replay_that_keeps_a_settlement_still_moves_the_owner(self):
        token = make_token(owner="A", global_balance="0.001")
        first = self.handover(token, 10, "h1", "A", "B")
        process_transaction(first)
        self.transfer(token, 20, "t1", "B", "X", "0.0002")
        second = self.handover(token, 20, "h2", "B", "C")
        process_transaction(second)
        indexed = self.settlements(token)
        self.assertEqual(indexed, [("h2", "C", "B", Decimal("0.0002"))])

        with self.assertLogs(level="WARNING") as logs:
            self.replay(first, second)

        self.assertKept(logs)
        self.assertEqual(self.settlements(token), indexed)
        token.refresh_from_db()
        self.assertEqual(token.owner_address, "C")


class WithdrawalStateMachineTests(TestCase):
    def setUp(self):
        self.block = make_block()
        self.token = make_token(owner="O", global_balance="0.001")

    def request_tx(self, tx_hash, amount):
        return make_tx(
            self.block,
            tx_hash,
            Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST,
            from_address="O",
            data={
                "Function": "VBTCWithdrawalRequest()",
                "ContractUID": self.token.sc_identifier,
                "RequestorAddress": "O",
                "BTCAddress": "btc-payout-addr",
                "Amount": amount,
                "FeeRate": "1",
            },
        )

    def complete_tx(self, tx_hash, request_hash):
        return make_tx(
            self.block,
            tx_hash,
            Transaction.Type.VBTC_V2_WITHDRAWAL_COMPLETE,
            from_address="O",
            data={
                "Function": "VBTCWithdrawalComplete()",
                "ContractUID": self.token.sc_identifier,
                "WithdrawalRequestHash": request_hash,
                "BTCTransactionHash": "btc-tx-hash",
            },
        )

    def cancel_tx(self, tx_hash, request_hash):
        return make_tx(
            self.block,
            tx_hash,
            Transaction.Type.VBTC_V2_WITHDRAWAL_CANCEL,
            from_address="O",
            data={
                "Function": "VBTCWithdrawalCancel()",
                "ContractUID": self.token.sc_identifier,
                "WithdrawalRequestHash": request_hash,
            },
        )

    def test_request_sets_pending_flag(self):
        process_transaction(self.request_tx("r1", "0.0001"))
        self.token.refresh_from_db()
        self.assertTrue(self.token.is_pending_withdrawal)
        self.assertEqual(
            self.token.withdrawal_requests.get().status,
            VbtcV2WithdrawalRequest.Status.REQUESTED,
        )

    def test_complete_keeps_flag_while_other_requests_open(self):
        process_transaction(self.request_tx("r1", "0.0001"))
        process_transaction(self.request_tx("r2", "0.0002"))

        process_transaction(self.complete_tx("c1", "r1"))
        self.token.refresh_from_db()
        self.assertTrue(self.token.is_pending_withdrawal)

        process_transaction(self.complete_tx("c2", "r2"))
        self.token.refresh_from_db()
        self.assertFalse(self.token.is_pending_withdrawal)

    def test_cancel_request_keeps_the_request_open(self):
        # A type-29 cancel is a request to the validators, not a refund: the
        # node keeps the row open (IsCompleted false) until a vote approves
        # it, so the contract stays blocked and any escrow stays debited.
        process_transaction(self.request_tx("r1", "0.0001"))
        process_transaction(self.cancel_tx("x1", "r1"))

        self.token.refresh_from_db()
        withdrawal = self.token.withdrawal_requests.get()
        self.assertEqual(
            withdrawal.status, VbtcV2WithdrawalRequest.Status.CANCELLATION_REQUESTED
        )
        self.assertIsNotNone(withdrawal.cancel_transaction)
        self.assertIsNone(withdrawal.cancelled_at)
        self.assertTrue(self.token.is_pending_withdrawal)

    def test_second_cancel_request_is_ignored(self):
        process_transaction(self.request_tx("r1", "0.0001"))
        process_transaction(self.cancel_tx("x1", "r1"))

        with self.assertLogs(level="ERROR"):
            process_transaction(self.cancel_tx("x2", "r1"))

        withdrawal = self.token.withdrawal_requests.get()
        self.assertEqual(withdrawal.cancel_transaction.hash, "x1")

    def test_cancel_of_completed_withdrawal_is_refused(self):
        process_transaction(self.request_tx("r1", "0.0001"))
        process_transaction(self.complete_tx("c1", "r1"))

        with self.assertLogs(level="ERROR"):
            process_transaction(self.cancel_tx("x1", "r1"))

        withdrawal = self.token.withdrawal_requests.get()
        self.assertEqual(withdrawal.status, VbtcV2WithdrawalRequest.Status.COMPLETED)

    def test_complete_after_cancel_request_completes(self):
        # The row is still open after a cancel request, so the node honours
        # the requester's completion (StateData.cs:3752).
        process_transaction(self.request_tx("r1", "0.0001"))
        process_transaction(self.cancel_tx("x1", "r1"))

        process_transaction(self.complete_tx("c1", "r1"))

        withdrawal = self.token.withdrawal_requests.get()
        self.assertEqual(withdrawal.status, VbtcV2WithdrawalRequest.Status.COMPLETED)

    def test_complete_from_a_non_requester_is_ignored(self):
        process_transaction(self.request_tx("r1", "0.0001"))
        stranger = self.complete_tx("c1", "r1")
        stranger.from_address = "xValidator"
        stranger.save(update_fields=["from_address"])

        with self.assertLogs(level="ERROR"):
            process_transaction(stranger)

        withdrawal = self.token.withdrawal_requests.get()
        self.assertEqual(withdrawal.status, VbtcV2WithdrawalRequest.Status.REQUESTED)


MINT_DATA = {
    "Function": "Mint()",
    "ContractUID": "dropped-sc:1",
}

CLI_PAYLOAD = {
    "SmartContractMain": {
        "Name": "Recovered vBTC",
        "Description": "showed up once the CLI caught up",
        "MinterName": "MINTER",
        "IsPublished": True,
        "SmartContractAsset": {"Name": "vbtc_v2_token", "FileSize": 0},
        "Features": [
            {
                "FeatureName": 14,
                "FeatureFeatures": {
                    "DepositAddress": "bc1p-recovered",
                    "FrostGroupPublicKey": "03ab",
                    "RequiredThreshold": 51,
                    "ProofBlockHeight": 42,
                },
            }
        ],
    }
}


class UnindexedMintTests(TestCase):
    """A mint the CLI will not serve must leave a trace. Before markers
    existed process_transaction returned silently and the token stayed
    invisible to the wallet forever."""

    def setUp(self):
        self.block = make_block(height=10)
        self.tx = make_tx(
            self.block,
            "mint-tx",
            Transaction.Type.VBTC_V2_MINT,
            from_address="MINTER",
            data=[MINT_DATA],
        )

    @patch("rbx.tasks.get_nft", return_value=None)
    def test_unavailable_contract_records_a_marker(self, _):
        with self.assertLogs(level="ERROR"):
            process_transaction(self.tx)

        marker = UnindexedMint.objects.get()
        self.assertEqual(marker.sc_identifier, "dropped-sc:1")
        self.assertEqual(marker.status, UnindexedMint.Status.PENDING)
        self.assertEqual(marker.attempts, 1)
        self.assertFalse(VbtcV2Token.objects.exists())

    @patch("rbx.tasks.get_nft", return_value=None)
    def test_reprocessing_the_same_mint_does_not_duplicate_markers(self, _):
        with self.assertLogs(level="ERROR"):
            process_transaction(self.tx)
            process_transaction(self.tx)

        self.assertEqual(UnindexedMint.objects.count(), 1)
        self.assertEqual(UnindexedMint.objects.get().attempts, 2)

    def test_recovery_indexes_the_token_and_resolves_the_marker(self):
        with patch("rbx.tasks.get_nft", return_value=None):
            with self.assertLogs(level="ERROR"):
                process_transaction(self.tx)

        with patch("rbx.tasks.get_nft", return_value=CLI_PAYLOAD):
            with patch("rbx.tasks.handle_vbtc_v2_icon_upload"):
                retry_unindexed_mints()

        token = VbtcV2Token.objects.get(sc_identifier="dropped-sc:1")
        self.assertEqual(token.deposit_address, "bc1p-recovered")
        self.assertEqual(token.required_threshold, 51)

        marker = UnindexedMint.objects.get()
        self.assertEqual(marker.status, UnindexedMint.Status.RESOLVED)
        self.assertIsNotNone(marker.resolved_at)

    def test_recovery_leaves_the_marker_pending_while_the_cli_still_refuses(self):
        with patch("rbx.tasks.get_nft", return_value=None):
            with self.assertLogs(level="ERROR"):
                process_transaction(self.tx)
                retry_unindexed_mints()

        marker = UnindexedMint.objects.get()
        self.assertEqual(marker.status, UnindexedMint.Status.PENDING)
        self.assertEqual(marker.attempts, 2)
        self.assertFalse(VbtcV2Token.objects.exists())


class MedialessMintTests(TestCase):
    """VBTCDefaultAssetOnly contracts carry no media; the CLI may omit
    SmartContractAsset entirely or serve it as null. Either way the mint
    must still index — an unguarded subscript here raises inside the
    per-transaction savepoint and rolls back the Transaction row itself,
    so the token silently never appears."""

    def setUp(self):
        self.block = make_block(height=15)
        self.tx = make_tx(
            self.block,
            "medialess-mint-tx",
            Transaction.Type.VBTC_V2_MINT,
            from_address="MINTER",
            data=[{"Function": "Mint()", "ContractUID": "medialess-sc:1"}],
        )

    def payload(self, asset="omit"):
        main = {
            "Name": "Media-less vBTC",
            "Description": "",
            "MinterName": "MINTER",
            "IsPublished": True,
            "Features": [
                {
                    "FeatureName": 14,
                    "FeatureFeatures": {
                        "DepositAddress": "bc1p-medialess",
                        "FrostGroupPublicKey": "03ab",
                        "RequiredThreshold": 51,
                        "ProofBlockHeight": 42,
                    },
                }
            ],
        }
        if asset is None:
            main["SmartContractAsset"] = None
        return {"SmartContractMain": main}

    def test_mint_with_omitted_asset_still_indexes(self):
        with patch("rbx.tasks.get_nft", return_value=self.payload()):
            process_transaction(self.tx)

        nft = Nft.objects.get(identifier="medialess-sc:1")
        self.assertEqual(nft.primary_asset_name, "")
        self.assertEqual(nft.primary_asset_size, 0)

        token = VbtcV2Token.objects.get(sc_identifier="medialess-sc:1")
        self.assertEqual(token.image_base64, "default")
        self.assertEqual(token.deposit_address, "bc1p-medialess")

    def test_mint_with_null_asset_still_indexes(self):
        with patch("rbx.tasks.get_nft", return_value=self.payload(asset=None)):
            process_transaction(self.tx)

        nft = Nft.objects.get(identifier="medialess-sc:1")
        self.assertEqual(nft.primary_asset_name, "")
        self.assertEqual(nft.primary_asset_size, 0)
        self.assertTrue(
            VbtcV2Token.objects.filter(sc_identifier="medialess-sc:1").exists()
        )


class ChainContractTests(TestCase):
    """A V2 mint carries its whole contract on chain, so the explorer can
    index it even when the CLI refuses to serve the contract."""

    def setUp(self):
        self.block = make_block(height=20)

    def source(self, features="14", deposit="bc1p-from-chain", validators=None):
        validators = "VAL1,VAL2,VAL3" if validators is None else validators
        return "\n".join([
            'let AssetName = "Bfly vBTC @sam"',
            'let AssetTicker = "vBTC"',
            f'let DepositAddress = "{deposit}"',
            "let TokenizationVersion = 2",
            "let RequiredThreshold = 51",
            "let ProofBlockHeight = 6991101",
            'let Name = "Bfly vBTC @sam"',
            "let Description = \"@sam's vBTC Token\"",
            'let MinterAddress = "MINTER"',
            'let MinterName = "MINTER"',
            'let SmartContractUID = "chain-sc:1"',
            f'let Features = "{features}"',
            "let SCVersion = 1",
            'let FileSize = "0"',
            'let FileName = "vbtc_v2_token"',
            'let AssetAuthorName = "MINTER"',
            "function GetFrostGroupPublicKey() : string",
            "{",
            '   var frostGroupKey = "0339cf9e"',
            "   return (frostGroupKey)",
            "}",
            "function GetValidatorSnapshot() : string",
            "{",
            f'   var validators = "{validators}"',
            "   return (validators)",
            "}",
            "function GetCeremonyId() : string",
            "{",
            '   var ceremonyId = "50f64306-e3c7"',
            "   return (ceremonyId)",
            "}",
            "function GetDKGProof() : string",
            "{",
            '   var proof = "eyJTZXNzaW9uSWQ"',
            '   var blockHeight = "6991101"',
            '   return (proof + "|->" + blockHeight)',
            "}",
            "function GetImageBase() : string",
            "{",
            '   var imageBase = ""',
            "   return (imageBase)",
            "}",
        ])

    def mint_tx(self, tx_hash="chain-mint", compress=True, **kwargs):
        source = self.source(**kwargs)
        if compress:
            source = base64.b64encode(
                gzip.compress(source.encode("utf-16-le"))
            ).decode()
        return make_tx(
            self.block,
            tx_hash,
            Transaction.Type.VBTC_V2_MINT,
            from_address="MINTER",
            data=[{
                "Function": "Mint()",
                "ContractUID": "chain-sc:1",
                "Data": source,
            }],
        )

    def test_rebuilds_the_cli_payload_shape(self):
        data = smart_contract_from_chain(self.mint_tx())

        main = data["SmartContractMain"]
        self.assertEqual(main["Name"], "Bfly vBTC @sam")
        self.assertEqual(main["SmartContractAsset"]["Name"], "vbtc_v2_token")

        feature = main["Features"][0]
        self.assertEqual(feature["FeatureName"], 14)

        ff = feature["FeatureFeatures"]
        self.assertEqual(ff["DepositAddress"], "bc1p-from-chain")
        self.assertEqual(ff["FrostGroupPublicKey"], "0339cf9e")
        self.assertEqual(ff["RequiredThreshold"], 51)
        self.assertEqual(ff["ProofBlockHeight"], 6991101)
        self.assertEqual(ff["ValidatorAddressesSnapshot"], ["VAL1", "VAL2", "VAL3"])
        # Only the proof is stored, not the "|->" concatenation the getter returns.
        self.assertEqual(ff["DKGProof"], "eyJTZXNzaW9uSWQ")

    def test_reads_uncompressed_sources(self):
        data = smart_contract_from_chain(self.mint_tx(compress=False))
        self.assertEqual(
            data["SmartContractMain"]["Features"][0]["FeatureFeatures"][
                "DepositAddress"
            ],
            "bc1p-from-chain",
        )

    def test_ignores_contracts_that_are_not_vbtc_v2(self):
        self.assertIsNone(smart_contract_from_chain(self.mint_tx(features="13")))

    def test_refuses_to_build_a_token_with_no_deposit_address(self):
        with self.assertLogs(level="ERROR"):
            self.assertIsNone(smart_contract_from_chain(self.mint_tx(deposit="")))

    def test_mint_falls_back_to_chain_when_the_cli_refuses(self):
        tx = self.mint_tx()

        with patch("rbx.tasks.get_nft", return_value=None):
            with patch("rbx.tasks.handle_vbtc_v2_icon_upload"):
                with self.assertLogs(level="WARNING"):
                    process_transaction(tx)

        token = VbtcV2Token.objects.get(sc_identifier="chain-sc:1")
        self.assertEqual(token.deposit_address, "bc1p-from-chain")
        self.assertEqual(token.frost_group_public_key, "0339cf9e")
        self.assertEqual(token.required_threshold, 51)
        self.assertEqual(token.validator_snapshot, ["VAL1", "VAL2", "VAL3"])
        self.assertEqual(token.owner_address, "MINTER")
        # Nothing was left outstanding, so no marker should survive.
        self.assertFalse(
            UnindexedMint.objects.filter(
                status=UnindexedMint.Status.PENDING
            ).exists()
        )

    def test_a_field_declared_with_no_value_does_not_eat_the_next_line(self):
        # The two 2026-05-27 mainnet mints carry `let SCVersion = ` with no
        # value, which is what the CLI's parser chokes on.
        source = self.source().replace("let SCVersion = 1", "let SCVersion = ")
        tx = make_tx(
            self.block,
            "empty-scversion",
            Transaction.Type.VBTC_V2_MINT,
            from_address="MINTER",
            data=[{
                "Function": "Mint()",
                "ContractUID": "chain-sc:1",
                "Data": source,
            }],
        )

        data = smart_contract_from_chain(tx)
        main = data["SmartContractMain"]

        self.assertEqual(main["SCVersion"], 1)
        # FileSize is declared on the line after SCVersion and must survive.
        self.assertEqual(main["SmartContractAsset"]["Name"], "vbtc_v2_token")
        self.assertEqual(
            main["Features"][0]["FeatureFeatures"]["DepositAddress"],
            "bc1p-from-chain",
        )

    def s3c_source(self, var_name, value, linked=""):
        """Contract source carrying the S3C getters under either spelling.

        The node's generator emitted `var isS3C` until 2026-07-31 and
        `var isStC` after it (Core-CLI 88e8a288). Both spellings are on
        chain, so both have to parse.
        """

        getter = "GetIsStC" if var_name == "isStC" else "GetIsS3C"
        return self.source() + "\n".join([
            "",
            f"function {getter}() : string",
            "{",
            f'   var {var_name} = "{value}"',
            f"   return ({var_name})",
            "}",
            "function GetLinkedContractUID() : string",
            "{",
            f'   var linkedContractUID = "{linked}"',
            "   return (linkedContractUID)",
            "}",
        ])

    def parse_s3c(self, tx_hash, var_name, value, linked=""):
        tx = make_tx(
            self.block,
            tx_hash,
            Transaction.Type.VBTC_V2_MINT,
            from_address="MINTER",
            data=[{
                "Function": "Mint()",
                "ContractUID": "chain-sc:1",
                "Data": self.s3c_source(var_name, value, linked),
            }],
        )
        return smart_contract_from_chain(tx)["SmartContractMain"]["Features"][0][
            "FeatureFeatures"
        ]

    def test_pre_frost_rename_contracts_keep_their_group_key(self):
        """`var mpcKey` became `var frostGroupKey` at Core-CLI 9fd937e1.

        Same rename hazard as isS3C/isStC: reading only the current spelling
        decodes a pre-9fd937e1 contract to an EMPTY FROST group public key,
        which is then published as `frost_group_public_key` on every V2 API
        response with no exception and no log.
        """

        old = self.source().replace(
            '   var frostGroupKey = "0339cf9e"', '   var mpcKey = "0339cf9e"'
        ).replace("   return (frostGroupKey)", "   return (mpcKey)")
        tx = make_tx(
            self.block,
            "old-frost-key",
            Transaction.Type.VBTC_V2_MINT,
            from_address="MINTER",
            data=[{
                "Function": "Mint()",
                "ContractUID": "chain-sc:1",
                "Data": old,
            }],
        )
        ff = smart_contract_from_chain(tx)["SmartContractMain"]["Features"][0][
            "FeatureFeatures"
        ]
        self.assertEqual(ff["FrostGroupPublicKey"], "0339cf9e")

    def test_post_frost_rename_contracts_keep_their_group_key(self):
        ff = self.parse_s3c("new-frost-key", "isStC", "false")
        self.assertEqual(ff["FrostGroupPublicKey"], "0339cf9e")

    def test_pre_rename_contracts_still_parse(self):
        # Contracts minted before 2026-07-31 carry `isS3C`.
        ff = self.parse_s3c("old-true", "isS3C", "true", linked="linked-sc:9")

        self.assertIs(ff["IsS3C"], True)
        self.assertEqual(ff["LinkedContractUID"], "linked-sc:9")
        self.assertEqual(ff["DepositAddress"], "bc1p-from-chain")

    def test_post_rename_contracts_parse(self):
        # Everything minted after 2026-07-31 carries `isStC`. Reading only the
        # old spelling made these decode to False with no exception and no
        # log — the failure the true case is here to catch.
        ff = self.parse_s3c("new-true", "isStC", "true", linked="linked-sc:9")

        self.assertIs(ff["IsS3C"], True)
        self.assertEqual(ff["LinkedContractUID"], "linked-sc:9")
        self.assertEqual(ff["DepositAddress"], "bc1p-from-chain")

    def test_false_parses_under_both_spellings(self):
        for tx_hash, var_name in (("old-false", "isS3C"), ("new-false", "isStC")):
            with self.subTest(var_name=var_name):
                ff = self.parse_s3c(tx_hash, var_name, "false")
                self.assertIs(ff["IsS3C"], False)
                self.assertIsNone(ff["LinkedContractUID"])

    def test_contracts_without_the_getters_default_to_false(self):
        ff = smart_contract_from_chain(self.mint_tx())["SmartContractMain"][
            "Features"
        ][0]["FeatureFeatures"]

        self.assertIs(ff["IsS3C"], False)
        self.assertIsNone(ff["LinkedContractUID"])


class WithdrawalExpiryTests(TestCase):
    """The chain stops honouring an incomplete withdrawal request after
    WITHDRAWAL_EXPIRY_BLOCKS. A flag that outlives that blocks users from
    withdrawals the chain would accept."""

    def setUp(self):
        self.block = make_block(height=1000)
        self.token = make_token(owner="O", global_balance="0.001")

    def add_request(self, tx_hash, height, status=None):
        block = Block.objects.filter(height=height).first() or make_block(height)
        tx = make_tx(block, tx_hash, Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST)
        return add_withdrawal(
            self.token, tx, "U", "0.0001",
            status or VbtcV2WithdrawalRequest.Status.REQUESTED,
        )

    def test_recent_request_still_blocks(self):
        self.add_request("w-recent", 1000)

        self.token.recompute_pending_withdrawal(current_height=1100)

        self.token.refresh_from_db()
        self.assertTrue(self.token.is_pending_withdrawal)

    def test_request_past_the_window_stops_blocking(self):
        self.add_request("w-old", 1000)
        self.token.recompute_pending_withdrawal(current_height=1100)

        # 361 blocks on, the chain would accept a new request.
        self.token.recompute_pending_withdrawal(current_height=1361)

        self.token.refresh_from_db()
        self.assertFalse(self.token.is_pending_withdrawal)

    def test_boundary_block_still_blocks(self):
        self.add_request("w-edge", 1000)

        self.token.recompute_pending_withdrawal(current_height=1360)

        self.token.refresh_from_db()
        self.assertTrue(self.token.is_pending_withdrawal)

    def test_a_newer_request_keeps_the_flag_while_an_old_one_expires(self):
        self.add_request("w-old", 1000)
        self.add_request("w-new", 1300)

        self.token.recompute_pending_withdrawal(current_height=1361)

        self.token.refresh_from_db()
        self.assertTrue(self.token.is_pending_withdrawal)

    def test_unknown_height_leaves_the_flag_set(self):
        # Failing toward "still pending" matches the CLI; wrongly clearing
        # would invite a duplicate request the chain then rejects.
        self.add_request("w-any", 1000)

        self.token.recompute_pending_withdrawal(current_height=0)

        self.token.refresh_from_db()
        self.assertTrue(self.token.is_pending_withdrawal)

    def test_sweep_clears_expired_flags(self):
        self.add_request("w-old", 1000)
        self.token.recompute_pending_withdrawal(current_height=1100)
        self.assertTrue(self.token.is_pending_withdrawal)

        make_block(height=1500)
        expire_stale_withdrawals()

        self.token.refresh_from_db()
        self.assertFalse(self.token.is_pending_withdrawal)


class PendingBtcWithdrawalTests(TestCase):
    """A withdrawal whose Bitcoin transaction has been FROST-signed must look
    different from one that was never signed. Nothing else records that: the
    BTC transaction hash only arrives with the Type 28 completion, so without
    this an operator deciding whether to retry sees two identical rows — and a
    retry re-runs the ceremony and can broadcast a second Bitcoin payout."""

    def setUp(self):
        self.block = make_block(height=1000)
        self.token = make_token(owner="O", global_balance="0.001")
        self.tx = make_tx(
            self.block, "w-req", Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST
        )
        self.withdrawal = add_withdrawal(
            self.token, self.tx, "U", "0.0001",
            VbtcV2WithdrawalRequest.Status.REQUESTED,
        )

    def test_signing_marks_the_withdrawal_pending_btc(self):
        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status, VbtcV2WithdrawalRequest.Status.PENDING_BTC
        )
        self.assertEqual(self.withdrawal.signed_btc_tx_hex, "0200000001deadbeef")
        self.assertIsNotNone(self.withdrawal.signed_at)

    def test_signed_and_unsigned_requests_are_distinguishable(self):
        other_tx = make_tx(
            self.block, "w-req-2", Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST
        )
        never_signed = add_withdrawal(
            self.token, other_tx, "U", "0.0001",
            VbtcV2WithdrawalRequest.Status.REQUESTED,
        )

        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        self.withdrawal.refresh_from_db()
        never_signed.refresh_from_db()
        self.assertNotEqual(self.withdrawal.status, never_signed.status)
        self.assertIsNone(never_signed.signed_at)

    def test_completed_withdrawal_is_not_walked_backwards(self):
        # The Type 28 completion is chain-confirmed and outranks a late
        # observation of the ceremony that produced it.
        self.withdrawal.status = VbtcV2WithdrawalRequest.Status.COMPLETED
        self.withdrawal.save(update_fields=["status"])

        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status, VbtcV2WithdrawalRequest.Status.COMPLETED
        )
        self.assertEqual(self.withdrawal.signed_btc_tx_hex, "0200000001deadbeef")

    def test_unknown_request_hash_does_not_raise(self):
        # The signature exists whether or not the explorer indexed the request.
        _mark_withdrawal_signed("no-such-request", "0200000001deadbeef")

        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status, VbtcV2WithdrawalRequest.Status.REQUESTED
        )

    def test_pending_btc_still_blocks_new_withdrawals(self):
        # Mirrors VBTCContractV2.HasActiveWithdrawal: Requested OR Pending_BTC.
        # Treating pending_btc as settled would free the token while its BTC
        # transaction is still in flight.
        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        self.token.recompute_pending_withdrawal(current_height=1100)

        self.token.refresh_from_db()
        self.assertTrue(self.token.is_pending_withdrawal)

    def test_pending_btc_amount_stays_reserved_at_ownership_transfer(self):
        t1 = make_tx(self.block, "t-1", Transaction.Type.VBTC_V2_TRANSFER)
        add_transfer(self.token, t1, "O", "U", "0.0005")
        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        # U holds 0.0005 and has 0.0001 signed but unconfirmed: only 0.0004
        # may settle to the incoming owner.
        self.assertEqual(
            self.token.settlement_amount_for("U"), Decimal("0.0004")
        )

    def test_api_exposes_pending_btc_without_leaking_the_signed_tx(self):
        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        self.withdrawal.refresh_from_db()
        data = VbtcV2WithdrawalRequestSerializer(self.withdrawal).data

        self.assertEqual(data["status"], "pending_btc")
        self.assertIsNotNone(data["signed_at"])
        # Anyone holding the signed hex can broadcast it; that is the
        # requestor's call, not a public block explorer's.
        self.assertNotIn("signed_btc_tx_hex", data)

    def test_cancelling_a_signed_withdrawal_is_logged(self):
        _mark_withdrawal_signed("w-req", "0200000001deadbeef")
        cancel_tx = make_tx(
            self.block, "w-cancel", Transaction.Type.VBTC_V2_WITHDRAWAL_CANCEL,
            from_address="U",
            data={"Function": "VBTCWithdrawalCancel()",
                  "ContractUID": self.token.sc_identifier,
                  "WithdrawalRequestHash": "w-req"},
        )

        with self.assertLogs(level="ERROR") as logs:
            process_transaction(cancel_tx)

        self.assertTrue(
            any("already FROST-signed" in line for line in logs.output),
            logs.output,
        )
        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status,
            VbtcV2WithdrawalRequest.Status.CANCELLATION_REQUESTED,
        )


class TransactionTypeCoverageTests(TestCase):
    """Transaction.Type mirrors TransactionType in the node
    (ReserveBlockCore/Models/Transaction.cs), which uses implicit positional
    ordinals. A member missing here is not a cosmetic gap: the dispatch chain
    never matches it and the explorer shows a bare ordinal for it."""

    # ordinal -> the node's enum member at that position
    NODE_ORDINALS = {
        24: "VBTC_V2_VALIDATOR_EXIT",
        39: "VBTC_V2_BRIDGE_POOL_UNLOCK",
        40: "VBTC_V2_BRIDGE_EXIT_TO_BTC",
        41: "VBTC_V2_BRIDGE_EXIT_TO_BTC_COMPLETE",
        42: "VBTC_V2_BRIDGE_EXIT_TO_BTC_FAIL",
    }

    def test_no_gaps_in_the_ordinal_range(self):
        values = sorted(Transaction.Type.values)
        self.assertEqual(values, list(range(0, max(values) + 1)))

    def test_node_ordinals_are_represented(self):
        for ordinal in self.NODE_ORDINALS:
            self.assertIn(
                ordinal, Transaction.Type.values,
                f"node ordinal {ordinal} ({self.NODE_ORDINALS[ordinal]}) missing",
            )

    def test_every_type_has_a_label(self):
        block = make_block()
        for ordinal in Transaction.Type.values:
            tx = Transaction(hash=f"t-{ordinal}", block=block, type=ordinal)
            # The fallback returns the bare ordinal as a string.
            self.assertNotEqual(
                tx.type_label, str(ordinal),
                f"type {ordinal} renders as a bare ordinal",
            )


class UnhandledTransactionTypeTests(TestCase):
    """Silent fallthrough is how the Base-bridge types stayed invisible: an
    unhandled type produced no output at all, so nothing distinguished it from
    one that was processed."""

    def setUp(self):
        self.block = make_block()

    def test_unknown_ordinal_is_logged(self):
        tx = make_tx(self.block, "future-type", 99)

        with self.assertLogs(level="WARNING") as logs:
            process_transaction(tx)

        self.assertTrue(
            any("No handler for transaction type 99" in line for line in logs.output),
            logs.output,
        )

    def test_deliberately_unindexed_type_stays_quiet(self):
        # A plain value transfer is the most common type on chain; warning on
        # every one of them would bury the types that actually need a handler.
        tx = make_tx(self.block, "plain-tx", Transaction.Type.TX)

        with self.assertNoLogs(level="WARNING"):
            process_transaction(tx)


class WithdrawCompleteExecuteRequiredFieldsTests(TestCase):
    """Amount and BTCDestination are what the CLI falls back to when the
    withdrawal request is not in its own DB. It reads amount 0 or an empty
    destination as "no delegated params" and answers "withdrawal request not
    found", so silently defaulting a missing field turned a caller's typo into
    a failure that names nothing."""

    URL = "/api/btc/vbtc-v2/withdraw/complete/execute/"

    def payload(self, **overrides):
        data = {
            "sc_identifier": "sc:1",
            "withdrawal_request_hash": "w-req",
            "owner_address": "OWNER",
            "session_id": "session-1",
            "start_signature": "sig-start",
            "start_timestamp": 1,
            "share_distribution_signature": "sig-share",
            "share_distribution_timestamp": 1,
            "amount": "0.0001",
            "btc_destination": "bc1p-payout",
        }
        data.update(overrides)
        return {k: v for k, v in data.items() if v is not None}

    def post(self, data):
        user = User.objects.create_user(email="t@example.com", password="x")
        request = APIRequestFactory().post(self.URL, data, format="json")
        force_authenticate(request, user=user)
        return VbtcV2WithdrawCompleteExecuteView.as_view()(request)

    def test_missing_amount_is_rejected(self):
        response = self.post(self.payload(amount=None))

        self.assertEqual(response.status_code, 400)
        self.assertIn("amount", response.data["message"])

    def test_missing_btc_destination_is_rejected(self):
        response = self.post(self.payload(btc_destination=None))

        self.assertEqual(response.status_code, 400)
        self.assertIn("btc_destination", response.data["message"])

    def test_zero_amount_is_rejected(self):
        # The CLI treats 0 as absent, so accepting it only defers the failure.
        response = self.post(self.payload(amount=0))

        self.assertEqual(response.status_code, 400)
        self.assertIn("amount", response.data["message"])


class _InlineThread:
    """Stand-in for threading.Thread that runs the target on start().

    The execute view does its FROST work on a background thread; running it
    inline makes the job cache deterministic to assert against.
    """

    def __init__(self, target=None, daemon=None):
        self._target = target

    def start(self):
        self._target()


class WithdrawCompleteExecuteMultiInputTests(TestCase):
    """Multi-input withdrawals sign one StartMessage per vault UTXO. Input 0
    travels in the legacy top-level start_signature; inputs >= 1 travel in
    start_signatures[] and must reach the CLI as StartSignatures with
    PascalCase keys — the proxy rebuilds every payload, so anything not
    forwarded here is silently dropped."""

    URL = "/api/btc/vbtc-v2/withdraw/complete/execute/"

    def payload(self, **overrides):
        data = {
            "sc_identifier": "sc:1",
            "withdrawal_request_hash": "w-req",
            "owner_address": "OWNER",
            "session_id": "session-1",
            "start_signature": "sig-start",
            "start_timestamp": 1,
            "share_distribution_signature": "sig-share",
            "share_distribution_timestamp": 1,
            "amount": "0.0001",
            "btc_destination": "bc1p-payout",
        }
        data.update(overrides)
        return {k: v for k, v in data.items() if v is not None}

    def post(self, data):
        user = User.objects.create_user(email="multi@example.com", password="x")
        request = APIRequestFactory().post(self.URL, data, format="json")
        force_authenticate(request, user=user)
        return VbtcV2WithdrawCompleteExecuteView.as_view()(request)

    def poll(self, job_id):
        user = User.objects.create_user(email="poll@example.com", password="x")
        request = APIRequestFactory().get(f"{self.URL}status/{job_id}/")
        force_authenticate(request, user=user)
        return VbtcV2WithdrawCompleteStatusView.as_view()(request, job_id=job_id)

    def execute_capturing_payload(self, data, result):
        # The job runs inline (no real thread), so connection.close() must
        # be a no-op — on the test's own thread it would close the connection
        # the test transaction lives on. Every result here is a failure, so
        # the job always logs one ERROR line.
        captured = {}

        def fake_execute(payload):
            captured.update(payload)
            return result

        with self.assertLogs(level="ERROR"):
            with patch("api.btc.views.threading.Thread", _InlineThread):
                with patch("api.btc.views.connection"):
                    with patch("api.btc.views.execute_complete_withdrawal", fake_execute):
                        response = self.post(data)

        return response, captured

    def test_start_signatures_reach_the_cli_in_pascal_case(self):
        response, captured = self.execute_capturing_payload(
            self.payload(start_signatures=[
                {"input_index": 1, "signature": "sig-i1"},
                {"input_index": 2, "signature": "sig-i2"},
            ]),
            {"Success": False, "Message": "InputCountMismatch probe"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured["StartSignatures"], [
            {"InputIndex": 1, "Signature": "sig-i1"},
            {"InputIndex": 2, "Signature": "sig-i2"},
        ])

    def test_single_input_omits_the_array_entirely(self):
        # The CLI treats the field as optional; omitting it keeps the payload
        # byte-compatible with the pre-multi-input node.
        response, captured = self.execute_capturing_payload(
            self.payload(),
            {"Success": False, "Message": "probe"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("StartSignatures", captured)

    def test_malformed_start_signature_entry_is_rejected(self):
        response = self.post(
            self.payload(start_signatures=[{"signature": "sig-without-index"}])
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("start_signatures", response.data["message"])

    def test_failed_job_serves_the_cli_diagnostics(self):
        response, _ = self.execute_capturing_payload(
            self.payload(),
            {
                "Success": False,
                "Message": "FROST signing ceremony failed",
                "FailureCode": "Round2InsufficientShares",
                "SessionId": "session-1",
                "InputIndex": 0,
                "Retryable": True,
                "ValidatorFailures": [
                    {"ValidatorAddress": "VAL1", "HttpStatus": 409, "Message": "dup"},
                ],
            },
        )
        job_id = response.data["job_id"]

        status = self.poll(job_id)

        self.assertEqual(status.status_code, 500)
        self.assertEqual(status.data["failure_code"], "Round2InsufficientShares")
        self.assertIs(status.data["retryable"], True)
        self.assertEqual(status.data["session_id"], "session-1")
        self.assertEqual(status.data["input_index"], 0)
        self.assertEqual(status.data["validator_failures"], [
            {"validator_address": "VAL1", "http_status": 409, "message": "dup"},
        ])

    def test_pre_ceremony_failure_serves_nulls_with_the_message(self):
        # Most CLI failure paths attach no ceremony — the diagnostics must
        # come back null, not crash the status view or invent values.
        response, _ = self.execute_capturing_payload(
            self.payload(),
            {"Success": False, "Message": "Withdrawal request not found"},
        )
        job_id = response.data["job_id"]

        status = self.poll(job_id)

        self.assertEqual(status.status_code, 500)
        self.assertEqual(status.data["message"], "Withdrawal request not found")
        self.assertIsNone(status.data["failure_code"])
        self.assertIsNone(status.data["retryable"])
        self.assertEqual(status.data["validator_failures"], [])


class WithdrawalStatusRaceTests(TestCase):
    """The FROST path runs in a thread in the web process; Type 28 and 29 are
    indexed by the sync worker, a different process. Neither serialises against
    the other, so a read-modify-write in either direction loses data:
    signing-last reverts a settled withdrawal to a fund-committing status, and
    completion-last erases the record of the signature it was completing."""

    def setUp(self):
        self.block = make_block(height=1000)
        self.token = make_token(owner="O", global_balance="0.001")
        self.tx = make_tx(
            self.block, "w-req", Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST
        )
        self.withdrawal = add_withdrawal(
            self.token, self.tx, "U", "0.0001",
            VbtcV2WithdrawalRequest.Status.REQUESTED,
        )

    def completion_tx(self):
        return make_tx(
            self.block, "w-complete",
            Transaction.Type.VBTC_V2_WITHDRAWAL_COMPLETE,
            from_address="U",
            data={
                "Function": "VBTCWithdrawalComplete()",
                "ContractUID": self.token.sc_identifier,
                "WithdrawalRequestHash": "w-req",
                "BTCTransactionHash": "btc-txid",
            },
        )

    def cancel_tx(self):
        return make_tx(
            self.block, "w-cancel",
            Transaction.Type.VBTC_V2_WITHDRAWAL_CANCEL,
            from_address="U",
            data={
                "Function": "VBTCWithdrawalCancel()",
                "ContractUID": self.token.sc_identifier,
                "WithdrawalRequestHash": "w-req",
            },
        )

    # --- signing arrives last -------------------------------------------

    def test_signing_does_not_revert_a_completed_withdrawal(self):
        # The completion committed while the ceremony was still running.
        process_transaction(self.completion_tx())

        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status, VbtcV2WithdrawalRequest.Status.COMPLETED
        )
        # The evidence is still recorded — a signed transaction did exist.
        self.assertEqual(self.withdrawal.signed_btc_tx_hex, "0200000001deadbeef")
        self.assertIsNotNone(self.withdrawal.signed_at)

    def test_reverted_completion_would_have_re_reserved_funds(self):
        # Why the above matters: PENDING_BTC is fund-committing, so a revert
        # would block the next withdrawal on a token that is actually free.
        process_transaction(self.completion_tx())
        self.token.refresh_from_db()
        self.assertFalse(self.token.is_pending_withdrawal)

        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        self.token.refresh_from_db()
        self.assertFalse(self.token.is_pending_withdrawal)

    def test_signing_does_not_revert_a_cancelled_withdrawal(self):
        process_transaction(self.cancel_tx())

        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status,
            VbtcV2WithdrawalRequest.Status.CANCELLATION_REQUESTED,
        )
        self.assertIsNotNone(self.withdrawal.signed_at)

    # --- completion arrives last, from an instance loaded before signing --

    def stale_instance(self):
        """A model instance loaded before the FROST path commits — exactly
        what the sync handler holds when the two overlap."""
        return VbtcV2WithdrawalRequest.objects.get(pk=self.withdrawal.pk)

    def test_completion_does_not_erase_signing_metadata(self):
        stale = self.stale_instance()
        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        with patch.object(
            VbtcV2WithdrawalRequest.objects, "get", return_value=stale
        ):
            process_transaction(self.completion_tx())

        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status, VbtcV2WithdrawalRequest.Status.COMPLETED
        )
        self.assertEqual(self.withdrawal.btc_transaction_hash, "btc-txid")
        # A bare save() would have written this instance's every column,
        # including the signed_at it was loaded without.
        self.assertIsNotNone(self.withdrawal.signed_at)
        self.assertEqual(self.withdrawal.signed_btc_tx_hex, "0200000001deadbeef")

    def test_cancel_does_not_erase_signing_metadata(self):
        stale = self.stale_instance()
        _mark_withdrawal_signed("w-req", "0200000001deadbeef")

        with patch.object(
            VbtcV2WithdrawalRequest.objects, "get", return_value=stale
        ):
            process_transaction(self.cancel_tx())

        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status,
            VbtcV2WithdrawalRequest.Status.CANCELLATION_REQUESTED,
        )
        self.assertIsNotNone(self.withdrawal.signed_at)
        self.assertEqual(self.withdrawal.signed_btc_tx_hex, "0200000001deadbeef")

    # --- the ordinary ordering still works -------------------------------

    def test_signing_then_completion_settles_completed(self):
        _mark_withdrawal_signed("w-req", "0200000001deadbeef")
        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status, VbtcV2WithdrawalRequest.Status.PENDING_BTC
        )

        process_transaction(self.completion_tx())

        self.withdrawal.refresh_from_db()
        self.assertEqual(
            self.withdrawal.status, VbtcV2WithdrawalRequest.Status.COMPLETED
        )
        self.assertEqual(self.withdrawal.btc_transaction_hash, "btc-txid")
        self.assertIsNotNone(self.withdrawal.signed_at)
        self.token.refresh_from_db()
        self.assertFalse(self.token.is_pending_withdrawal)


class NodeApiTokenTests(TestCase):
    """CLI 8.0 (security audit VX-03) wants the apitoken header on every call
    to our node; nothing else on the wire changes."""

    @override_settings(RBX_WALLET_API_TOKEN="secret")
    def test_token_goes_to_our_node_only(self):
        from rbx import client
        from project.utils.url import join_url

        self.assertEqual(
            client._node_headers(join_url(client.BASE_URL, "api/V1/SendBlock/1")),
            {"apitoken": "secret"},
        )
        self.assertEqual(
            client._node_headers(join_url(client.SHOP_CRAWLER_BASE_URL, "wsapi/WebShopV1/GetDecShopData")),
            {"apitoken": "secret"},
        )
        self.assertEqual(client._node_headers("http://203.0.113.9:17292/api/V1/CheckStatus"), {})

    @override_settings(RBX_WALLET_API_TOKEN="secret")
    def test_explicit_headers_are_kept_alongside_the_token(self):
        from rbx import client

        url = client.BASE_URL + "/wsapi/WebShopV1/SendBid/x/y"
        with patch.object(client.requests, "post") as post:
            client._http.post(url, json={"a": 1}, headers={"Content-Type": "application/json"})
        post.assert_called_once_with(
            url,
            json={"a": 1},
            headers={"apitoken": "secret", "Content-Type": "application/json"},
            timeout=client.NODE_TIMEOUT,
        )

    @override_settings(RBX_WALLET_API_TOKEN="")
    def test_no_token_means_the_request_is_unchanged(self):
        from rbx import client

        url = client.BASE_URL + "/api/V1/GetWalletInfo"
        with patch.object(client.requests, "get") as get:
            client._http.get(url, timeout=(5, 30))
        get.assert_called_once_with(url, timeout=(5, 30))


class HealthCheckAlertTests(TestCase):
    """Health-check alerts go to Discord (shared ops channel) and SMS, and a
    failure on one channel never blocks the other."""

    def _command(self):
        from rbx.management.commands.health_check import Command

        return Command()

    @override_settings(DISCORD_ALERT_WEBHOOK_URL="https://discord.test/hook", ENVIRONMENT="prod")
    def test_stall_alert_reaches_discord_even_when_sms_fails(self):
        with patch("rbx.discord_alerts.requests.post") as post, patch(
            "rbx.management.commands.health_check.send_sms", side_effect=RuntimeError("twilio 401")
        ) as sms:
            self._command().handle_problem(7387081, 4000)
        post.assert_called_once()
        content = post.call_args.kwargs["json"]["content"]
        self.assertTrue(content.startswith("🚨 VFX MAINNET Issue Detected!"))
        self.assertIn("4000 seconds since the last block", content)
        self.assertEqual(sms.call_count, 2)  # every number is still attempted

    @override_settings(DISCORD_ALERT_WEBHOOK_URL="https://discord.test/hook", ENVIRONMENT="testnet")
    def test_unreachable_alert_reaches_discord(self):
        with patch("rbx.discord_alerts.requests.post") as post, patch(
            "rbx.management.commands.health_check.send_sms"
        ) as sms:
            self._command().handle_exception(Exception("down"))
        content = post.call_args.kwargs["json"]["content"]
        self.assertTrue(content.startswith("⚠️ VFX TESTNET Issue Detected!"))
        self.assertIn("Explorer Wallet is Unreachable", content)
        sms.assert_not_called()  # only mainnet pages phones

    @override_settings(DISCORD_ALERT_WEBHOOK_URL="", ENVIRONMENT="prod")
    def test_no_webhook_means_sms_only(self):
        with patch("rbx.discord_alerts.requests.post") as post, patch(
            "rbx.management.commands.health_check.send_sms"
        ) as sms:
            self._command().handle_problem(1, 300)
        post.assert_not_called()
        self.assertEqual(sms.call_count, 2)

    @override_settings(DISCORD_ALERT_WEBHOOK_URL="https://discord.test/hook")
    def test_discord_failure_does_not_raise(self):
        import requests as real_requests
        from rbx.discord_alerts import send_discord_alert

        with patch("rbx.discord_alerts.requests.post", side_effect=real_requests.ConnectionError("down")):
            self.assertFalse(send_discord_alert("x"))




class GetCliVersionTests(TestCase):
    def test_reads_the_plain_text_version(self):
        from rbx import client

        response = type("R", (), {"status_code": 200, "text": "9.0.2\n"})()
        with patch.object(client._http, "get", return_value=response):
            self.assertEqual(client.get_cli_version(), "9.0.2")

    def test_an_unreachable_node_is_none(self):
        import requests
        from rbx import client

        with patch.object(client._http, "get", side_effect=requests.ConnectionError("down")):
            self.assertIsNone(client.get_cli_version())
