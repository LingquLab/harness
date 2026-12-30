#!/usr/bin/env bash
set -euo pipefail

if [[ $# -gt 0 ]]; then
    echo "Usage: ./install-wiki.sh" >&2
    exit 2
fi

for tool in npm npx; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "$tool was not found in PATH. Install Node.js before running install-wiki.sh." >&2
        exit 127
    fi
done

if command -v pip >/dev/null 2>&1; then
    pip_cmd=(pip)
elif command -v py >/dev/null 2>&1; then
    pip_cmd=(py -3 -m pip)
elif command -v python >/dev/null 2>&1; then
    pip_cmd=(python -m pip)
elif command -v python3 >/dev/null 2>&1; then
    pip_cmd=(python3 -m pip)
else
    echo "pip / Python 3 was not found in PATH." >&2
    exit 127
fi

npm config set registry http://mirrors.tools.huawei.com/npm/
"${pip_cmd[@]}" config set global.index-url http://mirrors.tools.huawei.com/pypi/simple
"${pip_cmd[@]}" config set global.trusted-host mirrors.tools.huawei.com

npm install @aimarket/agentcenter -g --@aimarket:registry=https://cmc.centralrepo.rnd.huawei.com/artifactory/api/npm/product_npm/ --strict-ssl=false

npm config set @aimarket:registry=https://cmc.centralrepo.rnd.huawei.com/artifactory/api/npm/product_npm/ strict-ssl=false

npx @aimarket/agentcenter cli add wiki-cli@1.1.5
