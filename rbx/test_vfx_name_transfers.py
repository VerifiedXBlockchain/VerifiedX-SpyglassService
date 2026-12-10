"""VFX name (.vfx) transfers: the recipient's address carries the name, even
when the transfer is the first transaction Spyglass sees for that address.
The block worker indexes a transaction before it creates the address rows for
it, so the name handler has to create the recipient's row itself."""

from django.test import TestCase

from rbx.models import Address, Adnr, Transaction
from rbx.tasks import process_adnr, sync_adnrs
from rbx.tests import make_block, make_tx

OWNER = "xNameOwner"
NEW_ADDRESS = "xNeverSeenBefore"


def create(height, domain="smoke", owner=OWNER):
    tx = make_tx(make_block(height), f"create-{domain}", Transaction.Type.ADDRESS, from_address=owner,
                 to_address="Adnr_Base", data={"Function": "AdnrCreate()", "Name": domain})
    process_adnr(tx)
    return tx


def transfer(height, recipient, domain="smoke", sender=OWNER):
    tx = make_tx(make_block(height), f"transfer-{domain}-{height}", Transaction.Type.ADDRESS, from_address=sender,
                 to_address=recipient, data={"Function": "AdnrTransfer()", "Name": domain})
    process_adnr(tx)
    return tx


def holder(domain):
    """The lookup /api/addresses/adnr/<domain>/ answers with."""
    return Address.objects.get(adnr__domain=domain).address


class VfxNameTransferTests(TestCase):
    def setUp(self):
        Address.objects.create(address=OWNER)

    def test_a_name_resolves_to_its_creator(self):
        create(10)
        self.assertEqual(holder("smoke.vfx"), OWNER)

    def test_a_transfer_to_an_address_never_seen_before_moves_the_name_there(self):
        create(10)
        self.assertFalse(Address.objects.filter(address=NEW_ADDRESS).exists())
        tx = transfer(11, NEW_ADDRESS)
        record = Adnr.objects.get(domain="smoke.vfx")
        self.assertEqual(record.address, NEW_ADDRESS)
        self.assertIn(tx, record.transfer_transactions.all())
        self.assertEqual(holder("smoke.vfx"), NEW_ADDRESS)
        self.assertIsNone(Address.objects.get(address=OWNER).adnr)

    def test_the_new_address_row_starts_with_no_balance(self):
        create(10)
        transfer(11, NEW_ADDRESS)
        self.assertEqual(Address.objects.get(address=NEW_ADDRESS).balance, 0)

    def test_a_transfer_to_a_known_address_still_moves_the_name(self):
        Address.objects.create(address="xKnown")
        create(10)
        transfer(11, "xKnown")
        self.assertEqual(holder("smoke.vfx"), "xKnown")

    def test_a_rebuild_links_a_name_a_transfer_left_unlinked(self):
        create(10)
        transfer(11, NEW_ADDRESS)
        # The state the old handler left: the name's record moved, no address carries it.
        Address.objects.filter(address=NEW_ADDRESS).delete()
        sync_adnrs()
        self.assertEqual(holder("smoke.vfx"), NEW_ADDRESS)
