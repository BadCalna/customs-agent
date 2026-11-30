"""RQ entry point: only a server-generated run identifier enters the broker."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import timedelta
from time import monotonic

from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.utils import timezone
from rq.timeouts import JobTimeoutException

from adapters.engines.mock import EngineTechnicalError
from adapters.engines.reference_bundle import ReferenceBundleError
from apps.reviews.models import ImportJob, Task
from . import services
from .models import Run, RunAttempt, RunWork


def perform_work(run_id):
    deadline = monotonic() + max(1, settings.CUSTOMS_QUEUE_TIMEOUT - min(5, settings.CUSTOMS_QUEUE_TIMEOUT / 10))
    if not connection.in_atomic_block:
        close_old_connections()
    token = services.claim_work(run_id)
    if token is None:
        return
    try:
        run = Run.objects.select_related("version", "submission").get(pk=run_id)
        job = ImportJob.objects.filter(precheck=run).first()
        if job and job.status != "succeeded":
            from apps.reviews.services.imports import ImportWorkerFenced, finish_import
            with transaction.atomic():
                Task.objects.select_for_update().get(pk=run.task_id)
                work = RunWork.objects.select_for_update().get(run=run)
                # The lease can change after claim_work returns: a stalled
                # worker may resume after recovery has handed the run to a
                # newer worker.  Do not consume an attempt for that stale
                # owner, or leave a running attempt with a dead token.
                if (work.state != "running" or str(work.token) != str(token)
                        or not work.lease_until or work.lease_until <= timezone.now()):
                    return
                exhausted = work.import_attempts >= settings.CUSTOMS_ROW_MAX_ATTEMPTS
                if not exhausted:
                    work.import_attempts += 1
                    work.save(update_fields=["import_attempts", "updated_at"])
                    import_attempt = RunAttempt.objects.create(
                        run=run, number=work.import_attempts, token=token,
                        input_hash=job.sha256,
                    )
            if exhausted:
                _import_exhausted_if_owner(run, token, job)
                return
            try:
                finish_import(str(job.pk), defer_precheck=True, worker_token=token)
            except ImportWorkerFenced:
                return
            except Exception as exc:
                cause = getattr(exc, "details", {}).get("cause", {})
                error_code = cause.get("code", type(exc).__name__)
                RunAttempt.objects.filter(pk=import_attempt.pk, status="running").update(
                    status="failed", error_code=error_code[:100], finished_at=timezone.now())
                _import_failed(run, token, type(exc).__name__)
                return
            RunAttempt.objects.filter(pk=import_attempt.pk, status="running").update(
                status="succeeded", result={"phase": "import", "sha256": job.sha256}, finished_at=timezone.now())
        with transaction.atomic():
            Task.objects.select_for_update().get(pk=run.task_id)
            services.register_run(run)
        item_ids = run.items.filter(status="queued").order_by("item__source_row").values_list("item_id", flat=True)
        # The composite's adapters handle provider exceptions internally.
        # Keep RQ's hard timeout on the coordinator even with one model slot.
        if settings.CUSTOMS_ROW_CONCURRENCY == 1 and run.engine_snapshot.get("engine_mode") != "skill_openai":
            _serial_rows(run, token, deadline, item_ids)
            services.finish_pass(run_id, token)
        elif _parallel_rows(run, token, deadline, iter(item_ids)):
            services.finish_pass(run_id, token)
    finally:
        if not connection.in_atomic_block:
            close_old_connections()


def _serial_rows(run, token, deadline, item_ids):
    for item_id in item_ids:
        if monotonic() >= deadline or not services.renew_lease(run.pk, token):
            break
        attempt = services.begin_attempt(run.pk, item_id, token)
        if attempt is None:
            continue
        try:
            output = services.evaluate_row(run, attempt.row.item)
        except JobTimeoutException:
            raise
        except Exception as exc:
            services.finish_attempt(attempt.pk, token, error=exc)
        else:
            services.finish_attempt(attempt.pk, token, output=output)
        services.renew_lease(run.pk, token)


def _parallel_rows(run, token, deadline, item_ids):
    # RQ owns the hard deadline. Stop admitting rows at the pass deadline,
    # but keep the lease while draining in-flight calls or until RQ interrupts.
    try:
        engine = services.row_engine(run)
    except (ReferenceBundleError, EngineTechnicalError):
        # finish_pass rechecks the frozen engine with the same token. It
        # releases the lease immediately even if the source recovered in between.
        return True
    limit = settings.CUSTOMS_ROW_CONCURRENCY
    heartbeat = min(5.0, settings.CUSTOMS_QUEUE_LEASE_SECONDS / 3)
    pool = ThreadPoolExecutor(max_workers=limit)
    pending = {}
    next_id = next(item_ids, None)
    try:
        while pending or next_id is not None:
            if not services.renew_lease(run.pk, token):
                return False
            while next_id is not None and len(pending) < limit and monotonic() < deadline:
                item_id, next_id = next_id, next(item_ids, None)
                attempt = services.begin_attempt(run.pk, item_id, token)
                if attempt is None:
                    if not services.renew_lease(run.pk, token):
                        return False
                    continue
                item = attempt.row.item
                try:
                    payload = services._payload(run, item)
                except JobTimeoutException:
                    raise
                except Exception as exc:
                    if not services.finish_attempt(attempt.pk, token, error=exc):
                        return False
                else:
                    pending[pool.submit(services.evaluate_payload, engine, payload, item.supplier_hs_raw)] = attempt
            if not pending:
                break
            done, _ = wait(pending, timeout=heartbeat, return_when=FIRST_COMPLETED)
            for future in done:
                attempt = pending.pop(future)
                try:
                    output = future.result()
                    services.attach_history(run, attempt.row.item, engine, output)
                except JobTimeoutException:
                    raise
                except Exception as exc:
                    written = services.finish_attempt(attempt.pk, token, error=exc)
                else:
                    written = services.finish_attempt(attempt.pk, token, output=output)
                if not written:
                    return False
        return True
    finally:
        # No pool task writes to the database, including a call returning after fencing.
        pool.shutdown(wait=False, cancel_futures=True)


@transaction.atomic
def _import_failed(run, token, error_code):
    Task.objects.select_for_update().get(pk=run.task_id)
    work = RunWork.objects.select_for_update().get(run=run)
    if (work.state != "running" or str(work.token) != token
            or not work.lease_until or work.lease_until <= timezone.now()):
        return
    work.state = "pending" if work.import_attempts < settings.CUSTOMS_ROW_MAX_ATTEMPTS else "done"
    work.token, work.lease_until, work.dispatched_at = None, None, None
    work.available_at = timezone.now() + timedelta(seconds=settings.CUSTOMS_RETRY_BACKOFF_SECONDS)
    work.last_error = error_code[:200]
    work.save()


@transaction.atomic
def _import_exhausted_if_owner(run, token, job):
    """Fence the terminal import failure before changing durable state."""
    Task.objects.select_for_update().get(pk=run.task_id)
    locked_run = Run.objects.select_for_update().get(pk=run.pk)
    locked_job = ImportJob.objects.select_for_update().get(pk=job.pk)
    work = RunWork.objects.select_for_update().get(run=locked_run)
    if (work.state != "running" or str(work.token) != str(token)
            or not work.lease_until or work.lease_until <= timezone.now()):
        return False
    if locked_job.status in (ImportJob.Status.SUCCEEDED, ImportJob.Status.SUPERSEDED):
        return False
    locked_job.status = ImportJob.Status.FAILED
    locked_job.error = {
        "code": "import_attempts_exhausted",
        "message": "文件解析中断次数达到上限，请重试原请求或联系维护人员",
    }
    locked_job.save(update_fields=["status", "error", "updated_at"])
    locked_run.status = Run.Status.FAILED
    locked_run.is_current = False
    locked_run.finished_at = timezone.now()
    locked_run.save(update_fields=["status", "is_current", "finished_at"])
    work.state = "done"
    work.token, work.lease_until, work.dispatched_at = None, None, None
    work.last_error = "import_attempts_exhausted"
    work.save(update_fields=["state", "token", "lease_until", "dispatched_at", "last_error", "updated_at"])
    return True
