# Validator maintenance and rollout guide

## Before upgrading an existing installation

These plays change the service identity, maintenance commands and bootstrap inputs. They do
not migrate an existing node automatically. Test on a disposable non-signing host, review the
fleet dry run, then start with a single canary.

1. Record the current unit, node home, chain ID, active binary, service account, RPC port
   and cron entries. Check free space for the download, unpacked data, retained database
   and a working copy for recovery. Keep an independent encrypted backup offline.
2. Use a dedicated non-login `node_user` with its own group and a private `user_dir`.
   Keep SSH administration, wallet access and broad sudo rights away from this account.
   The sample uses separate node and signer users. Install `acl` on existing hosts to allow
   Ansible to switch users safely. Setup handles this on new hosts.
3. During a planned outage, disable old cron entries and stop the old writer. Reconcile
   the latest signing state before changing homes or service users. Migrate only the
   required daemon files and state under the new identity. Check ownership, unit paths,
   environment and sudo policy. Keep the former service disabled throughout. Never start
   a second signer with the same identity. Resolve legacy `data-old`, `data-copy` and
   home-level signing state offline before enabling the new tools.
4. Reinstall the maintenance roles for each service. Verify the new systemd drop-in,
   unit-specific sudoers rule and service user's cron entries. Retire old wallet scripts,
   copies and logs under the previous account. Rotate credentials previously embedded in
   those scripts. Confirm ownership of the new unit and successful block progress before
   proceeding to the next host.

### What the migration checks cover

* Set `node_user` explicitly in inventory for every managed node and signer. The
  sample defines it in `all.vars` and overrides it for the signer group. Check the
  effective account and `custom_start_params` for each host before migration. Keep
  those choices out of playbook `group_vars/all.yml`, which takes precedence over
  inventory-wide settings. Avoid printing the full resolved inventory.
* Set `user_dir` to the account's exact passwd home. Use a real directory owned by
  `node_user` and its matching group, mode `0700`, with a non-login shell. Setup
  refuses to convert existing login accounts or take over an unrelated home. Check
  for privileged groups and review the full sudo policy. The play tests for permission
  to run a root shell. It cannot identify every equivalent grant.
* Update the existing service in place while it is stopped. Compare `User`, `Group`,
  `ExecStart`, `--home`, `DAEMON_HOME` and `DAEMON_NAME` with the unit templates.
  Run `systemctl daemon-reload` after edits. The checks require the explicit paths in
  these templates and reject external environment files or unset overrides on the
  validator and signer units. They also check the running process owner when present.
  Reset and removal require a managed unit under /etc/systemd/system. Both disable
  and stop the unit and verify it is inactive with no main PID before copying state.
  A failed reset can leave the service disabled. Reconcile the stored state and
  inspect the unit before any manual restart or re-enablement.
  Keep the existing validator database and keys together. Never use `reset_node` to
  move accounts. If a prior checkpoint exists, reconcile changes to signer file
  identity offline before installing the new jobs.
* The guard checks for the old snapshot and resync jobs under the configured SSH
  account. Separately check any **former** SSH users, root, system crontabs and
  timers. Never leave two schedules managing the same home. Keep the service user's
  rclone credentials separate from any operator account.
* Review Tenderseed, Tenderduty and price feeder identities before changing their
  units. The legacy Tenderduty install reads a root-only environment file but still
  passes arguments to its CLI. Restrict process visibility and rotate old credentials.
  ReStake expects an operator-supplied `restake.json` template and an existing
  checkout in `wallet_home`. Wallet data must remain outside the service home.

## Bootstrap and release verification

Set `network` to `mainnet` or `testnet` on every node, including archive and snapshot
hosts. A host alias or group selects machines independently of the profile path.
`vars/testnet/gno.yml` remains reference-only. Its daemon does not use this Cosmovisor flow.

Profiles with unavailable, stale or incompatible snapshots set `bootstrap_snapshot_required: true`.
Provide a trusted HTTPS `snapshot_url` for the exact chain and release. Pin a fixed object
with `snapshot_checksum` in `sha256:<digest>` format when possible. A rolling URL may
change between requests. The play downloads once outside the node directory and validates
the full archive before an explicit reset. The free space check counts unpacked file
sizes plus a 128 MiB reserve without assuming that deleting the old data will free space.
Allow extra room for filesystem overhead. Archive layout cannot establish the network,
height or application compatibility. If the release supports a full sync from genesis,
explicitly set `bootstrap_from_genesis=true` instead. Never use that option to skip a
required chain migration. Keep expiring URLs and credentials out of tracked files and
command history.

For Cosmos Hub testnet, choose a snapshot explicitly. A January 1, 2027 download
of the rolling object passed the archive checks but its database ended at
[block 20,076,701](https://cosmoshub-testnet.rpc.kjnodes.com/block?height=20076701)
from December 1, 2026. The provider’s RPC was more than 420,000 blocks ahead.
Before stopping a node, compare the actual database height and block hash with a
trusted [chain endpoint](https://cosmoshub-testnet.rpc.kjnodes.com/status), confirm
the required binary and intervening upgrades, and check that peers can serve the
missing blocks within the maintenance window. HTTP timestamps only date the object.
Test a restore on a non-signing replica first.

All prebuilt downloads require a SHA-256 pin. Initialization fetches and checks the
artifact even if a binary with the expected version is already present. Three profiles
also set `binary_checksum_measured: true`. Their pins match observed downloads. An
independent publisher SHA-256 or signed attestation was unavailable during review.

| Profile | Evidence and deployment limit |
| --- | --- |
| [dYdX protocol/v8.0.7](https://github.com/dydxprotocol/v4-chain/releases/tag/protocol%2Fv8.0.7) | The executable identifies the [release commit](https://github.com/dydxprotocol/v4-chain/commit/637511dbc92cd0f3ed295bc1097fa7636d4e124d). The pin covers the compressed archive. |
| [Sphinx v0.0.9](https://github.com/sphx-dev/infra-chain/releases/tag/v0.0.9) | The attached executable identifies `0.0.1-174-ga675e1c` and reports `vcs.modified=true`. Obtain confirmation for that specific build. |
| [Stable testnet v1.8.0-rc0](https://github.com/stablelabs/dev-docs/blob/358f0d7515326b7c78fbb199762fed16fd71918a/docs/pages/en/reference/testnet-version-history.mdx#L24-L30) | The embedded commit starts with `4cc6813`. The rc1 handler belongs to a later upgrade. The rolling snapshot follows newer releases and failed archive validation. Use compatible historical state or review a current release first. |

For these three, obtain the **exact asset** digest independently from a trusted publisher
channel. Supply that value as `verified_binary_checksum` in `sha256:<digest>` format for
the selected release. Never copy the observation into the verification field. Ansible
checks equality before downloading and checks the downloaded bytes. For measured
archives, `binary_member_checksum` identifies the exact extracted executable. Late
planning and activation also check the measured executable before invoking its version
command. Recheck the member digest when changing either archive. The operator is
responsible for the independent source. Leave the release on hold if evidence is missing
or disagrees. Recheck the archive member, daemon version and upgrade plan when changing tags.
A missing or ambiguous live ABCI application version blocks hotfixes.

The Celestia profile targets [Mainnet Beta](https://docs.celestia.org/operate/networks/mainnet-beta/)
and restricts in-place patching to app major 11. Its file checksum covers the exact JSON at
the pinned network commit. The [genesis block hash](https://github.com/celestiaorg/celestia-node/blob/v0.36.2/nodebuilder/p2p/genesis.go)
identifies the block. Follow upstream validator requirements including Fibre separately.
The play does not provision that infrastructure.

## Recovery and scheduled jobs

* `support_resync.yml` installs the helper, recovery command and a Monday 03:17 job in
  the host's cron time zone. Override `resync_hour` and `resync_minute` if needed.
  Supply `state_sync_rpc_servers` as a list of two HTTPS base URLs operated independently.
  Distinct hostnames alone cannot establish independent ownership. Both must be synced to
  the right chain and agree on the block hash at the lower height minus 2,000.
* `support_snapshot.yml` expects `{{ user_dir }}/go/bin/cosmprund`. Its help must list
  `prune` and `db-info`. The latter must accept the stopped data directory and return
  JSON with a positive `last_block_height`. Check compatibility on a disposable database.
  Builds such as [Notional](https://github.com/notional-labs/cosmprund/blob/687907086f39741f7a30af0380ea3d7befa65f7d/cmd/root.go#L75-L78)
  and [01builders](https://github.com/01builders/cosmprund/blob/8f6e42af6cbfc9edb858ec92400a72ddaec8d5f6/cmd/root.go#L30)
  offer pruning alone. The standalone prune job does not require height reporting.
* Configure the named rclone remote under the runtime user's own home. The default
  `snapshot_endpoint` is `cf-r2:snapshots`. The job appends `/<network>/<chain>`
  and uses `/<network>/wasm/<chain>` for Wasm copies. Prepare the network prefix
  and grant scoped list, read and write access. Scheduling checks the remote name
  with a clean cron environment. Each run lists the network prefix before downtime.
  This cannot establish write access. Test a publication with a disposable prefix.
* Snapshots default to 00:00 and 12:00 unless overridden. `support_backup_node.yml`
  checks snapshot prerequisites before scheduling either job. Optional genesis publication
  requires a separate HTTPS `genesis_endpoint`, AWS CLI and `snapshot_profile`.
* `support_sync_snapshot.yml` stages an LZ4 tar with nonempty `data/application.db`.
  Set `wasm: inside` for `data/wasm` or `wasm: outside` for `wasm` beside `data`.
  The local signing record takes precedence. WasmVM creates a [process lock](https://github.com/CosmWasm/wasmvm/blob/v2.3.7/internal/api/lib.go#L53-L65)
  and [runtime directories](https://github.com/CosmWasm/cosmwasm/blob/v2.3.7/packages/vm/src/cache.rs#L151-L159)
  even on a node with no stored contracts. A lock, cache or empty directory cannot
  satisfy a profile that requires Wasm. The restore checks for local contract files
  before and after stopping the daemon. If new state appears during shutdown and
  the archive lacks it, keep the node stopped and reconcile the state offline.
  The publisher verifies versioned objects before updating aliases and
  writes the full archive SHA-256 in `metadata.txt` last. Use the versioned filename
  with its digest. Monitor failed jobs and set a storage retention policy.
* Pruning or height validation failures leave the startup guard in place. If only
  packaging fails after successful pruning and height validation, the job checks signing
  state and restarts the service before propagating the error. Uploads run after restart.
* All local maintenance commands use a nonblocking lock under the node home's
  `.maintenance` directory. If a job collides, the second one exits without touching
  the service. Prune, resync and snapshot jobs require an active, enabled unit. They
  cannot enable a retired node. An explicit restore or recovery starts the service
  after validation and leaves its boot policy alone. Only a successful new installation
  enables the unit automatically. Avoid overlapping playbook runs, manual changes and cron.
  Schedule lengthy first restores outside production signing windows.

### If maintenance stops

Keep the service stopped and preserve the entire node home. Inspect the unit journal,
`.maintenance/blocked`, `pending`, `last`, `checkpoint.json` and the referenced backup
directories **locally**. Treat signing state and all backups as sensitive. The systemd
condition blocks startup while data is being exchanged. A missing, regressed or conflicting
signing record, unexpected signer metadata or an incomplete swap requires offline
reconciliation. Never clear the guard just to make the service start.

If the previous database is complete and both signing state and identity have been
verified, the installed `{{ user_dir }}/state_sync/resync/{{ chain }}_recover.sh` can restore
it as the runtime user. It stages a copy, retains newer signing state and requires the right
chain, synchronized block progress and an active service. A failed attempt leaves its
rollback source in place. `maintenance_timeout` defaults to 1,800 seconds. For an ambiguous
or interrupted rename, preserve all copies and have the validator operator reconcile
the latest signing record and configuration offline before any restart.

For an interrupted upgrade, check the canonical active path, halt record, applied marker,
service journal and live version. Never downgrade a migrated database by changing the
symlink alone. Restore the previous binary and data only if the chain's rollback procedure
permits it and the latest signing state is preserved. Reverting this code does not undo
on-host changes.

## Signers

Use one unambiguous inventory group beginning with `horcrux`, or set
`horcrux_cosigners` explicitly in shard order. Provide a distinct `ansible_host` per
signer, the actual `horcrux_threshold` and a spare signer. Require Python 3, PyYAML,
`ss` and a working Horcrux `leader` command on all peers. Check the configured
`nodes` list before a reset. Prepare new sentries first. The play verifies established
connections from the service PID and agreement on a live leader. It cannot prove that a
real signature was produced. Monitor chain participation during the rollout.

`support_chain_horcrux.yml` requires per-host `enable_priv_validator_laddr: true`.
Restrict the listener to signer IPs at the firewall. False, a string false and a missing
value all leave the host alone. An unchanged configuration does not trigger a restart.

## Wallets and public endpoints

The wallet helpers run interactively as `wallet_user` (defaults to the SSH operator).
Supply `wallet_home`, an independently installed `wallet_cli`, the key alias `wallet_key`
and a protected CLI keyring. Configure the operator's chain ID and RPC endpoint.
Remove any old `wallet_secret` setting. Helpers require a terminal, prompt through the
CLI and leave transaction confirmation with the operator.

For `skip` and `skip_extra`, provision `origin_certificate` and `origin_certificate_key`
on the host before running the endpoint play. Cover both RPC and API names and keep the
root-owned key at mode 0400 or 0600. Use the standard Ubuntu nginx package with rate
limiting and real IP support. The play checks names and expiration, runs `nginx -t`
and reloads only a valid configuration. Port 80 closes protected requests. Confirm the
certificate chain and [Full (strict)](https://developers.cloudflare.com/ssl/origin-configuration/ssl-modes/full-strict/)
at the edge. Enforce HTTPS for clients and restrict direct origin access. The play
does not change zone-wide TLS settings or rotate an existing password file.

## Tests

Run `tests/container.sh 22.04` and `tests/container.sh 24.04` from a committed checkout.
The build downloads packages. Each test run uses an isolated container without host
mounts or external network access. The suite uses synthetic state, simulated service
changes and local HTTP servers. It exercises Ansible, cron, nginx, LZ4, tar and socket
ownership. It never deploys a validator or contacts a fleet. Review on a disposable
non-signing node before using a real service manager, chain binary or object store.
