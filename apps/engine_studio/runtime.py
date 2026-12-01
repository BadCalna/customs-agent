"""Resolve only the immutable Profile bound to a Run or evaluation."""
from copy import deepcopy
from hashlib import sha256
import json

from django.core.exceptions import ValidationError

from adapters.engines.mock import EngineTechnicalError
from adapters.engines.openai import ModelConnection, OpenAICompletionModel, _status_error
from adapters.engines.skill_openai import SkillOpenAIEngine
from apps.agent_debug.errors import DebugError
from apps.agent_debug.security import get_endpoint, load_secret, open_secret
from apps.agent_debug.transport import post_completion

from .models import EngineProfile, StudioState


def digest(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def endpoint_policy_hash(endpoint) -> str:
    return digest({"id": endpoint.id, "url": endpoint.url, "auth_mode": endpoint.auth_mode, "target": endpoint.target})


def provider_endpoint(revision):
    endpoint = get_endpoint(revision.endpoint_id, revision.model, revision.auth_mode)
    if endpoint_policy_hash(endpoint) != revision.endpoint_fingerprint or endpoint.url != revision.endpoint_url:
        raise DebugError("ENDPOINT_NOT_ALLOWED", 409)
    return endpoint


def provider_key(revision) -> str | None:
    provider_endpoint(revision)
    if revision.auth_mode == "none":
        return None
    if not revision.secret_ref:
        raise DebugError("SECRET_UNAVAILABLE", 409)
    return open_secret(load_secret(revision.secret_ref), str(revision.pk))


def build_engine(profile: EngineProfile, *, verify=True) -> SkillOpenAIEngine:
    revision = profile.provider
    try:
        endpoint = provider_endpoint(revision)
    except DebugError:
        raise EngineTechnicalError("Profile 的模型端点不可用", code="provider_endpoint_unavailable") from None

    def post_model_request(body):
        try:
            key = provider_key(revision)
        except DebugError:
            raise EngineTechnicalError("Profile 的模型凭据或端点不可用", code="provider_unavailable") from None
        try:
            raw, _ = post_completion(endpoint, body, key, timeout=revision.timeout, use_proxy=True)
        except DebugError as exc:
            if exc.http_status is not None and not 200 <= exc.http_status < 300:
                raise _status_error(exc.http_status) from None
            code, retryable = {
                "TIMEOUT": ("timeout", True),
                "RESPONSE_TOO_LARGE": ("response_too_large", True),
                "ENDPOINT_NOT_ALLOWED": ("provider_endpoint_unavailable", False),
            }.get(exc.code, ("transport_error", True))
            raise EngineTechnicalError("Profile 的模型请求失败", code=code, retryable=retryable) from None
        return raw

    model = OpenAICompletionModel(ModelConnection(
        model=revision.model, temperature=revision.temperature, post=post_model_request,
    ))
    engine = SkillOpenAIEngine(
        reference_identity=profile.reference, enabled_tools=profile.enabled_tools, model=model,
        skill_content=profile.skill.content, precheck_prompt=profile.precheck_prompt.content,
        expert_prompt=profile.expert_prompt.content,
    )
    engine.prompt_version = f"p{profile.precheck_prompt.number}/e{profile.expert_prompt.number}:{engine.prompt_version}"
    engine.rules_version = f"s{profile.skill.number}:{engine.rules_version}"
    snapshot = {
        "engine_mode": "skill_openai", "result_mode": "live", "profile_id": str(profile.pk),
        "engine_version": engine.engine_version, "prompt_version": engine.prompt_version,
        "rules_version": engine.rules_version, "reference": deepcopy(profile.reference),
        "config_hash": digest({
            "provider_revision": str(revision.pk), "endpoint_fingerprint": revision.endpoint_fingerprint,
            "model": revision.model, "temperature": float(revision.temperature), "timeout": revision.timeout,
            "tools": profile.enabled_tools, "reference": profile.reference,
            "skill": str(profile.skill_id), "precheck_prompt": str(profile.precheck_prompt_id),
            "expert_prompt": str(profile.expert_prompt_id),
        }),
    }
    if verify and snapshot != profile.engine_snapshot:
        raise EngineTechnicalError("Profile 的执行快照已不匹配", code="profile_snapshot_mismatch")
    engine.studio_snapshot = snapshot
    return engine


def profile_engine(profile_id) -> SkillOpenAIEngine:
    try:
        profile = EngineProfile.objects.select_related("provider", "skill", "precheck_prompt", "expert_prompt").get(pk=profile_id)
    except (EngineProfile.DoesNotExist, ValidationError, ValueError, TypeError):
        raise EngineTechnicalError("执行绑定的 Profile 不可用", code="profile_unavailable") from None
    return build_engine(profile)


def active_engine() -> SkillOpenAIEngine | None:
    profile_id = StudioState.objects.filter(pk=1).values_list("active_id", flat=True).first()
    return profile_engine(profile_id) if profile_id is not None else None
