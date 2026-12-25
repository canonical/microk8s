import os
import shutil
import subprocess
from pathlib import Path

import pytest

UTILS = Path(__file__).parents[2] / "microk8s-resources" / "actions" / "common" / "utils.sh"

# Prints the address of the interface given by "ip -o -4 addr list <interface>".
FAKE_IP = """#!/bin/bash
[ "${@: -1}" = "$FAKE_INTERFACE" ] || exit 1
echo "7: $FAKE_INTERFACE    inet $FAKE_ADDRESS/32 scope global $FAKE_INTERFACE"
"""


def write_executable(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o755)


@pytest.fixture
def snap(tmp_path):
    for directory, tool in (
        ("bin", "sed"),
        ("bin", "grep"),
        ("usr/bin", "cut"),
        ("usr/bin", "gawk"),
    ):
        source = shutil.which(tool) or shutil.which("awk")
        target = tmp_path / directory / tool
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source)
    write_executable(tmp_path / "bin" / "hostname", '#!/bin/bash\necho "$HOST_IPS"\n')
    write_executable(tmp_path / "sbin" / "ip", FAKE_IP)
    return tmp_path


def get_ips(snap, host_ips, interface="", address=""):
    env = dict(
        os.environ,
        SNAP=str(snap),
        HOST_IPS=host_ips,
        FAKE_INTERFACE=interface,
        FAKE_ADDRESS=address,
    )
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; get_ips', "bash", str(UTILS)],
        env=env,
        check=True,
        stdout=subprocess.PIPE,
    )
    return result.stdout.decode().split()


@pytest.mark.parametrize("interface", ["vxlan.calico", "flannel.1", "cni0", "ovn0", "tunl0"])
def test_cni_address_is_ignored(snap, interface):
    ips = get_ips(snap, "192.0.2.10 10.1.176.140", interface, "10.1.176.140")
    assert ips == ["192.0.2.10"]


def test_other_addresses_are_kept(snap):
    ips = get_ips(snap, "192.0.2.10 198.51.100.7", "eth1", "198.51.100.7")
    assert ips == ["192.0.2.10", "198.51.100.7"]
