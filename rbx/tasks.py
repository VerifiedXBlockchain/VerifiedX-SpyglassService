import os
import logging
import time
import json
from functools import partial

import requests
from tqdm import tqdm
import base64
import gzip
from datetime import datetime
from decimal import Decimal
from typing import Optional
import pytz
from django.db import InterfaceError, InternalError, OperationalError
from django.db.models import Q, Sum, F, Max
from django.db.transaction import atomic as atomic_transaction, on_commit
from django.utils import timezone
from api.block.serializers import BlockSerializer
from project.celery import app
from project.utils.encoders import DecimalEncoder
from rbx.block_addresses import affected_addresses, changed_requestors, withdrawal_states
from rbx import balance_cache
from rbx.chain_contract import smart_contract_from_chain
from rbx.client import get_master_nodes, get_block, get_nft, get_topics
from shop.media import scp_down_folder, upload_to_s3
from rbx.exceptions import RBXException
from rbx.vbtc_gates import field, ledger_rules_batch_height, net_string, parse_envelope, parse_object
from rbx import forged_vfx_burn, historical_reserve_reversals, legacy_token_transfers, vbtc_bridge, vbtc_dispatch
from rbx.models import (
    FungibleToken,
    FungibleTokenTx,
    MasterNode,
    Block,
    TokenVoteTopic,
    TokenVoteTopicVote,
    Transaction,
    Address,
    Nft,
    Circulation,
    Topic,
    SentMasterNode,
    Adnr,
    NetworkMetrics,
    Callback,
    VbtcToken,
    VbtcTokenAmountTransfer,
    VbtcV2Token,
    VbtcV2TokenTransfer,
    VbtcV2WithdrawalRequest,
    UnindexedMint,
)
from rbx.utils import get_ip_location, network_metrics
from dateutil import parser
from django.conf import settings
from connect.email.tasks import send_sale_started_email
from shop.tasks import handle_auction_sale_complete_tx
from shop.models import Listing


@app.task(autoretry_for=[RBXException])
def sync_master_nodes(update_blocks: bool = False) -> None:
    start = time.time()
    logging.info("Synchronizing Master Nodes")

    active_nodes = []
    logging.info("Querying Master Nodes...")

    masternodes = SentMasterNode.objects.all()

    for m in masternodes:
        data = m.to_json()
        ip_address = data["IpAddress"]
        try:
            location = get_ip_location(ip_address)
        except:
            location = None

        last_answer = data["LastAnswerSendDate"]
        make_active = True
        if last_answer:
            d = parser.parse(f"{last_answer.replace('Z', '')}+00:00")

            delta = timezone.now() - d
            # d = parser.parse(last_answer).replace(tzinfo=None)
            # delta = datetime.now() - d
            minutes = delta.total_seconds() / 60

            if minutes > 15:
                make_active = False
        else:
            make_active = False

        if make_active:
            mn = MasterNode(
                address=data["Address"],
                name=data["UniqueName"],
                is_active=True,
                connection_id="",
                ip_address=ip_address,
                wallet_version=data["WalletVersion"],
                date_connected=data["ConnectDate"],
                city=location["city"] if location else None,
                region=location["region"] if location else None,
                country=location["country_name"] if location else None,
                time_zone=location["time_zone"] if location else None,
                latitude=location["latitude"] if location else Decimal(0),
                longitude=location["longitude"] if location else Decimal(0),
            )

            active_nodes.append(mn)

    active_addresses = []
    for node in active_nodes:
        active_addresses.append(node.address)

    current_nodes = MasterNode.objects.all()
    for node in current_nodes:
        if node.address not in active_addresses:
            node.is_active = False
            node.save()

    for node in active_nodes:
        try:
            n = MasterNode.objects.get(address=node.address)
        except MasterNode.DoesNotExist:
            n = MasterNode()

        n.name = node.name
        n.address = node.address
        n.is_active = True
        n.connection_id = node.connection_id
        n.ip_address = node.ip_address
        n.wallet_version = node.wallet_version
        n.date_connected = node.date_connected
        n.city = node.city
        n.region = node.region
        n.country = node.country
        n.time_zone = node.time_zone
        n.latitude = node.latitude or Decimal(0)
        n.longitude = node.longitude or Decimal(0)
        n.save()

    if update_blocks:
        logging.info("Updating Blocks...")
        nodes = MasterNode.objects.all()
        for node in nodes:
            blocks = Block.objects.filter(
                master_node__isnull=True, validator_address=node.address
            ).update(master_node=node)

    end = time.time()
    logging.info(f"Synchronized Master Nodes [elapsed: {end - start}]")


@app.task(autoretry_for=[RBXException, requests.RequestException])
def sync_block(height: int, data: Optional[dict] = None, notify: bool = True) -> None:
    start = time.time()

    if data is None:
        data = get_block(height)
    if not data:
        return

    # Exits on watched vaults that reach their window at this block: the
    # node fails one never pinned at the block's start, before its
    # transactions. Asked before the bridge lock is taken. They are asked
    # at this block only, so a node that does not answer stops the sync
    # here (ExitExpiryUnanswered) and the block is synced again on the next
    # run, rather than committed without the locks given back.
    edge = vbtc_bridge.expiry_window_edge(height)
    exit_expiries = vbtc_bridge.read_exit_expiries(height, {}, since=edge)

    # One transaction per block: a crash mid-block rolls the whole block back
    # so the next run re-syncs it instead of silently skipping its remaining
    # transactions, and the block's writes commit in a single round trip.
    with atomic_transaction():
        if height == 0:
            Address.objects.all().delete()

        validator_address = data["Validator"]
        try:
            master_node = MasterNode.objects.get(address=validator_address)
        except MasterNode.DoesNotExist:
            master_node = None

        block, block_created = Block.objects.get_or_create(
            height=height,
            defaults={
                "master_node": master_node,
                "hash": data["Hash"],
                "previous_hash": data["PrevHash"],
                "validator_address": validator_address,
                "validator_signature": data["ValidatorSignature"],
                "validator_answer": data["ValidatorAnswer"],
                "chain_ref_id": data["ChainRefId"],
                "merkle_root": data["MerkleRoot"],
                "state_root": data["StateRoot"],
                "total_reward": data["TotalReward"],
                "total_amount": data["TotalAmount"],
                "total_validators": data["TotalValidators"],
                "version": data["Version"],
                "size": data["Size"],
                "craft_time": data["BCraftTime"],
                "date_crafted": datetime.fromtimestamp(data["Timestamp"], pytz.UTC),
            },
        )

        if block.master_node != master_node:
            block.master_node = master_node
            block.save()

        # Core burns the forged VFX before the burn block's transactions apply.
        forged_vfx_burn.apply_at(height)

        if any(at is not None and at <= height for at in exit_expiries.values()):
            with atomic_transaction():
                vbtc_bridge.lock_bridge_state()
                vbtc_bridge.expire_exits(height, exit_expiries)

        for transaction in data["Transactions"]:
            if transaction.get("TransactionStatus") == 999:
                continue

            try:
                # Savepoint per tx: one bad transaction rolls back alone and
                # gets logged instead of wedging the sync in a rollback/retry
                # loop on this block (or, pre-atomic, silently losing every
                # tx after it).
                with atomic_transaction():
                    unlock_time = None
                    if "UnlockTime" in transaction and transaction["UnlockTime"]:
                        unlock_time = timezone.make_aware(
                            datetime.fromtimestamp(transaction["UnlockTime"])
                        )

                    tx = Transaction.objects.create(
                        hash=transaction["Hash"],
                        block=block,
                        height=block.height,
                        type=transaction["TransactionType"],
                        to_address=transaction["ToAddress"],
                        from_address=transaction["FromAddress"],
                        total_amount=Decimal(transaction["Amount"]),
                        total_fee=Decimal(transaction["Fee"]),
                        data=transaction["Data"],
                        signature=transaction["Signature"],
                        date_crafted=datetime.fromtimestamp(
                            data["Timestamp"], pytz.UTC
                        ),
                        unlock_time=unlock_time,
                    )

                    process_transaction(tx)

                    # Balances
                    to_address, _ = Address.objects.get_or_create(
                        address=tx.to_address
                    )
                    if tx.type in Transaction.RECIPIENT_CREDIT_TYPES:
                        to_address.balance = to_address.balance + tx.total_amount
                        to_address.save()

                    if (
                        tx.from_address != "Coinbase_TrxFees"
                        and tx.from_address != "Coinbase_BlkRwd"
                    ):
                        from_address, _ = Address.objects.get_or_create(
                            address=tx.from_address
                        )
                        from_address.balance = from_address.balance - (
                            tx.total_amount + tx.total_fee
                        )
                        from_address.save()
            except (OperationalError, InterfaceError, InternalError):
                # Transient DB failures (deadlock, lost connection, failover)
                # must fail the run so it retries — skipping would silently
                # drop the tx from a block that then commits without it.
                raise
            except Exception:
                logging.exception(
                    f"Failed to process tx {transaction.get('Hash')} in block "
                    f"{height}; skipping it"
                )

        vbtc_dispatch.settle_pending_owners(block)
        vbtc_dispatch.settle_matured_reserve_sends(block)

        if block_created and master_node:
            MasterNode.objects.filter(address=master_node.address).update(
                block_count=F("block_count") + 1
            )

    # The block is committed: drop the cached balances of every address it
    # touched (the saves above queued theirs too; this also covers rows the
    # indexer derived without a signal). Best effort, the block stands.
    try:
        invalidated = balance_cache.invalidate(affected_addresses(height))
    except Exception:
        logging.exception(f"Invalidating the cached balances of block {height} failed")
        invalidated = False
    # Only after the invalidation succeeded: the wallet summary trusts
    # cached balances for a block once this marker reaches it.
    if invalidated:
        balance_cache.mark_invalidated_through(height)

    # A Bitcoin report, rewind or rekey: the watched vaults' withdrawals and
    # exits take their outcome from the node, once, after the block is
    # committed. A failure here is logged; the block and its transactions
    # stand, and the next pass (or the ten-minute sweep) reads them again.
    # Requestors whose withdrawals the reconcile below changes, for the
    # block_addresses event: a refund or reopen links to no transaction.
    reconciled_requestors = set()
    if any(t.get("TransactionType") in ATTESTATION_TYPES for t in data["Transactions"]):
        rewound = any(t.get("TransactionType") == Transaction.Type.VBTC_V2_BTC_REORG for t in data["Transactions"])
        before = None
        snapshot_rewind = rewound
        if block_created and notify:
            try:
                # Completed requests too while an earlier rewind is still
                # being read, as the reconcile includes them then.
                snapshot_rewind = rewound or vbtc_dispatch.rewind_pending()
                before = withdrawal_states(after_rewind=snapshot_rewind)
            except Exception:
                logging.exception(f"Reading withdrawals before block {height}'s reconcile failed")
        try:
            vbtc_dispatch.reconcile_all_watched_vaults(after_rewind=rewound)
        except Exception:
            logging.exception(f"Reading the watched vaults' outcomes after block {height} failed")
        if before is not None:
            try:
                reconciled_requestors = changed_requestors(
                    before, withdrawal_states(after_rewind=snapshot_rewind, include=before.keys())
                )
            except Exception:
                logging.exception(f"Reading withdrawals after block {height}'s reconcile failed")
        try:
            vbtc_dispatch.refresh_all_watched_backings()
        except Exception:
            logging.exception(f"Reading the watched vaults' backing after block {height} failed")
    else:
        # A withdrawal request or a fee bump or release pins a Bitcoin
        # transaction in its own block: the vaults it touched are read again
        # now, not at the next report.
        try:
            vbtc_dispatch.refresh_pins_after_block(height)
        except Exception:
            logging.exception(f"Reading the watched vaults' pins after block {height} failed")

    if block_created and notify:
        b = None
        try:
            b = Block.objects.get(height=block.height)
        except Block.DoesNotExist:
            pass
        if b:

            socket_payload = json.dumps(
                {
                    "type": "new_block",
                    "data": BlockSerializer(b).data,
                    "message": f"block {b.height}",
                    "api_key": settings.SOCKET_TOKEN,
                },
                cls=DecimalEncoder,
            )

            try:
                notify_socket_service(socket_payload)
            except Exception:
                # Best effort: a socket-service hiccup must not fail (or
                # celery-retry) a block that already committed.
                logging.exception(f"Failed to send new_block event for {height}")

            # A separate event, sent after new_block, which stays as it was.
            # The relay forwards only type, data and message, so the list
            # rides in data of its own event type; listeners that check for
            # new_block ignore it.
            try:
                addresses_payload = json.dumps(
                    {
                        "type": "block_addresses",
                        "data": {
                            "height": b.height,
                            "hash": b.hash,
                            "affected_addresses": affected_addresses(b.height, reconciled_requestors),
                        },
                        "message": f"block {b.height} addresses",
                        "api_key": settings.SOCKET_TOKEN,
                    }
                )
                notify_socket_service(addresses_payload)
            except Exception:
                logging.exception(f"Failed to send block_addresses event for {height}")

    end = time.time()
    logging.info(f"Synchronized Block {height} [elapsed: {end - start}]")


@app.task(autoretry_for=[RBXException])
def resync_balances() -> None:
    print("Deleting Addresses")
    Address.objects.all().delete()
    print("Deleted.")

    transactions = Transaction.objects.all()
    with tqdm(total=len(transactions), desc="Processing Tx") as progress:
        for tx in transactions:
            to_address, _ = Address.objects.get_or_create(address=tx.to_address)
            if tx.type in Transaction.RECIPIENT_CREDIT_TYPES:
                to_address.balance = to_address.balance + tx.total_amount
                to_address.save()

            if (
                tx.from_address != "Coinbase_TrxFees"
                and tx.from_address != "Coinbase_BlkRwd"
            ):
                from_address, _ = Address.objects.get_or_create(address=tx.from_address)
                from_address.balance = from_address.balance - (
                    tx.total_amount + tx.total_fee
                )
                from_address.save()

            progress.update()

    # The forged-VFX burn has no transaction; take the recorded amounts off again.
    from rbx.models import ForgedVfxBurn

    for burn in ForgedVfxBurn.objects.all():
        row, _ = Address.objects.get_or_create(address=burn.address)
        row.balance = row.balance - burn.amount
        row.save()


# @app.task(autoretry_for=[RBXException])
# def sync_nfts() -> None:
#     start = time.time()

#     types = [
#         Transaction.Type.NFT_MINT,
#         Transaction.Type.NFT_TX,
#         Transaction.Type.NFT_BURN,
#         Transaction.Type.NFT_SALE,
#     ]

#     logging.info("Deleting all NFTs")
#     Nft.objects.all().delete()

#     transactions = Transaction.objects.filter(type__in=types).order_by("height")
#     total = len(transactions)
#     logging.info(f"Total Relevant Txs: {total}")

#     i = 0
#     for tx in transactions:
#         i += 1
#         logging.info(f"Processing {i}/{total}")
#         process_transaction(tx)

#     end = time.time()

#     logging.info(f"Synchronized NFTs [elapsed: {end - start}]")


def _enqueue_on_commit(task, *task_args, **options):
    # Dispatch after the enclosing DB transaction commits so a worker can't
    # pick the task up before the rows it needs exist. Outside a transaction
    # this fires immediately, so non-atomic callers behave as before.
    on_commit(partial(task.apply_async, args=list(task_args), **options))


def record_unindexed_mint(tx: Transaction, sc_identifier: str, reason: str) -> None:
    """Remember a mint we could not index so the recovery job can retry it."""

    marker, _ = UnindexedMint.objects.get_or_create(
        sc_identifier=sc_identifier,
        transaction=tx,
        defaults={"transaction_type": tx.type},
    )

    if marker.status == UnindexedMint.Status.RESOLVED:
        return

    marker.attempts = F("attempts") + 1
    marker.last_error = reason
    marker.last_attempted_at = timezone.now()
    marker.save(update_fields=["attempts", "last_error", "last_attempted_at"])


def resolve_unindexed_mint(sc_identifier: str) -> None:
    """Close out any marker for a mint that has now indexed successfully."""

    UnindexedMint.objects.filter(
        sc_identifier=sc_identifier, status=UnindexedMint.Status.PENDING
    ).update(status=UnindexedMint.Status.RESOLVED, resolved_at=timezone.now())


def retry_unindexed_mints():
    """Re-run the mints the CLI could not serve when their block was indexed.

    The smart contract usually shows up once the CLI has caught up, so this
    keeps trying rather than leaving the token invisible to the wallet.
    """

    pending = UnindexedMint.objects.filter(
        status=UnindexedMint.Status.PENDING
    ).select_related("transaction")

    for marker in pending:
        try:
            process_transaction(marker.transaction)
        except Exception as e:
            logging.error(
                f"Mint recovery failed for {marker.sc_identifier}: {e}"
            )
            marker.attempts = F("attempts") + 1
            marker.last_error = str(e)
            marker.last_attempted_at = timezone.now()
            marker.save(
                update_fields=["attempts", "last_error", "last_attempted_at"]
            )


def expire_stale_withdrawals():
    """Clear is_pending_withdrawal on tokens whose request has aged out.

    recompute_pending_withdrawal only runs when a withdrawal transaction is
    processed, but a request that never completes produces no further
    transactions — so nothing revisits the token and the flag stays set long
    after the chain stopped honouring it. This sweeps the flagged tokens as
    the chain advances.
    """

    current_height = Block.objects.aggregate(v=Max("height"))["v"] or 0

    if not current_height:
        logging.warning("Skipping withdrawal expiry sweep: no blocks synced")
        return

    vbtc_dispatch.lapse_cancellations(current_height)

    for token in VbtcV2Token.objects.filter(is_pending_withdrawal=True):
        was_pending = token.is_pending_withdrawal
        token.recompute_pending_withdrawal(current_height=current_height)
        if was_pending and not token.is_pending_withdrawal:
            logging.info(
                f"Cleared expired withdrawal flag on {token.sc_identifier}"
            )


# Types that reach process_transaction with nothing for it to index: plain
# value transfers, validator lifecycle, topic voting, the shielded transactions other than a vBTC shield or
# unshield (rbx/vbtc_bridge.py), and legacy V1 tokenization burns and
# withdrawals.
#
# Anything neither matched by a branch below nor listed here is a type nobody
# wired up, and until now it looked exactly like a type nobody needed to —
# which is how every Base-bridge transaction (37-42) has been passing through
# the indexer unnoticed.
# The attestation types after which sync_block reads the watched vaults'
# outcomes from the node.
ATTESTATION_TYPES = frozenset(
    {
        Transaction.Type.VBTC_V2_BTC_REPORT,
        Transaction.Type.VBTC_V2_BTC_REORG,
        Transaction.Type.VBTC_V2_VAULT_REKEY,
    }
)

UNINDEXED_TX_TYPES = frozenset(
    {
        Transaction.Type.TX,
        Transaction.Type.NODE,
        Transaction.Type.VOTE_TOPIC,
        Transaction.Type.VOTE,
        Transaction.Type.TKNZ_BURN,
        Transaction.Type.TKNZ_WITHDRAWAL_REQUEST,
        Transaction.Type.TKNZ_WITHDRAWAL_COMPLETE,
        Transaction.Type.VALIDATOR_REGISTRATION,
        Transaction.Type.VALIDATOR_HEARTBEAT,
        Transaction.Type.VALIDATOR_EXIT,
        Transaction.Type.VFX_SHIELD,
        Transaction.Type.VFX_UNSHIELD,
        Transaction.Type.VFX_PRIVATE_TRANSFER,
        Transaction.Type.VBTC_PRIVATE_TRANSFER,
        # A fee bump moves no balance.
        Transaction.Type.VBTC_V2_COIN_PIN,
    }
)


# The fungible-token functions of the node's contract-call switch
# (StateData.UpdateTreis). TokenDeploy() is indexed with the mints.
TOKEN_FUNCTIONS = frozenset(
    {
        "TokenTransfer()",
        "TokenMint()",
        "TokenBurn()",
        "TokenPause()",
        "TokenBanAddress()",
        "TokenContractOwnerChange()",
        "TokenVoteTopicCreate()",
        "TokenVoteTopicCast()",
    }
)


def token_function_of(tx: Transaction):
    """The token function tx calls, read as the node's dispatcher reads it,
    or None. The node runs it under every contract-call envelope type."""
    if tx.type not in vbtc_dispatch.SC_ENVELOPE_TYPES:
        return None
    payload, _ = parse_envelope(tx.data)
    function = net_string(field(payload, "Function"))
    return function if function in TOKEN_FUNCTIONS else None


def pause_calls_through(token, tx):
    """The TokenPause() calls the node applied to token in blocks up to tx's,
    tx's whole block included: object payloads under a contract-call type.
    Inside a block no order is stored, so the state is right once the block
    has been processed (each call of the block counts them all)."""
    count = 0
    candidates = Transaction.objects.filter(
        type__in=list(vbtc_dispatch.SC_ENVELOPE_TYPES), height__lte=tx.height
    ).only("data")
    for call in candidates.iterator():
        payload = parse_object(call.data)
        if (
            net_string(field(payload, "Function")) == "TokenPause()"
            and net_string(field(payload, "ContractUID")) == token.sc_identifier
        ):
            count += 1
    return count


def process_token_function(tx: Transaction):
    """A fungible-token function (TOKEN_FUNCTIONS), under whichever envelope
    type carries it: the node dispatches on Function for every one of them
    (StateData.UpdateTreis). Each handler there parses tx.Data as a single
    JSON object, so a call carried in an array applies nothing."""

    parsed = parse_object(tx.data)
    if parsed is None:
        logging.warning(f"Token call {tx.hash}: payload is not a JSON object; the node applies nothing.")
        # An older indexer applied it: its row goes.
        FungibleTokenTx.objects.filter(transaction=tx).delete()
        return

    func = parsed["Function"]
    sc_identifier = parsed["ContractUID"]

    try:
        token = FungibleToken.objects.get(sc_identifier=sc_identifier)
    except FungibleToken.DoesNotExist:
        print(f"FT doesn't exist with id of {sc_identifier}")
        return

    if func in ["TokenMint()", "TokenBurn()"]:

        type = (
            FungibleTokenTx.Type.MINT
            if func == "TokenMint()"
            else FungibleTokenTx.Type.BURN
        )

        from_address = parsed["FromAddress"]
        amount = parsed["Amount"]

        FungibleTokenTx.objects.update_or_create(
            transaction=tx,
            defaults={
                "type": type,
                "sc_identifier": sc_identifier,
                "token": token,
                "receiving_address": from_address,
                "sending_address": None,
                "amount": amount,
            },
        )

    elif func == "TokenTransfer()":
        from_address = parsed["FromAddress"]
        to_address = parsed["ToAddress"]
        amount = parsed["Amount"]

        FungibleTokenTx.objects.update_or_create(
            transaction=tx,
            defaults={
                "type": FungibleTokenTx.Type.TRANSFER,
                "sc_identifier": sc_identifier,
                "token": token,
                "receiving_address": legacy_token_transfers.credited_address(tx, to_address),
                "sending_address": from_address,
                "amount": amount,
            },
        )

    elif func == "TokenContractOwnerChange()":
        from_address = parsed["FromAddress"]
        to_address = parsed["ToAddress"]

        token.owner_address = to_address
        token.save()

    elif func == "TokenPause()":
        # StateData.TokenPause flips the state whatever the payload's Pause
        # says. Counted from the chain, so a re-index lands on the same state.
        token.is_paused = pause_calls_through(token, tx) % 2 == 1
        token.save(update_fields=["is_paused"])
    elif func == "TokenBanAddress()":
        address = parsed["BanAddress"]
        if address not in token.banned_addresses:
            token.banned_addresses.append(address)
            token.save()

    elif func == "TokenVoteTopicCreate()":
        sc_identifier = parsed["ContractUID"]
        from_address = parsed["FromAddress"]
        topic_data = parsed["TokenVoteTopic"]

        try:
            topic = TokenVoteTopic.objects.get(
                sc_identifier=sc_identifier, topic_id=topic_data["TopicUID"]
            )
        except TokenVoteTopic.DoesNotExist:
            topic = TokenVoteTopic(
                sc_identifier=sc_identifier, topic_id=topic_data["TopicUID"]
            )

        try:
            token = FungibleToken.objects.get(sc_identifier=sc_identifier)
        except FungibleToken.DoesNotExist:
            print(
                f"token with sc_identifier of {sc_identifier} not found when creating vote topic."
            )
            return

        topic.token = token
        topic.from_address = from_address
        topic.topic_id = topic_data["TopicUID"]
        topic.name = topic_data["TopicName"]
        topic.description = topic_data["TopicDescription"]
        topic.vote_requirement = topic_data["MinimumVoteRequirement"]
        topic.created_at = timezone.make_aware(
            datetime.fromtimestamp(topic_data["TopicCreateDate"])
        )
        topic.voting_ends_at = timezone.make_aware(
            datetime.fromtimestamp(topic_data["VotingEndDate"])
        )

        topic.save()

    elif func == "TokenVoteTopicCast()":
        topic_id = parsed["TopicUID"]
        try:
            topic = TokenVoteTopic.objects.get(topic_id=topic_id)

        except TokenVoteTopic.DoesNotExist:
            print(f"TokenVoteTopic with topic id of {topic_id} not found.")
            return

        TokenVoteTopicVote.objects.get_or_create(
            topic=topic,
            address=parsed["FromAddress"],
            created_at=tx.date_crafted,
            defaults={"value": parsed["VoteType"] == 1},
        )


def process_transaction(tx: Transaction):
    # The legacy smart-contract envelope types can carry vBTC V2 functions;
    # the node routes them through its function switch before anything else.
    if vbtc_dispatch.route_envelope(tx):
        return

    if vbtc_bridge.route(tx):
        return

    if token_function_of(tx):
        process_token_function(tx)
        return

    if tx.type in [Transaction.Type.NFT_MINT, Transaction.Type.TKNZ_MINT, Transaction.Type.VBTC_V2_MINT]:
        logging.info(f"NFT Mint: {tx.hash}")

        parsed = json.loads(tx.data)[0]

        identifier = parsed["ContractUID"]
        minter_address = tx.from_address

        function = parsed["Function"]

        data = get_nft(identifier)

        if not data:
            # The CLI can refuse a contract indefinitely, but a V2 mint carries
            # the whole contract on chain, so rebuild it from the transaction
            # rather than losing the token.
            data = smart_contract_from_chain(tx)

            if data:
                logging.warning(
                    f"CLI would not serve {identifier}; rebuilt the contract "
                    f"from mint tx {tx.hash}."
                )

        if not data:
            logging.error(f"No SC data found for {identifier} (tx {tx.hash}).")
            record_unindexed_mint(tx, identifier, "CLI returned no smart contract data")
            return

        smart_contract_data = data

        try:
            sanitized_smart_contract_data = json.dumps(smart_contract_data)
        except:
            logging.error(
                "Could not parse smart_contract_data. Likely has been burned."
            )
            # handle_unavailable_nft(tx, parsed)
            return

        # due to the change in tx structure on cli update
        if "SmartContractMain" in data:
            smart_contract_data = data["SmartContractMain"]

        name = smart_contract_data["Name"]
        description = smart_contract_data["Description"]
        minter_name = smart_contract_data["MinterName"]
        is_published = smart_contract_data["IsPublished"]
        # Media-less contracts (vBTC V2 with VBTCDefaultAssetOnly) may omit
        # SmartContractAsset entirely or carry it as null.
        primary_asset = smart_contract_data.get("SmartContractAsset") or {}
        primary_asset_name = primary_asset.get("Name") or ""
        primary_asset_size = primary_asset.get("FileSize") or 0

        try:
            nft = Nft.objects.get(identifier=identifier)
        except Nft.DoesNotExist:
            nft = Nft(identifier=identifier)

        identifier = identifier
        nft.name = name
        nft.description = description
        nft.minter_name = minter_name
        nft.minter_address = minter_address
        nft.owner_address = minter_address
        nft.data = tx.data
        nft.mint_transaction = tx
        nft.minted_at = tx.date_crafted
        nft.is_published = is_published
        nft.primary_asset_name = primary_asset_name
        nft.primary_asset_size = primary_asset_size
        nft.smart_contract_data = sanitized_smart_contract_data
        nft.on_chain = True
        nft.save()

        tx.nft = nft
        tx.save()

        if function == "TokenDeploy()":

            features = smart_contract_data["Features"]
            if features:

                for feature in features:
                    if feature["FeatureName"] == 13:
                        token_info = feature["FeatureFeatures"]
                        try:
                            token = FungibleToken.objects.get(sc_identifier=identifier)
                        except FungibleToken.DoesNotExist:
                            token = FungibleToken(sc_identifier=identifier)

                        token.smart_contract = nft
                        token.create_transaction = tx
                        token.name = token_info["TokenName"]
                        token.ticker = token_info["TokenTicker"]
                        token.decimal_places = token_info["TokenDecimalPlaces"]
                        token.initial_supply = token_info["TokenSupply"]
                        token.can_burn = token_info["TokenBurnable"]
                        token.can_vote = token_info["TokenVoting"]
                        token.can_mint = token_info["TokenMintable"]
                        token.image_url = token_info["TokenImageURL"]
                        token.image_base64 = token_info["TokenImageBase"]
                        token.owner_address = tx.from_address
                        token.original_owner_address = tx.from_address

                        token.save()

                        nft.is_fungible_token = True
                        nft.save()

                        _enqueue_on_commit(handle_token_icon_upload, identifier)

        if function == "Mint()":

            features = smart_contract_data["Features"]
            if features:

                for feature in features:
                    if feature["FeatureName"] == 3:
                        vbtc_info = feature["FeatureFeatures"]

                        try:
                            vbtc_token = VbtcToken.objects.get(sc_identifier=identifier)
                        except VbtcToken.DoesNotExist:
                            vbtc_token = VbtcToken(sc_identifier=identifier)

                        vbtc_token.nft = nft
                        vbtc_token.name = nft.name
                        vbtc_token.description = nft.description
                        vbtc_token.owner_address = nft.owner_address
                        vbtc_token.image_base64 = vbtc_info["ImageBase"]
                        vbtc_token.deposit_address = vbtc_info["DepositAddress"]
                        vbtc_token.public_key_proofs = vbtc_info["PublicKeyProofs"]
                        vbtc_token.global_balance = Decimal(0)
                        vbtc_token.created_at = tx.date_crafted
                        vbtc_token.save()

                        nft.is_vbtc = True
                        nft.save()

                        _enqueue_on_commit(handle_vbtc_icon_upload, identifier)

                    if feature["FeatureName"] == 14:
                        v2_info = feature["FeatureFeatures"]

                        try:
                            v2_token = VbtcV2Token.objects.get(sc_identifier=identifier)
                            is_new_v2_token = False
                        except VbtcV2Token.DoesNotExist:
                            v2_token = VbtcV2Token(sc_identifier=identifier)
                            is_new_v2_token = True

                        v2_token.nft = nft
                        v2_token.name = nft.name
                        v2_token.description = nft.description
                        v2_token.image_base64 = v2_info.get("ImageBase", "default")
                        # A watched vault's current address comes from the
                        # chain (a rekey moves it); a reprocessed mint must
                        # not put the mint-time one back.
                        if is_new_v2_token or not v2_token.is_watched:
                            v2_token.deposit_address = v2_info["DepositAddress"]
                        v2_token.frost_group_public_key = v2_info.get("FrostGroupPublicKey", "")
                        v2_token.dkg_proof = v2_info.get("DKGProof", "")
                        v2_token.validator_snapshot = v2_info.get(
                            "ValidatorAddressesSnapshot"
                        )
                        v2_token.required_threshold = v2_info.get("RequiredThreshold", 0)
                        v2_token.proof_block_height = v2_info.get("ProofBlockHeight", 0)
                        if is_new_v2_token:
                            # Only a first index starts the token empty. On a
                            # reprocess the owner may have changed hands since
                            # the mint, and global_balance is the BTC on
                            # deposit as of the last chain sync: resetting it
                            # to zero drops every owner anchor until the next
                            # sync runs (seen on the 2026-09-25 backfill).
                            v2_token.owner_address = nft.owner_address
                            v2_token.global_balance = Decimal(0)
                            v2_token.created_at = tx.date_crafted
                        v2_token.save()

                        nft.is_vbtc = True
                        nft.save()

                        _enqueue_on_commit(handle_vbtc_v2_icon_upload, identifier)

        resolve_unindexed_mint(identifier)

        return

    elif tx.type == Transaction.Type.NFT_TX:
        logging.info(f"NFT Transfer: {tx.hash}")

        parsed = json.loads(tx.data)[0]
        identifier = parsed["ContractUID"]

        func = parsed["Function"]

        try:
            nft = Nft.objects.get(identifier=identifier)
        except Nft.DoesNotExist:
            logging.error(f"NFT with identifier {identifier} not found.")
            return

        if func == "Transfer()":
            nft.transfer_transactions.add(tx)
            v2_token = VbtcV2Token.objects.filter(sc_identifier=identifier).first()
            if v2_token is not None:
                # Moves the NFT owner with the contract owner, which waits for
                # the unlock when the sender is a reserve address.
                vbtc_dispatch.apply_ownership_transfer(v2_token, tx)
                nft.refresh_from_db(fields=["owner_address"])
            else:
                nft.owner_address = tx.to_address

        elif func in ["ChangeEvolveStateSpecific()", "Evolve()", "Devolve()"]:
            nft.misc_transactions.add(tx)

            updated_data = get_nft(nft.identifier)
            if updated_data:
                nft.smart_contract_data = json.dumps(updated_data)

        nft.save()

    elif tx.type == Transaction.Type.NFT_SALE:
        logging.info(f"NFT Sale: {tx.hash}")

        parsed = json.loads(tx.data)
        identifier = parsed["ContractUID"]
        func = parsed["Function"]

        if func == "Sale_Start()":
            can_complete = handle_auction_sale_complete_tx(tx.hash, True)
            if can_complete:
                _enqueue_on_commit(
                    handle_auction_sale_complete_tx, tx.hash, False, countdown=60
                )
            else:
                _enqueue_on_commit(send_sale_started_email, tx.hash)

        if func == "Sale_Complete()":
            sub_transactions = parsed["Transactions"]

            if len(sub_transactions) > 0:
                try:
                    nft = Nft.objects.get(identifier=identifier)
                except Nft.DoesNotExist:
                    logging.error(f"NFT with identifier {identifier} not found.")
                    return
                first_sub_tx = sub_transactions[0]
                to_address = (
                    first_sub_tx["FromAddress"]
                    if "FromAddress" in first_sub_tx
                    else tx.to_address
                )  # the buyer

                nft.owner_address = to_address
                nft.sale_transactions.add(tx)

                nft.save()

                try:
                    listing = Listing.objects.get(
                        smart_contract_uid=identifier, owner_address=tx.to_address
                    )
                    listing.is_sale_complete = True
                    listing.save()
                except Listing.DoesNotExist:
                    logging.error(
                        f"Listing with identifier {identifier} and owner of {tx.to_address} not found."
                    )
                    return

    elif tx.type == Transaction.Type.NFT_BURN:
        logging.info(f"NFT Burn: {tx.hash}")

        parsed = json.loads(tx.data)[0]
        identifier = parsed["ContractUID"]

        try:
            nft = Nft.objects.get(identifier=identifier)
        except Nft.DoesNotExist:
            logging.error(f"NFT with identifier {identifier} not found.")
            return

        nft.burn_transaction = tx
        nft.save()

        # The burn row carries its NFT, as a mint row does.
        tx.nft = nft
        tx.save(update_fields=["nft"])

    elif tx.type == Transaction.Type.ADDRESS:
        process_adnr(tx)

    elif tx.type == Transaction.Type.DST_REGISTRATION:
        process_shop(tx)

    elif tx.type == Transaction.Type.RESERVE:
        parsed = json.loads(tx.data)
        func = parsed["Function"]
        recipient_keeps = historical_reserve_reversals.recipient_keeps_transfer(tx)
        if func == "CallBack()":
            original_tx_hash = parsed["Hash"]
            try:
                original_tx = Transaction.objects.get(hash=original_tx_hash)
            except Transaction.DoesNotExist:
                print("Could not find callback original TX")
                return

            if vbtc_dispatch.call_back_ownership_transfer(original_tx):
                # A vBTC V2 contract: its owner and its NFT's owner never moved.
                pass

            elif original_tx.type == Transaction.Type.TX:
                Callback.objects.get_or_create(
                    transaction=tx,
                    original_transaction=original_tx,
                    defaults={
                        "amount": original_tx.total_amount,
                        "to_address": original_tx.to_address,
                        "from_address": original_tx.from_address,
                        "recipient_keeps": recipient_keeps,
                    },
                )
                if not recipient_keeps:
                    original_tx.voided_from_callback = True
                    original_tx.save()

            elif original_tx.type == Transaction.Type.VBTC_V2_TRANSFER:
                vbtc_dispatch.void_reserve_transfer(original_tx)

            elif original_tx.type == Transaction.Type.NFT_TX:
                parsed = json.loads(original_tx.data)[0]
                identifier = parsed["ContractUID"]

                try:
                    nft = Nft.objects.get(identifier=identifier)
                except Nft.DoesNotExist:
                    logging.error(f"NFT with identifier {identifier} not found.")
                    return
                nft.owner_address = tx.from_address
                nft.save()

        if func == "Recover()":
            from rbx.models import Recovery, Address

            original_address = tx.from_address
            new_address = parsed["RecoveryAddress"]

            a = Address(address=original_address)
            existing_balance, _, _ = a.get_balance()

            # The recovery address may already be on record (any earlier transaction to or from it); a plain create
            # raised, and the block sync skipped the whole recovery.
            Address.objects.get_or_create(address=new_address)

            outstanding_transactions = Transaction.objects.filter(
                Q(
                    Q(from_address=original_address)
                    & Q(voided_from_callback=False)
                    & Q(
                        Q(unlock_time__isnull=False)
                        # Still pending at the recovery's second: the node
                        # settles a send only in a block stamped after it.
                        & Q(unlock_time__gte=tx.date_crafted)
                    )
                )
            )

            # Materialised: the redirect below moves a transaction's unlock time,
            # which would otherwise drop it from this lazily re-evaluated set.
            outstanding_transactions = list(outstanding_transactions)
            vbtc_sends = []
            for transaction in outstanding_transactions:
                # additional_balance += tx.total_amount

                if transaction.type == Transaction.Type.TX:
                    callback = Callback(
                        transaction=transaction,
                        original_transaction=transaction,
                        amount=transaction.total_amount,
                        to_address=transaction.to_address,
                        from_address=new_address,
                        from_recovery=True,
                        recipient_keeps=recipient_keeps,
                    )
                    callback.save()

                    if not recipient_keeps:
                        transaction.voided_from_callback = True
                        transaction.save()

                elif transaction.type == Transaction.Type.VBTC_V2_TRANSFER:
                    vbtc_sends.append(transaction)

                elif transaction.type == Transaction.Type.NFT_TX:
                    parsed = json.loads(transaction.data)[0]
                    identifier = parsed["ContractUID"]

                    try:
                        nft = Nft.objects.get(identifier=identifier)
                    except Nft.DoesNotExist:
                        logging.error(f"NFT with identifier {identifier} not found.")
                        continue
                    nft.owner_address = new_address
                    nft.save()

            # Judged together, in Core's order, before the sweep reads them.
            vbtc_dispatch.redirect_reserve_sends(tx, vbtc_sends, new_address)
            vbtc_dispatch.apply_recovery(tx, new_address)

            recovery = Recovery(
                original_address=original_address,
                new_address=new_address,
                amount=existing_balance,
                transaction=tx,
            )

            recovery.save()
            recovery.outstanding_transactions.set(outstanding_transactions)

            Nft.objects.filter(owner_address=original_address).update(
                owner_address=new_address
            )

    elif tx.type in [
        Transaction.Type.FTKN_TX,
        Transaction.Type.FTKN_BURN,
        Transaction.Type.FTKN_MINT,
    ]:
        # Any other function under these types: nothing is indexed for it.
        pass

    elif tx.type == Transaction.Type.TKNZ_TX:

        parsed = json.loads(tx.data)
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
        if isinstance(parsed, list):
            parsed = parsed[0]

        func = parsed["Function"]

        if func == "TransferCoin()":
            sc_identifier = parsed["ContractUID"]
            amount = Decimal(parsed["Amount"])
            try:
                token = VbtcToken.objects.get(sc_identifier=sc_identifier)
            except VbtcToken.DoesNotExist:
                print(f"VbtcToken with sc id of{sc_identifier} not found.")
                return

            transfer = VbtcTokenAmountTransfer(
                token=token,
                transaction=tx,
                address=tx.to_address,
                amount=amount,
                created_at=tx.date_crafted,
            )
            transfer.save()

        elif func == "Transfer()":
            sc_identifier = parsed["ContractUID"]
            # Try V1 token first
            try:
                token = VbtcToken.objects.get(sc_identifier=sc_identifier)
                token.owner_address = tx.to_address
                token.save()
                return
            except VbtcToken.DoesNotExist:
                pass

            # Try V2 token: the ownership effect is shared with every envelope
            # type the node routes Transfer() through.
            try:
                v2_token = VbtcV2Token.objects.get(sc_identifier=sc_identifier)
            except VbtcV2Token.DoesNotExist:
                print(f"No VbtcToken or VbtcV2Token with sc id of {sc_identifier} found.")
                return
            vbtc_dispatch.apply_ownership_transfer(v2_token, tx)
            return

        elif func == "TransferCoinMulti()":
            inputs = parsed["Inputs"]

            for input in inputs:

                try:
                    amount = Decimal(input["Amount"])

                    sc_identifier = input["SCUID"]
                    from_address = input["FromAddress"]

                    try:
                        token = VbtcToken.objects.get(sc_identifier=sc_identifier)
                    except VbtcToken.DoesNotExist:
                        print(f"VbtcToken with sc id of{sc_identifier} not found.")
                        continue
                    print(f"token {token}")

                    transfer = VbtcTokenAmountTransfer(
                        token=token,
                        transaction=tx,
                        address=tx.to_address,
                        amount=amount,
                        created_at=tx.date_crafted,
                        is_multi=True,
                    )
                    transfer.save()
                except Exception as e:
                    print("ERROR")
                    print(e)

    elif tx.type == Transaction.Type.VBTC_V2_TRANSFER:
        vbtc_dispatch.route_transfer(tx)

    elif tx.type == Transaction.Type.VBTC_V2_WITHDRAWAL_REQUEST:
        vbtc_dispatch.route_withdrawal_request(tx)

    elif tx.type == Transaction.Type.VBTC_V2_WITHDRAWAL_COMPLETE:
        vbtc_dispatch.apply_complete(tx)

    elif tx.type == Transaction.Type.VBTC_V2_WITHDRAWAL_CANCEL:
        vbtc_dispatch.apply_cancel(tx)

    elif tx.type in (
        Transaction.Type.VBTC_V2_BTC_REPORT,
        Transaction.Type.VBTC_V2_BTC_REORG,
        Transaction.Type.VBTC_V2_VAULT_REKEY,
    ):
        # Bitcoin moved in consensus: sync_block reads the watched vaults'
        # outcomes from the node once the block is committed.
        pass

    elif tx.type == Transaction.Type.VBTC_V2_WITHDRAWAL_VOTE:
        vbtc_dispatch.apply_vote(tx)

    elif tx.type not in UNINDEXED_TX_TYPES:
        logging.warning(
            f"No handler for transaction type {tx.type} ({tx.type_label}) on "
            f"tx {tx.hash} — recorded but not indexed. Either add a handler or "
            f"add the type to UNINDEXED_TX_TYPES."
        )


# def handle_unavailable_nft(tx: Transaction, data: dict):

#     identifier = data["ContractUID"]

#     tx.data.replace("\x00", "\uFFFD")
#     b64_decoded = base64.b64decode(tx.data)
#     print(b64_decoded)
#     code = str(gzip.decompress(b64_decoded).decode(), "utf-8")

#     nft = Nft.objects.create(
#         identifier=identifier,
#         name="",
#         description="",
#         minter_name="",
#         minter_address=tx.to_address,
#         owner_address=tx.to_address,
#         data=tx.data,
#         mint_transaction=tx,
#         minted_at=tx.date_crafted,
#         is_published=True,
#         primary_asset_name="",
#         primary_asset_size=0,
#         smart_contract_data={},
#     )


def btc_name_record(btc_address, sender):
    """The BTC name at [btc_address] that a transfer or delete from [sender]
    acts on: the sender's own when the address holds more than one (Core acts
    only on the sender's record), else the one there. None when there is none."""
    records = Adnr.objects.filter(is_btc=True, btc_address=btc_address)
    return records.filter(address=sender).first() or records.first()


def vfx_name_of(address):
    """The VFX name [address] holds, or None. Core keeps one per address."""
    return Adnr.objects.filter(is_btc=False, address=address).order_by("pk").first()


def vfx_name_taken(domain):
    """Whether Core's SaveAdnr finds [domain] taken. Core stores names in
    lower case and compares the new name as given, so a name with a capital
    letter never matches. The mainnet node holds the names from before
    V4Height under ".vfx" as well, as this table does."""
    return domain == domain.lower() and Adnr.objects.filter(is_btc=False, domain__iexact=domain).exists()


def link_vfx_name(address, adnr):
    """Make [address] the one Address row linked to [adnr], creating the row
    when the explorer has not seen the address yet: sync_block indexes a
    transaction before it writes the balance rows of its parties, so a name
    sent to a new address otherwise had no row to link and
    /api/addresses/adnr/<domain>/ could not find it."""
    Address.objects.filter(adnr=adnr).exclude(address=address).update(adnr=None)
    row, _ = Address.objects.get_or_create(address=address)
    row.adnr = adnr
    row.save(update_fields=["adnr"])


def process_adnr(tx):
    if tx.type != Transaction.Type.ADDRESS:
        print("Not an ADNR TX")
        return

    parsed = json.loads(tx.data)
    kind = parsed["Function"]
    domain = parsed["Name"] if "Name" in parsed else None

    address = tx.from_address
    is_btc = kind in ["BTCAdnrCreate()", "BTCAdnrTransfer()", "BTCAdnrDelete()"]

    btc_address = None
    if domain:
        if is_btc:
            domain = domain if ".btc" in domain else f"{domain}.btc"
        else:
            domain = domain if ".vfx" in domain else f"{domain}.vfx"

    if kind == "AdnrCreate()" or kind == "BTCAdnrCreate()":

        btc_address = None
        if is_btc and "BTCAddress" in parsed:
            btc_address = parsed["BTCAddress"]

        if not is_btc and (vfx_name_taken(domain) or vfx_name_of(address) is not None):
            # Core's Adnr.SaveAdnr stores nothing when the name is taken or the
            # sender already holds one. Validation refuses both, but a create
            # in a block that passed anyway is ignored by the node: on mainnet
            # "t", "airdrop", "bitcoin", "marketplace" and "pizza" were each
            # registered a second time, and the node kept the first owner.
            print(f"ADNR create {tx.hash} skipped: {domain} is taken or {address} already holds a name")
            return

        adnr = Adnr.objects.create(
            address=address,
            domain=domain,
            create_transaction=tx,
            is_btc=is_btc,
            btc_address=btc_address,
        )
        if not is_btc:
            link_vfx_name(tx.from_address, adnr)

    elif kind == "AdnrTransfer()":
        # Core moves the sender's name, whatever the Name field says
        # (StateData.TransferAdnr finds it by FromAddress).
        adnr = vfx_name_of(tx.from_address)
        if adnr is None:
            print(f"ADNR transfer {tx.hash}: {tx.from_address} holds no name")
        else:
            adnr.transfer_transactions.add(tx)
            adnr.address = tx.to_address
            adnr.save()
            link_vfx_name(tx.to_address, adnr)

    elif kind == "BTCAdnrTransfer()":

        btc_to_address = parsed["BTCToAddress"]
        btc_from_address = parsed["BTCFromAddress"]

        adnr = btc_name_record(btc_from_address, tx.from_address)
        if adnr is None:
            print(f"ADNR with btc_address of {btc_from_address} not found.")
        elif tx.height >= ledger_rules_batch_height() and Adnr.objects.filter(
            is_btc=True, btc_address=btc_to_address
        ).exists():
            # Core (BtcNameOneRecordPerAddressHeight) skips a transfer to a
            # Bitcoin address that already holds a name, including one moved
            # there earlier in the same block.
            print(f"BTC name transfer to {btc_to_address} skipped: it already holds a name.")
        else:
            # Core makes the transaction's recipient the name's owner.
            adnr.btc_address = btc_to_address
            adnr.address = tx.to_address
            adnr.save()
            adnr.transfer_transactions.add(tx)

    elif kind == "AdnrDelete()":
        # Core deletes the sender's name (StateData.DeleteAdnr); the owner's
        # link is cleared by the foreign key (SET_NULL).
        adnr = vfx_name_of(tx.from_address)
        if adnr is None:
            print(f"ADNR delete {tx.hash}: {tx.from_address} holds no name")
        else:
            adnr.delete()

    elif kind == "BTCAdnrDelete()":
        if "BTCFromAddress" in parsed:
            adnr = btc_name_record(parsed["BTCFromAddress"], tx.from_address)
            if adnr is None:
                print(f"ADNR not found with domain {domain}.")
            else:
                adnr.delete()


def process_shop(tx):
    from shop.tasks import import_shop
    from shop.models import Shop

    if tx.type != Transaction.Type.DST_REGISTRATION:
        print("Not a DST TX")
        return

    logging.info("Dec Shop TX")

    parsed = json.loads(tx.data)
    func = parsed["Function"]

    if func in ["DecShopCreate()", "DecShopUpdate()"]:
        dec_shop = parsed["DecShop"]
        url = dec_shop["DecShopURL"]

        # Post-commit and off this worker: the shop import crawls the shop
        # over the network with retries/sleeps, which must not run inside
        # the block's DB transaction holding row locks for the duration.
        _enqueue_on_commit(import_shop, url, func == "DecShopCreate()", dec_shop)

    elif func == "DecShopDelete()":
        unique_id = parsed["UniqueId"]

        try:
            shop = Shop.objects.get(unique_id=unique_id)
        except Shop.DoesNotExist:
            logging.error(f"Could not find shop with unique id of {unique_id}")
            return

        shop.is_deleted = True
        shop.save()


@app.task(autoretry_for=[RBXException])
def sync_circulation():
    total = Decimal(0)

    circulation = Circulation.load()

    # Block zero balance
    query = Transaction.objects.filter(height=0).aggregate(Sum("total_amount"))
    total = query["total_amount__sum"] or Decimal(0)

    rewards = Transaction.objects.filter(from_address="Coinbase_BlkRwd").aggregate(
        Sum("total_amount")
    )

    total = total + (rewards["total_amount__sum"] or Decimal(0))

    # burn fees
    query = Transaction.objects.all().aggregate(Sum("total_fee"))
    fees = query["total_fee__sum"] or Decimal(0)

    # adnr
    query = Transaction.objects.filter(type=Transaction.Type.ADDRESS).aggregate(
        Sum("total_amount")
    )
    adnr_burned_sum = query["total_amount__sum"] or Decimal(0)

    # decshop
    query = Transaction.objects.filter(
        type=Transaction.Type.DST_REGISTRATION
    ).aggregate(Sum("total_amount"))
    dst_burned_sum = query["total_amount__sum"] or Decimal(0)

    # vault activations
    vault_burned_sum = Transaction.objects.filter(
        type=Transaction.Type.RESERVE,
        to_address="Reserve_Base",
    ).count() * Decimal(4.0)

    # total = total - fees - adnr_burned_sum - dst_burned_sum - vault_burned_sum

    active_master_nodes = MasterNode.objects.filter(is_active=True).count()
    total_master_nodes = MasterNode.objects.all().count()

    stake = active_master_nodes * 5000
    total_addresses = Address.objects.all().count()

    total_burned = fees + adnr_burned_sum + dst_burned_sum + vault_burned_sum + forged_vfx_burn.total_burned()

    circulating_supply = Decimal(200000000) - total_burned
    lifetime_supply = Decimal(200000000) - total_burned

    total_transactions = (
        Transaction.objects.all().exclude(from_address="Coinbase_BlkRwd").count()
    )

    circulation.balance = circulating_supply
    circulation.lifetime_supply = lifetime_supply
    circulation.fees_burned_sum = total_burned
    circulation.fees_burned = total_burned
    circulation.total_staked = stake
    circulation.total_master_nodes = total_master_nodes
    circulation.active_master_nodes = active_master_nodes
    circulation.total_addresses = total_addresses
    circulation.total_transactions = total_transactions

    circulation.save()


@app.task(autoretry_for=[RBXException])
def sync_block_count():
    print("Wiping block count on master nodes...")
    MasterNode.objects.all().update(block_count=0)
    print("Done.")
    print("Fetching blocks with prefetch...")
    blocks = Block.objects.all().prefetch_related("master_node")
    print("Done.")
    with tqdm(total=len(blocks), desc="Processing Blocks") as progress:
        for block in blocks:
            if block.master_node:
                MasterNode.objects.filter(address=block.master_node.address).update(
                    block_count=F("block_count") + 1
                )
            progress.update()

    print("Completed!")


@app.task(autoretry_for=[RBXException])
def sync_topics() -> None:
    topics = get_topics()
    for t in topics:
        uid = t["TopicUID"]
        try:
            topic = Topic.objects.get(uid=uid)
        except Topic.DoesNotExist:
            topic = Topic()

        topic.name = t["TopicName"]
        topic.description = t["TopicDescription"]
        topic.owner_address = t["TopicOwnerAddress"]
        topic.owner_signature = t["TopicOwnerSignature"]
        topic.adjudicator_address = t["AdjudicatorAddress"]
        topic.block_height = t["BlockHeight"]
        topic.validator_count = t["ValidatorCount"]
        topic.adjudicator_signature = t["AdjudicatorSignature"]
        topic.created_at = t["TopicCreateDate"]
        topic.ends_at = t["VotingEndDate"]
        topic.voter_type = t["VoterType"]
        topic.category = t["VoteTopicCategory"]
        topic.votes_yes = t["VoteYes"]
        topic.votes_no = t["VoteNo"]
        topic.total_votes = t["TotalVotes"]
        topic.percent_votes_yes = t["PercentVotesYes"]
        topic.percent_votes_no = t["PercentVotesNo"]
        topic.percent_in_favor = t["PercentInFavor"]
        topic.percent_against = t["PercentAgainst"]

        topic.save()


@app.task(autoretry_for=[RBXException])
def sync_adnrs() -> None:
    from django.db import connection

    with atomic_transaction():
        # Address then names, the order the block worker writes them in, so the
        # two can't deadlock: the worker's writes wait until the rebuild commits
        # and then apply on top of it, and anything committed before is in the
        # history read below. Block indexing pauses for the rebuild; reads (the
        # API) are not blocked.
        with connection.cursor() as cursor:
            cursor.execute(
                f'LOCK TABLE "{Address._meta.db_table}", "{Adnr._meta.db_table}" IN EXCLUSIVE MODE'
            )

        transactions = Transaction.objects.filter(type=Transaction.Type.ADDRESS).order_by(
            "block__height"
        )
        # The node's order of every block that needs it is fetched before
        # anything is deleted; a node that can't answer, or any failure
        # part-way, rolls the whole rebuild back.
        print("Ordering ADNR transactions")
        ordered = list(in_node_order(transactions))

        print("Deleting ADNRs...")
        Adnr.objects.all().delete()
        print("Clearing ADNRs from addresses...")
        Address.objects.filter(adnr__isnull=False).update(adnr=None)

        print("Processing ADNR transactions")
        for tx in ordered:
            process_adnr(tx)


def in_node_order(transactions):
    """[transactions] (ordered by height) in the order the node applied them.
    The order inside a block is not stored, and it decides name transactions
    that meet in one block (two transfers to one Bitcoin address, a delete then
    a transfer into the freed address), so a block holding more than one is
    put in the node's order. Raises RBXException when the node can't say."""
    from itertools import groupby

    for height, group in groupby(transactions, key=lambda tx: tx.height):
        group = list(group)
        if len(group) > 1:
            block = get_block(height)
            order = [t.get("Hash") for t in (block or {}).get("Transactions") or []]
            if any(tx.hash not in order for tx in group):
                raise RBXException(f"Node did not give the transaction order of block {height}")
            group.sort(key=lambda tx: order.index(tx.hash))
        yield from group


@app.task(autoretry_for=[RBXException])
def sync_network_metrics():
    nm = NetworkMetrics.load()

    metrics = network_metrics()
    if metrics:
        if metrics.block_difference_average:
            nm.block_difference_average = metrics.block_difference_average
        if metrics.block_last_received:
            nm.block_last_received = metrics.block_last_received
        if metrics.block_last_delay:
            nm.block_last_delay = metrics.block_last_delay
        if metrics.time_since_last_block:
            nm.time_since_last_block = metrics.time_since_last_block
        if metrics.blocks_averages:
            nm.blocks_averages = metrics.blocks_averages
        if metrics.created_at:
            nm.created_at = metrics.created_at
        nm.save()


@app.task(autoretry_for=[RBXException])
def migrate_nft_assets(sc_id: str):
    try:
        nft = Nft.objects.get(identifier=sc_id)
    except Nft.DoesNotExist:
        print("NFT does not exist")
        return

    logging.info("Found NFT")

    if nft.asset_urls:
        print("NFT already has assets")
        return

    print(f"Migrating assets for NFT: {nft.identifier}")

    folder_name = f"{sc_id.replace(':', '')}/"
    try:
        local_folder = scp_down_folder(folder_name)
    except Exception as e:
        print(f"Error downloading folder {folder_name}. Not minted on web wallet.")
        nft.asset_urls = {}
        nft.save()
        return

    files = [
        file
        for file in os.listdir(local_folder)
        if os.path.isfile(os.path.join(local_folder, file))
    ]

    urls = {}
    for file in files:
        path_components = file.split("/")
        file_name = path_components[len(path_components) - 1]

        logging.info(f"Uploading Asset {file}")

        url = upload_to_s3(
            sc_id,
            os.path.join(local_folder, file),
            bucket=settings.AWS_BUCKET_NFT_ASSETS,
        )
        if url:
            logging.info(f"Uploaded to {url}")
            urls[file_name] = url

    logging.info("Saving NFT with asset_urls")

    nft.asset_urls = urls
    nft.save()


@app.task(autoretry_for=[RBXException])
def handle_token_icon_upload(sc_identifier: str):

    import tempfile

    try:
        ft = FungibleToken.objects.get(sc_identifier=sc_identifier)
    except FungibleToken.DoesNotExist:
        print(f"FT not found with sc_id of {sc_identifier}")
        return

    image_data = base64.b64decode(ft.image_base64)

    # Create a temporary file
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as temp_file:
        temp_file.write(image_data)
        temp_file.flush()
        url = upload_to_s3(
            sc_identifier,
            temp_file.name,
            bucket=settings.AWS_BUCKET_NFT_ASSETS,
        )

        ft.image_base64_url = url
        ft.save()


@app.task(autoretry_for=[RBXException])
def handle_vbtc_icon_upload(sc_identifier: str):

    import tempfile

    try:
        vbtc_token = VbtcToken.objects.get(sc_identifier=sc_identifier)
    except VbtcToken.DoesNotExist:
        print(f"FT not found with sc_id of {sc_identifier}")
        return

    if vbtc_token.image_is_default:
        return

    image_data = base64.b64decode(vbtc_token.image_base64)

    # Create a temporary file
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as temp_file:
        temp_file.write(image_data)
        temp_file.flush()
        url = upload_to_s3(
            sc_identifier,
            temp_file.name,
            bucket=settings.AWS_BUCKET_NFT_ASSETS,
        )

        vbtc_token.image_base64_url = url
        vbtc_token.save()


@app.task(autoretry_for=[RBXException])
def handle_vbtc_v2_icon_upload(sc_identifier: str):

    import tempfile

    try:
        v2_token = VbtcV2Token.objects.get(sc_identifier=sc_identifier)
    except VbtcV2Token.DoesNotExist:
        print(f"VbtcV2Token not found with sc_id of {sc_identifier}")
        return

    if v2_token.image_is_default:
        return

    image_data = base64.b64decode(v2_token.image_base64)

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as temp_file:
        temp_file.write(image_data)
        temp_file.flush()
        url = upload_to_s3(
            sc_identifier,
            temp_file.name,
            bucket=settings.AWS_BUCKET_NFT_ASSETS,
        )

        v2_token.image_base64_url = url
        v2_token.save()


def notify_socket_service(payload: dict):

    if settings.SOCKET_BASE_URL:

        requests.post(
            f"{settings.SOCKET_BASE_URL}/event/",
            data=payload,
            headers={
                "Content-Type": "application/json",
            },
            timeout=10,
        )
