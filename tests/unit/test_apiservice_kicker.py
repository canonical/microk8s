import os
import subprocess
from pathlib import Path

import pytest

KICKER = Path(__file__).parents[2] / "microk8s-resources" / "wrappers" / "apiservice-kicker"

FAKE_UTILS = """
use_snap_env() { :; }
get_microk8s_or_cis_group() { echo microk8s; }
produce_certs() { echo "$CERTS_MODIFIED"; }
ensure_server_ca() { echo 0; }
remove_all_containers() { :; }
kill_all_container_shims() { :; }
start_all_containers() { echo "start_all_containers" >> "$CALLS"; }
"""

FAKE_SNAPCTL = """#!/bin/bash
if [ "$1" = "services" ]; then
  echo "Service                    Startup  Current  Notes"
  echo "microk8s.daemon-kubelite   enabled  active   -"
  exit 0
fi
echo "$*" >> "$CALLS"
[ "$*" != "$FAILING_CALL" ]
"""

# The kicker loops forever. Let it run once, then fail so that "set -e" ends it.
FAKE_SLEEP = """#!/bin/bash
[ ! -e "$CALLS.slept" ] && touch "$CALLS.slept"
"""


def write_executable(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o755)


def run_kicker(tmp_path, certs_modified="1", failing_call=""):
    snap = tmp_path / "snap"
    fakes = tmp_path / "fakes"
    calls = tmp_path / "calls"
    calls.touch()
    write_executable(snap / "actions" / "common" / "utils.sh", FAKE_UTILS)
    write_executable(snap / "usr" / "bin" / "python3", "#!/bin/bash\n")
    write_executable(snap / "kubectl", "#!/bin/bash\n")
    write_executable(fakes / "snapctl", FAKE_SNAPCTL)
    write_executable(fakes / "sleep", FAKE_SLEEP)
    write_executable(fakes / "ip", '#!/bin/bash\necho "default via 192.0.2.1 dev eth0"\n')
    env = dict(
        os.environ,
        PATH="{}:{}".format(fakes, os.environ["PATH"]),
        SNAP=str(snap),
        SNAP_DATA=str(tmp_path / "data"),
        SNAP_COMMON=str(tmp_path / "common"),
        CALLS=str(calls),
        CERTS_MODIFIED=certs_modified,
        FAILING_CALL=failing_call,
    )
    subprocess.run(["bash", str(KICKER)], env=env, cwd=str(tmp_path), timeout=30)
    return calls.read_text().splitlines()


@pytest.mark.parametrize(
    "failing_call",
    ["", "stop microk8s.daemon-kubelite", "restart microk8s.daemon-containerd"],
)
def test_kubelite_is_started_after_cert_change(tmp_path, failing_call):
    assert run_kicker(tmp_path, failing_call=failing_call) == [
        "restart microk8s.daemon-cluster-agent",
        "stop microk8s.daemon-kubelite",
        "restart microk8s.daemon-containerd",
        "start microk8s.daemon-kubelite",
        "start_all_containers",
    ]


def test_nothing_is_restarted_without_cert_change(tmp_path):
    assert run_kicker(tmp_path, certs_modified="0") == []
