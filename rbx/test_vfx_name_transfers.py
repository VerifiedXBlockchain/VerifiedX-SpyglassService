"""VFX names (ADNR) indexed the way Core applies them (StateData.AddNewAdnr,
TransferAdnr, DeleteAdnr): a create gives the name to its sender, a transfer
moves the sender's name to the recipient and a delete removes the sender's
name. Whatever the Name field says, Core acts on the sender's record. The
owner's Address row is linked to the name, which is what
/api/addresses/adnr/<domain>/ (the SDK's lookupDomain) reads."""

from django.core.cache import cache
from django.test import TestCase

from rbx.models import Address, Adnr, Transaction
from rbx.tasks import process_adnr, sync_adnrs
from rbx.tests import make_block, make_tx

OWNER = "xOwner111"
FRESH = "xFresh222"
KNOWN = "xKnown333"
OTHER = "xOther444"


def create(height, tx_hash, sender, label):
    tx = make_tx(make_block(height), tx_hash, Transaction.Type.ADDRESS, from_address=sender, to_address="Adnr_Base",
                 data={"Function": "AdnrCreate()", "Name": label})
    process_adnr(tx)
    return tx


def transfer(height, tx_hash, sender, recipient, label):
    tx = make_tx(make_block(height), tx_hash, Transaction.Type.ADDRESS, from_address=sender, to_address=recipient,
                 data={"Function": "AdnrTransfer()", "Name": label})
    process_adnr(tx)
    return tx


def delete(height, tx_hash, sender, label):
    tx = make_tx(make_block(height), tx_hash, Transaction.Type.ADDRESS, from_address=sender, to_address="Adnr_Base",
                 data={"Function": "AdnrDelete()", "Name": label})
    process_adnr(tx)
    return tx


def linked(address):
    row = Address.objects.filter(address=address).select_related("adnr").first()
    return row.adnr.domain if row and row.adnr else None


class VfxNameTransferTests(TestCase):
    def setUp(self):
        cache.clear()
        Address.objects.create(address=OWNER, balance=10)
        create(1, "c1", OWNER, "alice")

    def test_a_create_links_the_sender(self):
        self.assertEqual(linked(OWNER), "alice.vfx")

    def test_a_create_from_a_sender_with_no_address_row_links_a_new_row(self):
        create(2, "c2", OTHER, "carol")
        self.assertEqual(linked(OTHER), "carol.vfx")

    def test_a_create_from_a_sender_that_holds_a_name_stores_nothing(self):
        # Core's Adnr.SaveAdnr refuses it.
        create(2, "c2", OWNER, "second")
        self.assertEqual(list(Adnr.objects.values_list("domain", "address")), [("alice.vfx", OWNER)])
        self.assertEqual(linked(OWNER), "alice.vfx")

    def test_a_create_of_a_taken_name_stores_nothing_and_the_creator_can_still_receive_one(self):
        # Mainnet 620,016: a second "t" was ignored by the node, and its sender
        # took a name by transfer at 620,118.
        create(2, "c2", OTHER, "alice")
        self.assertEqual(list(Adnr.objects.values_list("domain", "address")), [("alice.vfx", OWNER)])
        transfer(3, "t1", OWNER, OTHER, "alice.vfx")
        self.assertEqual(linked(OTHER), "alice.vfx")

    def test_a_create_spelled_with_capitals_is_not_taken_as_core_compares_it(self):
        # Core lowercases the stored names but compares the new one as given.
        create(2, "c2", OTHER, "Alice")
        self.assertEqual(Adnr.objects.filter(domain__iexact="alice.vfx").count(), 2)

    def test_a_transfer_to_an_address_never_seen_creates_and_links_its_row(self):
        # sync_block indexes the transaction before it writes the balance
        # rows, so the recipient has no Address row yet.
        tx = transfer(3, "t1", OWNER, FRESH, "alice.vfx")
        name = Adnr.objects.get(domain="alice.vfx")
        self.assertEqual(name.address, FRESH)
        self.assertIn(tx, name.transfer_transactions.all())
        self.assertEqual(linked(FRESH), "alice.vfx")
        self.assertEqual(Address.objects.get(address=FRESH).balance, 0)

    def test_a_transfer_to_a_known_address_links_it_and_keeps_its_balance(self):
        Address.objects.create(address=KNOWN, balance=5)
        transfer(3, "t1", OWNER, KNOWN, "alice.vfx")
        self.assertEqual(linked(KNOWN), "alice.vfx")
        self.assertEqual(Address.objects.get(address=KNOWN).balance, 5)

    def test_a_transfer_unlinks_the_old_owner(self):
        transfer(3, "t1", OWNER, FRESH, "alice.vfx")
        self.assertIsNone(linked(OWNER))
        self.assertEqual(Address.objects.get(address=OWNER).balance, 10)

    def test_no_other_row_stays_linked_to_a_transferred_name(self):
        name = Adnr.objects.get(domain="alice.vfx")
        Address.objects.create(address=OTHER, adnr=name)
        transfer(3, "t1", OWNER, FRESH, "alice.vfx")
        self.assertEqual(list(Address.objects.filter(adnr=name).values_list("address", flat=True)), [FRESH])

    def test_a_name_passed_on_twice_ends_with_the_last_recipient(self):
        transfer(3, "t1", OWNER, FRESH, "alice.vfx")
        transfer(4, "t2", FRESH, KNOWN, "alice.vfx")
        self.assertEqual(Adnr.objects.get(domain="alice.vfx").address, KNOWN)
        self.assertEqual((linked(OWNER), linked(FRESH), linked(KNOWN)), (None, None, "alice.vfx"))

    def test_a_transfer_moves_the_senders_name_whatever_the_name_field_says(self):
        # Core finds the record by the sender (StateData.TransferAdnr).
        create(2, "c2", OTHER, "carol")
        transfer(3, "t1", OWNER, FRESH, "carol.vfx")
        self.assertEqual(Adnr.objects.get(domain="alice.vfx").address, FRESH)
        self.assertEqual(Adnr.objects.get(domain="carol.vfx").address, OTHER)
        self.assertEqual(linked(OTHER), "carol.vfx")

    def test_a_transfer_from_an_address_with_no_name_changes_nothing(self):
        transfer(3, "t1", OTHER, FRESH, "alice.vfx")
        self.assertEqual(Adnr.objects.get(domain="alice.vfx").address, OWNER)
        self.assertEqual(linked(OWNER), "alice.vfx")
        self.assertIsNone(linked(FRESH))

    def test_a_delete_removes_the_senders_name_whatever_the_name_field_says(self):
        # Core deletes by the sender (StateData.DeleteAdnr).
        create(2, "c2", OTHER, "carol")
        delete(3, "d1", OWNER, "carol.vfx")
        self.assertFalse(Adnr.objects.filter(domain="alice.vfx").exists())
        self.assertTrue(Adnr.objects.filter(domain="carol.vfx").exists())
        self.assertIsNone(linked(OWNER))

    def test_a_btc_name_transfer_leaves_the_vfx_link_alone(self):
        # A BTC name is never linked (Core's VFX lookup of an address,
        # ResolveAddressAdnr/<address>/rbx, answers only VFX names).
        btc_create = make_tx(make_block(2), "bc1", Transaction.Type.ADDRESS, from_address=OWNER,
                             data={"Function": "BTCAdnrCreate()", "Name": "bob", "BTCAddress": "tb1qa"})
        process_adnr(btc_create)
        make_tx(make_block(3), "bt1", Transaction.Type.ADDRESS, from_address=OWNER, to_address=FRESH,
                data={"Function": "BTCAdnrTransfer()", "Name": "bob", "BTCFromAddress": "tb1qa", "BTCToAddress": "tb1qb"})
        process_adnr(Transaction.objects.get(hash="bt1"))
        self.assertEqual(Adnr.objects.get(domain="bob.btc").address, FRESH)
        self.assertEqual(linked(OWNER), "alice.vfx")
        self.assertIsNone(linked(FRESH))

    def test_the_lookup_answers_the_new_owner_after_a_transfer_to_a_fresh_address(self):
        transfer(3, "t1", OWNER, FRESH, "alice.vfx")
        response = self.client.get("/api/addresses/adnr/alice.vfx/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["address"], response.json()["adnr"]), (FRESH, "alice.vfx"))

    def test_a_rebuild_replays_a_transfer_to_a_fresh_address(self):
        transfer(3, "t1", OWNER, FRESH, "alice.vfx")
        # The state the indexer left before the fix: the name moved, nothing linked.
        Address.objects.filter(address=FRESH).delete()
        Address.objects.filter(address=OWNER).update(adnr=None)

        sync_adnrs()

        self.assertEqual(Adnr.objects.get(domain="alice.vfx").address, FRESH)
        self.assertEqual((linked(OWNER), linked(FRESH)), (None, "alice.vfx"))
        self.assertEqual(self.client.get("/api/addresses/adnr/alice.vfx/").json()["address"], FRESH)
