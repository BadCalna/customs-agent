"""Durable Studio work with bounded RQ delivery and fenced completion."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
import logging
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rq.job import JobStatus
from rq.timeouts import JobTimeoutException

from adapters.engines.mock import EngineTechnicalError
from adapters.engines.reference_bundle import ReferenceBundleError
from apps.accounts.errors import ApiError
from apps.agent_debug.connections import probe_body, validate_probe_response
from apps.agent_debug.errors import DebugError
from apps.agent_debug.transport import probe_timeout, send
from apps.ops_admin.models import AuditRecord
from apps.ops_admin.mutations import idempotency_key
from apps.ops_admin.security import digest as ops_digest, opaque, request_id
from evaluation.studio import score_profile

from .models import EngineProfile, Provider, ProviderRevision, StudioJob
from .runtime import build_engine, provider_endpoint, provider_key
from .services import authorize, check_reference_scope, event, get_record, locked_state
from .suites import load_suite

logger = logging.getLogger(__name__)
REDELIVERY = timedelta(seconds=30)
LEASE_GRACE = 60


def submit_probe(request, provider_revision_id):
    authorize(request.user)
    provider = get_record(ProviderRevision.objects.select_related("provider"), provider_revision_id)
    return _submit(request, StudioJob.Kind.PROBE, provider)


def submit_evaluation(request, profile_id, suite_id):
    authorize(request.user)
    profile = get_record(EngineProfile.objects.select_related("provider", "provider__provider"), profile_id)
    _, suite_hash = load_suite(suite_id)
    return _submit(request, StudioJob.Kind.EVALUATION, profile.provider, profile, suite_id, suite_hash)


@transaction.atomic
def _submit(request, kind, provider, profile=None, suite_id="", suite_hash=""):
    if settings.EXECUTOR_MODE != "rq":
        raise ApiError(409, "studio_queue_required", "探针和评测需要已配置的 RQ worker")
    locked_state()
    if Provider.objects.filter(pk=provider.provider_id, archived_at__isnull=False).exists():
        raise ApiError(409, "provider_archived", "该 Provider 已停用")
    key = ops_digest("engine_studio.job", idempotency_key(request))
    existing = StudioJob.objects.filter(actor=request.user, idempotency_hash=key).first()
    profile_id = profile.pk if profile else None
    if existing is not None:
        if (existing.kind, existing.provider_id, existing.profile_id, existing.suite_id, existing.suite_sha256) != (
            kind, provider.pk, profile_id, suite_id, suite_hash,
        ):
            raise ApiError(409, "idempotency_conflict", "此请求编号已用于另一项操作")
        return existing
    job = StudioJob.objects.create(
        kind=kind, provider=provider, profile=profile, suite_id=suite_id, suite_sha256=suite_hash,
        actor=request.user, request_id=request_id(request), idempotency_hash=key,
    )
    event(request, f"{job.kind}.queued", job)
    transaction.on_commit(partial(dispatch_pending, job_id=job.pk), robust=True)
    return job


def _enqueue(job_id):
    import django_rq
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    queue = settings.STUDIO_QUEUE_NAME
    connection = Redis.from_url(settings.RQ_QUEUES[queue]["URL"],
                                socket_connect_timeout=0.5, socket_timeout=0.5, retry=Retry(NoBackoff(), 0))
    try:
        broker = django_rq.get_queue(queue, connection=connection)
        broker_id = f"studio-{job_id}"
        existing = broker.fetch_job(broker_id)
        if existing is not None and existing.get_status() in (JobStatus.QUEUED, JobStatus.STARTED):
            return
        broker.enqueue(
            perform, str(job_id), job_id=broker_id,
            job_timeout=settings.RQ_QUEUES[queue]["DEFAULT_TIMEOUT"], result_ttl=60,
        )
    finally:
        connection.close()


def dispatch_pending(*, job_id=None, limit=24):
    now = timezone.now()
    eligible = StudioJob.objects.filter(status=StudioJob.Status.QUEUED).filter(
        Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - REDELIVERY),
    )
    if job_id is not None:
        eligible = eligible.filter(pk=job_id)
    for identifier in list(eligible.order_by("created_at").values_list("pk", flat=True)[:limit]):
        stamped = eligible.filter(pk=identifier).update(dispatched_at=now)
        if stamped:
            try:
                _enqueue(identifier)
            except Exception:
                StudioJob.objects.filter(pk=identifier, status=StudioJob.Status.QUEUED, dispatched_at=now).update(
                    dispatched_at=None,
                )
                logger.warning("Studio RQ dispatch deferred job_id=%s", identifier)


def _job_event(job, action, *, code="ok", outcome="success"):
    AuditRecord.objects.create(
        event_type=f"engine_studio.{job.kind}.{action}", target_type="studio.job", target_id=opaque(job.pk),
        actor_id=job.actor_id, request_id=job.request_id, summary_code=code,
        outcome=outcome, source="ops_admin", payload={},
    )


def _call_timeout(job):
    timeout = job.provider.timeout
    return min(timeout, probe_timeout()) if job.kind == StudioJob.Kind.PROBE else timeout


def _probe(provider, timeout):
    checked = send(provider_endpoint(provider), probe_body(provider.model), provider_key(provider),
                   timeout=timeout, use_proxy=True)
    return {"http_status": validate_probe_response(checked, provider.model)}


@transaction.atomic
def _claim(job_id):
    job = StudioJob.objects.select_for_update().filter(pk=job_id).first()
    if job is None or job.status != StudioJob.Status.QUEUED:
        return None
    now = timezone.now()
    job.status, job.token, job.started_at = StudioJob.Status.RUNNING, uuid4(), now
    job.lease_until = now + timedelta(seconds=_call_timeout(job) + LEASE_GRACE)
    job.save(update_fields=["status", "token", "started_at", "lease_until"])
    _job_event(job, "started")
    return job


def _finish_locked(job, result, error_code):
    job.status = StudioJob.Status.FAILED if error_code else StudioJob.Status.SUCCEEDED
    job.finished_at, job.token, job.lease_until = timezone.now(), None, None
    job.result, job.error_code = result, error_code
    job.save(update_fields=["status", "finished_at", "token", "lease_until", "result", "error_code"])
    _job_event(job, "finished", code=error_code or "ok", outcome="failure" if error_code else "success")


@transaction.atomic
def _finish(job, result, error_code=""):
    current = StudioJob.objects.select_for_update().get(pk=job.pk)
    if (current.status == StudioJob.Status.RUNNING and current.token == job.token
            and current.lease_until and current.lease_until > timezone.now()):
        _finish_locked(current, result, error_code)


def expire_jobs(*, limit=24):
    expired = StudioJob.objects.filter(status=StudioJob.Status.RUNNING, lease_until__lte=timezone.now())
    for job_id in list(expired.values_list("pk", flat=True)[:limit]):
        with transaction.atomic():
            job = expired.select_for_update().filter(pk=job_id).first()
            if job is not None:
                _finish_locked(job, {}, "worker_interrupted")


def perform(job_id):
    job = _claim(job_id)
    if job is None:
        return
    timeout = _call_timeout(job)
    lease_duration = timedelta(seconds=timeout + LEASE_GRACE)

    def verify_job():
        actor = get_user_model().objects.filter(pk=job.actor_id, is_active=True).first()
        authorize(actor)
        now = timezone.now()
        if not StudioJob.objects.filter(pk=job.pk, token=job.token, status=StudioJob.Status.RUNNING,
                                        lease_until__gt=now).update(lease_until=now + lease_duration):
            raise ApiError(409, "studio_fenced", "评测执行权已失效")
        return actor

    # RQ delivers its hard deadline to this thread. Adapter error handling
    # runs in the pool, so it cannot turn that signal into a row-level error.
    pool = ThreadPoolExecutor(max_workers=1)

    def execute(call, *args, **kwargs):
        return pool.submit(call, *args, **kwargs).result()

    try:
        actor = verify_job()
        provider = job.provider
        if provider.provider.archived_at:
            raise ApiError(409, "provider_archived", "该 Provider 已停用")
        if job.kind == StudioJob.Kind.PROBE:
            result = execute(_probe, provider, timeout)
        else:
            suite, fingerprint = load_suite(job.suite_id, job.suite_sha256)
            profile = EngineProfile.objects.select_related("provider", "skill", "precheck_prompt", "expert_prompt").get(
                pk=job.profile_id,
            )
            engine = execute(build_engine, profile)
            check_reference_scope(actor, engine.precheck.bundle, engine.reference_identity["history_generation"])
            result = score_profile(suite, engine, before_case=verify_job, execute=execute)
            result.update(profile_hash=profile.engine_snapshot["config_hash"], suite_sha256=fingerprint)
        _finish(job, result)
    except JobTimeoutException:
        _finish(job, {}, "timeout")
        raise
    except (ApiError, DebugError, EngineTechnicalError) as exc:
        _finish(job, {}, (exc.code or "engine_error")[:64].lower())
    except ReferenceBundleError:
        _finish(job, {}, "reference_not_ready")
    except Exception:
        _finish(job, {}, "execution_failed")
        logger.warning("Studio execution failed job_id=%s", job.pk)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
