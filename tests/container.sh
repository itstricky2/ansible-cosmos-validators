#!/bin/bash
# Test the committed tree. No host directories, credentials, SSH or external network at runtime.
set -euo pipefail
cd "$(dirname "$0")/.."
version=${1:-24.04}
case "$version" in
    22.04) core=2.17.14 ;;
    24.04) core=2.19.9 ;;
    *) echo 'Choose Ubuntu 22.04 or 24.04' >&2; exit 2 ;;
esac
image="cosmos-tests:$version"
docker build --build-arg VERSION="$version" --build-arg CORE="$core" -t "$image" - < tests/Dockerfile
for suite in unit fleet stage hotfix late helpers download bootstrap migration support origin signers patch; do
    echo "Running $suite on $version"
    git archive HEAD -- . ':(exclude)local' ':(exclude)inventory.yml' |
        docker run --rm --network=none -i -e COSMOS_TEST_CONTAINER=1 "$image" \
        bash -ec 'tar -xf -
            if [[ "$1" == unit ]]; then
                tests/run.sh
            else
                python3 tests/integration/run.py "$1"
            fi' bash "$suite"
done
