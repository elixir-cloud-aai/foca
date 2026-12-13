"""Snapshot tests of the library chart foca-common.

Each case renders the thin chart of the petstore example with `helm template`
and compares the output to a stored snapshot in `__snapshots__/`. After
intended changes of the output, update the snapshots with
`UPDATE_SNAPSHOTS=1 pytest charts/foca-common/tests` and review their diff.
"""

import os
from pathlib import Path

import pytest
from chart_helpers import HELM, template

pytestmark = pytest.mark.skipif(HELM is None, reason="helm not installed")

SNAPSHOTS = Path(__file__).parent / "__snapshots__"

# Arguments of `helm template`, by snapshot name
CASES: dict[str, tuple[str, ...]] = {
    "default": (),
    "mongodb-external": (
        "--set",
        "mongodb.enabled=false",
        "--set",
        "config.db.host=mongodb.example.org",
    ),
    "route": (
        "--set",
        "petstore.ingress.enabled=false",
        "--api-versions",
        "route.openshift.io/v1",
        "--api-versions",
        "security.openshift.io/v1",
    ),
    "ingress-https": (
        "--set",
        "petstore.ingress.https.enabled=true",
        "--set",
        "petstore.ingress.className=nginx",
        "--set",
        "config.server.max_content_length=1048576",
    ),
    "http-route": (
        "--set",
        "petstore.ingress.enabled=false",
        "--set",
        "petstore.httpRoute.enabled=true",
        "--set-json",
        'petstore.httpRoute.parentRefs=[{"name": "gateway", "sectionName": "https"}]',
        "--set",
        "petstore.httpRoute.httpsRedirect.enabled=true",
        "--set-json",
        'petstore.httpRoute.httpsRedirect.parentRefs=[{"name": "gateway", '
        '"sectionName": "http"}]',
        "--set",
        "petstore.networkPolicy.enabled=true",
        "--set-json",
        'petstore.networkPolicy.ingressFrom=[{"namespaceSelector": {"matchLabels": '
        '{"kubernetes.io/metadata.name": "envoy-gateway-system"}}}]',
    ),
    "replicas": (
        "--set",
        "petstore.replicas=2",
    ),
    "celery": (
        "--set",
        "worker.enabled=true",
        "--set-json",
        'worker.command=["python", "-m", "celery", "--app", "worker:celery_app", '
        '"worker"]',
        "--set",
        "broker.enabled=true",
        "--set",
        "broker.existingSecret=celery",
    ),
    # A PersistentVolumeClaim and a ConfigMap in the app and the worker
    "extra-volumes": (
        "--set",
        "worker.enabled=true",
        "--set-json",
        'worker.command=["python", "-m", "celery", "--app", "worker:celery_app", '
        '"worker"]',
        "--set",
        "broker.existingSecret=celery",
        "--set-json",
        'petstore.extraVolumes=[{"name": "geoip", "persistentVolumeClaim": '
        '{"claimName": "geoip", "readOnly": true}}, {"name": "ca-bundle", '
        '"configMap": {"name": "ca-bundle"}}]',
        "--set-json",
        'petstore.extraVolumeMounts=[{"name": "geoip", "mountPath": "/data/geoip", '
        '"readOnly": true}, {"name": "ca-bundle", "mountPath": '
        '"/etc/ssl/custom/ca.crt", "subPath": "ca.crt", "readOnly": true}]',
    ),
}


@pytest.mark.parametrize("name", CASES)
def test_snapshot(chart: Path, name: str) -> None:
    """Rendered manifests equal the stored snapshot."""
    rendered = template(chart, *CASES[name])
    snapshot = SNAPSHOTS / f"{name}.yaml"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        SNAPSHOTS.mkdir(exist_ok=True)
        snapshot.write_text(rendered)
    assert snapshot.exists(), f"no snapshot {snapshot.name}"
    assert rendered == snapshot.read_text(), (
        f"output differs from {snapshot.name}; if intended, update the "
        "snapshots (with the Helm version of CI, see "
        ".github/actions/test-chart)"
    )


def test_no_stale_snapshots() -> None:
    """Every stored snapshot belongs to a case."""
    stored = {path.stem for path in SNAPSHOTS.glob("*.yaml")}
    assert stored == set(CASES)
