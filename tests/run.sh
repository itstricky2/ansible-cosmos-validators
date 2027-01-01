#!/bin/bash
# The inventory uses a deliberately nonexistent connection plugin.
set -euo pipefail
cd "$(dirname "$0")/.."
export ANSIBLE_CONFIG="$PWD/tests/ansible.cfg" ANSIBLE_INVENTORY="$PWD/tests/hosts.yml"
export ANSIBLE_ROLES_PATH="$PWD/roles" ANSIBLE_FILTER_PLUGINS="$PWD/filter_plugins"
export ANSIBLE_NOCOLOR=1
command -v lz4 >/dev/null
python3 -m unittest discover -s tests -v
count=0
for play in ./*.yml; do
    case "$play" in
        ./requirements.yml|./sample.inventory.yml|./inventory.yml) continue ;;
        ./horcrux.yml|./support_horcrux_config.yml) group=horcrux_cluster ;;
        *) group=mainnet ;;
    esac
    ansible-playbook -i "$ANSIBLE_INVENTORY" --syntax-check "$play" \
        -e "target=$group chain=cosmos var_file=vars/mainnet/cosmos.yml"
    count=$((count+1))
done
echo "$count playbooks passed syntax checks"
