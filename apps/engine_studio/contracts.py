"""Request contracts for explicitly authorized Studio operations."""
from typing import Literal
from uuid import UUID

from ninja import Schema
from pydantic import ConfigDict, Field, SecretStr

from adapters.engines.tool_registry import TOOLS

from .models import RuleVersion


class StudioInput(Schema):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class ProviderIn(StudioInput):
    name: str = Field(min_length=1, max_length=80)
    protocol: Literal["openai_compatible"] = "openai_compatible"
    endpoint_id: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=200)
    temperature: float = Field(default=0, ge=0, le=2)
    timeout: int = Field(default=60, ge=1, le=240)
    api_key: SecretStr | None = Field(default=None, max_length=4096)


class RuleIn(StudioInput):
    kind: RuleVersion.Kind
    content: str = Field(min_length=1, max_length=200000)

    # Retain line endings and indentation for the exact stored version.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class ProfileIn(StudioInput):
    name: str = Field(min_length=1, max_length=80)
    provider_revision: UUID
    release_id: str = Field(min_length=1, max_length=120)
    history_generation: str = Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")
    enabled_tools: list[str] = Field(max_length=len(TOOLS))
    skill: UUID
    precheck_prompt: UUID
    expert_prompt: UUID


class EvaluationIn(StudioInput):
    suite_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$")


class PublishIn(StudioInput):
    evaluation_id: UUID
    expected_version: int = Field(ge=0)


class RollbackIn(StudioInput):
    expected_version: int = Field(ge=0)
