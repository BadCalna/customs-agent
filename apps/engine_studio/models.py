"""Configuration versions and queue records owned by the engine studio."""
from uuid import uuid4

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.model_guards import FixedInputModel, protect_from_direct_delete


class Provider(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    name = models.CharField(max_length=80, unique=True)
    archived_at = models.DateTimeField(null=True, blank=True)


class ProviderRevision(FixedInputModel):
    fixed_input_fields = (
        "provider", "number", "protocol", "endpoint_id", "endpoint_fingerprint", "endpoint_url", "auth_mode",
        "model", "temperature", "timeout", "secret_ref", "created_by",
    )

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    provider = models.ForeignKey(Provider, on_delete=models.PROTECT, related_name="revisions")
    number = models.PositiveIntegerField()
    protocol = models.CharField(max_length=24, default="openai_compatible")
    endpoint_id = models.CharField(max_length=100)
    endpoint_fingerprint = models.CharField(max_length=64)
    endpoint_url = models.URLField(max_length=500)
    auth_mode = models.CharField(max_length=12)
    model = models.CharField(max_length=200)
    temperature = models.FloatField(default=0)
    timeout = models.PositiveSmallIntegerField(default=60)
    secret_ref = models.CharField(max_length=64, blank=True, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(FixedInputModel.Meta):
        ordering = ("-number",)
        constraints = [models.UniqueConstraint(fields=("provider", "number"), name="studio_provider_version")]


class RuleVersion(FixedInputModel):
    class Kind(models.TextChoices):
        SKILL = "skill", "预审 Skill"
        PRECHECK_PROMPT = "precheck_prompt", "预审 Prompt"
        EXPERT_PROMPT = "expert_prompt", "专家核查 Prompt"

    fixed_input_fields = ("kind", "number", "content", "sha256", "created_by")

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    kind = models.CharField(max_length=24, choices=Kind.choices)
    number = models.PositiveIntegerField()
    content = models.TextField()
    sha256 = models.CharField(max_length=64)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(FixedInputModel.Meta):
        ordering = ("kind", "-number")
        constraints = [models.UniqueConstraint(fields=("kind", "number"), name="studio_rule_version")]


class EngineProfile(FixedInputModel):
    fixed_input_fields = (
        "name", "number", "provider", "reference", "enabled_tools", "skill",
        "precheck_prompt", "expert_prompt", "engine_snapshot", "created_by",
    )

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    name = models.CharField(max_length=80)
    number = models.PositiveIntegerField()
    provider = models.ForeignKey(ProviderRevision, on_delete=models.PROTECT)
    reference = models.JSONField()
    enabled_tools = models.JSONField()
    skill = models.ForeignKey(RuleVersion, on_delete=models.PROTECT, related_name="+")
    precheck_prompt = models.ForeignKey(RuleVersion, on_delete=models.PROTECT, related_name="+")
    expert_prompt = models.ForeignKey(RuleVersion, on_delete=models.PROTECT, related_name="+")
    engine_snapshot = models.JSONField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(FixedInputModel.Meta):
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=("name", "number"), name="studio_profile_version")]


class StudioState(models.Model):
    """The transaction lock for publishing and allocating immutable version numbers."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    version = models.PositiveIntegerField(default=0)
    active = models.ForeignKey(EngineProfile, null=True, on_delete=models.PROTECT, related_name="+")
    previous = models.ForeignKey(EngineProfile, null=True, on_delete=models.PROTECT, related_name="+")


class StudioJob(FixedInputModel):
    class Kind(models.TextChoices):
        PROBE = "probe", "连通性探针"
        EVALUATION = "evaluation", "验证集评测"

    class Status(models.TextChoices):
        QUEUED = "queued", "等待执行"
        RUNNING = "running", "执行中"
        SUCCEEDED = "succeeded", "执行完成"
        FAILED = "failed", "执行失败"

    fixed_input_fields = (
        "kind", "provider", "profile", "suite_id", "suite_sha256", "actor", "request_id", "idempotency_hash",
    )

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    provider = models.ForeignKey(ProviderRevision, on_delete=models.PROTECT)
    profile = models.ForeignKey(EngineProfile, null=True, on_delete=models.PROTECT)
    suite_id = models.CharField(max_length=100, blank=True)
    suite_sha256 = models.CharField(max_length=64, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    request_id = models.CharField(max_length=64)
    idempotency_hash = models.CharField(max_length=64)
    result = models.JSONField(default=dict)
    error_code = models.CharField(max_length=64, blank=True)
    token = models.UUIDField(null=True)
    dispatched_at = models.DateTimeField(null=True)
    lease_until = models.DateTimeField(null=True)
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)

    class Meta(FixedInputModel.Meta):
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=("actor", "idempotency_hash"), name="studio_job_idempotency")]
        indexes = [models.Index(fields=("status", "dispatched_at"), name="studio_job_dispatch")]


for version_model in (ProviderRevision, RuleVersion, EngineProfile, StudioJob):
    protect_from_direct_delete(version_model)
