from concurrent.futures import wait
from datetime import timedelta
from threading import Barrier, Event, Lock
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from adapters.engines.mock import EngineTechnicalError
from adapters.engines.reference_bundle import ReferenceBundleError
from apps.accounts.models import Role
from apps.runs import dispatch, services
from apps.runs.jobs import perform_work
from apps.runs.models import Run, RunWork
from tests.p01.factories import make_item, make_task, make_user, make_version


@override_settings(ENGINE_MODE="mock", EXECUTOR_MODE="rq", CUSTOMS_ROW_CONCURRENCY=2,
                   CUSTOMS_RETRY_BACKOFF_SECONDS=0,
                   PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ParallelRowsTests(TestCase):
    def setUp(self):
        supplier = make_user("parallel-supplier", Role.SUPPLIER)
        self.task = make_task(supplier)
        version = make_version(self.task, supplier)
        self.items = [make_item(version, row=index + 5, name=f"合成商品{index}") for index in range(4)]
        self.run = Run.objects.create(task=self.task, version=version, kind=Run.Kind.PRECHECK, is_current=True)
        services.register_run(self.run)

    def test_parallel_limit_and_only_failed_row_is_retried(self):
        evaluate = services.evaluate_payload
        barrier = Barrier(2, timeout=5)
        lock = Lock()
        active = peak = 0
        visits = []

        def evaluate_with_limit(engine, payload, original_hs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                visits.append(payload.name)
                visit_number = len(visits)
            try:
                if visit_number <= 2:
                    barrier.wait()
                if payload.name == "合成商品0" and visit_number <= 2:
                    raise TimeoutError("synthetic timeout")
                return evaluate(engine, payload, original_hs)
            finally:
                with lock:
                    active -= 1

        with self.assertLogs("apps.runs.services", level="WARNING") as logs, \
             patch.object(services, "evaluate_payload", side_effect=evaluate_with_limit):
            perform_work(str(self.run.pk))
            self.assertEqual(self.run.items.filter(status="succeeded").count(), 3)
            self.assertEqual(self.run.items.filter(status="queued").count(), 1)
            perform_work(str(self.run.pk))

        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "succeeded")
        self.assertEqual(peak, 2)
        self.assertEqual(len(visits), 5)
        self.assertEqual(visits.count("合成商品0"), 2)
        failed_attempt = self.run.items.get(item=self.items[0]).attempt_records.get(number=1)
        self.assertEqual(failed_attempt.error_code, "TimeoutError")
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"run_id={self.run.pk}", logs.output[0])
        self.assertIn(f"attempt_id={failed_attempt.pk}", logs.output[0])
        self.assertIn("error_code=TimeoutError", logs.output[0])
        self.assertNotIn("synthetic timeout", logs.output[0])

    def test_heartbeat_and_expired_token_fence_all_in_flight_outputs(self):
        evaluate = services.evaluate_payload
        release = Event()
        waited = False

        def blocked(engine, payload, original_hs):
            if not release.wait(timeout=5):
                raise AssertionError("coordinator did not release test calls")
            return evaluate(engine, payload, original_hs)

        def expire_during_wait(futures, **kwargs):
            nonlocal waited
            if not waited:
                waited = True
                return set(), futures
            self.assertGreaterEqual(renew.call_count, 2)
            RunWork.objects.filter(run=self.run).update(lease_until=timezone.now() - timedelta(seconds=1))
            self.assertEqual(dispatch.recover_expired(), 1)
            release.set()
            return wait(futures, **kwargs)

        with patch.object(services, "evaluate_payload", side_effect=blocked), \
             patch.object(services, "renew_lease", wraps=services.renew_lease) as renew, \
             patch("apps.runs.jobs.wait", side_effect=expire_during_wait):
            try:
                perform_work(str(self.run.pk))
            finally:
                release.set()
        self.assertEqual(self.run.items.filter(status="queued").count(), 4)
        for item in self.items[:2]:
            self.assertEqual(self.run.items.get(item=item).attempt_records.get().status, "interrupted")
        perform_work(str(self.run.pk))
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "succeeded")

    def test_permanent_input_rejection_uses_one_attempt(self):
        evaluate = services.evaluate_payload

        def fail_one(engine, payload, original_hs):
            if payload.name == "合成商品0":
                raise EngineTechnicalError("合成输入拒绝", code="input_rejected", retryable=False)
            return evaluate(engine, payload, original_hs)

        with self.assertLogs("apps.runs.services", level="WARNING") as logs, \
             patch.object(services, "evaluate_payload", side_effect=fail_one):
            perform_work(str(self.run.pk))
        rejected = self.run.items.get(item=self.items[0])
        self.assertEqual(rejected.status, "failed")
        self.assertEqual(rejected.attempt_records.get().error_code, "input_rejected")
        self.assertIn("error_code=input_rejected", logs.output[0])
        self.assertNotIn("合成输入拒绝", logs.output[0])
        self.assertEqual(self.run.items.filter(status="succeeded").count(), 3)

    def test_engine_initialization_failure_releases_lease(self):
        with patch.object(services, "row_engine", side_effect=ReferenceBundleError("synthetic interruption")):
            perform_work(str(self.run.pk))
        work = RunWork.objects.get(run=self.run)
        self.assertEqual(work.state, "pending")
        self.assertIsNone(work.token)
        self.assertIsNone(work.lease_until)

    def test_lease_loss_during_admission_stops_scan(self):
        begin = services.begin_attempt

        def expire_before_begin(*args):
            RunWork.objects.filter(run=self.run).update(lease_until=timezone.now() - timedelta(seconds=1))
            return begin(*args)

        with patch.object(services, "begin_attempt", side_effect=expire_before_begin) as attempts:
            perform_work(str(self.run.pk))
        attempts.assert_called_once()
        self.assertEqual(self.run.items.filter(status="queued").count(), 4)
