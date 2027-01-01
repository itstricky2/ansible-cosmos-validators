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

## Bootstrap and release verification

Set `network` to `mainnet` or `testnet` on every node, including archive and snapshot
hosts. A host alias or group selects machines independently of the profile path.
`vars/testnet/gno.yml` remains reference-only. Its daemon does not use this Cosmovisor flow.

Profiles with unavailable or invalid default snapshots set `bootstrap_snapshot_required: true`.
Provide a trusted HTTPS `snapshot_url` for the correct chain and, when available, a
`snapshot_checksum` in Ansible's `sha256:<digest>` format. A successful HEAD request checks
availability only. If the release supports a full sync from genesis, explicitly set
`bootstrap_from_genesis=true` instead. Never use that option to skip a required chain migration.
Keep expiring URLs and credentials out of tracked files and command history.

All prebuilt downloads require a SHA-256 pin. For dYdX, Sphinx and Stable the pins are
measurements of the release assets downloaded over HTTPS. Independently verify these with
the publisher before authorizing a production rollout. Recheck the archive member and
reported daemon version when updating any tag. A binary mismatch blocks initialization
or placement. A missing or ambiguous live ABCI application version blocks hotfixes.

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
* `support_snapshot.yml` requires a compatible `cosmprund` under `{{ user_dir }}/go/bin`.
  Configure the runtime user's rclone remote and `snapshot_endpoint` before enabling it.
  Snapshots default to 00:00 and 12:00 unless the profile overrides them.
  `support_backup_node.yml` installs both sets of jobs. Genesis publication is optional
  and needs a separate HTTPS `genesis_endpoint`, AWS CLI and `snapshot_profile`.
* `support_sync_snapshot.yml` downloads and unpacks an LZ4 tar into a private stage.
  The layout must contain nonempty `data/application.db` data and the configured wasm
  directories. The local signing state takes precedence over archive contents. The
  publisher verifies versioned objects before updating aliases and metadata. Monitor
  retained failed jobs and apply a storage retention policy to old remote versions.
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
