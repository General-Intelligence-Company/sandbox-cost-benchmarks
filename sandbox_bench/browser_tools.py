"""Pinned preparation for the local dev/browser cost experiment."""

import base64
import hashlib
import io
import json
from pathlib import Path
import shlex
import tarfile

from .runner import assets
NODE_VERSION = "24.22.3"
NODE_SHA256 = "4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb"
AGENT_BROWSER_VERSION = "0.44.0"
CHROME_VERSION = "158.0.8127.88"


def archive():
    files = {name: (assets() / name).read_bytes() for name in (
        "browser_workload.py", "cost_telemetry.py", "browser-app.bundle")}
    files["record_resource_usage.py"] = b"from cost_telemetry import main\nmain()\n"
    files["prepared.sha256"] = "".join(hashlib.sha256(data).hexdigest() + "  " + name + "\n"
                                     for name, data in files.items()).encode()
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def installation():
    payload = base64.b64encode(archive()).decode()
    script = r'''set -euo pipefail
test "$(uname -m)" = x86_64
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends ca-certificates curl xz-utils git python3 unzip
mkdir -p /opt/bench /workspace /var/log/bench /opt/browser-node /opt/browser-tools
printf %s PAYLOAD | base64 -d | tar xzf - -C /opt/bench
curl --fail --location --silent --show-error https://nodejs.org/dist/vNODE/node-vNODE-linux-x64.tar.xz -o /tmp/bench-node.tar.xz
printf 'NODESHA  /tmp/bench-node.tar.xz\n' | sha256sum -c -
tar xf /tmp/bench-node.tar.xz --strip-components=1 -C /opt/browser-node
rm /tmp/bench-node.tar.xz
export PATH=/opt/browser-node/bin:$PATH
npm install --prefix /opt/browser-tools --no-audit --no-fund agent-browser@ABVERSION
/opt/browser-tools/node_modules/.bin/agent-browser install --with-deps
git clone /opt/bench/browser-app.bundle /workspace/browser-app
cd /workspace/browser-app
npm ci --no-audit --no-fund
python3 - <<'PYCONFIG'
from pathlib import Path
import hashlib, json, subprocess
candidates=list(Path('/root/.agent-browser/browsers/chrome-CHROMEVERSION').rglob('chrome'))
assert len(candidates)==1, candidates
chrome=candidates[0]
version=subprocess.check_output([str(chrome),'--version'],text=True).strip()
assert 'CHROMEVERSION' in version, version
config={'executablePath':str(chrome),'profile':'/workspace/browser-profile',
        'args':'--no-sandbox,--disable-dev-shm-usage','json':True,'idleTimeout':'1h'}
Path('/opt/bench/agent-browser.json').write_text(json.dumps(config))
receipt={'node':subprocess.check_output(['node','--version'],text=True).strip(),
         'npm':subprocess.check_output(['npm','--version'],text=True).strip(),
         'agent_browser':subprocess.check_output(['/opt/browser-tools/node_modules/.bin/agent-browser','--version'],text=True).strip(),
         'chrome':version,'chrome_sha256':hashlib.sha256(chrome.read_bytes()).hexdigest(),
         'repository_commit':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
         'lock_sha256':hashlib.sha256(Path('package-lock.json').read_bytes()).hexdigest()}
Path('/opt/bench/browser-prepared.json').write_text(json.dumps(receipt,indent=2))
PYCONFIG
python3 /opt/bench/browser_workload.py --check-prepared > /opt/bench/browser-preparation-check.json
git restore src/appearance.json
test -z "$(git status --porcelain --untracked-files=no)"
rm -rf /workspace/browser-profile /workspace/bench-evidence /workspace/browser-app/node_modules/.vite
mkdir -p /workspace/bench-evidence
cd /opt/bench
sha256sum -c prepared.sha256
cat browser-prepared.json
'''
    script = (script.replace("PAYLOAD", shlex.quote(payload)).replace("NODESHA", NODE_SHA256)
              .replace("ABVERSION", AGENT_BROWSER_VERSION).replace("CHROMEVERSION", CHROME_VERSION)
              .replace("NODE", NODE_VERSION))
    return "$(command -v sudo || true) bash -c " + shlex.quote(script)
