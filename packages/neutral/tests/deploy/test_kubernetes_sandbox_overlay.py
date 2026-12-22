"""The sandbox-runners overlay points ZOF_NEUTRAL_CONFIG at the file it actually mounts."""

from __future__ import annotations

import posixpath

import yaml

from tests._helpers.repo_paths import REPO_ROOT

OVERLAY = REPO_ROOT / "deploy" / "kubernetes" / "overlays" / "sandbox-runners"


def test_the_named_config_is_a_key_of_the_mounted_sandbox_configmap() -> None:
    patch = yaml.safe_load((OVERLAY / "deployment-patch.yaml").read_text())
    pod = patch["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    named = next(e["value"] for e in container["env"] if e["name"] == "ZOF_NEUTRAL_CONFIG")
    configmaps = {
        volume["name"]: volume["configMap"]["name"]
        for volume in pod["volumes"]
        if "configMap" in volume
    }
    mounts = {
        mount["mountPath"].rstrip("/"): configmaps[mount["name"]]
        for mount in container["volumeMounts"]
        if mount["name"] in configmaps
    }
    directory, key = posixpath.split(named)

    assert directory in mounts, f"{named} is not under any mounted ConfigMap: {sorted(mounts)}"
    configmap = yaml.safe_load((OVERLAY / "sandbox-config.yaml").read_text())
    assert configmap["metadata"]["name"] == mounts[directory]
    assert key in configmap["data"]
    assert "sandbox" in yaml.safe_load(configmap["data"][key])
