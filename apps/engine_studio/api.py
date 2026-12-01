"""Session-protected System API for the Engine Studio."""
from difflib import unified_diff
from uuid import UUID

from django.conf import settings
from django.http import JsonResponse
from ninja import Router

from adapters.engines.expert_check import SYSTEM_PROMPT
from adapters.engines.reference_bundle import ReferenceBundleError
from adapters.engines.skill_openai import reference_options
from adapters.engines.skill_precheck import DEFAULT_SKILL_PATH, _default_prompt
from adapters.engines.tool_registry import TOOLS
from apps.accounts.auth import session_auth
from apps.accounts.errors import ApiError
from apps.agent_debug.errors import DebugError
from apps.agent_debug.security import endpoints
from apps.ops_admin.events import audit
from apps.reference_browser.permissions import scope_allows

from . import jobs, services
from .contracts import EvaluationIn, ProfileIn, ProviderIn, PublishIn, RollbackIn, RuleIn
from .models import EngineProfile, ProviderRevision, RuleVersion, StudioJob, StudioState
from .suites import suite_options

router = Router(tags=["引擎调教"], auth=session_auth)


def provider_metadata(row):
    return {
        "id": row.pk, "provider_id": row.provider_id, "name": row.provider.name, "number": row.number,
        "protocol": row.protocol, "endpoint_id": row.endpoint_id, "endpoint_url": row.endpoint_url,
        "model": row.model, "temperature": row.temperature, "timeout": row.timeout,
        "has_key": bool(row.secret_ref), "auth_mode": row.auth_mode, "archived": row.provider.archived_at is not None,
    }


def rule_metadata(row):
    return {"id": row.pk, "kind": row.kind, "number": row.number, "sha256": row.sha256, "created_at": row.created_at}


def profile_metadata(row):
    return {
        "id": row.pk, "name": row.name, "number": row.number, "provider_revision": row.provider_id,
        "release_id": row.reference["release_id"], "history_generation": row.reference["history_generation"],
        "enabled_tools": row.enabled_tools, "skill": row.skill_id, "precheck_prompt": row.precheck_prompt_id,
        "expert_prompt": row.expert_prompt_id, "created_at": row.created_at,
    }


def switch_metadata(state):
    return {"active": state.active_id, "previous": state.previous_id, "version": state.version}


def job_metadata(row, *, details=False):
    result = row.result if details else {key: value for key, value in row.result.items() if key != "bad_cases"}
    return {
        "id": row.pk, "kind": row.kind, "status": row.status, "provider_revision": row.provider_id,
        "profile": row.profile_id, "suite_id": row.suite_id, "result": result,
        "error_code": row.error_code, "created_at": row.created_at,
    }


@router.get("/state")
def studio_state(request):
    services.authorize(request.user)
    unavailable = []
    try:
        approved = list(endpoints().values())
        if not approved:
            unavailable.append("尚未配置获准端点")
    except DebugError:
        approved = ()
        unavailable.append("获准端点配置不可用")
    try:
        references = reference_options()
    except ReferenceBundleError:
        references = {"releases": [], "history_generations": []}
        unavailable.append("已发布参考快照不可用")
    references["releases"] = [value for value in references["releases"] if all(
        scope_allows(request.user, kind=kind, snapshot_id=value) for kind in ("hs", "note")
    )]
    references["history_generations"] = [value for value in references["history_generations"] if (
        scope_allows(request.user, kind="history", snapshot_id=value)
    )]
    try:
        suites = suite_options()
    except ApiError:
        suites = []
        unavailable.append("验证集目录不可用")
    state = StudioState.objects.filter(pk=1).first() or StudioState()
    audit(request, "engine_studio.state.viewed", target_type="studio.state")
    return {
        "endpoints": [{"id": ep.id, "label": ep.label, "url": ep.url, "models": ep.models,
                       "auth_mode": ep.auth_mode} for ep in approved],
        "providers": [provider_metadata(row) for row in
                      ProviderRevision.objects.select_related("provider").order_by("provider__name", "-number")],
        "rules": [rule_metadata(row) for row in RuleVersion.objects.defer("content")],
        "profiles": [profile_metadata(row) for row in EngineProfile.objects.defer("engine_snapshot")],
        "references": references,
        "tools": [{"id": key, "label": tool.label} for key, tool in TOOLS.items()],
        "suites": suites,
        "state": switch_metadata(state),
        "unavailable": unavailable,
        "queue_ready": settings.EXECUTOR_MODE == "rq",
        "publish_ready": settings.ENGINE_MODE == "skill_openai" and settings.EXECUTOR_MODE == "rq",
    }


@router.post("/providers")
def create_provider(request, payload: ProviderIn):
    return provider_metadata(services.save_provider(request, payload))


@router.put("/providers/{provider_id}")
def update_provider(request, provider_id: UUID, payload: ProviderIn):
    return provider_metadata(services.save_provider(request, payload, provider_id))


@router.delete("/providers/{provider_id}")
def archive_provider(request, provider_id: UUID):
    provider = services.archive_provider(request, provider_id)
    return {"id": provider.pk, "archived": True}


@router.post("/providers/{revision_id}/probe")
def probe_provider(request, revision_id: UUID):
    return job_metadata(jobs.submit_probe(request, revision_id))


@router.get("/rule-defaults")
def rule_defaults(request):
    services.authorize(request.user)
    audit(request, "engine_studio.rule.defaults_viewed", target_type="studio.ruleversion")
    return {
        "skill": DEFAULT_SKILL_PATH.read_text(encoding="utf-8"),
        "precheck_prompt": _default_prompt(),
        "expert_prompt": SYSTEM_PROMPT,
    }


@router.get("/rules/{rule_id}")
def read_rule(request, rule_id: UUID):
    services.authorize(request.user)
    row = services.get_record(RuleVersion.objects, rule_id)
    services.event(request, "rule.viewed", row)
    return {**rule_metadata(row), "content": row.content}


@router.post("/rules")
def create_rule(request, payload: RuleIn):
    return rule_metadata(services.save_rule(request, payload))


@router.post("/rules/{rule_id}/restore")
def restore_rule(request, rule_id: UUID):
    services.authorize(request.user)
    row = services.get_record(RuleVersion.objects, rule_id)
    return rule_metadata(services.save_rule(request, RuleIn(kind=row.kind, content=row.content), restored_from=row.pk))


@router.get("/rules/{rule_id}/diff/{other_id}")
def diff_rules(request, rule_id: UUID, other_id: UUID):
    services.authorize(request.user)
    original = services.get_record(RuleVersion.objects, rule_id)
    updated = services.get_record(RuleVersion.objects.filter(kind=original.kind), other_id)
    diff = list(unified_diff(
        original.content.splitlines(keepends=True), updated.content.splitlines(keepends=True),
        fromfile=f"v{original.number}", tofile=f"v{updated.number}", lineterm="\n",
    ))
    services.event(request, "rule.diff_viewed", updated)
    return {"diff": "".join(line if line.endswith("\n") else f"{line}\n" for line in diff)}


@router.post("/profiles")
def create_profile(request, payload: ProfileIn):
    return profile_metadata(services.save_profile(request, payload))


@router.post("/profiles/{profile_id}/evaluations")
def evaluate_profile(request, profile_id: UUID, payload: EvaluationIn):
    return job_metadata(jobs.submit_evaluation(request, profile_id, payload.suite_id))


@router.get("/jobs")
def list_jobs(request, profile: UUID | None = None):
    services.authorize(request.user)
    records = StudioJob.objects.all()
    if profile is not None:
        records = records.filter(profile_id=profile, kind=StudioJob.Kind.EVALUATION)
    return {"jobs": [job_metadata(row) for row in records[:40]]}


@router.get("/jobs/{job_id}")
def read_job(request, job_id: UUID):
    services.authorize(request.user)
    row = services.get_record(StudioJob.objects, job_id)
    services.event(request, f"{row.kind}.viewed", row)
    return job_metadata(row, details=True)


@router.post("/profiles/{profile_id}/publish")
def publish_profile(request, profile_id: UUID, payload: PublishIn):
    return switch_metadata(services.publish_profile(request, profile_id, payload.evaluation_id, payload.expected_version))


@router.post("/rollback")
def rollback_profile(request, payload: RollbackIn):
    return switch_metadata(services.rollback_profile(request, payload.expected_version))


@router.post("/profiles/{profile_id}/export")
def export_profile(request, profile_id: UUID):
    services.authorize(request.user)
    row = services.get_record(EngineProfile.objects.select_related("provider", "skill", "precheck_prompt", "expert_prompt"),
                              profile_id)
    response = JsonResponse(services.export_profile(request, row), json_dumps_params={"ensure_ascii": False, "indent": 2})
    response["Content-Disposition"] = f'attachment; filename="engine-profile-{row.pk}.json"'
    return response
