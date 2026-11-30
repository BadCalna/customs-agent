import asyncio
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings

from adapters.engines.mock import EngineTechnicalError
from adapters.engines.openai import OpenAICompletionModel
from adapters.engines.protocols import ExpertCheckInput, get_engine
from adapters.engines.reference_bundle import ReferenceBundle, ReferenceBundleError
from adapters.engines.skill_precheck import DEFAULT_SKILL_PATH
from adapters.files.ooxml import Workbook
from adapters.sources.history_publish import publish_staging
from adapters.sources.history_search import HistorySearchSource
from adapters.sources.reference_import import publish
from apps.accounts.models import Role
from apps.reviews.models import Confirmation, Task
from apps.reviews.schemas import SubmissionIn
from apps.reviews.services.claims import claim_task
from apps.reviews.services.submissions import create_submission
from apps.runs.engine_config import current_engine_snapshot
from apps.runs.jobs import perform_work
from apps.runs.models import Run
from tests.p01.factories import assign, make_user
from tests.p04.builders import build_package
from tests.p16_real.test_reference_bundle import HS, payloads, release_fixture, write_json
from tests.p16_real.test_skill_precheck import payload


def model_transport(handler):
    client = httpx.AsyncClient

    def offline_client(**options):
        options.pop("proxy", None)
        return client(transport=httpx.MockTransport(handler), **options)

    return patch("adapters.engines.openai.httpx.AsyncClient", side_effect=offline_client)


@override_settings(ENGINE_MODE="skill_openai", EXECUTOR_MODE="rq", CUSTOMS_ROW_CONCURRENCY=2,
                   CUSTOMS_RETRY_BACKOFF_SECONDS=0, CUSTOMS_AI_API_BASE="https://provider.invalid/v1",
                   CUSTOMS_AI_MODEL="unit-model",
                   PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SkillEngineTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.release, self.release_metadata = release_fixture(self.root, reviewed=True)
        self.publish_history("synthetic-history-1")
        self.env = patch.dict(os.environ, {
            "CUSTOMS_REFERENCE_RELEASE_DIR": "",
            "CUSTOMS_REFERENCE_PUBLISHED_DIR": str(self.root / "published"),
            "CUSTOMS_HISTORY_RECORDS_PATH": str(self.root / "history/history_records.json"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.settings_patch = override_settings(CUSTOMS_FILE_ROOT=self.root / "files",
                                                CUSTOMS_AI_API_KEY=token_urlsafe())
        self.settings_patch.enable()
        self.addCleanup(self.settings_patch.disable)

    def publish_history(self, dataset_id):
        staging = self.root / "staging"
        staging.mkdir(exist_ok=True)
        path = staging / "history_records.json"
        write_json(path, {
            "schema_version": "p15.history.1",
            "dataset": {"dataset_id": dataset_id, "synthetic": False},
            "records": [{
                "record_id": "UNIT-1", "historical_hs": HS, "historical_name": "合成部件1",
                "recorded_at": "2026-11-17", "outcome": "approved",
                "source": {"document": "UNIT-HISTORY-DOCUMENT", "locator": "item 1"},
            }],
        })
        publish_staging(staging, self.root / "history", [path])

    def test_runtime_skill_source_is_synced(self):
        doc = Path(settings.BASE_DIR) / "docs/skills/steel-hs-declaration/SKILL.md"
        self.assertEqual(DEFAULT_SKILL_PATH.read_text(encoding="utf-8"), doc.read_text(encoding="utf-8"))

    def test_missing_published_inputs_cannot_silently_fall_back(self):
        with patch.dict(os.environ, {"CUSTOMS_HISTORY_RECORDS_PATH": ""}), \
             patch("adapters.engines.openai.httpx.AsyncClient") as transport:
            with self.assertRaisesRegex(ReferenceBundleError, "CUSTOMS_HISTORY_RECORDS_PATH"):
                get_engine()
        transport.assert_not_called()

    def test_queued_engine_uses_original_p23_and_p15_after_publication_switch(self):
        with patch("adapters.engines.openai.httpx.AsyncClient") as transport:
            snapshot = current_engine_snapshot()
        transport.assert_not_called()
        self.assertNotIn(str(self.root), json.dumps(snapshot))
        self.assertFalse(settings.CUSTOMS_AI_API_KEY in json.dumps(snapshot))

        next_data = payloads(reviewed=True)
        next_data["p14_tariff"]["codes"][0]["description"] = "Second synthetic release"
        new_release, meta = release_fixture(self.root, data=next_data, reviewed=True, activate=False)
        current = self.root / "published" / "current"
        if publish.POINTER_BACKEND == "atomic_json":
            write_json(current.with_suffix(".json"), {
                "schema_version": "p23.current.1", "pointer_backend": "atomic_json",
                **{key: meta[key] for key in ("release_id", "release_fingerprint", "business_fingerprint", "review_status")},
            })
        else:
            current.unlink()
            current.symlink_to(f"releases/{new_release.name}", target_is_directory=True)
        self.publish_history("synthetic-history-2")
        next_snapshot = current_engine_snapshot()
        self.assertNotEqual(next_snapshot["reference"]["release_id"], snapshot["reference"]["release_id"])
        self.assertNotEqual(next_snapshot["reference"]["history_fingerprint"], snapshot["reference"]["history_fingerprint"])
        reopened = get_engine(snapshot=snapshot)
        self.assertEqual(current_engine_snapshot(reopened), snapshot)
        self.assertEqual(reopened.history_source.search({"name": "合成部件1"}).dataset.dataset_id, "synthetic-history-1")

    def test_snapshot_reuses_validated_files_and_excludes_transport_timeout(self):
        with patch.object(ReferenceBundle, "load", wraps=ReferenceBundle.load) as load:
            snapshot = current_engine_snapshot()
            get_engine(snapshot=snapshot)
            with override_settings(CUSTOMS_AI_TIMEOUT_SECONDS=90):
                self.assertEqual(current_engine_snapshot(), snapshot)
            load.assert_called_once()
            write_json(self.release / "tariff.json", {})
            with self.assertRaises(ReferenceBundleError):
                get_engine(snapshot=snapshot)
            self.assertEqual(load.call_count, 2)

    def test_workbench_product_specs_and_nonblocking_gaps(self):
        specification = 'DN50/PN16 220V/50Hz 1/2" kg/m³ t/h kW/h pcs/box Steel/Brass On/Off Φ50/Φ60 304（不锈钢）/316L'

        def handler(req):
            wire = json.loads(req.content)
            facts = json.loads(wire["messages"][1]["content"])["facts"]
            self.assertEqual(facts["name"], "合成部件 304/316L")
            self.assertEqual(facts["attributes"]["specification"], specification)
            self.assertIn("材质/用途", facts["elements_text"])
            self.assertIn("数字编号已隐去", facts["elements_text"])
            self.assertNotIn("1122334455", facts["elements_text"])
            self.assertEqual(facts["elements_text"].count("原编码已隐去"), 3)
            self.assertNotIn("5544332211", facts["elements_text"])
            self.assertNotIn("73071900", facts["elements_text"])
            self.assertIn("87654321", facts["elements_text"])
            self.assertIn("304/316L", facts["elements_text"])
            answer = {"candidates": [{"hs": HS, "evidence_ids": []}], "suggested_hs": HS,
                      "missing_facts": ["images", "process"]}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

        with model_transport(handler) as transport:
            output = get_engine().recommend(payload(
                name="合成部件 304/316L", attributes={"specification": specification},
                elements_text="材质/用途：钢制，合成图号1122334455，原编码：5544332211，"
                              "原HS：73071900 304/316L，原编码：无，料号87654321",
            ))
        transport.assert_called_once()
        self.assertEqual(output.suggested_hs, HS)
        self.assertNotIn("CANDIDATE_UNDECIDED", {gap.code for gap in output.gaps})
        self.assertEqual([gap.field for gap in output.gaps if gap.code == "MODEL_FACTS_PENDING"], ["process"])

    def test_workbench_path_and_secret_markers_are_not_sent_or_retried(self):
        for value in ("/tmp/A1/B2", "合成件 /private/AB/CD", "C:/A1/B2", "A1/../B2",
                      "../B2/C3", "relative/path", "https://unit.invalid/A1/B2",
                      "C:Steel/Brass", "/tmp/Steel/Brass", "Steel/../Brass", "Steel/Brass.xlsx",
                      "原编码：/private/A1", "原编码：无效", "api_key：synthetic-marker"):
            with self.subTest(value=value), patch("adapters.engines.openai.httpx.AsyncClient") as transport:
                with self.assertRaises(EngineTechnicalError) as caught:
                    get_engine().recommend(payload(elements_text=value))
                self.assertEqual(caught.exception.code, "input_rejected")
                self.assertFalse(caught.exception.retryable)
                transport.assert_not_called()

    def test_workbench_preserves_expert_schema_failure_code(self):
        facts = ExpertCheckInput(context=payload().context, submission_id="PRIVATE-SUBMISSION", submitted_hs=HS,
                                 name="合成部件1", elements_text="用途：合成试验")
        response = {"choices": [{"message": {"content": "synthetic invalid body"}}]}
        with model_transport(lambda _request: httpx.Response(200, json=response)):
            with self.assertRaises(EngineTechnicalError) as caught:
                get_engine().expert_check(facts)
        self.assertEqual(caught.exception.code, "invalid_model_json")
        self.assertNotIn("synthetic invalid body", str(caught.exception))

    def test_workbench_precheck_export_and_expert_retry_use_live_composition(self):
        supplier = make_user("skill-supplier", Role.SUPPLIER)
        operator = make_user("skill-operator", Role.OPERATOR)
        expert = make_user("skill-expert", Role.EXPERT)
        self.client.force_login(supplier)
        specs = ("304（不锈钢）/316L Φ50/Φ60", "图号1122334455 t/h kW/h pcs/box",
                 'DN50/PN16 220V/50Hz 1/2" Steel/Brass On/Off')
        workbook = build_package(declaration_rows=[
            ["SYNTHETIC-C", str(i), f"合成部件{i}", "0000000000", f"用途：合成试验 {spec}", "13%", None, ""]
            for i, spec in enumerate(specs, 1)
        ], packing_rows=[
            ["SYNTHETIC-C", str(i), f"合成部件{i}", "", spec, "M", "", 1, "件"]
            for i, spec in enumerate(specs, 1)
        ])
        original = Path(workbook.build(self.root / "synthetic.xlsx")).read_bytes()
        upload = self.client.post("/api/v1/tasks", {"file": SimpleUploadedFile("合成.xlsx", original)},
                                  HTTP_IDEMPOTENCY_KEY="skill-upload")
        self.assertEqual(upload.status_code, 200)
        precheck = Run.objects.get(pk=upload.json()["precheck_run_id"])
        seen = []
        expert_retried = False

        def complete(req):
            nonlocal expert_retried
            self.assertEqual(str(req.url), "https://provider.invalid/v1/chat/completions")
            self.assertTrue(req.headers["Authorization"] == f"Bearer {settings.CUSTOMS_AI_API_KEY}")
            self.assertEqual(req.extensions["timeout"]["read"], settings.CUSTOMS_AI_TIMEOUT_SECONDS)
            wire = json.loads(req.content)
            self.assertEqual(wire["model"], "unit-model")
            packet = json.loads(wire["messages"][1]["content"])
            seen.append(packet)
            if packet.get("stage") == "precheck":
                self.assertNotIn("0000000000", json.dumps(packet["facts"]))
                self.assertNotIn("1122334455", json.dumps(packet["facts"]))
                self.assertEqual(packet["skill"]["name"], "steel-hs-declaration")
                missing = ["material"] if packet["facts"]["name"] == "合成部件1" else []
                answer = {"candidates": [{"hs": HS, "evidence_ids": []}],
                          "suggested_hs": None if missing else HS, "missing_facts": missing}
            else:
                self.assertEqual(packet["facts"]["submitted_hs"], HS)
                if not expert_retried and packet["facts"]["name"] == "合成部件1":
                    expert_retried = True
                    return httpx.Response(429)
                answer = {"elements_semantic_conflict": False, "elements_conflict_reason": "",
                          "image_verdict": "unknown", "image_reason": "", "suggested_hs": None}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

        with model_transport(complete):
            with patch.object(HistorySearchSource, "search", autospec=True, side_effect=HistorySearchSource.search) as search:
                perform_work(str(precheck.pk))
            self.assertEqual(search.call_count, 3)
            self.assertEqual(len(seen), 3)
            precheck.refresh_from_db()
            self.assertEqual(precheck.status, "succeeded")
            row = precheck.items.get(item__name="合成部件1")
            self.assertIsNone(row.suggested_hs)
            self.assertEqual(row.result["result_mode"], "live")
            self.assertTrue(row.result["history_reference"]["reference_only"])
            self.assertNotIn("UNIT-HISTORY-DOCUMENT", json.dumps(row.result["evidence"]))
            self.assertEqual(next(issue["missing"] for issue in row.result["issues"]
                                  if issue["code"] == "MODEL_FACTS_PENDING"), "材质")

            task = Task.objects.get(pk=precheck.task_id)
            claim_task(operator, str(task.pk), "skill-claim")
            assign(task, expert, Role.EXPERT)
            task.refresh_from_db()
            self.client.force_login(operator)
            detail = self.client.get(f"/api/v1/versions/{precheck.version_id}/items/{row.item_id}")
            self.assertEqual(detail.status_code, 200)
            self.assertIn("材质", [issue["missing"] for issue in detail.json()["issues"]])
            export = self.client.post(f"/api/v1/versions/{precheck.version_id}/exports",
                                      data={"kind": "issues", "run_id": str(precheck.pk)},
                                      content_type="application/json")
            self.assertEqual(export.status_code, 200)
            sheet = Workbook(b"".join(export.streaming_content)).sheet("补料清单")
            exported = [(sheet.cell(f"D{number}").value, sheet.cell(f"F{number}").value)
                        for number in range(5, 30)]
            self.assertIn((f"{row.item.source_sheet}!第{row.item.source_row}行", "材质"), exported)

            items = []
            for item in precheck.version.items.all():
                confirmation = Confirmation.objects.create(item=item, revision=item.revision, confirmed_hs=HS,
                                                           previous_hs="", reason="合成验证", created_by=operator)
                items.append({"item_id": str(item.pk), "confirmation_id": str(confirmation.pk)})
            submission = create_submission(operator, str(task.pk), SubmissionIn(
                version_id=str(precheck.version_id), revision=task.revision, items=items,
            ), "skill-submit")
            expert_run = Run.objects.get(pk=submission["expert_run_id"])
            with override_settings(CUSTOMS_ROW_CONCURRENCY=1):
                perform_work(str(expert_run.pk))
                perform_work(str(expert_run.pk))

        expert_run.refresh_from_db()
        self.assertEqual(expert_run.status, "succeeded")
        result = expert_run.items.get(item_id=row.item_id)
        self.assertEqual(result.result["target_hs"], HS)
        self.assertEqual({finding["aspect"] for finding in result.result["findings"]},
                         {"elements", "images", "tax", "regulatory"})
        self.assertEqual(list(result.attempt_records.order_by("number").values_list("status", "error_code")),
                         [("failed", "http_429"), ("succeeded", "")])


@override_settings(CUSTOMS_AI_API_BASE="https://provider.invalid/v1", CUSTOMS_AI_MODEL="unit-model")
class SkillModelTransportTests(SimpleTestCase):
    def test_status_and_body_failures_have_distinct_redacted_codes(self):
        cases = [
            (400, b"provider diagnostic", "http_400", False),
            (401, b"provider diagnostic", "http_401", False),
            (429, b"provider diagnostic", "http_429", True),
            (502, b"provider diagnostic", "http_502", True),
            (200, b"x" * 65537, "response_too_large", True),
            (200, b"provider diagnostic", "invalid_model_envelope", True),
        ]
        with override_settings(CUSTOMS_AI_API_KEY=token_urlsafe()):
            for status, body, code, retryable in cases:
                def respond(_request):
                    return httpx.Response(status, content=body)

                with self.subTest(code=code), model_transport(respond):
                    with self.assertRaises(EngineTechnicalError) as caught:
                        OpenAICompletionModel().complete({"system": "synthetic instructions"})
                    self.assertEqual(caught.exception.code, code)
                    self.assertEqual(caught.exception.retryable, retryable)
                    self.assertNotIn("provider diagnostic", str(caught.exception))

    @override_settings(CUSTOMS_AI_TIMEOUT_SECONDS=0.05)
    def test_request_deadline_includes_dripping_response(self):
        class SlowBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(30):
                    await asyncio.sleep(0.01)
                    yield b"x"

        with override_settings(CUSTOMS_AI_API_KEY=token_urlsafe()), \
             model_transport(lambda _req: httpx.Response(200, stream=SlowBody())):
            with self.assertRaises(EngineTechnicalError) as caught:
                OpenAICompletionModel().complete({"system": "synthetic instructions"})
        self.assertEqual(caught.exception.code, "timeout")
