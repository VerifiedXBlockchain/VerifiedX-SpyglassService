"""The name (ADNR) repair: the rebuild (rbx.tasks.sync_adnrs) with a preview,
a snapshot to put the table back, and a check against the node.

A name is identified by its create transaction, which a rebuild replays and
so keeps, unlike the row's id. Its state here is what the API serves: the
owner (Adnr.address), the Bitcoin address of a BTC name, and the Address rows
linked to it (what /api/addresses/adnr/<domain>/ reads; for a VFX name that
is the owner's row alone)."""

import json
from collections import defaultdict

from django.db import connection, transaction

from rbx.exceptions import InvalidNodePath, RBXException
from rbx.models import Address, Adnr, Transaction


def name_state():
    """{create transaction hash: the name's state} for every stored name."""
    links = defaultdict(list)
    for address, create_hash in Address.objects.filter(adnr__isnull=False).values_list(
        "address", "adnr__create_transaction_id"
    ):
        links[create_hash].append(address)

    state = {}
    for name in Adnr.objects.prefetch_related("transfer_transactions").order_by("pk"):
        state[name.create_transaction_id] = {
            "domain": name.domain,
            "is_btc": name.is_btc,
            "address": name.address,
            "btc_address": name.btc_address,
            "linked": sorted(links.get(name.create_transaction_id, [])),
        }
    return state


def diff_states(before, after):
    """What a rebuild changes, by name: those that appear, disappear, change
    owner (or Bitcoin address) and change linked rows."""
    appear = sorted(set(after) - set(before))
    disappear = sorted(set(before) - set(after))
    owner, linked = [], []
    for key in sorted(set(before) & set(after)):
        b, a = before[key], after[key]
        if (b["address"], b["btc_address"], b["domain"]) != (a["address"], a["btc_address"], a["domain"]):
            owner.append(key)
        if b["linked"] != a["linked"]:
            linked.append(key)
    return {"appear": appear, "disappear": disappear, "owner": owner, "linked": linked}


def lock_names():
    """The rebuild's lock (rbx.tasks.sync_adnrs): Address then names."""
    with connection.cursor() as cursor:
        cursor.execute(
            f'LOCK TABLE "{Address._meta.db_table}", "{Adnr._meta.db_table}" IN EXCLUSIVE MODE'
        )


def rebuild(dry_run, before_hook=None):
    """Run the rebuild and return (before, after). A dry run rolls everything
    back, the Address rows the replay created included. [before_hook] gets
    the state taken under the lock, before anything is deleted."""
    from rbx.tasks import sync_adnrs

    with transaction.atomic():
        lock_names()
        before = name_state()
        if before_hook:
            before_hook(before)
        sync_adnrs()
        after = name_state()
        if dry_run:
            transaction.set_rollback(True)
    return before, after


def snapshot():
    """Every name and every Address.adnr link, as JSON-ready data, enough to
    put both back with restore(). Both are read from one REPEATABLE READ
    transaction, so a block synced meanwhile cannot fall between them; it
    takes no table lock, so it cannot deadlock with block sync (which writes
    Address and Adnr in either order). Inside a transaction already (the
    rebuild, which holds both tables) it reads there."""
    if connection.in_atomic_block:
        return _snapshot()
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        return _snapshot()


def _snapshot():
    names = []
    for name in Adnr.objects.prefetch_related("transfer_transactions").order_by("pk"):
        names.append(
            {
                "id": name.pk,
                "domain": name.domain,
                "address": name.address,
                "is_btc": name.is_btc,
                "btc_address": name.btc_address,
                "create_transaction": name.create_transaction_id,
                "delete_transaction": name.delete_transaction_id,
                "transfer_transactions": sorted(t.pk for t in name.transfer_transactions.all()),
            }
        )
    links = [
        {"address": address, "adnr": adnr_id}
        for address, adnr_id in Address.objects.filter(adnr__isnull=False)
        .order_by("address")
        .values_list("address", "adnr_id")
    ]
    return {"names": names, "links": links}


def restore(data):
    """Put the names and links of a snapshot() back, in one transaction under
    the rebuild's lock. Address rows the snapshot does not link are unlinked;
    no Address row is created or removed, and balances are not touched."""
    with transaction.atomic():
        lock_names()
        Address.objects.filter(adnr__isnull=False).update(adnr=None)
        Adnr.objects.all().delete()
        for row in data["names"]:
            name = Adnr.objects.create(
                pk=row["id"],
                domain=row["domain"],
                address=row["address"],
                is_btc=row["is_btc"],
                btc_address=row["btc_address"],
                create_transaction_id=row["create_transaction"],
                delete_transaction_id=row["delete_transaction"],
            )
            name.transfer_transactions.set(row["transfer_transactions"])
        for link in data["links"]:
            updated = Address.objects.filter(address=link["address"]).update(adnr_id=link["adnr"])
            if not updated:
                raise RBXException(f"Snapshot links {link['address']}, which has no Address row")
        _reset_adnr_sequence()


def _reset_adnr_sequence():
    """Restored ids were written explicitly; move the id sequence past them."""
    from django.core.management.color import no_style

    with connection.cursor() as cursor:
        for sql in connection.ops.sequence_reset_sql(no_style(), [Adnr]):
            cursor.execute(sql)


def _owner_addresses():
    """Every address the history could have left a name on, read from the
    stored ADDRESS transactions: VFX addresses (create senders, transfer
    recipients) and Bitcoin addresses (BTC create and transfer targets)."""
    vfx, btc = set(), set()
    for sender, recipient, data in Transaction.objects.filter(type=Transaction.Type.ADDRESS).values_list(
        "from_address", "to_address", "data"
    ):
        try:
            parsed = json.loads(data or "{}")
        except json.JSONDecodeError:
            continue
        function = parsed.get("Function") if isinstance(parsed, dict) else None
        if function == "AdnrCreate()":
            vfx.add(sender)
        elif function == "AdnrTransfer()":
            vfx.add(recipient)
        elif function == "BTCAdnrCreate()" and parsed.get("BTCAddress"):
            btc.add(parsed["BTCAddress"])
        elif function == "BTCAdnrTransfer()" and parsed.get("BTCToAddress"):
            btc.add(parsed["BTCToAddress"])
    vfx.discard("")
    return sorted(vfx), sorted(btc)


def _same_vfx_name(ours, node):
    """A name from before V4Height is "label.rbx" on the node and
    "label.vfx" here (renamed_adnrs); Core stores names in lower case."""
    def canonical(name):
        name = (name or "").lower()
        return name[: -len(".rbx")] + ".vfx" if name.endswith(".rbx") else name

    return canonical(ours) == canonical(node)


def compare_with_node(state, client=None):
    """Names on which the explorer [state] and the node disagree.

    Each stored name is resolved on the node (V2/ResolveAdnr): a VFX name must
    give its owner, under its own spelling or the legacy ".rbx" one, and must
    be linked to the owner's Address row alone; a BTC name must give its
    Bitcoin address. Then every address the history could have left a name on
    is asked the other way (V2/ResolveAddressAdnr), which finds the names the
    node holds and the explorer does not. A lookup the node does not answer
    is listed as unchecked, never as agreement.

    Returns {"disagree": [str], "unchecked": [str], "checked": int,
    "legacy_spelling": int}."""
    if client is None:
        from rbx import client

    disagree, unchecked = [], []
    checked = legacy = 0

    ours_by_vfx_address = defaultdict(list)
    ours_by_btc_address = defaultdict(list)
    for name in state.values():
        if name["is_btc"]:
            if name["btc_address"]:
                ours_by_btc_address[name["btc_address"]].append(name["domain"])
        else:
            ours_by_vfx_address[name["address"]].append(name["domain"])

    for name in sorted(state.values(), key=lambda name: name["domain"]):
        domain = name["domain"]
        try:
            if name["is_btc"]:
                node = client.resolve_name(domain)
                checked += 1
                if node != name["btc_address"]:
                    disagree.append(f"{domain}: Bitcoin address here {name['btc_address']}, node {node}")
                continue

            node = client.resolve_name(domain)
            if node != name["address"] and domain.lower().endswith(".vfx"):
                legacy_node = client.resolve_name(domain[: -len(".vfx")] + ".rbx")
                if legacy_node == name["address"]:
                    node = legacy_node
                    legacy += 1
            checked += 1
            if node != name["address"]:
                disagree.append(f"{domain}: owner here {name['address']}, node {node}")
            if name["linked"] != [name["address"]]:
                disagree.append(f"{domain}: linked to {name['linked'] or 'no row'}, owner {name['address']}")
        except (RBXException, InvalidNodePath) as e:
            unchecked.append(f"{domain}: {e}")

    vfx_addresses, btc_addresses = _owner_addresses()
    for asset, addresses, ours in (("rbx", vfx_addresses, ours_by_vfx_address), ("btc", btc_addresses, ours_by_btc_address)):
        for address in addresses:
            try:
                node = client.resolve_address_name(address, asset)
            except (RBXException, InvalidNodePath) as e:
                unchecked.append(f"{address} ({asset}): {e}")
                continue
            here = ours.get(address, [])
            if node is None:
                continue
            if asset == "rbx":
                if not any(_same_vfx_name(domain, node) for domain in here):
                    disagree.append(f"{address}: node holds {node}, here {here or 'no name'}")
            elif node.lower() not in {domain.lower() for domain in here}:
                disagree.append(f"{address} (btc): node holds {node}, here {here or 'no name'}")

    return {"disagree": disagree, "unchecked": unchecked, "checked": checked, "legacy_spelling": legacy}


def format_report(before, after, changes):
    """The preview / run report: each changed name, then the counts."""
    lines = []

    def describe(name):
        if name["is_btc"]:
            return f"owner {name['address']} btc {name['btc_address']}"
        return f"owner {name['address']} linked {name['linked'] or '-'}"

    for key in changes["appear"]:
        lines.append(f"APPEAR    {after[key]['domain']} ({key[:12]}): {describe(after[key])}")
    for key in changes["disappear"]:
        lines.append(f"DISAPPEAR {before[key]['domain']} ({key[:12]}): {describe(before[key])}")
    for key in changes["owner"]:
        b, a = before[key], after[key]
        lines.append(
            f"OWNER     {a['domain']} ({key[:12]}): {b['domain']} {b['address']} btc {b['btc_address']}"
            f" -> {a['domain']} {a['address']} btc {a['btc_address']}"
        )
    for key in changes["linked"]:
        b, a = before[key], after[key]
        lines.append(f"LINKED    {a['domain']} ({key[:12]}): {b['linked'] or '-'} -> {a['linked'] or '-'}")
    lines.append(
        f"Names before: {len(before)}; after: {len(after)}. Would appear: {len(changes['appear'])}; "
        f"disappear: {len(changes['disappear'])}; owner changes: {len(changes['owner'])}; "
        f"link changes: {len(changes['linked'])}"
    )
    return lines
