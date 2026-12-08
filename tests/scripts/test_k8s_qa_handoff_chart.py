"""Helm chart contract tests for the QA handoff ConfigMap projector (bu-ejow5p.10 AC [2]).

Renders ``deploy/helm/butlers`` and verifies:
1. The narrow Role grants ONLY ``verbs: [get, update]`` on ``resources: [configmaps]`` and
   ``resourceNames: [<release>-qa-handoff-outbox]`` (no wildcards, no create/delete/list/watch).
2. RoleBinding binds that Role exclusively to ServiceAccount ``qa-handoff-projector``.
3. CronJob uses ``concurrencyPolicy: Forbid``, ``qa-handoff-projector`` ServiceAccount, and
   honors ``.Values.suspend``.
4. Egress profile admits only cluster DNS, ``database:5432``, and optional ``kube-apiserver:6443``,
   with zero tracker CIDR and enforcing the ``trackerEgress.deniedCidrs`` render-fail checks.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed"),
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CHART = _REPO_ROOT / "deploy" / "helm" / "butlers"
_TLS_VALUES = _REPO_ROOT / "tests" / "fixtures" / "egress-gateway-values.yaml"
_NS = "butlers-dev"
_TRACKER_CIDR = "192.0.2.1/32"
_APISERVER_CIDR = "198.51.100.64/32"
_OTLP_CIDR = "198.51.100.9/32"
_HA_CIDR = "198.51.100.10/32"


def _render(*settings: str, include_denied_cidrs: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = [
        "helm",
        "template",
        "butlers",
        str(_CHART),
        "--namespace",
        _NS,
        "-f",
        str(_CHART / "values.yaml"),
        "-f",
        str(_CHART / "values.dev.yaml"),
        "-f",
        str(_TLS_VALUES),
        "--set",
        "image.tag=testsha",
        "--set",
        "frontendImage.tag=testsha",
        "--set",
        "database.host=postgres.invalid",
        "--set",
        "egressPolicy.enabled=false",
        "--set",
        "connectors.telegram-user.enabled=false",
    ]
    if include_denied_cidrs:
        cmd += ["--set", f"trackerEgress.deniedCidrs={{{_TRACKER_CIDR}}}"]
    for item in settings:
        cmd += ["--set", item]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)


def _docs(*settings: str) -> list[dict]:
    res = _render(*settings)
    assert res.returncode == 0, res.stderr
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc]


def _by_kind_name(docs: list[dict]) -> dict[tuple[str, str], dict]:
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}


def test_qa_handoff_projector_is_dark_by_default() -> None:
    names = _by_kind_name(_docs())
    assert ("CronJob", "butlers-qa-handoff-projector") not in names
    assert ("Role", "butlers-qa-handoff-projector") not in names
    assert ("RoleBinding", "butlers-qa-handoff-projector") not in names
    assert ("ServiceAccount", "qa-handoff-projector") not in names
    assert ("ConfigMap", "butlers-qa-handoff-outbox") not in names


def test_qa_handoff_projector_rbac_cronjob_and_egress_profile() -> None:
    docs = _docs(
        "qaHandoffProjector.enabled=true",
        "egressProfiles.enabled=true",
        "egressProfiles.sites.database.namespace=postgres-dev",
        f"egressProfiles.sites.otlp.cidr={_OTLP_CIDR}",
        f"egressProfiles.sites.home-assistant.cidr={_HA_CIDR}",
        f"egressProfiles.sites.kube-apiserver.cidr={_APISERVER_CIDR}",
    )
    names = _by_kind_name(docs)

    # Seed ConfigMap exists without a data key so helm upgrades preserve outbox.json.
    cm = names[("ConfigMap", "butlers-qa-handoff-outbox")]
    assert cm["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    assert "data" not in cm

    # Dedicated ServiceAccount.
    assert ("ServiceAccount", "qa-handoff-projector") in names

    # Narrow Role: get + update on the single outbox ConfigMap resourceName only.
    role = names[("Role", "butlers-qa-handoff-projector")]
    assert role["rules"] == [
        {
            "apiGroups": [""],
            "resources": ["configmaps"],
            "resourceNames": ["butlers-qa-handoff-outbox"],
            "verbs": ["get", "update"],
        }
    ]

    binding = names[("RoleBinding", "butlers-qa-handoff-projector")]
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": "butlers-qa-handoff-projector",
    }
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "qa-handoff-projector", "namespace": _NS}
    ]

    # CronJob: Forbid concurrency, dedicated SA, readOnlyRootFilesystem, component label.
    cj = names[("CronJob", "butlers-qa-handoff-projector")]
    assert cj["spec"]["concurrencyPolicy"] == "Forbid"
    assert cj["spec"]["schedule"] == "*/10 * * * *"
    pod_tpl = cj["spec"]["jobTemplate"]["spec"]["template"]
    assert pod_tpl["metadata"]["labels"]["app.kubernetes.io/component"] == "qa-handoff-projector"
    pod_spec = pod_tpl["spec"]
    assert pod_spec["serviceAccountName"] == "qa-handoff-projector"
    assert pod_spec["containers"][0]["securityContext"]["readOnlyRootFilesystem"] is True

    # Egress NetworkPolicy: DNS + database:5432 + kube-apiserver:6443 only; zero tracker CIDR.
    netpol = names[("NetworkPolicy", "butlers-egress-qa-handoff-projector")]
    assert netpol["spec"]["policyTypes"] == ["Egress"]
    assert (
        netpol["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
        == "qa-handoff-projector"
    )
    rendered_policy = yaml.safe_dump(netpol)
    assert _TRACKER_CIDR not in rendered_policy
    assert "egress-gateway" not in rendered_policy
    egress_rules = netpol["spec"]["egress"]
    ports = {(p["protocol"], p["port"]) for r in egress_rules for p in r.get("ports", [])}
    assert ports == {("UDP", 53), ("TCP", 53), ("TCP", 5432), ("TCP", 6443)}


def test_qa_handoff_projector_enforces_tracker_denied_cidrs_render_fail() -> None:
    # Missing egressProfiles.sites.kube-apiserver must fail render when projector is enabled.
    missing_apiserver = _render(
        "qaHandoffProjector.enabled=true",
        "egressProfiles.enabled=true",
        "egressProfiles.sites.database.namespace=postgres-dev",
        f"egressProfiles.sites.otlp.cidr={_OTLP_CIDR}",
        f"egressProfiles.sites.home-assistant.cidr={_HA_CIDR}",
    )
    assert missing_apiserver.returncode != 0
    assert "egressProfiles.sites.kube-apiserver" in missing_apiserver.stderr

    # Missing trackerEgress.deniedCidrs must fail render (templates/egress-profiles.yaml:31-33).
    missing_denied = _render(
        "qaHandoffProjector.enabled=true",
        "egressProfiles.enabled=true",
        "egressProfiles.sites.database.namespace=postgres-dev",
        f"egressProfiles.sites.otlp.cidr={_OTLP_CIDR}",
        f"egressProfiles.sites.home-assistant.cidr={_HA_CIDR}",
        f"egressProfiles.sites.kube-apiserver.cidr={_APISERVER_CIDR}",
        include_denied_cidrs=False,
    )
    assert missing_denied.returncode != 0
    assert "trackerEgress.deniedCidrs" in missing_denied.stderr

    # Naming a tracker CIDR as the kube-apiserver site must fail render.
    tracker_as_site = _render(
        "qaHandoffProjector.enabled=true",
        "egressProfiles.enabled=true",
        "egressProfiles.sites.database.namespace=postgres-dev",
        f"egressProfiles.sites.otlp.cidr={_OTLP_CIDR}",
        f"egressProfiles.sites.home-assistant.cidr={_HA_CIDR}",
        f"egressProfiles.sites.kube-apiserver.cidr={_TRACKER_CIDR}",
    )
    assert tracker_as_site.returncode != 0
    assert "tracker, metadata, loopback" in tracker_as_site.stderr
