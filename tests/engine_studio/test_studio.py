import json
import os
import signal
import ssl
from datetime import timedelta
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import Event
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

import httpx
from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from redis import Redis
from rq import Queue, SimpleWorker
from rq.timeouts import JobTimeoutException, UnixSignalDeathPenalty

from adapters.engines.openai import OpenAICompletionModel
from adapters.engines.protocols import get_engine
from adapters.sources.history_publish import pin_history_output, publish_staging
from apps.accounts.models import Role
from apps.agent_debug.errors import DebugError
from apps.agent_debug.transport import TransportResult
from apps.engine_studio import jobs
from apps.engine_studio.models import EngineProfile, Provider, ProviderRevision, RuleVersion, StudioJob
from apps.engine_studio.runtime import build_engine, provider_key
from apps.ops_admin.models import AuditRecord
from apps.runs.engine_config import current_engine_snapshot
from apps.runs.models import Run
from apps.runs.services import row_engine
from tests.p01.factories import make_task, make_user, make_version
from tests.p13.test_skill_engine import model_transport
from tests.p16_real.test_reference_bundle import HS, release_fixture, write_json
from tests.p16_real.test_skill_precheck import payload

PAGE = "/ops/admin/engine-studio/"
API = "/api/v1/ops/system/engine-studio"
ENDPOINT = "https://provider.invalid/v1/chat/completions"
PUBLIC_ADDRESS = "8.8.8.8"


def completion_response(answer):
    body = json.dumps({"model": "unit-one", "choices": [{"message": {"content": json.dumps(answer)}}]}).encode()
    return httpx.Response(200, stream=httpx.ByteStream(body))


@override_settings(ENGINE_MODE="skill_openai", EXECUTOR_MODE="rq",
                   PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class EngineStudioTests(TestCase):
    def setUp(self):
        self.user = make_user("studio-operator", Role.OPERATOR)
        permission = Permission.objects.get(
            content_type__app_label="ops_admin", content_type__model="permissioncatalog", codename="manage_engine_studio",
        )
        self.user.user_permissions.add(permission)
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.user)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.release, self.release_metadata = release_fixture(self.root, reviewed=True)
        history = self.root / "input" / "history_records.json"
        history.parent.mkdir()
        write_json(history, {"schema_version": "p15.history.1",
                             "dataset": {"dataset_id": "studio-fixture", "synthetic": False}, "records": []})
        publish_staging(history.parent, self.root / "history", [history])
        self.generation = pin_history_output(self.root / "history").name
        self.suites = self.root / "suites"
        self.suites.mkdir()
        self.secrets = self.root / "secrets"
        self.endpoint = {"id": "fixture", "target": "external", "auth_mode": "bearer",
                         "url": ENDPOINT, "models": ["unit-one", "unit-two"]}
        env = patch.dict(os.environ, {
            "CUSTOMS_REFERENCE_RELEASE_DIR": "",
            "CUSTOMS_REFERENCE_PUBLISHED_DIR": str(self.root / "published"),
            "CUSTOMS_HISTORY_RECORDS_PATH": str(self.root / "history/history_records.json"),
            "OPS_DEBUG_ENDPOINTS": json.dumps([self.endpoint]),
            "OPS_DEBUG_MASTER_KEY": token_urlsafe(32),
            "OPS_DEBUG_DATA_KEY": token_urlsafe(32),
            "OPS_DEBUG_SECRET_STORE": str(self.secrets),
        })
        env.start()
        self.addCleanup(env.stop)
        config = override_settings(STUDIO_SUITE_ROOT=str(self.suites))
        config.enable()
        self.addCleanup(config.disable)
        self.enterContext(patch("apps.agent_debug.transport._public_address", return_value=PUBLIC_ADDRESS))
        response = self.client.get(PAGE)
        self.assertEqual(response.status_code, 200)
        self.csrf = response.cookies["csrftoken"].value

    def write(self, path, body=None, *, method="POST", key=None):
        return self.client.generic(method, API + path, json.dumps(body) if body is not None else b"",
                                   content_type="application/json", HTTP_X_CSRFTOKEN=self.csrf,
                                   HTTP_IDEMPOTENCY_KEY=key or token_urlsafe())

    def value(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content if response.status_code != status else "")
        return response.json()

    def provider(self, *, key=None, model="unit-one"):
        config = {"name": "合成 Provider", "model": model, "endpoint_id": "fixture", "timeout": 17, "temperature": 0.3}
        return self.value(self.write("/providers", {**config, "api_key": key or token_urlsafe()}))

    def rules(self):
        return {kind: self.value(self.write("/rules", {"kind": kind, "content": content}))["id"]
                for kind, content in self.value(self.client.get(API + "/rule-defaults")).items()}

    def candidate(self, revision, rules, **changes):
        return self.write("/profiles", {"name": "合成 Profile", "provider_revision": revision,
                                       "release_id": self.release.name, "history_generation": self.generation,
                                       "enabled_tools": ["tariff", "elements", "history"], **rules, **changes})

    def submit_job(self, path, body=None, *, key=None):
        with patch("apps.engine_studio.jobs._enqueue") as enqueue, self.captureOnCommitCallbacks(execute=True):
            response = self.write(path, body, key=key)
        return self.value(response), enqueue

    def gold_suite(self):
        cases = [
            {"id": "sparse", "name": "合成稀疏记录", "expected_hs": None, "expected_missing": ["material", "usage"]},
            {"id": "full", "name": "合成完整记录", "attributes": {"material": "钢", "usage": "合成试验"},
             "expected_hs": HS},
        ]
        expert = {"id": "unknown", "description": "合成业务评测契约", "synthetic": False, "submitted_hs": HS,
                  "elements_text": "", "direction": "unknown", "tariff_version": None, "declaration_date": None,
                  "expected_evidence_status": "query_failed",
                  "expected_verdicts": dict.fromkeys(("elements", "images", "tax", "regulatory"), "unknown")}
        suite = {"id": "studio-gold", "label": "合成业务评测契约", "synthetic": False, "precheck": cases,
                 "precheck_thresholds": {"min_accuracy": 1, "min_gap_hit_rate": 1},
                 "expert_gold": {"suite_id": "studio-d11", "annotated_by": "Test fixture", "annotated_at": "2026-11-30",
                                 "thresholds": {"min_conflict_recall": 0}, "cases": [expert]}}
        write_json(self.suites / "studio-gold.json", suite)
        return suite

    def complete_evaluation(self, profile, *, suite_id="studio-gold", good=True):
        row, enqueued = self.submit_job(f"/profiles/{profile['id']}/evaluations", {"suite_id": suite_id})
        enqueued.assert_called_once()

        def respond(request):
            body = json.loads(request.content)
            facts = json.loads(body["messages"][1]["content"])["facts"]
            full = facts["name"] == "合成完整记录"
            answer = {"candidates": [{"hs": HS, "evidence_ids": []}] if full else [],
                      "suggested_hs": HS if full and good else None,
                      "missing_facts": [] if full else ["material", "usage"]}
            return completion_response(answer)

        with model_transport(respond):
            jobs.perform(row["id"])
        return self.value(self.client.get(API + f"/jobs/{row['id']}"))

    def test_explicit_permission_and_csrf_for_html_and_api(self):
        outsider = make_user("studio-outsider", Role.OPERATOR)
        outsider.is_staff = outsider.is_superuser = True
        outsider.save(update_fields=["is_staff", "is_superuser"])
        client = Client()
        self.assertEqual(client.get(PAGE).status_code, 401)
        client.force_login(outsider)
        self.assertEqual(client.get(PAGE).status_code, 403)
        self.assertEqual(client.get(API + "/state").status_code, 403)
        self.assertEqual(client.post(API + "/rules", {"kind": "skill", "content": "x"},
                                     content_type="application/json").status_code, 403)
        no_csrf = self.client.post(API + "/rules", {"kind": "skill", "content": "x"}, content_type="application/json")
        self.assertEqual(no_csrf.status_code, 403)
        self.assertEqual(no_csrf.json()["error"]["code"], "csrf_failed")
        self.assertFalse(RuleVersion.objects.exists())
        self.assertTrue(AuditRecord.objects.filter(event_type="engine_studio.open_denied").exists())
        self.assertContains(self.client.get("/ops/admin/"), PAGE)

    def test_provider_revisions_probe_archive_and_credential_free_export(self):
        ephemeral = token_urlsafe()
        revision = self.provider(key=ephemeral)
        stored = ProviderRevision.objects.get(pk=revision["id"])
        self.assertTrue(provider_key(stored) == ephemeral)
        self.assertFalse(ephemeral in (self.secrets / stored.secret_ref).read_text())
        self.assertFalse(ephemeral in json.dumps(revision) or stored.secret_ref in json.dumps(revision))
        update_path = f"/providers/{revision['provider_id']}"
        updated = self.value(self.write(update_path, {"name": revision["name"], "endpoint_id": "fixture",
                                                     "model": "unit-two"}, method="PUT"))
        self.assertEqual(updated["number"], 2)
        self.assertTrue(provider_key(ProviderRevision.objects.get(pk=updated["id"])) == ephemeral)
        self.assertEqual(stored.model, "unit-one")
        with self.assertRaises(ValidationError):
            ProviderRevision.objects.filter(pk=stored.pk).update(model="changed")

        probe_path = f"/providers/{updated['id']}/probe"
        idem = token_urlsafe()
        probe, enqueue = self.submit_job(probe_path, key=idem)
        enqueue.assert_called_once()
        replay, enqueue = self.submit_job(probe_path, key=idem)
        self.assertEqual(replay["id"], probe["id"])
        enqueue.assert_not_called()
        with patch("apps.engine_studio.jobs.send", return_value=TransportResult('{"ok":true}', 200, "unit-two")) as send:
            jobs.perform(probe["id"])
            jobs.perform(probe["id"])
        send.assert_called_once()
        self.assertTrue(send.call_args.args[2] == ephemeral)
        self.assertEqual(self.value(self.client.get(API + f"/jobs/{probe['id']}"))["result"], {"http_status": 200})

        profile = self.value(self.candidate(updated["id"], self.rules()))
        response = self.write(f"/profiles/{profile['id']}/export")
        exported = self.value(response)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(exported["provider"]["model"], "unit-two")
        self.assertFalse(ephemeral in response.content.decode() or stored.secret_ref in response.content.decode())
        self.assertTrue({"skill", "precheck_prompt", "expert_prompt"} == exported["rules"].keys())
        self.value(self.write(update_path, method="DELETE"))
        self.assertEqual(self.write(probe_path).status_code, 409)
        self.assertTrue(AuditRecord.objects.filter(event_type="engine_studio.profile.exported").exists())
        self.assertFalse(ephemeral in json.dumps(list(AuditRecord.objects.values_list("payload", flat=True))))

    def test_rule_diff_restore_and_validation_errors_are_scrubbed(self):
        revision = self.rules()
        task = RuleVersion.Kind.PRECHECK_PROMPT
        changed = self.value(self.write("/rules", {"kind": task, "content": "可控预审规则\n"}))
        diff = self.value(self.client.get(API + f"/rules/{revision[task]}/diff/{changed['id']}"))
        self.assertIn("+可控预审规则", diff["diff"])
        restored = self.value(self.write(f"/rules/{revision[task]}/restore"))
        self.assertEqual(restored["number"], changed["number"] + 1)
        self.assertEqual(restored["sha256"], RuleVersion.objects.get(pk=revision[task]).sha256)
        self.assertEqual(self.write("/rules", {"kind": "skill", "content": "缺少章节"}).status_code, 422)
        ephemeral = token_urlsafe()
        response = self.write("/providers", {"api_key": {"test-marker": ephemeral}})
        self.assertEqual(response.status_code, 422)
        self.assertFalse(ephemeral in response.content.decode())

    def test_failed_provider_save_discards_uncommitted_secret_for_debug_errors(self):
        with patch("apps.engine_studio.services.event", side_effect=DebugError("SECRET_UNAVAILABLE")):
            response = self.write("/providers", {"name": "合成失败版本", "endpoint_id": "fixture",
                                                 "model": "unit-one", "api_key": token_urlsafe()})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Provider.objects.exists())
        self.assertEqual(list(self.secrets.iterdir()), [])

    def test_reference_policy_uses_manifest_snapshot_for_options_and_execution(self):
        provider = self.provider()
        rules = self.rules()
        self.gold_suite()

        def scoped(user, *, kind, snapshot_id, **unused):
            expected = self.generation if kind == "history" else self.release_metadata["snapshot_id"]
            return snapshot_id == expected

        with override_settings(REFERENCE_BROWSER_SCOPE_POLICY=scoped):
            options = self.value(self.client.get(API + "/state"))["references"]
            self.assertEqual(options, {"releases": [self.release.name], "history_generations": [self.generation]})
            profile = self.value(self.candidate(provider["id"], rules))
            done = self.complete_evaluation(profile)
            self.assertTrue(done["result"].get("qualified"), done)
            path = f"/profiles/{profile['id']}"
            job, _ = self.submit_job(path + "/evaluations", {"suite_id": "studio-gold"})

        def unavailable(*args, **kwargs):
            raise RuntimeError("scope policy unavailable")

        publication = {"evaluation_id": done["id"], "expected_version": 0}
        with override_settings(REFERENCE_BROWSER_SCOPE_POLICY=unavailable):
            options = self.value(self.client.get(API + "/state"))["references"]
            self.assertEqual(options, {"releases": [], "history_generations": []})
            forbidden = self.value(self.candidate(provider["id"], rules), status=403)
            self.assertEqual(forbidden["error"]["code"], "snapshot_forbidden")
            with patch("apps.engine_studio.runtime.post_completion") as outbound:
                jobs.perform(job["id"])
                outbound.assert_not_called()
            self.assertEqual(StudioJob.objects.get(pk=job["id"]).error_code, "snapshot_forbidden")
            forbidden = self.value(self.write(path + "/publish", publication), status=403)
            self.assertEqual(forbidden["error"]["code"], "snapshot_forbidden")
        with override_settings(REFERENCE_BROWSER_SCOPE_POLICY=scoped):
            self.assertEqual(self.value(self.write(path + "/publish", publication))["active"], profile["id"])

    def test_published_profiles_pin_legacy_and_in_flight_runs_and_roll_back(self):
        self.gold_suite()
        provider = self.provider()
        rules = self.rules()
        task = make_task(self.user)
        version = make_version(task, self.user)
        legacy = Run.objects.create(task=task, version=version, kind=Run.Kind.PRECHECK)
        first = self.value(self.candidate(provider["id"], rules))
        job = self.complete_evaluation(first)
        self.assertTrue(job["result"].get("qualified"), job)
        self.assertEqual(job["result"]["gap_hit_rate"], 1)
        self.assertEqual(job["result"]["expert_accuracy"], 1)
        publish1 = self.value(self.write(f"/profiles/{first['id']}/publish", {"evaluation_id": job["id"], "expected_version": 0}))
        old_run = Run.objects.create(task=task, version=version, kind=Run.Kind.PRECHECK)
        self.assertEqual(old_run.engine_snapshot["profile_id"], first["id"])
        self.assertEqual(current_engine_snapshot(row_engine(legacy)), legacy.engine_snapshot)
        self.assertEqual(self.write(f"/providers/{provider['provider_id']}", method="DELETE").status_code, 409)
        default = self.value(self.write("/rollback", {"expected_version": publish1["version"]}))
        self.assertIsNone(default["active"])
        self.assertEqual(current_engine_snapshot(), legacy.engine_snapshot)
        self.assertEqual(current_engine_snapshot(row_engine(old_run)), old_run.engine_snapshot)
        publish1 = self.value(self.write(f"/profiles/{first['id']}/publish",
                                         {"evaluation_id": job["id"], "expected_version": default["version"]}))

        next_prompt = self.value(self.write("/rules", {"kind": "precheck_prompt", "content": "第二版预审规则"}))
        second = self.value(self.candidate(provider["id"], rules, precheck_prompt=next_prompt["id"], enabled_tools=[]))
        job2 = self.complete_evaluation(second)
        self.assertTrue(job2["result"].get("qualified"), job2)
        path = f"/profiles/{second['id']}/publish"
        self.assertEqual(self.write(path, {"evaluation_id": job2["id"], "expected_version": 0}).status_code, 409)
        publish2 = self.value(self.write(path, {"evaluation_id": job2["id"], "expected_version": publish1["version"]}))
        new_run = Run.objects.create(task=task, version=version, kind=Run.Kind.PRECHECK)
        self.assertEqual(new_run.engine_snapshot["profile_id"], second["id"])
        self.assertNotEqual(new_run.engine_snapshot["prompt_version"], old_run.engine_snapshot["prompt_version"])
        self.assertEqual(current_engine_snapshot(row_engine(old_run)), old_run.engine_snapshot)
        self.assertIsNone(row_engine(new_run).history_source)
        self.assertIsNotNone(row_engine(old_run).history_source)

        def model_call(request):
            self.assertEqual(request.url.host, PUBLIC_ADDRESS)
            self.assertEqual(request.headers["Host"], "provider.invalid")
            sent = json.loads(request.content)
            self.assertEqual(sent["model"], "unit-one")
            self.assertEqual(sent["temperature"], 0.3)
            self.assertEqual(sent["messages"][0]["content"], "第二版预审规则")
            return completion_response({"candidates": [], "suggested_hs": None, "missing_facts": ["material"]})

        with model_transport(model_call) as transport:
            output = row_engine(new_run).recommend(payload())
        transport.assert_called_once()
        self.assertIsNone(output.suggested_hs)
        rolled_back = self.value(self.write("/rollback", {"expected_version": publish2["version"]}))
        self.assertEqual(rolled_back["active"], first["id"])
        self.assertEqual(current_engine_snapshot(get_engine()), old_run.engine_snapshot)
        self.assertTrue(AuditRecord.objects.filter(event_type="engine_studio.profile.rolled_back").exists())

    def test_profile_probe_and_inference_share_proxy_and_tls_policy(self):
        revision = self.provider()
        candidate = self.value(self.candidate(revision["id"], self.rules()))
        engine = build_engine(EngineProfile.objects.get(pk=candidate["id"]))
        job, _ = self.submit_job(f"/providers/{revision['id']}/probe")
        proxy = "http://proxy.invalid:8080"
        client = httpx.AsyncClient
        settings_seen = []
        requests_seen = []

        def respond(request):
            requests_seen.append(request)
            if json.loads(request.content).get("stream") is False:
                return completion_response({"ok": True})
            return completion_response({"candidates": [], "suggested_hs": None, "missing_facts": ["material"]})

        def offline_client(**options):
            settings_seen.append(options.copy())
            options.pop("proxy")
            return client(transport=httpx.MockTransport(respond), **options)

        with (patch("apps.agent_debug.transport.httpx.AsyncClient", side_effect=offline_client),
              patch.dict(os.environ, {"HTTPS_PROXY": proxy, "https_proxy": proxy, "NO_PROXY": "", "no_proxy": ""})):
            jobs.perform(job["id"])
            engine.recommend(payload())
            os.environ["NO_PROXY"] = os.environ["no_proxy"] = "provider.invalid"
            engine.recommend(payload())
        self.assertEqual(StudioJob.objects.get(pk=job["id"]).result, {"http_status": 200})
        self.assertEqual([options["proxy"] for options in settings_seen], [proxy, proxy, None])
        for options in settings_seen[:2]:
            context = options["verify"]
            tls = context.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname=PUBLIC_ADDRESS)
            self.assertEqual(tls.server_hostname, "provider.invalid")
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)
        for sent in requests_seen:
            self.assertEqual(sent.url.host, PUBLIC_ADDRESS)
            self.assertEqual(sent.headers["Host"], "provider.invalid")
            self.assertEqual(sent.extensions["sni_hostname"], "provider.invalid")

    @skipUnless(hasattr(signal, "SIGALRM"), "requires the RQ Unix hard deadline")
    def test_rq_timeout_during_model_call_terminates_precheck_or_expert(self):
        suite = self.gold_suite()
        suite["expert_gold"]["cases"][0]["elements_text"] = "用途：合成试验"
        write_json(self.suites / "studio-gold.json", suite)
        revision = self.provider()
        profile = self.value(self.candidate(revision["id"], self.rules()))
        for stage in ("precheck", "expert"):
            with self.subTest(stage=stage):
                job, _ = self.submit_job(f"/profiles/{profile['id']}/evaluations", {"suite_id": "studio-gold"})
                entered, release = Event(), Event()

                def complete(packet):
                    if packet.get("stage", "expert") == stage:
                        entered.set()
                        release.wait(4)
                    return '{"candidates":[],"suggested_hs":null,"missing_facts":["material","usage"]}'

                try:
                    with (patch.object(OpenAICompletionModel, "complete", side_effect=complete) as model,
                          self.assertRaises(JobTimeoutException), UnixSignalDeathPenalty(1, JobTimeoutException)):
                        jobs.perform(job["id"])
                    self.assertTrue(entered.is_set())
                    self.assertEqual(model.call_count, 1 if stage == "precheck" else 3)
                    saved = StudioJob.objects.get(pk=job["id"])
                    self.assertEqual((saved.status, saved.error_code, saved.result), ("failed", "timeout", {}))
                finally:
                    release.set()

    def test_evaluation_renews_short_lease_between_cases(self):
        revision = self.provider()
        profile = self.value(self.candidate(revision["id"], self.rules()))
        job, _ = self.submit_job(f"/profiles/{profile['id']}/evaluations", {"suite_id": "studio-smoke"})
        started = timezone.now()
        duration = timedelta(seconds=revision["timeout"] + jobs.LEASE_GRACE)

        def score(suite, engine, *, before_case, execute):
            self.assertEqual(StudioJob.objects.get(pk=job["id"]).lease_until, started + duration)
            for seconds in (45, 90):
                clock.return_value = started + timedelta(seconds=seconds)
                before_case()
                self.assertEqual(StudioJob.objects.get(pk=job["id"]).lease_until, clock.return_value + duration)
            return {"qualified": False}

        with (patch("apps.engine_studio.jobs.timezone.now", return_value=started) as clock,
              patch("apps.engine_studio.jobs.score_profile", side_effect=score)):
            jobs.perform(job["id"])
        self.assertEqual(StudioJob.objects.get(pk=job["id"]).status, "succeeded")

    def test_unqualified_or_obsolete_evaluation_cannot_publish(self):
        suite = self.gold_suite()
        provider = self.provider()
        rules = self.rules()
        self.assertEqual(self.candidate(provider["id"], rules, enabled_tools=["unregistered"]).status_code, 422)
        self.assertEqual(self.candidate(provider["id"], rules, history_generation="").status_code, 422)
        profile = self.value(self.candidate(provider["id"], rules))
        path = f"/profiles/{profile['id']}/publish"
        for suite_id, good in (("studio-smoke", True), ("studio-gold", False)):
            with self.subTest(suite_id=suite_id):
                result = self.complete_evaluation(profile, suite_id=suite_id, good=good)
                self.assertEqual(result["status"], "succeeded", result)
                self.assertFalse(result["result"]["qualified"])
                self.assertEqual(self.write(path, {"evaluation_id": result["id"], "expected_version": 0}).status_code, 409)
        good = self.complete_evaluation(profile)
        self.assertTrue(good["result"].get("qualified"), good)
        suite["label"] = "已更新格式版本"
        write_json(self.suites / "studio-gold.json", suite)
        rejected = self.write(path, {"evaluation_id": good["id"], "expected_version": 0})
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["error"]["code"], "suite_changed")
        self.assertNotIn("profile_id", current_engine_snapshot())
        with self.assertRaises(ValidationError):
            EngineProfile.objects.filter(pk=profile["id"]).update(enabled_tools=["unknown"])

    def test_revoked_operator_and_expired_worker_are_fenced(self):
        revision = self.provider()
        probe, _ = self.submit_job(f"/providers/{revision['id']}/probe")
        self.user.user_permissions.clear()
        with patch("apps.engine_studio.jobs.send") as send:
            jobs.perform(probe["id"])
        send.assert_not_called()
        self.assertEqual(StudioJob.objects.get(pk=probe["id"]).error_code, "forbidden")

        stale = StudioJob.objects.create(kind=StudioJob.Kind.PROBE, provider_id=revision["id"],
                                       actor=self.user, request_id="lease-test", idempotency_hash="lease-test")
        claimed = jobs._claim(stale.pk)
        self.assertEqual(claimed.lease_until - claimed.started_at, timedelta(seconds=revision["timeout"] + jobs.LEASE_GRACE))
        StudioJob.objects.filter(pk=stale.pk).update(lease_until=timezone.now())
        jobs.expire_jobs()
        jobs._finish(claimed, {"http_status": 200})
        stale.refresh_from_db()
        self.assertEqual(stale.error_code, "worker_interrupted")
        self.assertEqual(stale.result, {})

    @skipUnless(os.environ.get("STUDIO_TEST_REDIS_URL"), "requires isolated test Redis")
    def test_rq_accepts_and_delivers_studio_job_without_duplicate_queue_entries(self):
        revision = self.provider()
        url = os.environ["STUDIO_TEST_REDIS_URL"]
        queue_name = f"engine-studio-test-{uuid4().hex}"
        queues = {**settings.RQ_QUEUES, queue_name: {"URL": url, "DEFAULT_TIMEOUT": 10}}
        with (Redis.from_url(url) as connection, override_settings(STUDIO_QUEUE_NAME=queue_name, RQ_QUEUES=queues),
              patch("django_rq.settings.QUEUES", queues)):
            queue = Queue(queue_name, connection=connection)
            with self.captureOnCommitCallbacks(execute=True):
                row = self.value(self.write(f"/providers/{revision['id']}/probe"))
            self.assertEqual(len(queue), 1)
            StudioJob.objects.filter(pk=row["id"]).update(dispatched_at=timezone.now() - jobs.REDELIVERY)
            jobs.dispatch_pending(job_id=row["id"])
            self.assertEqual(len(queue), 1)
            with patch("apps.engine_studio.jobs.send", return_value=TransportResult('{"ok":true}', 200, "unit-one")) as send:
                SimpleWorker([queue], connection=connection).work(burst=True, logging_level="WARNING")
            send.assert_called_once()
            self.assertEqual(StudioJob.objects.get(pk=row["id"]).result, {"http_status": 200})
