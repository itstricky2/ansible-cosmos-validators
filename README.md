# Cosmos CometBFT Setup with Horcrux Support

This repository secures cloud provider servers, installs and configures CometBFT based chains for validator, sentry and relayer node types as well as Horcrux using [Ansible](https://docs.ansible.com/ansible/latest/getting_started/index.html).

## Design Philosophy
1. Secure server setup
1. Extendable to most CometBFT-based (Formerly known as Tendermint) chains
1. Support both mainnet and testnet
1. Support horcrux install and node config updates
1. Stable playbooks and roles; Customizable variables
1. Support essential functions (snapshot, state-sync, public RPC/API endpoints) through separate playbooks

## TL/DR
Read [Operations](OPERATIONS.md) before migrating an existing node or using a scheduled job. The examples assume a configured inventory.

```bash
# Install dependencies
ansible-galaxy collection install -r requirements.yml

# Node Setup
ansible-playbook setup.yml -e "target=<mainnet|testnet|horcrux_cluster>" -e "ssh_port=<non_standard_ssh_port>"

# Install/Configure Chain
ansible-playbook main.yml -e "target=<mainnet|testnet>" -e "chain=<chain>"

# Install/Configure Horcrux
ansible-playbook horcrux.yml -e "target=horcrux_cluster"

# Configure Prometheus for Chain
ansible-playbook support_prometheus.yml -e "target=<mainnet|testnet|horcrux_cluster>" -e "chain=<chain>"

# Configure Tenderduty for Chain
ansible-playbook support_tenderduty.yml -e "target=<mainnet|testnet|horcrux_cluster>" -e "chain=<chain>"
```

## Architecture
The example connects two sentries to a three-cosigner [Horcrux](https://github.com/strangelove-ventures/horcrux)
cluster with a threshold of two. Check the actual shard order and threshold before any maintenance.
A three-of-three cluster has no spare signer and cannot use these rolling changes.

## Node Setup
Use an existing SSH administrator with sudo privileges. Setup creates a separate, non-login
runtime account. Read the [migration and recovery notes](OPERATIONS.md) before updating an
existing host. Test on a disposable node first. Setup makes the following changes.

1. Update server: Simply update and upgrade all applications shipped with the OS.
1. Install and configure essential software dependencies
1. Install ufw
1. Install firewall
1. Install fail2ban
1. Install cosmovisor
1. Optionally install node exporter (configurable in inventory)
1. Optionally install promtail (configurable in inventory)
1. Optionally install nginx (configurable in inventory)

### Secure Node

1. Disable the default ssh port of 22 and set up the alternative port.
1. Deny all incoming traffic.
1. Enable firewall to allow the ssh alternative port from the bastion/jumpbox ip.
1. Disable root account access.
1. Disable password authentication.

### Variables
Look at the `sample.inventory.yml` file. You will see an example of how the structure should be to configure your CometBFT clusters:

1. `target`: Required. Whether `mainnet` or `testnet`.
1. `ansible_host`: Required. The IP address of the server(s).
1. `ssh_port`: Required. Alternate ssh port to configure on the server. This can be different per host. By default, it will apply the same port for all servers.
1. `server_hostname` Required. Sets the hostname to this value.
1. `bastion_ip` Required. Bastion/Jumpbox IP to allow ssh access to the server. It can be an address range as well.

Change the file name from sample.inventory.yml to `inventory.yml` and update the values accordingly.

### Run node setup playbook
```bash
# Node Setup
ansible-playbook setup.yml -e "target=<mainnet|testnet|horcrux_cluster>" -e "ssh_port=<non_standard_ssh_port>"
```

## Install/Configure Chain

Choose the host type explicitly. Use `sentry` for nodes connected to Horcrux, `validator` for
local signing, or `relayer` for relayer settings.

### Opinionated Configuration

We have 2 strong opinions about the node configuration:

1. Each chain will have its custom 3-digit port prefix. This is to prevent port collision if you run multiple nodes on the same server. For example, you can configure Babylon with the custom port prefix 109 and Osmosis with 110. It is up to you what port prefix to use.
1. Each type of node will have its setting based on our experience. For example, the main node (validator) has 100/0/<prime number> pruning, sentry node has 1000/100/<prime number> pruning, and relayer has 50000/100/<prime number> pruning. We will force these settings on you unless you fork the code.

### Variables

Look at the `sample.inventory.yml` file. You will see an example of how the structure should be to configure your CometBFT clusters. All these values can be set per mainnet/testnet, host, chain or global.

1. `target`: Required. Whether mainnet or testnet.
1. `ansible_host`: Required. The IP address of the server.
1. `chain`: Required. The chain network name to install/configure (should match file vars/<testnet/mainnet>).
1. `type`: Required. It can be `validator`, `sentry` or `relayer`. Each is opinionated in its configuration settings.
1. `ansible_user`: The sample file assumes `ubuntu`, but feel free to use another username. This user needs sudo privilege.
1. `ansible_port`: The sample file assumes `22`. If you ran the node setup playbook, it should match ssh_port.
1. `ansible_ssh_private_key_file`: Path to ssh key file.
1. `var_file`: It tells the program where to look for the variable file.
1. Set `node_user` to a dedicated, non-administrative user. The sample uses `cosmos` on nodes and `cosigner` on signer hosts.
1. Set `user_dir` to its home. The sample defaults to `/home/{{ node_user }}`.
1. Set `path` so builds can find Go and the runtime account's binaries.

1. `node_name`: This is your node name or moniker for the config.toml file.

There are additional variables under `group_vars/all.yml` for global configuration applied to all chains.

1. `node_exporter_version`: Node exporter version to install.
1. `promtail_version`: Promtail version to install.
1. `go_version`: Go version to install.
1. `cosmovisor_version`: Cosmovisor version to install.
1. `cosmovisor_service_name`: Systemctl prefix for the chain's cosmovisor service.
1. `node_exporter`: Default is `true`. Change it to `false` if you do not want to install node_exporter. If true, enables the prometheus port in config.toml.
1. `promtail`: Default is `false`. Change it to `true` if you want to install promtail.
1. `nginx`: Default is `false`. Change it to `true` if you want to install nginx.
1. `log_monitor`: Enter your monitor server IP if you install promtail.
1. `log_name`: This is the server's name for the promtail service.
1. `pagerduty_key`: This is the PagerDuty key if you use TenderDuty.
1. `enableapi` Default is `false`. Set to `true` if you want to enable the api endpoint. 
1. `enablegrpc`: Default is `false`. Set to `true` if you want to enable the grpc endpoint.
1. `publicrpc`: Default is `false`. Set to `true` if you want to allow the rpc port on the server.
1. `external_address`: IP address to set as an external address in config.toml.

Look at `vars/mainnet|testnet/<chain>.yml` for chain specific variables.

### Run install/configure playbook
```bash
# Install/Configure Chain
ansible-playbook main.yml -e "target=<mainnet|testnet>" -e "chain=<chain>"
```

Use `main.yml` for new nodes. Check the chain profile first. If it sets `bootstrap_snapshot_required`,
supply a current, trusted HTTPS `snapshot_url` or explicitly choose `bootstrap_from_genesis=true`
only if the selected version can sync from genesis. Cosmos Hub testnet requires this choice too.
Verify the snapshot's block height against a trusted RPC before scheduling downtime.
The dYdX, Sphinx and Stable profiles require
a separately sourced `verified_binary_checksum` before downloading. See the
[release evidence and migration steps](OPERATIONS.md#bootstrap-and-release-verification).

### Back up validator keys

The existing-node guard rejects a populated node home. An explicit `reset_node=true`
deletes that home after copying the key files and signing state to `{{ user_dir }}/node_backups`.
These on-host emergency copies can be lost with the server. Keep a separate encrypted backup offline.
Before restoring a key, confirm no other node can sign with it and reconcile the latest signing state.

## Install/Configure Horcrux
This playbook will install Horcrux, a multi-party-computation (MPC) signing service for CometBFT, on the servers defined in inventory.yml under `horcrux_cluster`. 

### Variables

1. `ansible_host`: Required. The IP address of the server.
1. `type`: Should always be set to horcrux.
1. `restart_horcrux`: Defaults to `true`. Only unkeyed signers can stage sentry changes with `false`.
1. `nodes`: priv-val interface listen address for the chain sentry nodes to add to the config.

There are additional variables under `group_vars/all.yml` for global configuration applied to all horcrux cosigner nodes.

1. `horcrux_repo`: Repo URL where the horcrux code resides.
1. `horcrux_version`: Horcrux version to install.
1. `horcrux_cosigner_port`: Defaults to `2222`. Port cosigner nodes listen on.

### Run install/configure playbook
```bash
# Install/Configure Horcrux
ansible-playbook horcrux.yml -e "target=horcrux_cluster"
```

Install without keys first. After manual provisioning, supply the sentries and use
`-e horcrux_bootstrap=true` only for the initial start of inactive keyed signers. The final check
requires the entire cluster. For routine changes omit this flag. The play verifies all peers,
their common leader and the sentry connections before and after each restart.

Existing configuration is retained by default. An explicit `-e horcrux_reset_config=true` builds
a complete staged configuration with existing and requested sentries. Use
`support_horcrux_config.yml` to add sentries without resetting the cluster. See
[signer prerequisites](OPERATIONS.md#signers) for group names, shard order and listener opt-in.

## Configure Prometheus for Chain
This playbook will configure a new prometheus target with info from the chain.yml on the servers defined in inventory.yml under `telemetry`. 

### Variables

1. `target`: Required. Whether mainnet or testnet.
1. `chain`: Required. The chain network name to install/configure (should match file vars/<testnet/mainnet>).
1. `var_file`: It tells the program where to look for the variable file.
1. `cosmos_prom_file`: It tells the program the filename of the prometheus targets for the chains.

### Run install/configure playbook
```bash
# Configure Prometheus for Chain
ansible-playbook support_prometheus.yml -e "target=<mainnet|testnet>" -e "chain=<chain>"
```

## Configure Tenderduty for Chain
This playbook will configure a new Tenderduty chain with info from the chain.yml on the servers defined in inventory.yml under `telemetry`. 

### Variables

1. `target`: Required. Whether mainnet or testnet.
1. `chain`: Required. The chain network name to install/configure (should match file vars/<testnet/mainnet>).
1. `var_file`: It tells the program where to look for the variable file.
1. `tender_config_file`: It tells the program the filename of the prometheus targets for the chains.
1. `tender_url`: It tells the program the url for to check for liveness and health after editing the tender_config_file.

### Run install/configure playbook
```bash
# Configure Tenderduty for Chain
ansible-playbook support_tenderduty.yml -e "target=<mainnet|testnet>" -e "chain=<chain>"
```

### Manual Steps
- Horcrux uses secp256k1 keys to encrypt (ECIES) and sign (ECDSA) cosigner-to-cosigner p2p communication. This is done by encrypting the payloads that are sent over GRPC between cosigners. Due to security reasons, this step must be done manually, and the key files should be copied to each cosigner accordingly after running the following command:
```bash
horcrux create-ecies-shards --shards 3
```
- Horcrux uses threshold Ed25519 cryptography to sign a block payload on the cosigners and combine the resulting signatures to produce a signature that can be validated against your validator's Ed25519 public key. On your local machine which contains your full `priv_validator_key.json` key file(s), run the following command and copy the files to each cosigner accordingly:
```bash
horcrux create-ed25519-shards --chain-id <chain> --key-file /path/to/priv_validator_key.json --threshold 2 --shards 3
```
- To avoid double-signing issues, manually supply signer state data to each cosigner.

For more information, refer to the [documentation](https://github.com/strangelove-ventures/horcrux/blob/main/docs/migrating.md).


## Chain Upgrades

### Single node — `upgrade.yml`

```bash
ansible-playbook upgrade.yml -e "target=<host-or-group>" -e "chain=<chain>"
```

Both upgrade plays verify the exact daemon version. Use `daemon_version_expected` if the
reported version differs from the download or Git tag `node_version`. Only a leading `v` and
surrounding whitespace are normalized. Fleet planning separately protects newer versions.

### Fleet upgrades

```bash
ansible-playbook upgrade_fleet.yml -e chain=cosmos -e dry_run=true
ansible-playbook upgrade_fleet.yml -e chain=cosmos -e target=mainnet
ansible-playbook upgrade_fleet.yml -e chain=<chain> -e late=true -e dry_run=true
```

Use Cosmos SDK chains managed by Cosmovisor. Each host needs its own `network` in inventory.
**Never override `network` on the command line.** The default groups are mainnet, testnet,
relayer, archive and snapshot. A missing profile is reported. An invalid profile fails the run.
Verify all exclusions and the canary in the plan before confirming. `auto_confirm=true` skips
the prompt. Each change runs on one host at a time.

| Intent | Profile or flag | Behavior |
| --- | --- | --- |
| Stage | `upgrade_mode: stage`, default with an `upgrade_folder` | Place and verify an inactive binary. Cosmovisor switches at the halt height. |
| Hotfix | `upgrade_mode: hotfix`, default without an `upgrade_folder` | Verify the active path, keep a binary backup, replace it and restart. An explicit folder must be active. |
| Late recovery | `-e late=true` for a staged release only | Check the halt name and positive height, genesis and symlink. Stage if needed. Stop, write the marker, switch and start. |

For a late upgrade, `upgrade_name` defaults to `upgrade_folder`. A previous switch requires
a matching marker and a healthy live application before the play proceeds. If a start failed,
inspect the failure and reconcile the service and marker on that host before retrying. After
activation, the service must be active, the chain and ABCI version must match, and blocks must
advance with catch-up complete. Defaults are 180 seconds for `rpc_wait_timeout` and 900 seconds
for `catch_up_timeout`. See [recovery notes](OPERATIONS.md) before attempting a rollback.

## OS Patching — `patch_node.yml`

```bash
ansible-playbook patch_node.yml -e target=<host|group> -e dry_run=true   # report pending updates only
ansible-playbook patch_node.yml -e target=<host|group>
ansible-playbook patch_node.yml -e target=<host|group> -e reboot=false
```

Applies apt updates within the host's current Ubuntu release (never `do-release-upgrade`; the
release codename is asserted unchanged). Play 1 reports pending updates per host and asks for one
confirmation. Play 2 patches one host at a time, stops at the first failure, reboots only
where `/var/run/reboot-required` exists, then verifies every watched service (`cosmovisor-*`,
horcrux, tenderduty, price feeder, node_exporter, promtail, nginx, alertmanager, prometheus) that
was running beforehand is active again and still active after `settle_seconds`, then waits for each
chain's RPC (port read from its `config.toml`) to report `catching_up: false` before the next host.
It also records a baseline before patching and, after the reboot, fails if anything that was healthy
before is not: ufw active, clock NTP-synchronised, no newly failed systemd units, and each chain that
had peers has peers again.
Bastion hosts are skipped unless `-e include_bastion=true` (it is usually the controller). A host
with a watched service running but not enabled fails before patching, since it would not come back.

Signer hosts also run the same cluster checks as the Horcrux play before apt and after the reboot.
Operator controls include `dry_run`, `auto_confirm`, `reboot` (default `true`),
`apt_upgrade` (default `dist`, use `yes` for a plain upgrade), `autoremove` (default
`false`), `reboot_timeout` (default `900`), `settle_seconds` (default `60`),
`catch_up_timeout` (default `900`), `include_bastion` (default `false`),
`patch_watch_services_regex`.

## Playbooks

| Playbook                       | Description                                                                                      |
| ------------------------------ | ------------------------------------------------------------------------------------------------ |
| `main.yml`| The main playbook to set up a node |
| `upgrade.yml` | Upgrade a single node / group to `node_version` (stage for cosmovisor or restart) |
| `upgrade_fleet.yml` | Stage releases, activate hotfixes or recover a late upgrade |
| `patch_node.yml` | OS patch upgrade (apt, same release) with rolling reboot and service verification |
| `node_alertmanager.yml` | Installs and configures alert manager |
| `support_install_tenderduty.yml` | Install the legacy Tenderduty service under the runtime account |
| `setup.yml`| Secure the server with ssh config changes and firewall rules, and install dependencies |
| `support_backup_node.yml` | Install snapshot, state sync and resync jobs, plus optional genesis publication |
| `support_snapshot.yml` | Install snapshot script and a cron job |
| `support_state_sync.yml` | Install state-sync script |
| `support_resync.yml` | Install weekly scheduled state-sync and recovery script |
| `support_genesis.yml` | Install a script to upload genesis |
| `support_prune.yml` | Install a script to prune using cosmprund |
| `support_public_endpoints.yml` | Set up Nginx reverse proxy for public RPC/API |
| `support_seed.yml` | Install seed node with Tenderseed. You need a node_key.json.j2 file so the node_id is consistent |
| `support_price_feeder.yml` | Install price feeders for selected chains (such Umee, Kujira, etc.) |
| `support_scripts.yml` | Install interactive wallet helpers for a separate operator |
| `support_sync_snapshot.yml` | Sync node from a snapshot |
| `support_remove_node.yml` | Remove a node and clean up |
| `support_update_min_gas.yml` | Update minimum gas price |
| `horcrux.yml` | Install horcrux cluster |
| `support_horcrux_config.yml` | Add additional nodes to the horcrux config |
| `support_chain_horcrux` | Updates priv_validator_laddr with horcrux port |
| `support_bastion_firewall` | Allow additional IPs to connect to bastion |
| `support_prometheus` | Configure Prometheus with a given chain |
| `support_tenderduty` | Configure Tenderduty with a given chain |
| `support_cosmos_watcher` | Adds given chain to cosmos_watcher monitoring and integrates with prometheus |


### Selected playbook Usage Example

##### support_seed

```bash
ansible-playbook support_seed.yml -e "target=<mainnet|testnet>" -e "chain=<chain>" -e "seed=190c4496f3b46d339306182fe6a507d5487eacb5@65.108.131.174:36656"
```

##### support_scripts

```bash
ansible-playbook support_scripts.yml -e "target=<mainnet|testnet>"
```

Currently, we have 4 supported scripts. Their usage is documented below using Juno as example:

```bash
./scripts/bank_balances/juno.sh
./scripts/bank_send/juno.sh ADDRESS 1000000ujuno
./scripts/distribution_withdrawal/juno.sh
./scripts/gov_vote/juno.sh 1 yes
```

##### support_horcrux_config

```bash
ansible-playbook support_horcrux_config.yml
```

## Contribute

We believe we can always improve so feel free to fork this repo and create a PR with your changes so other people can also benefit from them.

## Acknowledgement

This could not have been possible without the help of the people listed below. **Thank you very much for providing this framework and creating an environment of collaboration while promoting automation, reliability, and security:**

- [Polkachu]("https://polkachu.com/")
- [Strangelove Labs Inc.]("https://strange.love/)

## Known Issues

Because this repo tries to accommodate as many Tendermint-based chains as possible, it cannot adapt to all edge cases. Here are some known issues and how to resolve them.

| Chain            | Issue                                                    | Solution                                                                             |
| ---------------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| Axelar           | Some extra lines at the end of app.toml                  | Delete extra lines and adjust some settings these extra lines are supposed to change |
| Canto            | genesis file needs to be unwrapped from .result.genesis  | Unwrap genesis with jq command                                                       |
| Injective        | Some extra lines at the end of app.toml                  | Delete extra lines and adjust some settings these extra lines are supposed to change |
| Kichain          | Some extra lines at the end of app.toml                  | Delete extra lines and adjust some settings these extra lines are supposed to change |
| Celestia testnet | inconsistent config.toml file variable naming convention | Manually adjust config.toml file                                                     |
