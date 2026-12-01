"""Audited Studio writes and atomic production pointer changes."""
from copy import deepcopy
from hashlib import sha256
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import F, Max
from django.utils import timezone
from rq.timeouts import JobTimeoutException

from adapters.engines.mock import EngineTechnicalError
from adapters.engines.reference_bundle import ReferenceBundleError
from adapters.engines.skill_openai import SkillOpenAIEngine, identity_for_reference, pin_reference
from adapters.engines.skill_precheck import parse_skill
from adapters.engines.tool_registry import TOOLS
from apps.accounts.errors import ApiError
from apps.agent_debug.errors import DebugError
from apps.agent_debug.security import discard_secret, get_endpoint, persist_secret, seal_secret
from apps.ops_admin.events import audit
from apps.ops_admin.security import opaque, require
from apps.reference_browser.permissions import scope_allows

from .models import EngineProfile, Provider, ProviderRevision, RuleVersion, StudioJob, StudioState
from .runtime import build_engine, endpoint_policy_hash, provider_key
from .suites import load_suite

PERMISSION = "manage_engine_studio"


def authorize(user) -> None:
    require(user, PERMISSION)


def get_record(query, identifier):
    try:
        return query.get(pk=identifier)
    except (query.model.DoesNotExist, ValidationError, ValueError, TypeError):
        raise ApiError(404, "not_found", "配置或评测记录不存在") from None


def locked_state():
    if connection.vendor == "sqlite":
        StudioState.objects.filter(pk=1).update(id=F("id"))
    return StudioState.objects.select_for_update().get_or_create(pk=1)[0]


def _next_number(query):
    return (query.aggregate(latest=Max("number"))["latest"] or 0) + 1


def event(request, action, obj, *, references=None):
    payload = {"filters": {key: opaque(value) for key, value in references.items()}} if references else {}
    audit(request, f"engine_studio.{action}", target_type=f"studio.{obj._meta.model_name}",
          target_id=obj.pk, payload=payload)


def _key_for_save(data, previous, endpoint, revision_id):
    key = data.api_key.get_secret_value() if data.api_key else None
    if endpoint.auth_mode == "none":
        if key:
            raise ApiError(422, "credential_not_allowed", "此端点使用免鉴权配置")
        return ""
    if not key and previous and previous.endpoint_fingerprint == endpoint_policy_hash(endpoint):
        key = provider_key(previous)
    if not key or any(not ("!" <= char <= "~") for char in key):
        raise ApiError(422, "credential_required", "请输入此获准端点的 API Key")
    return persist_secret(seal_secret(key, str(revision_id)))


def save_provider(request, data, provider_id=None):
    authorize(request.user)
    revision_id = uuid4()
    secret_ref = ""
    try:
        with transaction.atomic():
            locked_state()
            if Provider.objects.filter(name=data.name).exclude(pk=provider_id).exists():
                raise ApiError(409, "provider_name_exists", "Provider 名称已存在")
            provider = get_record(Provider.objects.select_for_update(), provider_id) if provider_id else Provider()
            if provider.archived_at:
                raise ApiError(409, "provider_archived", "该 Provider 已停用")
            previous = provider.revisions.first() if provider_id else None
            endpoint = get_endpoint(data.endpoint_id, data.model)
            secret_ref = _key_for_save(data, previous, endpoint, revision_id)
            provider.name = data.name
            provider.save()
            revision = ProviderRevision.objects.create(
                id=revision_id, provider=provider, number=(previous.number + 1 if previous else 1),
                protocol=data.protocol, endpoint_id=endpoint.id, endpoint_fingerprint=endpoint_policy_hash(endpoint),
                endpoint_url=endpoint.url, auth_mode=endpoint.auth_mode, model=data.model,
                temperature=data.temperature, timeout=data.timeout, secret_ref=secret_ref, created_by=request.user,
            )
            event(request, "provider.version_created", revision)
    except Exception as exc:
        if secret_ref and not ProviderRevision.objects.filter(pk=revision_id).exists():
            discard_secret(secret_ref)
        if isinstance(exc, DebugError):
            raise ApiError(409, exc.code.lower(), "端点、模型或凭据不可用") from None
        raise
    return revision


@transaction.atomic
def archive_provider(request, provider_id):
    authorize(request.user)
    state = locked_state()
    provider = get_record(Provider.objects.select_for_update(), provider_id)
    if any(profile.provider.provider_id == provider.pk for profile in (state.active, state.previous) if profile):
        raise ApiError(409, "provider_in_use", "该 Provider 被线上版本或可回滚版本引用")
    if provider.archived_at is None:
        provider.archived_at = timezone.now()
        provider.save(update_fields=["archived_at"])
        event(request, "provider.archived", provider)
    return provider


@transaction.atomic
def save_rule(request, data, *, restored_from=None):
    authorize(request.user)
    content = data.content
    if not content.strip() or "\x00" in content:
        raise ApiError(422, "invalid_rule", "规则正文为空或包含无效字符")
    try:
        raw = content.encode("utf-8")
    except UnicodeError:
        raise ApiError(422, "invalid_rule", "规则正文必须是有效文本") from None
    if data.kind == RuleVersion.Kind.SKILL:
        try:
            parse_skill(raw)
        except (EngineTechnicalError, UnicodeError):
            raise ApiError(422, "invalid_skill", "Skill 正文未通过运行时章节校验") from None
    locked_state()
    version = RuleVersion.objects.create(kind=data.kind, number=_next_number(RuleVersion.objects.filter(kind=data.kind)),
                                         content=content, sha256=sha256(raw).hexdigest(), created_by=request.user)
    event(request, "rule.restored" if restored_from else "rule.version_created", version,
          references={"restored_from": restored_from} if restored_from else None)
    return version


def reference_scope_allows(user, kind, snapshot_id):
    try:
        return scope_allows(user, kind=kind, snapshot_id=snapshot_id)
    except JobTimeoutException:
        raise
    except Exception:
        return False


def release_scope_allows(user, snapshot_id):
    return all(reference_scope_allows(user, kind, snapshot_id) for kind in ("hs", "note"))


def check_reference_scope(user, bundle, generation):
    snapshot_id = bundle.source_metadata["release"]["snapshot_id"]
    history = generation or bundle.source_metadata["history"]["dataset_id"]
    if not (release_scope_allows(user, snapshot_id) and reference_scope_allows(user, "history", history)):
        raise ApiError(403, "snapshot_forbidden", "所选参考快照不在授权范围")


def save_profile(request, data):
    authorize(request.user)
    tools = sorted(set(data.enabled_tools))
    if len(tools) != len(data.enabled_tools) or not set(tools) <= TOOLS.keys():
        raise ApiError(422, "invalid_tools", "请选择已注册且互不重复的工具")
    try:
        bundle, generation = pin_reference(data.release_id, data.history_generation)
    except ReferenceBundleError:
        raise ApiError(409, "reference_not_ready", "所选发布快照不可用") from None
    check_reference_scope(request.user, bundle, generation)
    with transaction.atomic():
        locked_state()
        provider = get_record(ProviderRevision.objects.select_related("provider"), data.provider_revision)
        if provider.provider.archived_at:
            raise ApiError(409, "provider_archived", "该 Provider 已停用")
        revisions = [get_record(RuleVersion.objects.filter(kind=kind), ref) for kind, ref in (
            (RuleVersion.Kind.SKILL, data.skill), (RuleVersion.Kind.PRECHECK_PROMPT, data.precheck_prompt),
            (RuleVersion.Kind.EXPERT_PROMPT, data.expert_prompt),
        )]
        profile = EngineProfile(
            name=data.name, number=_next_number(EngineProfile.objects.filter(name=data.name)), provider=provider,
            reference=identity_for_reference(bundle, generation), enabled_tools=tools, skill=revisions[0],
            precheck_prompt=revisions[1], expert_prompt=revisions[2], created_by=request.user,
        )
        try:
            profile.engine_snapshot = build_engine(profile, verify=False).studio_snapshot
        except (EngineTechnicalError, ReferenceBundleError):
            raise ApiError(409, "profile_not_ready", "候选 Profile 无法加载") from None
        profile.save(force_insert=True)
        event(request, "profile.version_created", profile)
        return profile


def _assert_deployable(user, profile):
    if settings.ENGINE_MODE != "skill_openai" or settings.EXECUTOR_MODE != "rq":
        raise ApiError(409, "workbench_mode", "正式工作台需启用 skill_openai 和 RQ")
    if profile and profile.provider.provider.archived_at:
        raise ApiError(409, "provider_archived", "所选 Provider 已停用")
    try:
        if profile:
            engine = build_engine(profile)
            provider_key(profile.provider)
        else:
            engine = SkillOpenAIEngine()
    except (DebugError, EngineTechnicalError, ReferenceBundleError):
        raise ApiError(409, "profile_not_ready", "Profile 快照、端点或凭据不可用") from None
    check_reference_scope(user, engine.precheck.bundle, engine.reference_identity["history_generation"])


def _switch(request, state, profile, *, evaluation=None):
    _assert_deployable(request.user, profile)
    state.previous, state.active = state.active, profile
    state.version += 1
    state.save(update_fields=["active", "previous", "version"])
    references = {}
    if state.previous_id:
        references["previous_profile"] = state.previous_id
    if evaluation:
        references["evaluation"] = evaluation.pk
    event(request, "profile.published" if evaluation else "profile.rolled_back", profile or state,
          references=references)
    return state


@transaction.atomic
def publish_profile(request, profile_id, evaluation_id, expected_version):
    authorize(request.user)
    state = locked_state()
    if state.version != expected_version:
        raise ApiError(409, "active_profile_changed", "线上版本已变化，请刷新后确认")
    profile = get_record(EngineProfile.objects.all(), profile_id)
    if state.active_id == profile.pk:
        return state
    evaluation = get_record(StudioJob.objects.filter(kind=StudioJob.Kind.EVALUATION, profile=profile), evaluation_id)
    if (evaluation.status != StudioJob.Status.SUCCEEDED or evaluation.result.get("qualified") is not True
            or evaluation.result.get("gold_standard") is not True
            or evaluation.result.get("profile_hash") != profile.engine_snapshot["config_hash"]
            or evaluation.result.get("suite_sha256") != evaluation.suite_sha256):
        raise ApiError(409, "evaluation_required", "发布需要此候选版本的达标业务评测")
    load_suite(evaluation.suite_id, evaluation.suite_sha256)
    return _switch(request, state, profile, evaluation=evaluation)


@transaction.atomic
def rollback_profile(request, expected_version):
    authorize(request.user)
    state = locked_state()
    if state.version != expected_version:
        raise ApiError(409, "active_profile_changed", "线上版本已变化，请刷新后确认")
    if not state.version:
        raise ApiError(409, "no_previous_profile", "没有可回滚的线上 Profile")
    return _switch(request, state, state.previous)


def export_profile(request, profile):
    authorize(request.user)
    provider = profile.provider
    event(request, "profile.exported", profile)
    return {
        "schema_version": 1, "name": profile.name, "version": profile.number,
        "identity": deepcopy(profile.engine_snapshot), "source_versions": deepcopy(profile.reference),
        "tools": list(profile.enabled_tools),
        "provider": {"protocol": provider.protocol, "endpoint_id": provider.endpoint_id,
                     "endpoint_url": provider.endpoint_url, "model": provider.model, "temperature": provider.temperature,
                     "timeout": provider.timeout, "auth_mode": provider.auth_mode, "revision": provider.number},
        "rules": {item.kind: {"version": item.number, "sha256": item.sha256, "content": item.content}
                  for item in (profile.skill, profile.precheck_prompt, profile.expert_prompt)},
    }
