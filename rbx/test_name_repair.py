"""The name repair (sync_adnrs --dry-run / --snapshot / --restore and the
comparison with the node, rbx/name_repair.py)."""

import io
import json
import os
import tempfile
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, TransactionTestCase

from rbx import name_repair
from rbx.exceptions import RBXException
from rbx.models import Address, Adnr, Transaction
from rbx.tests import make_block, make_tx

OWNER = "xOwner111"
FRESH = "xFresh222"


class FakeNode:
    """The node's two name lookups, answered from dicts."""

    def __init__(self, names=None, by_address=None, down=()):
        self.names = names or {}
        self.by_address = by_address or {}
        self.down = set(down)

    def resolve_name(self, name):
        if name in self.down:
            raise RBXException("node down")
        return self.names.get(name.lower())

    def resolve_address_name(self, address, asset):
        if address in self.down:
            raise RBXException("node down")
        return self.by_address.get((address, asset))


def index_history():
    """A name created by OWNER and sent to FRESH, indexed by the old code: the
    name moved, but FRESH's row (written after the transaction) was never linked."""
    Address.objects.create(address=OWNER, balance=10)
    create = make_tx(make_block(1), "c1", Transaction.Type.ADDRESS, from_address=OWNER, to_address="Adnr_Base",
                     data={"Function": "AdnrCreate()", "Name": "alice"})
    transfer = make_tx(make_block(2), "t1", Transaction.Type.ADDRESS, from_address=OWNER, to_address=FRESH,
                       data={"Function": "AdnrTransfer()", "Name": "alice.vfx"})
    name = Adnr.objects.create(address=FRESH, domain="alice.vfx", create_transaction=create)
    name.transfer_transactions.add(transfer)
    Address.objects.create(address=FRESH, balance=0)
    return name


def run(*args):
    out = io.StringIO()
    call_command("sync_adnrs", *args, stdout=out)
    return out.getvalue()


class NameRepairRunTests(TestCase):
    def setUp(self):
        index_history()

    def test_a_dry_run_reports_the_relink_and_changes_nothing(self):
        before = name_repair.snapshot()
        output = run("--dry-run", "--skip-node")
        self.assertIn("DRY RUN", output)
        self.assertIn("LINKED    alice.vfx (c1): - -> ['xFresh222']", output)
        self.assertIn("would appear: 0".lower(), output.lower())
        self.assertIn("link changes: 1", output)
        self.assertEqual(name_repair.snapshot(), before)

    def test_a_dry_run_rolls_back_the_rows_the_replay_creates(self):
        Address.objects.filter(address=FRESH).delete()
        run("--dry-run", "--skip-node")
        self.assertFalse(Address.objects.filter(address=FRESH).exists())

    def test_the_run_links_the_owner_logs_the_state_it_replaced_and_a_second_preview_is_empty(self):
        output = run("--skip-node")
        self.assertIn("Rebuild committed.", output)
        snapshot_line = next(line for line in output.splitlines() if line.startswith("SNAPSHOT-BEFORE "))
        self.assertEqual(json.loads(snapshot_line[len("SNAPSHOT-BEFORE "):])["links"], [])
        self.assertEqual(Address.objects.get(address=FRESH).adnr.domain, "alice.vfx")
        self.assertIn("owner changes: 0; link changes: 0", run("--dry-run", "--skip-node"))

    def test_a_snapshot_puts_the_names_and_links_back(self):
        dump = run("--snapshot")
        run("--skip-node")
        self.assertIsNotNone(Address.objects.get(address=FRESH).adnr)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write(dump)
        try:
            run("--restore", f.name)
        finally:
            os.unlink(f.name)

        self.assertEqual(name_repair.snapshot(), json.loads(dump))
        # The id sequence moved past the restored ids.
        Adnr.objects.create(address="xNew", domain="new.vfx", create_transaction_id="t1")

    def test_a_restore_naming_a_row_that_is_gone_changes_nothing(self):
        data = name_repair.snapshot()
        data["links"] = [{"address": "xNobody", "adnr": data["names"][0]["id"]}]
        with self.assertRaises(RBXException):
            name_repair.restore(data)
        self.assertEqual(Adnr.objects.count(), 1)


    def test_a_preview_cannot_be_combined_with_a_mode_that_changes_names(self):
        from unittest.mock import patch

        for args in (("--dry-run", "--async"), ("--dry-run", "--restore", "-"), ("--snapshot", "--restore", "-")):
            with self.subTest(args=args), patch("rbx.tasks.sync_adnrs.apply_async") as queued:
                with self.assertRaises(CommandError):
                    run(*args)
                queued.assert_not_called()
        self.assertIsNone(Address.objects.get(address=FRESH).adnr)



class SnapshotIsolationTests(TransactionTestCase):
    """Outside a transaction (as the command runs on Porter), not wrapped in
    the test case's own one."""

    def test_a_snapshot_reads_one_repeatable_read_transaction_and_locks_nothing(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        index_history()
        with CaptureQueriesContext(connection) as queries:
            dump = json.loads(run("--snapshot"))
        statements = [q["sql"] for q in queries.captured_queries]
        self.assertIn("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ", statements)
        self.assertFalse([sql for sql in statements if sql.startswith("LOCK TABLE")])
        self.assertEqual([name["domain"] for name in dump["names"]], ["alice.vfx"])


class CompareWithNodeTests(TestCase):
    def setUp(self):
        index_history()
        call_command("sync_adnrs", "--skip-node", stdout=io.StringIO())
        self.state = name_repair.name_state()

    def test_agreement(self):
        node = FakeNode(names={"alice.vfx": FRESH}, by_address={(FRESH, "rbx"): "alice.vfx"})
        result = name_repair.compare_with_node(self.state, node)
        self.assertEqual((result["disagree"], result["unchecked"], result["checked"]), ([], [], 1))

    def test_a_different_owner_on_the_node(self):
        node = FakeNode(names={"alice.vfx": OWNER}, by_address={(OWNER, "rbx"): "alice.vfx"})
        result = name_repair.compare_with_node(self.state, node)
        self.assertEqual(len(result["disagree"]), 2)
        self.assertIn("alice.vfx: owner here xFresh222, node xOwner111", result["disagree"])

    def test_a_name_from_before_v4_answers_under_its_rbx_spelling(self):
        node = FakeNode(names={"alice.rbx": FRESH}, by_address={(FRESH, "rbx"): "alice.rbx"})
        result = name_repair.compare_with_node(self.state, node)
        self.assertEqual((result["disagree"], result["legacy_spelling"]), ([], 1))

    def test_a_name_only_the_node_holds(self):
        node = FakeNode(names={"alice.vfx": FRESH}, by_address={(FRESH, "rbx"): "alice.vfx", (OWNER, "rbx"): "bob.vfx"})
        result = name_repair.compare_with_node(self.state, node)
        self.assertEqual(result["disagree"], ["xOwner111: node holds bob.vfx, here no name"])

    def test_an_owner_row_not_linked(self):
        Address.objects.filter(address=FRESH).update(adnr=None)
        node = FakeNode(names={"alice.vfx": FRESH}, by_address={(FRESH, "rbx"): "alice.vfx"})
        result = name_repair.compare_with_node(name_repair.name_state(), node)
        self.assertEqual(result["disagree"], ["alice.vfx: linked to no row, owner xFresh222"])

    def test_a_lookup_the_node_does_not_answer_is_unchecked_not_agreement(self):
        node = FakeNode(names={"alice.vfx": FRESH}, down={"alice.vfx"})
        result = name_repair.compare_with_node(self.state, node)
        self.assertEqual((result["checked"], len(result["unchecked"])), (0, 1))

    def test_invalid_domain_is_unchecked_and_the_next_name_is_compared(self):
        self.state["c2"] = {**self.state["c1"], "domain": "../name.vfx"}
        with patch("rbx.client._get_session") as session:
            response = session.return_value.get.return_value
            response.status_code = 200
            response.json.return_value = {"Success": True, "Address": FRESH}
            result = name_repair.compare_with_node(self.state)
        self.assertEqual(result["unchecked"], ["../name.vfx: Invalid node path."])
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["disagree"], [])

    def test_invalid_address_is_unchecked_and_the_next_address_is_compared(self):
        with patch.object(name_repair, "_owner_addresses", return_value=(["..", OWNER], [])), \
                patch("rbx.client._get_session") as session:
            response = session.return_value.get.return_value
            response.status_code = 200
            response.json.return_value = {"Success": True, "Adnr": "bob.vfx"}
            result = name_repair.compare_with_node({})
        self.assertEqual(result["unchecked"], [".. (rbx): Invalid node path."])
        self.assertEqual(result["disagree"], [f"{OWNER}: node holds bob.vfx, here no name"])

    def test_the_command_fails_when_the_comparison_is_incomplete(self):
        from unittest.mock import patch

        with patch("rbx.client.resolve_name", side_effect=RBXException("down")), patch(
            "rbx.client.resolve_address_name", side_effect=RBXException("down")
        ):
            with self.assertRaises(CommandError):
                run("--dry-run")
