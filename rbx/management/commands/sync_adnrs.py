import json
import sys

from django.core.management.base import BaseCommand, CommandError

from rbx import name_repair
from rbx.tasks import sync_adnrs


class Command(BaseCommand):
    help = (
        "Rebuild every name (ADNR) and Address.adnr link from the stored ADDRESS transactions, in the node's order. "
        "--dry-run previews it and changes nothing; --snapshot prints a dump to put back with --restore. "
        "Both runs then compare the result with the node."
    )

    def add_arguments(self, parser):
        # One mode at a time: a preview must never fall through to a change.
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--async", action="store_true", help="Queue the rebuild on Celery (no report).")
        mode.add_argument("--dry-run", action="store_true", help="Run the rebuild, report, roll it all back.")
        mode.add_argument("--snapshot", action="store_true", help="Print every name and link as JSON; change nothing.")
        mode.add_argument("--restore", metavar="PATH", help="Put back a --snapshot dump (a file, or - for stdin).")
        parser.add_argument("--skip-node", action="store_true", help="Leave out the comparison with the node.")

    def handle(self, *args, **options):
        if options["async"]:
            sync_adnrs.apply_async(args=[])
            return

        if options["snapshot"]:
            self.stdout.write(json.dumps(name_repair.snapshot(), sort_keys=True))
            return

        if options["restore"]:
            source = sys.stdin if options["restore"] == "-" else open(options["restore"])
            with source:
                data = json.load(source)
            name_repair.restore(data)
            self.stdout.write(f"Restored {len(data['names'])} names and {len(data['links'])} links.")
            return

        dry_run = options["dry_run"]

        def keep_snapshot(_before):
            # The real run writes the exact state it replaces into its own log.
            self.stdout.write("SNAPSHOT-BEFORE " + json.dumps(name_repair.snapshot(), sort_keys=True))

        before, after = name_repair.rebuild(dry_run=dry_run, before_hook=None if dry_run else keep_snapshot)
        changes = name_repair.diff_states(before, after)
        self.stdout.write("DRY RUN: nothing was changed." if dry_run else "Rebuild committed.")
        for line in name_repair.format_report(before, after, changes):
            self.stdout.write(line)

        if options["skip_node"]:
            return
        result = name_repair.compare_with_node(after)
        for line in result["disagree"]:
            self.stdout.write(f"NODE-DISAGREES {line}")
        for line in result["unchecked"]:
            self.stdout.write(f"NODE-UNCHECKED {line}")
        self.stdout.write(
            f"Node check: {result['checked']} names checked ({result['legacy_spelling']} under the legacy .rbx spelling); "
            f"disagree: {len(result['disagree'])}; unchecked: {len(result['unchecked'])}"
        )
        if result["unchecked"]:
            raise CommandError("The node did not answer every lookup; the comparison is incomplete.")
