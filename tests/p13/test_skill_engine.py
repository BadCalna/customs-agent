import io
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from adapters.engines.protocols import get_engine
from adapters.engines.reference_bundle import ReferenceBundleError
from adapters.engines.skill_precheck import DEFAULT_SKILL_PATH
from adapters.files.ooxml import Workbook
from adapters.sources.history_publish import publish_staging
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
from tests.p06.samples import sample
from tests.p16_real.test_reference_bundle import HS, payloads, release_fixture, write_json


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
             patch("adapters.engines.openai.request.build_opener") as transport:
            with self.assertRaisesRegex(ReferenceBundleError, "CUSTOMS_HISTORY_RECORDS_PATH"):
                get_engine()
        transport.assert_not_called()

    def test_queued_engine_uses_original_p23_and_p15_after_publication_switch(self):
        with patch("adapters.engines.openai.request.build_opener") as transport:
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

    def test_workbench_precheck_export_and_expert_retry_use_live_composition(self):
        supplier = make_user("skill-supplier", Role.SUPPLIER)
        operator = make_user("skill-operator", Role.OPERATOR)
        expert = make_user("skill-expert", Role.EXPERT)
        self.client.force_login(supplier)
        upload = self.client.post("/api/v1/tasks", {"file": SimpleUploadedFile("合成.xlsx", sample())},
                                  HTTP_IDEMPOTENCY_KEY="skill-upload")
        self.assertEqual(upload.status_code, 200)
        precheck = Run.objects.get(pk=upload.json()["precheck_run_id"])
        seen = []
        expert_retried = False

        def complete(req, *, timeout):
            nonlocal expert_retried
            self.assertEqual(req.full_url, "https://provider.invalid/v1/chat/completions")
            self.assertTrue(req.get_header("Authorization") == f"Bearer {settings.CUSTOMS_AI_API_KEY}")
            self.assertEqual(timeout, settings.CUSTOMS_AI_TIMEOUT_SECONDS)
            wire = json.loads(req.data)
            self.assertEqual(wire["model"], "unit-model")
            packet = json.loads(wire["messages"][1]["content"])
            seen.append(packet)
            if packet.get("stage") == "precheck":
                self.assertNotIn("0000000000", json.dumps(packet["facts"]))
                self.assertEqual(packet["skill"]["name"], "steel-hs-declaration")
                missing = ["material"] if packet["facts"]["name"] == "合成部件1" else []
                answer = {"candidates": [{"hs": HS, "evidence_ids": []}], "suggested_hs": HS, "missing_facts": missing}
            else:
                self.assertEqual(packet["facts"]["submitted_hs"], HS)
                if not expert_retried and packet["facts"]["name"] == "合成部件1":
                    expert_retried = True
                    raise HTTPError(req.full_url, 429, "test limit", None, None)
                answer = {"elements_semantic_conflict": False, "elements_conflict_reason": "",
                          "image_verdict": "unknown", "image_reason": "", "suggested_hs": None}
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(answer)}}]}).encode())

        with patch("adapters.engines.openai.request.build_opener") as transport:
            transport.return_value.open.side_effect = complete
            perform_work(str(precheck.pk))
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
        self.assertEqual(list(result.attempt_records.order_by("number").values_list("status", flat=True)),
                         ["failed", "succeeded"])
