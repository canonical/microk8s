"""
containerd + runc acceptance tests for MicroK8s, in classic and strict confinement.

Environment:
    MK8S_RUNTIME_TEST_IMAGE    image used for workloads (default: nginx).
    MK8S_RUNTIME_TEST_ALLOWED_DENIALS
                               regex of runtime-related AppArmor denials to tolerate.
"""

import json
import os
import re
import time
from pathlib import Path

import pytest
import yaml
from utils import (
    ctr,
    delete_pod,
    get_arch,
    get_container_id,
    get_container_pid,
    get_service_pid,
    is_strict,
    kubectl,
    kubectl_logs,
    run_until_success,
    wait_for_containerd,
    wait_for_new_container,
    wait_for_pod_state,
)

SNAP = Path("/snap/microk8s/current")
SNAP_COMMON = Path("/var/snap/microk8s/common")
MICROK8S = "/snap/bin/microk8s"
NAMESPACE = "mk8s-runtime-test"
IMAGE = os.environ.get("MK8S_RUNTIME_TEST_IMAGE", "docker.io/library/nginx:1.29")
EXPECTED_LABEL = "cri-containerd.apparmor.d (enforce)"
# With kernel.apparmor_restrict_unprivileged_unconfined=1 (default since Ubuntu 25.04), the
# kernel converts runc's profile change from unconfined (classic) into a stack:
# "cri-containerd.apparmor.d//&unconfined (enforce)".
STACKED_LABEL = "cri-containerd.apparmor.d//&unconfined (enforce)"
TEST_STARTED_AT = int(time.time())

# Defines `report <prefix>`, which prints the AppArmor label, NoNewPrivs flag and uid of the process
# that runs it. The tests use it to check that runc applied the expected security settings.
#
# <prefix> is used to distinguish between different reports:
#   report main - run by the container's main process.
#   report exec - run through `kubectl exec`.
SH_REPORT = """
report() {
    echo "$1-label=$(cat /proc/self/attr/apparmor/current 2>/dev/null || cat /proc/self/attr/current)"
    echo "$1-nnp=$(grep NoNewPrivs /proc/self/status | cut -f2)"
    echo "$1-uid=$(id -u)"
}
"""


def _confinement():
    return yaml.safe_load((SNAP / "meta" / "snap.yaml").read_text())["confinement"]


STRICT = _confinement() == "strict"

CONTAINER_LABELS = {EXPECTED_LABEL} if STRICT else {EXPECTED_LABEL, STACKED_LABEL}


def main_report(pod):
    """The report printed by the main process of the pod's main container."""
    # the output can reach the logs a moment after the container shows as running
    deadline = time.time() + 30
    output = kubectl_logs(pod, NAMESPACE, container="main")
    while "main-uid=" not in output and time.time() < deadline:
        time.sleep(1)
        output = kubectl_logs(pod, NAMESPACE, container="main")
    return output


def exec_report(pod):
    """Run `report exec` through `kubectl exec` in the pod's main container."""
    script = f"{SH_REPORT}\nreport exec"
    return kubectl(["exec", "-n", NAMESPACE, pod, "-c", "main", "--", "sh", "-c", script])


def create_pod(name, security_context=None, pull_policy=None):
    # The container runs this script as the entrypoint, it reports the security context
    # of the main process then waits for the container to be stopped.
    #
    #
    # On deletion containerd sends the image's STOPSIGNAL (SIGTERM/SIGQUIT), which the PID 1 process
    # in the container (`sh`) will ignore, since the kernel drops signals sent to PID 1 unless
    # it has a handler for them. The container would ignore the signal and only die
    # when containerd sends SIGKILL after `terminationGracePeriodSeconds`. The same scenario would happen with
    # a misconfigured runc that fails to pass the signal (due to AppArmor or a failing patch in strict).
    # Adding a signal handler with trap would allow us to catch the signal and exit quickly, therefore spotting
    # a failing runc that didn't pass the signal.
    script = f"""{SH_REPORT}
trap 'exit 0' TERM QUIT
report main
sleep infinity &
wait
"""
    container = {
        "name": "main",
        "image": IMAGE,
        "command": ["sh", "-c", script],
        "securityContext": security_context or {},
    }
    if pull_policy:
        container["imagePullPolicy"] = pull_policy
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": {"app": name}},
        "spec": {"terminationGracePeriodSeconds": 30, "containers": [container]},
    }
    # `create`, not `apply`: apply stores the pod (and this script, with escaped newlines) in an
    # annotation, and utils.kubectl_get cannot parse that output.
    kubectl("create -f -", input=json.dumps(pod))


def has_container_label(output, prefix):
    lines = output.splitlines()
    return any(f"{prefix}-label={label}" in lines for label in CONTAINER_LABELS)


def assert_report(output, prefix, nnp, uid):
    lines = output.splitlines()
    assert has_container_label(output, prefix), output
    assert f"{prefix}-nnp={nnp}" in lines, output
    assert f"{prefix}-uid={uid}" in lines, output


def kernel_log_lines():
    cmd = f"journalctl -k --no-pager -o short-iso --since @{TEST_STARTED_AT}"
    return run_until_success(cmd).splitlines()


def audit_log_lines():
    """AppArmor messages go to the audit log instead of the kernel log when auditd runs."""
    path = Path("/var/log/audit/audit.log")
    if not path.exists():
        return []
    lines = []
    for line in path.read_text(errors="replace").splitlines():
        m = re.search(r"msg=audit\((\d+)\.", line)
        if m and int(m.group(1)) >= TEST_STARTED_AT:
            lines.append(line)
    return lines


@pytest.fixture(scope="module", autouse=True)
def namespace():
    kubectl(f"create namespace {NAMESPACE}")
    yield NAMESPACE
    kubectl(f"delete namespace {NAMESPACE} --timeout=180s", timeout_insec=180)


#
# Build: confirm the artifact under test is the expected one.
#


def test_apparmor_is_enabled():
    enabled = Path("/sys/module/apparmor/parameters/enabled")
    assert enabled.exists() and enabled.read_text().strip() == "Y", "AppArmor is not enabled"


def test_confinement_matches_expectation():
    assert _confinement() == ("strict" if is_strict() else "classic")


def test_bom_lists_patches_for_confinement():
    components = json.loads((SNAP / "bom.json").read_text())["components"]

    runc_patches = components["runc"]["patches"]
    runc_strict = [p for p in runc_patches if "/runc/strict-patches/" in p]
    if STRICT:
        assert runc_strict, f"strict build has no runc strict-patches: {runc_patches}"
    else:
        assert not runc_strict, f"classic build has runc strict-patches: {runc_patches}"

    assert any(
        "microk8s-sideload-images-plugin" in p for p in components["containerd"]["patches"]
    ), components["containerd"]["patches"]


#
# containerd service
#


def test_containerd_is_running_with_expected_confinement():
    wait_for_containerd()
    label = Path(f"/proc/{get_service_pid('containerd')}/attr/current").read_text().strip("\x00\n ")
    if STRICT:
        assert label == "snap.microk8s.daemon-containerd (enforce)", label
    else:
        assert label == "unconfined", label


def test_containerd_plugins_loaded():
    plugins = ctr("plugins ls")
    rows = [line for line in plugins.splitlines() if "sideload-images" in line]
    assert rows and all(line.split()[-1] == "ok" for line in rows), plugins


def test_default_apparmor_profile_loaded():
    profiles = Path("/sys/kernel/security/apparmor/profiles").read_text()
    assert EXPECTED_LABEL in profiles


def test_image_pull():
    ctr(f"image pull {IMAGE}")
    assert IMAGE in ctr("image ls -q")


#
# Workloads
#


def test_pod_starts():
    create_pod("nginx-test")
    wait_for_pod_state("nginx-test", NAMESPACE, "running")
    assert_report(main_report("nginx-test"), "main", nnp=0, uid=0)


def test_exec_joins_running_container():
    out = exec_report("nginx-test")
    assert_report(out, "exec", nnp=0, uid=0)


def test_delete_and_recreate_pod():
    started = time.time()
    delete_pod("nginx-test", NAMESPACE)
    # main exits on the stop signal: a fast deletion proves runc delivered the signal into the
    # confined container instead of waiting out the grace period and SIGKILLing it.
    assert time.time() - started < 20, "stop signal was not delivered to the container"

    create_pod("nginx-test")
    wait_for_pod_state("nginx-test", NAMESPACE, "running")
    out = exec_report("nginx-test")
    assert_report(out, "exec", nnp=0, uid=0)


# Security context matching the "restricted" Pod Security Standard. In strict, pods with
# allowPrivilegeEscalation: false depend on the runc strict patches, therefore a failure
# in the restricted pod tests likely indicates an issue with the patches.
RESTRICTED = {
    "allowPrivilegeEscalation": False,
    "runAsNonRoot": True,
    "runAsUser": 1000,
    "runAsGroup": 1000,
    "capabilities": {"drop": ["ALL"]},
    "seccompProfile": {"type": "RuntimeDefault"},
}


def test_restricted_pod():
    """A restricted pod starts and accepts exec, both with NNP set and running as uid 1000."""
    create_pod("restricted", security_context=RESTRICTED)
    wait_for_pod_state("restricted", NAMESPACE, "running")
    assert_report(main_report("restricted"), "main", nnp=1, uid=1000)
    assert_report(exec_report("restricted"), "exec", nnp=1, uid=1000)


def test_containerd_restart_keeps_containers_running():
    """Restarting only containerd must not restart containers; shims must reconnect."""
    cids = {pod: get_container_id(pod, NAMESPACE) for pod in ("nginx-test", "restricted")}
    pids = {pod: get_container_pid(cid) for pod, cid in cids.items()}
    assert all(pids.values()), f"containerd has no running task for some pods: {pids}"
    old_pid = get_service_pid("containerd")

    run_until_success("snap restart microk8s.daemon-containerd", timeout_insec=300)
    wait_for_containerd()
    assert get_service_pid("containerd") != old_pid

    # Ask containerd instead of the API, kubelet only updates the pod status some time later.
    for pod, cid in cids.items():
        assert get_container_pid(cid) == pids[pod], f"{pod} main process was restarted"
        assert has_container_label(exec_report(pod), "exec")


def test_recovery_after_microk8s_restart():
    """microk8s stop removes all containers, start must recreate them with the same settings."""
    old_cids = {pod: get_container_id(pod, NAMESPACE) for pod in ("nginx-test", "restricted")}

    run_until_success(f"{MICROK8S} stop", timeout_insec=600)
    run_until_success(f"{MICROK8S} start", timeout_insec=600)
    run_until_success(f"{MICROK8S} status --wait-ready --timeout 600", timeout_insec=600)
    wait_for_containerd()

    for pod, nnp, uid in (("nginx-test", 0, 0), ("restricted", 1, 1000)):
        # the API still shows the old container until kubelet syncs the pod
        wait_for_new_container(pod, NAMESPACE, old_cids[pod])
        assert_report(main_report(pod), "main", nnp=nnp, uid=uid)
        assert_report(exec_report(pod), "exec", nnp=nnp, uid=uid)

    # new workloads still start after the restart
    create_pod("after-restart", security_context=RESTRICTED)
    wait_for_pod_state("after-restart", NAMESPACE, "running")
    assert_report(main_report("after-restart"), "main", nnp=1, uid=1000)


def test_sideload_image_runs_with_pull_policy_never():
    sideload_dir = SNAP_COMMON / "etc" / "sideload"
    staging = SNAP_COMMON / "runtime-test-sideload.tar"
    target = sideload_dir / "runtime-test-sideload.tar"
    loaded = sideload_dir / "runtime-test-sideload.tar.loaded"
    for path in (staging, target, loaded):
        path.unlink(missing_ok=True)

    ctr(f"image export --platform linux/{get_arch()} {staging} {IMAGE}")
    ctr(f"image rm {IMAGE}")
    assert IMAGE not in ctr("image ls -q")

    # rename within the filesystem so the plugin never sees a partial file
    staging.rename(target)
    deadline = time.time() + 120
    while not loaded.exists() and time.time() < deadline:
        time.sleep(2)
    assert loaded.exists(), "sideload plugin did not import the image"
    assert IMAGE in ctr("image ls -q")

    # Never: the pod can only run if the sideloaded image is used
    create_pod("sideload", pull_policy="Never")
    wait_for_pod_state("sideload", NAMESPACE, "running")
    assert has_container_label(exec_report("sideload"), "exec")

    delete_pod("sideload", NAMESPACE)
    loaded.unlink(missing_ok=True)


#
# AppArmor denials.
#

RUNTIME_DENIAL = re.compile(
    r"cri-containerd\.apparmor\.d|snap\.microk8s\.daemon-containerd|"
    r'comm="(runc|runc:\[\d:[A-Z]+\]|containerd|containerd-shim[^"]*)"'
)


def test_no_unexpected_apparmor_denials():
    # delete the remaining pods first, so their stop and cleanup are scanned too
    kubectl(f"delete pods --all -n {NAMESPACE} --timeout=180s")

    denials = [
        line for line in kernel_log_lines() + audit_log_lines() if 'apparmor="DENIED"' in line
    ]
    for line in denials:
        print("AppArmor denial:", line)

    allowed = os.environ.get("MK8S_RUNTIME_TEST_ALLOWED_DENIALS")
    unexpected = [
        line
        for line in denials
        if RUNTIME_DENIAL.search(line) and not (allowed and re.search(allowed, line))
    ]
    assert not unexpected, "unexpected runtime AppArmor denials:\n" + "\n".join(unexpected)
