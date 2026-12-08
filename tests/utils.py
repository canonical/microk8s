import os.path
import datetime
import time
import yaml
import platform
import psutil
from subprocess import check_output, CalledProcessError, check_call


arch_translate = {"aarch64": "arm64", "x86_64": "amd64"}


def get_arch():
    """
    Returns the architecture we are running on
    """
    return arch_translate[platform.machine()]


def run_until_success(cmd, timeout_insec=60, err_out=None, input=None):
    """
    Run a command until it succeeds or times out.
    Args:
        cmd: Command to run, as a string or a list of arguments
        timeout_insec: Time out in seconds
        err_out: If command fails and this is the output, return.
        input: Text passed to the command on stdin

    Returns: The string output of the command

    """
    if isinstance(cmd, str):
        cmd = cmd.split()
    # check_output(input=None) would give the command an empty stdin, so only pass input when set
    stdin = {"input": input.encode()} if input is not None else {}
    deadline = datetime.datetime.now() + datetime.timedelta(seconds=timeout_insec)
    while True:
        try:
            output = check_output(cmd, **stdin).strip().decode("utf8")
            return output.replace("\\n", "\n")
        except CalledProcessError as err:
            output = err.output.strip().decode("utf8").replace("\\n", "\n")
            print(output)
            if output == err_out:
                return output
            if datetime.datetime.now() > deadline:
                raise
            print("Retrying {}".format(cmd))
            time.sleep(3)


def kubectl(cmd, timeout_insec=300, err_out=None, input=None):
    """
    Do a kubectl <cmd>
    Args:
        cmd: left part of kubectl <left_part> command, as a string or a list of arguments
        timeout_insec: timeout for this job
        err_out: If command fails and this is the output, return.
        input: Text passed to kubectl on stdin

    Returns: the kubectl response in a string

    """
    if isinstance(cmd, str):
        cmd = cmd.split()
    return run_until_success(["/snap/bin/microk8s.kubectl", *cmd], timeout_insec, err_out, input)


def ctr(cmd, timeout_insec=300):
    """
    Do a ctr <cmd>, in the k8s.io namespace
    Args:
        cmd: left part of ctr <left_part> command
        timeout_insec: timeout for this job

    Returns: the ctr response in a string

    """
    return run_until_success("/snap/bin/microk8s.ctr " + cmd, timeout_insec)


def docker(cmd):
    """
    Do a docker <cmd>
    Args:
        cmd: left part of docker <left_part> command

    Returns: the docker response in a string

    """
    docker_bin = "/usr/bin/docker"
    if os.path.isfile("/snap/bin/microk8s.docker"):
        docker_bin = "/snap/bin/microk8s.docker"
    cmd = docker_bin + " " + cmd
    return run_until_success(cmd)


def kubectl_get(target, timeout_insec=300):
    """
    Do a kubectl get and return the results in a yaml structure.
    Args:
        target: which resource we are getting
        timeout_insec: timeout for this job

    Returns: YAML structured response

    """
    cmd = "get -o yaml " + target
    output = kubectl(cmd, timeout_insec)
    return yaml.safe_load(output)


def kubectl_logs(pod, namespace, container=None, timeout_insec=300):
    """
    Return the logs of a pod, or of one of its containers
    """
    cmd = "logs -n {} {}".format(namespace, pod)
    if container:
        cmd += " -c {}".format(container)
    return kubectl(cmd, timeout_insec)


def delete_pod(pod, namespace, timeout_insec=120):
    """
    Delete a pod and wait until it is gone
    """
    kubectl("delete po {} -n {} --timeout={}s".format(pod, namespace, timeout_insec), timeout_insec)


def wait_for_pod_state(
    pod, namespace, desired_state, desired_reason=None, label=None, timeout_insec=600
):
    """
    Wait for a a pod state. If you do not specify a pod name and you set instead a label
    only the first pod will be checked.
    """
    deadline = datetime.datetime.now() + datetime.timedelta(seconds=timeout_insec)
    while True:
        if datetime.datetime.now() > deadline:
            all_res = kubectl("get all -A")
            err_msg = f"Pod {pod} not in {desired_state} after {timeout_insec} seconds, "
            err_msg += f"label: {label}, desired_reason: {desired_reason}.\n"
            print(err_msg)
            print(f"kubectl get all -A\n{all_res}\n")
            raise TimeoutError(err_msg)
        cmd = "po {} -n {}".format(pod, namespace)
        if label:
            cmd += " -l {}".format(label)
        data = kubectl_get(cmd, timeout_insec)
        if pod == "":
            if len(data["items"]) > 0:
                status = data["items"][0]["status"]
            else:
                status = []
        else:
            status = data["status"]
        if "containerStatuses" in status:
            container_status = status["containerStatuses"][0]
            state, details = list(container_status["state"].items())[0]
            if desired_reason:
                reason = details.get("reason")
                if state == desired_state and reason == desired_reason:
                    break
            elif state == desired_state:
                break
        time.sleep(3)


def get_container_id(pod, namespace):
    """
    Returns the containerd ID of the pod's first container, or "" if it has none yet
    """
    status = kubectl_get("po {} -n {}".format(pod, namespace))["status"]
    container_status = status.get("containerStatuses", [{}])[0]
    # containerID looks like containerd://<id>
    return container_status.get("containerID", "").split("://")[-1]


def wait_for_new_container(pod, namespace, old_id, timeout_insec=300):
    """
    Wait until the pod runs a container other than old_id
    """
    deadline = datetime.datetime.now() + datetime.timedelta(seconds=timeout_insec)
    while get_container_id(pod, namespace) in ("", old_id):
        if datetime.datetime.now() > deadline:
            raise TimeoutError(
                f"Pod {pod} did not get a new container after {timeout_insec} seconds"
            )
        time.sleep(3)
    wait_for_pod_state(pod, namespace, "running", timeout_insec=timeout_insec)


def wait_for_installation(cluster_nodes=1, timeout_insec=360):
    """
    Wait for kubernetes service to appear.
    """
    while True:
        cmd = "svc kubernetes"
        data = kubectl_get(cmd, timeout_insec)
        service = data["metadata"]["name"]
        if "kubernetes" in service:
            break
        else:
            time.sleep(3)

    while True:
        cmd = "get no"
        nodes = kubectl(cmd, timeout_insec)
        if nodes.count(" Ready") == cluster_nodes:
            break
        else:
            time.sleep(3)

    # Allow rest of the services to come up
    time.sleep(30)


def wait_for_namespace_termination(namespace, timeout_insec=360):
    """
    Wait for the termination of the provided namespace.
    """

    print("Waiting for namespace {} to be removed".format(namespace))
    deadline = datetime.datetime.now() + datetime.timedelta(seconds=timeout_insec)
    while True:
        try:
            cmd = "/snap/bin/microk8s.kubectl get ns {}".format(namespace)
            check_output(cmd.split()).strip().decode("utf8")
            print("Waiting...")
        except CalledProcessError:
            if datetime.datetime.now() > deadline:
                raise
            else:
                return
        time.sleep(10)


def microk8s_enable(addon, timeout_insec=300):
    """
    Disable an addon

    Args:
        addon: name of the addon
        timeout_insec: seconds to keep retrying

    """
    # NVidia pre-check so as to not wait for a timeout.
    if addon == "gpu":
        nv_out = run_until_success("lsmod", timeout_insec=10)
        if "nvidia" not in nv_out:
            print("Not a cuda capable system. Will not test gpu addon")
            raise CalledProcessError(1, "Nothing to do for gpu")

    cmd = "/snap/bin/microk8s.enable {}".format(addon)
    return run_until_success(cmd, timeout_insec)


def microk8s_disable(addon):
    """
    Enable an addon

    Args:
        addon: name of the addon

    """
    cmd = "/snap/bin/microk8s.disable {}".format(addon)
    return run_until_success(cmd, timeout_insec=300)


def microk8s_clustering_capable():
    """
    Are we in a clustering capable microk8s?
    """
    return os.path.isfile("/snap/bin/microk8s.join")


def microk8s_reset(cluster_nodes=1):
    """
    Call microk8s reset
    """
    cmd = "/snap/bin/microk8s.reset"
    run_until_success(cmd, timeout_insec=300)
    wait_for_installation(cluster_nodes)


def update_yaml_with_arch(manifest_file):
    """
    Updates any $ARCH entry with the architecture in the manifest

    """
    arch = arch_translate[platform.machine()]
    with open(manifest_file) as f:
        s = f.read()

    with open(manifest_file, "w") as f:
        s = s.replace("$ARCH", arch)
        f.write(s)


def is_container():
    """
    Returns: True if the deployment is in a VM/container.

    """
    try:
        if os.path.isdir("/run/systemd/system"):
            container = check_output("sudo systemd-detect-virt --container".split())
            print("Tests are running in {}".format(container))
            return True
    except CalledProcessError:
        print("systemd-detect-virt did not detect a container")

    if os.path.exists("/run/container_type"):
        return True

    try:
        check_call("sudo grep -E (lxc|hypervisor) /proc/1/environ /proc/cpuinfo".split())
        print("Tests are running in an undetectable container")
        return True
    except CalledProcessError:
        print("no indication of a container in /proc")

    return False


def is_strict():
    if "STRICT" in os.environ and os.environ["STRICT"] == "yes":
        return True
    return False


def is_ipv6_configured():
    try:
        output = check_output(["ip", "-6", "address"])
        return b"inet6" in output
    except CalledProcessError:
        return False


def _get_process(name):
    return [p for p in psutil.process_iter() if name == p.name()]


def get_service_pid(service):
    """
    Returns the main PID of a MicroK8s daemon, e.g. "containerd" for snap.microk8s.daemon-containerd
    """
    cmd = "systemctl show -p MainPID --value snap.microk8s.daemon-{}".format(service)
    return int(check_output(cmd.split()).decode("utf8").strip())


def wait_for_containerd(timeout_insec=180):
    """
    Wait until the containerd service is active and answers requests
    """
    run_until_success("systemctl is-active snap.microk8s.daemon-containerd", timeout_insec)
    ctr("version", timeout_insec)


def get_container_pid(container_id):
    """
    Returns the PID of a container's main process as seen by containerd,
    or None if containerd has no running task for it
    """
    for line in ctr("task ls").splitlines()[1:]:
        task, pid, status = line.split()
        if task == container_id and status == "RUNNING":
            return int(pid)
    return None
