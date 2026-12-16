# VFX Explorer (RBX Explorer)

Blockchain explorer for the VFX/RBX network. Django + PostgreSQL + Celery. Syncs blocks, indexes transactions, and provides APIs for wallet/transaction data.

## Quick Commands

```bash
make up           # Start docker services
make migrate      # Apply migrations
make shell        # Django shell
make test         # Run tests
make celery       # Start celery worker
```

---

## Mainnet & Testnet Databases

Both connection URLs are in `.env.local` (gitignored). `.mcp.json` picks them up via `${VAR}` substitution when Claude launches via `./scripts/launch-claude.sh`.

| MCP Server | Network | Database | Read-only |
|---|---|---|---|
| `postgres-mainnet` | Mainnet (production) | `rbxexplorermainnet` | `default_transaction_read_only=on` session guard |
| `postgres-testnet` | Testnet | `rbxtestnet` | `default_transaction_read_only=on` session guard |

Both use the admin `postgres` user with a session-level read-only guard. **Do not attempt to disable it or issue INSERT/UPDATE/DELETE.**

### Two ways to query

1. **Postgres MCP (preferred):**
   - `mcp__postgres-mainnet__pg_execute_query` / `mcp__postgres-testnet__pg_execute_query`
2. **Raw psql:**
   ```bash
   psql "$VFX_EXPLORER_MAINNET_DB_URL" -c "SELECT ..."
   psql "$VFX_EXPLORER_TESTNET_DB_URL" -c "SELECT ..."
   ```

Always `LIMIT` queries on large tables.

---

## Porter Production Logs

Porter logs are fetched via `./scripts/fetch-logs.sh`:

- `./scripts/fetch-logs.sh mainnet [porter flags...]` → `porter app logs rbx-explorer-mainnet`
- `./scripts/fetch-logs.sh testnet [porter flags...]` → `porter app logs rbx-explorer-testnet`

Defaults: `--since 30m --limit 500`. Secret scrubbing is applied in the output pipe.

### Porter CLI context

Tyler uses `porter-switch vfx` / `porter-switch surf` to switch between Porter projects. If log fetches error with "app not found" or auth errors, run `porter-switch vfx` first.

### Log investigator subagent

For log investigation, dispatch the `log-investigator` subagent (`subagent_type: "log-investigator"`) instead of calling `fetch-logs.sh` directly. This keeps raw log output out of the main context window. Pass: **symptom**, **time window**, **network** (mainnet/testnet/both), and **identifiers** to grep for.

Use the log-investigator when:
- Sentry doesn't have a matching error signature
- A Celery task is stuck with no exception (block sync, vBTC processing)
- A startup error occurred before Sentry initialized
- A print-style debug line is the only trace

Skip it when:
- The symptom is purely a DB state issue (use the postgres MCPs)
- Sentry already has the exact error

### Porter services

| Service | Role |
|---|---|
| `web` | Gunicorn HTTP server (API, admin, wallet/transaction queries) |
| `default-worker` | Celery worker for default queue |
| `blocks-worker` | Celery worker for block sync (concurrency=1) |
| `vbtc-worker` | Celery worker for vBTC operations (concurrency=1) |
| `runner` | Celery beat scheduler |

---

## Sentry

- **Org:** verifiedx (`https://verifiedx.sentry.io`)
- **Project:** `python-django`

Use `mcp__sentry__*` tools to search issues, get details, analyze root causes. Filter by project `python-django`.

---

## Hard Rules

1. **Never write to mainnet or testnet databases.** The session-level read-only guard is the primary defense. Do not attempt to circumvent it.
2. **Never run migrations from Claude.** Migrations go through the normal deploy pipeline.
3. **Don't commit secrets.** `.env.local` is gitignored. Keep it that way.
4. **Use `./scripts/launch-claude.sh` to start sessions.** It sources the DB URLs that the MCP servers need.

---

## vBTC V2 indexer: rollout checklist (read before any mainnet deploy)

The vBTC V2 indexer (`rbx/vbtc_dispatch.py`, `rbx/vbtc_gates.py`, balance math in `rbx/models.py`) mirrors the node's state apply. Rows indexed by older code are wrong until they are re-derived, so a deploy of indexer changes is not finished until the backfill has run.

1. **Deploy** (push to `main` for mainnet, `testnet` for testnet). Porter's predeploy runs migrations; the workers restart.
2. **Wait for quiescence**: no fresh `ready.` lines in `./scripts/fetch-logs.sh <network> --since 8m` for a few minutes (Porter can roll a second revision after the Action goes green).
3. **Preview the run.** `--dry-run` lists the transactions, the settlement rows the run would write, change or remove, and the ones it would leave because the order inside the block is not stored, all read from the table as it is:
   ```bash
   python3 -c 'import pty,sys; sys.exit(pty.spawn(["porter","app","run","rbx-explorer-<network>","--wait","--","python","manage.py","reprocess_vbtc_v2","--dry-run"]))'
   ```
   `Settlement rows that would change: 0; left as stored: 0` is what a chain that was indexed correctly gives when no transfer shares its block with other activity. Account for every row it names before going on. A row "left as stored" is not checked by the run at all: compare that holder with the node by hand (step 7). The run rebuilds the table as it goes, so it can end on a different row than the preview names: where one settlement feeds the next on the same contract, and where a row of the transfer's block is missing until the run writes it. Steps 4 and 6 are the check on the result.
4. **Snapshot the balances** the API serves, before anything is rewritten:
   ```bash
   ./scripts/vbtc-v2-balances.py snapshot <network> before.json
   ```
5. **Run the backfill once**, on the app, not locally:
   ```bash
   python3 -c 'import pty,sys; sys.exit(pty.spawn(["porter","app","run","rbx-explorer-<network>","--wait","--","python","manage.py","reprocess_vbtc_v2"]))'
   ```
   (`porter app run` needs a pseudo-terminal; macOS `script` fails when stdin is a socket, the Python pty module does not.) It reprocesses types 25-30, the bridge and shield types (34-35, 37-42, after clearing the bridge lock, exit and spent-burn state it rebuilds), the vBTC part of every `Recover()`, and the legacy envelope transactions that touch vBTC V2 contracts, block by block, idempotently. Inside a block it goes in hash order, which is not the chain's, with ownership transfers last so that the rest of the block is back in the table when they are reached. Run it whole: `--type 25` and `--skip-envelopes` replay mints without the transfers that follow them and leave `Nft.owner_address` on the minter. Pause block sync for the run (stop the `blocks-worker`). A full run clears the bridge lock, exit and spent-burn state and rebuilds it inside one transaction holding the bridge advisory lock, so a block synced meanwhile that carries a bridge transaction waits for the whole run; with sync paused nothing waits. A `WARNING block N` line (shown by `--dry-run` too) names bridge transactions of one block that share a lock or a burn; the run takes such a block in the chain's order, read from the node (`get_block`). When the line says `hash order (the node gave none)`, the node did not answer: check that block's holders and locks against the node in step 7, or rerun with the node reachable. Expect one `Found N transaction(s)` line and `Done. Processed: N, Errors: 0`. A clean exit says the transactions were processed, not that the ledger is right; steps 6 and 7 say that.
6. **Read every balance the backfill changed**:
   ```bash
   ./scripts/vbtc-v2-balances.py snapshot <network> after.json
   ./scripts/vbtc-v2-balances.py diff before.json after.json
   ```
   Each line must be a change the deployed code was meant to make. A backfill over a chain that was indexed correctly changes nothing.
7. **Verify against a Core node**, not against Spyglass itself:
   ```bash
   VFX_NODE_TOKEN=<token> ./scripts/vbtc-v2-balances.py node after.json --node http://<node>:<port> --token-env VFX_NODE_TOKEN
   ```
   It compares every holder balance Spyglass lists with the node's `vbtcapi/VBTC/GetVBTCBalance/{address}/{scUID}`. A balance that matched the node before the backfill and does not after it is a defect in the backfill. A holder the backfill dropped is not in `after.json` and is not asked about; step 6 is what shows it. Known owner-formula differences on Core's side are listed in the 2026-09-25 notes (`reviews/remediation-audit-2026-09-25` in the platform-context repo); on mainnet they are the owners of `4bb6f099`, `76c995d5`, `8234b371` and `d11a9ef3`, and holder `RNiQ` on `d11a9ef3`.

**What went wrong on 2026-09-28.** The first mainnet backfill replayed each ownership transfer against the present-day ledger and wrote three settlement rows that handed the former owner's current balance to the new owner (contracts `3de79275`, `6fc51819`, `b8f0d376`). The rows were deleted and the settlement now comes from the ledger as it stood at the transfer (`planned_settlement`, `before=tx`). Anything else that derives a row from the ledger during a replay needs the same cut-off. The order of transactions inside a block is not stored, so when the transfer's block holds other activity on the contract a replay keeps the row that is stored and logs a warning.

**What a replay cannot order.** `sync_block` stamps every transaction with its block's time, so nothing stored says which of two transactions in one block the chain applied first. `VbtcV2Token.has_unordered_activity` names the cases: a row or a request on the contract in the transfer's block, a refund decided in that block or with no time recorded, and a reserve send that unlocked between the block before and the transfer's block. In each a replay, or a second pass over a transfer that already has its row, leaves the settlement as it is stored and logs a warning. `--dry-run` lists it as left when the rows of the block are in the table; when one is missing until the run writes it, the preview names a change the run will not make. Nothing checks such a settlement: compare the holders of that contract with the node by hand. It does not matter whose row it is, because a row stored under the wrong parties is corrected by the same replay and can be reached after the transfer. A completion or a cancellation request does not hold a settlement, because an open request and a completed one settle the same. Neither network holds any of these cases as of 2026-09-29 (59 transfers on mainnet, 2 on testnet).

A block cannot hold two `Transfer()` of one contract: the node checks each against the owner before the block and rejects a block where one sender touches a contract twice (`TransactionValidatorService.cs:981`, `BlockValidatorService.cs:1066`).

A reserve send that a recovery redirected keeps the recovery's address on every later pass (`Recovery.outstanding_transactions`).

Known limits, with what each network holds on 2026-09-29:

- The backfill does not replay callbacks or sales, and of a `Recover()` it replays only the vBTC part (`apply_recovery`: the vaults the reserve owned at the recovery, read from the chain by `VbtcV2Token.owner_before`, go to the recovery address with their settlement, and its vBTC elsewhere is swept there). A run with `--skip-envelopes` or `--type` does not replay recoveries. It resets `Nft.owner_address` to what the mint, the transfers and the recoveries give, so a change a `CallBack()` of a non-vBTC NFT or a `Sale_Complete()` made to it is lost. A sale does not move `VbtcV2Token.owner_address`. No recovery on either network involves a vBTC V2 party (2026-09-29), and every contract's two owner fields agree.
- A request that the indexer before `faae121` marked CANCELLED at the cancel transaction, without a vote, stays CANCELLED through a backfill, because a cancel on a closed request is ignored. Such a row has `cancelled_at` equal to its cancel transaction's time. Mainnet holds no cancelled request; testnet holds one, cancelled by vote.
- `validate_transactions --fix` deletes a block's transactions and re-syncs it. The delete cascades to every ledger row and withdrawal request that points at one of them, including a request from an earlier block whose completion or cancel is in this one. After using it on a block with vBTC V2 activity, run the backfill by this checklist. When a re-synced block holds a bridge transaction, `--fix` rebuilds the bridge lock, exit and spent-burn state from every bridge transaction (`rebuild_bridge_state`). The backfill brings back rows, requests and the vBTC part of a recovery, not what a callback or a FROST signing wrote on them.
- A second pass outside `replaying()` over a transfer with no row settles against the table as it is. No caller does this today. Wrap any new replay in `replaying()`.
- When a transfer is first indexed, a reserve send counts as applied if its unlock time is before the transfer's block time. Core applies a send at the end of the first block stamped after the unlock (`ReserveService.Run`), so a send that unlocked since the block before has not been applied yet. `Recover()` has the same window. From the path-audit rules Core judges a send again when it falls due and refuses one its sender no longer covers; each synced block judges the sends falling due in it (`settle_matured_reserve_sends`, `Transaction.refused_at_maturity`), with the owner of that day (`owner_before`), and a full backfill judges them again block by block inside its replay. A send a recovery redirected is not judged at maturity; the recovery judges it once (`redirect_reserve_sends`), and one its sender does not cover there is taken back, never applied. The holder limit and the attested owner balance of a watched vault are not mirrored (#159). Read from Core's code, not confirmed against a node. No vBTC V2 contract on either network has a reserve send.
- A `Transfer()` from a reserve address records the recipient as pending owner; the owner moves at the end of the first block stamped after the unlock, unless a callback or a `Recover()` of the sender came first (`settle_pending_owners`, `apply_recovery`). A backfill reads both from the chain (`reserve_transfer_undone`). One mainnet contract is owned by a reserve address.
- `Recover()` to an address that already has an `Address` row raises and the whole recovery is skipped.

Storing each transaction's index inside its block at sync would remove the cases a replay cannot order. That is a schema change and its own piece of work.

**Mainnet specifics.** `VBTC_NETWORK` defaults to the mainnet height table whenever `ENVIRONMENT` is not `testnet` (`project/settings/rbx.py`), so mainnet needs no new env var. The escrow gate on mainnet is block 7,296,200 and the multi-transfer gate 7,281,000. The mainnet backfill ran on 2026-09-28 and, once the three settlement rows were removed, left every balance as it was. A deploy that changes how rows are derived needs the backfill again; one that does not, such as the fix to the backfill itself, needs none.

**Testnet specifics.** Testnet restarted from genesis on 2026-10-22 on a Core build that escrows from height 1, records the Bitcoin attestation from block 400 and freezes legacy vaults from 401; `rbx/vbtc_gates.py` follows those heights. The old chain's escrow height (`VBTC_WITHDRAWAL_ESCROW_HEIGHT=927986`) was removed from the testnet Porter app env on 2026-10-23: while it was set, every request on the reset chain counted as unescrowed, so a watched withdrawal was taken off the owner and held back from its requester a second time (VerifiedX-Issues#354). Do not pin it again. To remove an app env variable use `porter env unset --app <app> -v <NAME>`; `porter app update -f` merges the env and keeps a key the file leaves out.

---

## Names (ADNR): rebuild and repair

`process_adnr` (`rbx/tasks.py`) follows Core's `StateData`: a create gives the name to its sender, a transfer moves the sender's name to the recipient and a delete removes the sender's name, whatever the `Name` field says. The owner's `Address` row is linked to a VFX name (`Address.adnr`, what `/api/addresses/adnr/<domain>/` and the SDK's `lookupDomain` read) and is created when the explorer has not seen the address yet. BTC names are never linked.

`sync_adnrs` rebuilds every name and link from the stored ADDRESS transactions in the node's order, in one transaction under a lock on `Address` and `Adnr` (block sync waits for it; reads do not):

1. Deploy and wait for quiescence, as for the vBTC backfill.
2. Snapshot, kept beside the run log: `porter app run rbx-explorer-<network> --wait -- python manage.py sync_adnrs --snapshot > adnr-snapshot-<network>.json` (through the pty wrapper above).
3. Preview: `sync_adnrs --dry-run`. It runs the rebuild, prints each name that would appear, disappear, change owner or change linked rows with the counts, rolls everything back, then resolves every name on the indexer node (`api/V2/ResolveAdnr`, `api/V2/ResolveAddressAdnr`) and prints `NODE-DISAGREES` lines. It exits non-zero when the node did not answer every lookup.
4. Run: `sync_adnrs`. It prints the state it replaced (`SNAPSHOT-BEFORE`), the same report and the node check. A second `--dry-run` must report no change.
5. To put a snapshot back: `sync_adnrs --restore <file>` (or `-` for stdin).

A name registered before V4Height is `label.rbx` on the node and `label.vfx` here (`renamed_adnrs`); the node check accepts either spelling. `resync_balances` deletes every `Address` row and so every link: run `sync_adnrs` after it.
