#!/usr/bin/env python3
"""Run #342's round-two index by digest on a native ARM64 Docker host."""
import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


ROOT = "sha256:6c7f3037005f14424bed88da99dd1d06283428d8253aa3d3acda64fa2ca0f9d6"
ARM = "sha256:2166c02ab55f61fa947c0075bb3e5ee98dd2c778b0203e62d43ab57d190a93f4"
CONFIG = "sha256:e2e5c61d4fc1ee9c853f40b80ace3d97457ed775e591e4e5ea96bb30a2e10423"
AMD = "sha256:024be4b35af89408ee58d96d09c208c05516a898003a6c807182a391c6f9e9f0"
AMD_CONFIG = "sha256:1cad75a595942186aebee36c4b56a4d10690b3d4d9b3cb0d0fbc325b43769475"
REGISTRY = "localhost:52154"
REPO = "acceptance/crater342"
REF = f"{REGISTRY}/{REPO}@{ROOT}"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(*args, data=None):
    return subprocess.run(args, input=data, stdout=subprocess.PIPE, check=True).stdout


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def file_for(layout, hash_value):
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", hash_value), "Invalid descriptor digest")
    return layout / "blobs" / "sha256" / hash_value[7:]


def read_object(layout, hash_value, size=None):
    data = file_for(layout, hash_value).read_bytes()
    require(digest(data) == hash_value, f"Fixture content mismatch: {hash_value}")
    require(size is None or len(data) == size, f"Fixture size mismatch: {hash_value}")
    return data


def stage_registry(layout, registry_dir):
    # Populate distribution's filesystem driver with the original manifest bytes.
    # No image gets imported into the test node or preselected for the kubelet.
    base = registry_dir / "docker" / "registry" / "v2"
    repo_dir = base / "repositories" / REPO
    root = json.loads(read_object(layout, ROOT))
    indexed = {e["platform"]["architecture"]: e["digest"] for e in root["manifests"]}
    require(indexed == {"amd64": AMD, "arm64": ARM}, "Unexpected original root descriptors")
    manifest_ids = {ROOT}
    blob_ids = {ROOT}
    for edge in root["manifests"]:
        leaf_id = edge["digest"]
        leaf = json.loads(read_object(layout, leaf_id, edge["size"]))
        manifest_ids.add(leaf_id)
        blob_ids.add(leaf_id)
        expected = CONFIG if leaf_id == ARM else AMD_CONFIG
        require(leaf["config"]["digest"] == expected, "Leaf points to wrong config")
        for desc in [leaf["config"], *leaf["layers"]]:
            if leaf_id == AMD and not file_for(layout, desc["digest"]).exists():
                continue
            read_object(layout, desc["digest"], desc["size"])
            blob_ids.add(desc["digest"])
    require(CONFIG in blob_ids, "Missing ARM64 config")
    for blob in blob_ids:
        hex_id = blob[7:]
        data = base / "blobs" / "sha256" / hex_id[:2] / hex_id / "data"
        data.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file_for(layout, blob), data)
        locations = [repo_dir / "_layers"]
        if blob in manifest_ids:
            locations.append(repo_dir / "_manifests" / "revisions")
        for directory in locations:
            link = directory / "sha256" / hex_id / "link"
            link.parent.mkdir(parents=True, exist_ok=True)
            link.write_text(blob)
    return len(blob_ids)


def verify(layout, evidence):
    system, machine = platform.system(), platform.machine()
    require((system, machine) == ("Linux", "aarch64"), f"Need a native Linux ARM64 host, got {system} {machine}")
    with open("/proc/self/exe", "rb") as exe:
        elf = exe.read(20)
    require(elf[:6] == b"\x7fELF\x02\x01" and struct.unpack_from("<H", elf, 18)[0] == 183,
            "Test process must be a native ARM64 ELF")
    runner_arch = os.environ.get("RUNNER_ARCH")
    require(not runner_arch or runner_arch == "ARM64", f"Unexpected runner architecture: {runner_arch}")
    docker_arch = run("docker", "info", "--format", "{{.Architecture}}").decode().strip()
    require(docker_arch in ("arm64", "aarch64"), f"Docker daemon architecture is {docker_arch}")
    require(not os.environ.get("DOCKER_DEFAULT_PLATFORM") or os.environ["DOCKER_DEFAULT_PLATFORM"] == "linux/arm64",
            "Unexpected DOCKER_DEFAULT_PLATFORM")
    name = "crater342-arm-" + uuid.uuid4().hex[:10]
    registry = name + "-registry"
    node = name + "-control-plane"
    with tempfile.TemporaryDirectory(prefix=name) as temp:
        work = Path(temp)
        config = str(work / "kubeconfig")
        staged = stage_registry(layout, work / "registry")
        def kubectl(*args, data=None):
            return run("kubectl", "--kubeconfig", config, *args, data=data)
        def node_exec(*args):
            return run("docker", "exec", node, *args)
        def content():
            return set(node_exec("ctr", "-n", "k8s.io", "content", "ls", "-q").decode().splitlines())
        try:
            run("kind", "create", "cluster", "--name", name, "--kubeconfig", config, "--wait", "3m")
            ni = json.loads(kubectl("get", "node", node, "-o", "json"))
            info = ni["status"]["nodeInfo"]
            require(info["operatingSystem"] == "linux" and info["architecture"] == "arm64" and
                    ni["metadata"]["labels"]["kubernetes.io/arch"] == "arm64" and
                    info["containerRuntimeVersion"].startswith("containerd://"), "Incorrect node platform/runtime")
            require(not content().intersection({ROOT, ARM, CONFIG, AMD, AMD_CONFIG}), "Fixture already present in node")
            hosts_dir = f"/etc/containerd/certs.d/{REGISTRY}"
            node_exec("mkdir", "-p", hosts_dir)
            hosts = work / "hosts.toml"
            hosts.write_text(f'server = "http://{REGISTRY}"\n[host."http://{REGISTRY}"]\n  capabilities = ["pull", "resolve"]\n')
            run("docker", "cp", str(hosts), f"{node}:{hosts_dir}/hosts.toml")
            run("docker", "run", "-d", "--name", registry, "--network", f"container:{node}",
                "--env", "REGISTRY_HTTP_ADDR=127.0.0.1:52154", "--env", "REGISTRY_LOG_FORMATTER=json",
                "--volume", f"{work / 'registry'}:/var/lib/registry:ro", "registry:2.8.3")
            # Do not force an ARM leaf in the client, the Pod spec or the runtime.
            pod_name = "uname"
            terms = [{"key": key, "operator": "In", "values": values} for key, values in (
                ("kubernetes.io/hostname", [ni["metadata"]["labels"]["kubernetes.io/hostname"]]),
                ("kubernetes.io/os", ["linux"]), ("kubernetes.io/arch", ["amd64", "arm64"]))]
            pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": pod_name},
                   "spec": {"restartPolicy": "Never", "automountServiceAccountToken": False,
                            "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
                                "nodeSelectorTerms": [{"matchExpressions": terms}]}}},
                            "containers": [{"name": "uname", "image": REF, "imagePullPolicy": "Always",
                                            "command": ["/uname"], "args": ["-m"]}]}}
            kubectl("create", "-f", "-", data=json.dumps(pod).encode())
            limit = time.monotonic() + 180
            while True:
                pod = json.loads(kubectl("get", "pod", pod_name, "-o", "json"))
                phase = pod["status"].get("phase")
                if phase in ("Succeeded", "Failed") or time.monotonic() >= limit:
                    if phase != "Succeeded":
                        sys.stderr.buffer.write(kubectl("describe", "pod", pod_name))
                        raise RuntimeError(f"Pod phase is {phase}")
                    break
                time.sleep(2)
            status = pod["status"]["containerStatuses"][0]
            output = kubectl("logs", pod_name).decode().strip()
            require(output == "aarch64" and status["state"]["terminated"]["exitCode"] == 0, "Container uname failed")
            require(pod["spec"]["nodeName"] == node and pod["spec"]["containers"][0]["image"] == REF, "Pod identity changed")
            runtime_id = status["containerID"].removeprefix("containerd://")
            ctr_status = json.loads(node_exec("crictl", "inspect", runtime_id))["status"]
            require(ctr_status["id"] == runtime_id and ctr_status["exitCode"] == 0, "Running container identity mismatch")
            image_ref = ctr_status["imageRef"]
            cri = json.loads(node_exec("crictl", "inspecti", image_ref))
            require(cri["status"]["id"] == CONFIG and REF in cri["status"]["repoDigests"], "CRI image/config identity mismatch")
            spec = cri["info"]["imageSpec"]
            require((spec["os"], spec["architecture"]) == ("linux", "arm64"), "CRI image is not Linux ARM64")
            objects = {}
            for h in (ROOT, ARM, CONFIG):
                data = node_exec("ctr", "-n", "k8s.io", "content", "get", h)
                require(digest(data) == h, f"containerd content mismatch for {h}")
                objects[h] = json.loads(data)
            require(any(e["digest"] == ARM and e["platform"]["architecture"] == "arm64" for e in objects[ROOT]["manifests"])
                    and objects[ARM]["config"]["digest"] == cri["status"]["id"], "Actual config does not map to the ARM leaf")
            # CRI's selected config is decisive; containerd may prefetch other metadata.
            cached = content()
            registry_log = subprocess.run(["docker", "logs", registry], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True).stdout
            requests = []
            for line in registry_log.decode(errors="replace").splitlines():
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get("http.request.uri") and entry.get("http.response.status"):
                    requests.append([entry.get("http.request.method"), entry["http.request.uri"], entry["http.response.status"]])
            fetched = {path for method, path, http_status in requests if method == "GET" and 200 <= int(http_status) < 300}
            observed_gets = {value: f"/v2/{REPO}/{kind}/{value}" in fetched for kind, value in
                             (("manifests", ROOT), ("manifests", ARM), ("blobs", CONFIG),
                              ("manifests", AMD), ("blobs", AMD_CONFIG))}
            result = {"timeUTC": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                      "hostArchitecture": machine, "hostElfMachine": 183, "dockerArchitecture": docker_arch,
                      "githubRunnerArchitecture": runner_arch, "node": node, "nodeInfo": {k: info[k] for k in
                      ("architecture", "operatingSystem","containerRuntimeVersion","kubeletVersion","kernelVersion")},
                      "stagedObjectCount": staged, "initialFixtureCacheEmpty": True,
                      "podUID": pod["metadata"]["uid"], "podImage": REF, "podPhase": phase, "podImageID": status["imageID"],
                      "containerID": runtime_id, "criContainerImageRef": image_ref, "criRepoDigests": cri["status"]["repoDigests"],
                      "selectedLeafDigest": ARM, "criImageConfigDigest": cri["status"]["id"],
                      "amd64LeafCached": AMD in cached, "amd64ConfigCached": AMD_CONFIG in cached,
                      "nodeContentHashesVerified": list(objects), "containerCommand": ["/uname", "-m"],
                      "containerUname": output, "exitCode": 0, "observedGet": observed_gets, "registryRequests": requests}
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(json.dumps(result, indent=2) + "\n")
            print(json.dumps(result, indent=2))
        finally:
            subprocess.run(["docker", "rm", "-f", registry], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["kind", "delete", "cluster", "--name", name, "--kubeconfig", config], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("layout", type=Path)
    parser.add_argument("--evidence", type=Path, default=Path("result.json"))
    args = parser.parse_args()
    verify(args.layout, args.evidence)
