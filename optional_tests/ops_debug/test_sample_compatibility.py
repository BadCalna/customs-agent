"""New built-ins must not take over an already configured sample identity."""
from copy import deepcopy
import json

import pytest

from apps.agent_debug.contracts import PreviewIn, RunIn, digest
from apps.agent_debug.engine import prepare
from apps.agent_debug.security import open_data
from apps.agent_debug.services import (
    _input, create_preview, create_run, external_packet_digest, samples,
)
from apps.agent_debug.worker import work_once

from .fixture import make_published
from .test_materials import _live_connection
from .test_workflow import API, _client


def legacy_sample():
    return {"id": "expert-demo", "label": "原有预审样例",
            "facts": {"name": "测试连接线", "attributes": {"material": "铜"},
                      "elements_text": "用途:传输"},
            "query_basis": {"declaration_date": "2026-11-18", "tariff_version": "2026"}}


def test_configured_expert_demo_remains_the_original_precheck(settings):
    row = legacy_sample()
    settings.OPS_DEBUG_SAMPLES = [row]
    registry = samples()
    label, source, kind = registry["expert-demo"]
    assert label == row["label"] and kind == "approved_sample"
    assert source == _input(row["facts"], row["query_basis"])
    assert source.get("stage", "precheck") == "precheck" and "expert" not in source
    expert = [(key, value) for key, value in registry.items() if value[1].get("stage") == "expert_check"]
    assert len(expert) == 1 and expert[0][0] != "expert-demo" and expert[0][1][2] == "mock_sample"


@pytest.mark.django_db(transaction=True)
def test_existing_precheck_id_keeps_http_run_and_rerun_semantics(tmp_path, settings, user):
    settings.OPS_DEBUG_SAMPLES = [legacy_sample()]
    release, _, maps = make_published(tmp_path)
    settings.OPS_DEBUG_PUBLISHED_DIR = str(release.parent.parent)
    settings.OPS_DEBUG_EVIDENCE_MAP_ROOT = str(maps.parent)
    _live_connection(settings, target="local")
    client = _client(user)
    assert client.get("/ops/debug/").status_code == 200
    listed = client.get(API + "capabilities").json()["samples"]
    assert next(row for row in listed if row["id"] == "expert-demo")["stage"] == "precheck"
    data = PreviewIn(mode="mock", sample_id="expert-demo")
    preview = create_preview(user, data)
    assert "stage" not in preview
    run = create_run(user, RunIn(ticket=preview["ticket"]), digest("legacy-precheck-run"), __import__("uuid").uuid4())
    protected = open_data(run.input_ciphertext, f"run:{run.pk}")
    assert protected["input"]["facts"]["name"] == legacy_sample()["facts"]["name"]
    assert work_once(transport=lambda *args: pytest.fail("mock dispatched"))
    detail = client.get(API + f"runs/{run.pk}").json()
    assert detail["stage"] == "precheck" and "findings" not in detail
    rerun = create_preview(user, PreviewIn(mode="mock", parent_run_id=run.pk))
    assert "stage" not in rerun


@pytest.mark.django_db(transaction=True)
def test_existing_id_retains_exact_precheck_external_approval(tmp_path, settings, user):
    row = legacy_sample()
    settings.OPS_DEBUG_SAMPLES = [row]
    release, _, maps = make_published(tmp_path)
    settings.OPS_DEBUG_PUBLISHED_DIR = str(release.parent.parent)
    settings.OPS_DEBUG_EVIDENCE_MAP_ROOT = str(maps.parent)
    _live_connection(settings, target="external")
    from apps.agent_debug.materials import live_materials
    source = _input(row["facts"], row["query_basis"])
    expected = digest(prepare(source, "live", "debug-model", live_materials(user))[3])
    actual = external_packet_digest("expert-demo", "external-test", "debug-model")
    assert actual == expected
    settings.OPS_DEBUG_EXTERNAL_PACKET_DIGESTS = {"external-test": [actual]}
    preview = create_preview(user, PreviewIn(mode="live", sample_id="expert-demo"))
    assert preview["packet_digest"] == expected and "stage" not in preview


@pytest.mark.parametrize("problem", ["invalid", "duplicate"])
def test_invalid_or_ambiguous_configured_id_is_never_replaced_with_mock(settings, problem):
    row = legacy_sample()
    settings.OPS_DEBUG_SAMPLES = [row, deepcopy(row)] if problem == "duplicate" else [{**row, "facts": {}}]
    registry = samples()
    assert "expert-demo" not in registry
    assert any(value[1].get("stage") == "expert_check" for value in registry.values())


def test_builtin_expert_id_stays_available_without_configured_collision(settings):
    settings.OPS_DEBUG_SAMPLES = []
    registry = samples()
    assert registry["expert-demo"][1]["stage"] == "expert_check"
    assert registry["expert-demo"][2] == "mock_sample"


@pytest.mark.parametrize("encoding", ["list", "json"])
def test_expert_fallback_does_not_take_a_second_valid_configured_id(settings, encoding):
    rows = [legacy_sample(), {**legacy_sample(), "id": "builtin-expert-demo", "label": "另一个原样例"}]
    settings.OPS_DEBUG_SAMPLES = json.dumps(rows, ensure_ascii=False) if encoding == "json" else rows
    registry = samples()
    assert registry["expert-demo"][2] == registry["builtin-expert-demo"][2] == "approved_sample"
    expert = [key for key, value in registry.items() if value[1].get("stage") == "expert_check"]
    assert len(expert) == 1 and expert[0] not in {row["id"] for row in rows}
