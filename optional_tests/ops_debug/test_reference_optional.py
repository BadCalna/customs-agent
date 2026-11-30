"""Optional regulatory failures cannot disable a valid pinned precheck release."""
from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from adapters.engines.reference_bundle import ReferenceBundle, ReferenceBundleConfig, ReferenceBundleError
from adapters.sources.tax_lookup import SourceStoreError, SourceStoreNotConfigured
from apps.agent_debug.engine import prepare
from apps.agent_debug.expert import DebugExpertAdapter, payload_for, safe_result
from tests.p16_real.test_reference_bundle import HS, SOURCE, dataset, payloads, release_fixture


def reference_data():
    data = payloads(reviewed=True)
    data["p17_regulatory"] = {
        "schema_version": "p17.regulatory.1",
        "dataset": {**dataset("p17_regulatory", reviewed=True), "source_type": "official_regulatory"},
        "versions": deepcopy(data["p14_tariff"]["versions"]),
        "records": [{"hs_code": HS, "version": "2026", "direction": "export", "state": "in_force",
                     "effective_from": "2026-11-16", "effective_to": "2026-12-31", "measures": [],
                     "source": {**SOURCE, "locator": "reg-row-1"}}],
    }
    return data


def broken_data(problem):
    data = reference_data()
    reg = data["p17_regulatory"]
    if problem == "schema":
        reg["schema_version"] = "PRIVATE-UNSUPPORTED-SCHEMA"
    elif problem == "records":
        del reg["records"]
    elif problem == "direction":
        reg["records"][0]["direction"] = "PRIVATE-BAD-DIRECTION"
    elif problem == "version":
        reg["records"][0]["version"] = "PRIVATE-UNDECLARED-VERSION"
    return data


def load_release(tmp_path, data, *, include_commentary=True):
    path, _ = release_fixture(tmp_path, data=data, reviewed=True)
    return ReferenceBundle.load(ReferenceBundleConfig(release_dir=path, include_commentary=include_commentary))


def regulatory_query():
    return {"hs_code_raw": HS, "direction": "export", "basis": {"declaration_date": "2026-11-18"}}


def precheck_input():
    return {"facts": {"name": "测试商品", "attributes": {}, "elements_text": "用途：测试"},
            "query_basis": {"declaration_date": "2026-11-18"}}


def test_valid_optional_regulatory_source_is_available_and_frozen(tmp_path):
    data = reference_data()
    path, _ = release_fixture(tmp_path, data=data, reviewed=True)
    bundle = ReferenceBundle.load(ReferenceBundleConfig(release_dir=path))
    result = bundle.regulatory_source.lookup(regulatory_query())
    assert result.query_status.value == "ok" and result.usable_as_basis
    assert result.outcome.value == "declared_none"
    assert bundle.source_metadata["p17_regulatory"]["status"] == "ready"
    before = bundle.regulatory_store.load()
    (path / "regulatory.json").write_text("{}", encoding="utf-8")
    returned = bundle.regulatory_store.load()
    returned.records[0].direction = "import"
    assert bundle.regulatory_store.load() == before


def test_absent_optional_regulatory_source_keeps_core_usable(tmp_path):
    bundle = load_release(tmp_path, payloads(reviewed=True))
    assert bundle.regulatory_source is None and bundle.regulatory_store is None
    assert "p17_regulatory" not in bundle.source_metadata
    assert bundle.hs_source.lookup({"hs_code_raw": HS, "basis": {"declaration_date": "2026-11-18"}}).declaration_ready


@pytest.mark.parametrize("problem", ["schema", "records", "direction", "version"])
@pytest.mark.parametrize("include_commentary", [False, True])
def test_invalid_optional_snapshot_isolated_from_default_core_load(tmp_path, problem, include_commentary):
    bundle = load_release(tmp_path, broken_data(problem), include_commentary=include_commentary)
    assert bundle.hs_source.lookup({"hs_code_raw": HS, "basis": {"declaration_date": "2026-11-18"}}).declaration_ready
    assert bundle.regulatory_source is not None and bundle.regulatory_store is not None
    with pytest.raises(SourceStoreError) as failure:
        bundle.regulatory_store.load()
    assert not isinstance(failure.value, SourceStoreNotConfigured)
    assert "PRIVATE" not in str(failure.value) and failure.value.__cause__ is None
    metadata = bundle.source_metadata["p17_regulatory"]
    assert metadata["status"] == "query_failed" and metadata["error_code"] == "REG_SNAPSHOT_INVALID"
    assert metadata["authoritative"] is False and metadata["versions"] == []
    assert "PRIVATE" not in json.dumps(metadata)
    result = bundle.regulatory_source.lookup(regulatory_query())
    assert result.query_status.value == "source_unreadable"
    assert result.evidence_status.value == "query_failed" and result.outcome.value == "unknown"
    assert not result.usable_as_basis and result.evidence == []
    assert "PRIVATE" not in result.model_dump_json()


def test_invalid_optional_records_do_not_block_precheck_prepare_or_recommend(tmp_path):
    bundle = load_release(tmp_path, broken_data("records"))
    materials = SimpleNamespace(bundle=bundle, snapshot_id="unit-contract-aabbccddeeff", map_digest="")
    payload, adapter, packet, body, versions = prepare(precheck_input(), "live", "debug-model", materials)
    assert packet["stage"] == "precheck" and body and versions["bundle_fingerprint"] == bundle.fingerprint
    model = Mock()
    model.complete.return_value = {"candidates": [], "suggested_hs": None, "missing_facts": []}
    adapter.model = model
    output = adapter.recommend(payload)
    assert model.complete.call_count == 1 and output.suggested_hs is None


@pytest.mark.django_db(transaction=True)
def test_live_precheck_http_and_worker_remain_usable_with_invalid_optional_records(tmp_path, settings, user):
    from apps.agent_debug.transport import TransportResult
    from apps.agent_debug.worker import work_once
    from .test_materials import _live_connection
    from .test_workflow import API, _client, _post

    path, _ = release_fixture(tmp_path, data=broken_data("records"), reviewed=True)
    settings.OPS_DEBUG_PUBLISHED_DIR = str(path.parent.parent)
    settings.OPS_DEBUG_EVIDENCE_MAP_ROOT = ""
    _live_connection(settings, target="local")
    client = _client(user)
    assert client.get("/ops/debug/").status_code == 200
    preview = _post(client, "previews", {"mode": "live", "sample_id": "fixture-demo"}, 201)
    queued = _post(client, "runs", {"ticket": preview["ticket"]}, 202)
    calls = []

    def transport(endpoint, wire, key):
        calls.append(wire)
        packet = json.loads(json.loads(wire)["messages"][1]["content"])
        assert packet["stage"] == "precheck"
        return TransportResult(text='{"candidates":[],"suggested_hs":null,"missing_facts":[]}',
                               http_status=200, model="debug-model")

    assert work_once(transport=transport) and len(calls) == 1
    result = client.get(API + f"runs/{queued['id']}").json()
    assert result["status"] == "succeeded" and result["stage"] == "precheck"
    assert "findings" not in result and result["outbound_counts"]["parsed"] == 1


def test_expert_consuming_invalid_optional_source_is_query_failed_not_no_requirements(tmp_path):
    bundle = load_release(tmp_path, broken_data("records"))
    source = {**precheck_input(), "stage": "expert_check",
              "expert": {"submitted_hs": HS, "supplier_tax_rate_raw": "0%", "direction": "export"}}
    source["facts"]["elements_text"] = ""
    adapter = DebugExpertAdapter(source, "live", SimpleNamespace(bundle=bundle))
    payload = payload_for(source, "live")
    assert adapter.build_request(payload)["model_required"] is False
    model = Mock(side_effect=AssertionError("source-only must not dispatch"))
    result = safe_result(adapter.execute(payload, model))
    model.complete.assert_not_called()
    assert result["evidence_status"] == "query_failed"
    assert result["regulatory"] == {"outcome": "unknown", "verified": False, "measures": []}
    assert next(f for f in result["findings"] if f["aspect"] == "regulatory")["verdict"] == "unknown"
    codes = {g["code"] for g in result["gaps"]}
    assert "REG_QUERY_FAILED" in codes
    assert "REG_SOURCE_UNCONFIGURED" not in codes and "REG_NOT_FOUND" not in codes


@pytest.mark.parametrize("corruption", ["bytes", "sha256", "file", "undeclared", "fingerprint"])
def test_optional_parser_isolation_never_bypasses_release_integrity(tmp_path, corruption):
    path, release = release_fixture(tmp_path, data=broken_data("records"), reviewed=True)
    if corruption == "bytes":
        (path / "regulatory.json").write_bytes((path / "regulatory.json").read_bytes() + b" ")
    elif corruption == "sha256":
        raw = (path / "regulatory.json").read_bytes()
        (path / "regulatory.json").write_bytes(raw.replace(b"p17.regulatory.1", b"p17.regulatory.2"))
    elif corruption == "file":
        release["files"]["p17_regulatory"]["file"] = "../regulatory.json"
    elif corruption == "undeclared":
        del release["files"]["p17_regulatory"]
    else:
        release["converter_version"] = "tampered"
    (path / "release.json").write_text(json.dumps(release), encoding="utf-8")
    with pytest.raises(ReferenceBundleError):
        ReferenceBundle.load(ReferenceBundleConfig(release_dir=path))


@pytest.mark.parametrize("meta_change", [
    {"synthetic": True}, {"source_type": "third_party"}, {"dataset_id": ""},
    {"authority": "INVALID"}, {"retrieved_at": "INVALID"}, {"review_status": "INVALID"},
])
def test_optional_parser_isolation_never_bypasses_source_metadata(tmp_path, meta_change):
    data = broken_data("records")
    data["p17_regulatory"]["dataset"].update(meta_change)
    path, _ = release_fixture(tmp_path, data=data, reviewed=True)
    with pytest.raises(ReferenceBundleError):
        ReferenceBundle.load(ReferenceBundleConfig(release_dir=path))
