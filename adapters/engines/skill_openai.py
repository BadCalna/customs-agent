"""Workbench composition of P16 and P18 over a published reference bundle."""
from dataclasses import replace
from functools import lru_cache
import hashlib
from pathlib import Path
import re

from adapters.sources.history_publish import PublishError, SNAPSHOTS_DIR_NAME, pin_history_output
from adapters.sources.regulatory_lookup import RegulatorySource, SourceStoreNotConfigured

from .expert_check import ExpertCheckEngine, SYSTEM_PROMPT
from .openai import OpenAICompletionModel
from .protocols import CompareInput, CompareOutput, ExpertCheckInput, ExpertCheckOutput, RecommendInput, RecommendOutput
from .reference_bundle import ReferenceBundle, ReferenceBundleConfig, ReferenceBundleError, _RELEASE_ID, _plain_reference_path
from .skill_precheck import SkillPrecheckAdapter


def valid_reference_identity(identity) -> bool:
    return (
        isinstance(identity, dict)
        and isinstance(identity.get("release_id"), str)
        and _RELEASE_ID.fullmatch(identity["release_id"]) is not None
        and all(isinstance(identity.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", identity[key])
                for key in ("release_fingerprint", "history_fingerprint"))
        and isinstance(identity.get("history_generation"), str)
        and re.fullmatch(r"[A-Za-z0-9_-]{0,100}", identity["history_generation"]) is not None
    )


@lru_cache(maxsize=2)
def _load_pinned(config: ReferenceBundleConfig, history_fingerprint: str) -> ReferenceBundle:
    # The cached value has already been checked against both immutable fingerprints.
    bundle = ReferenceBundle.load(config)
    if bundle.source_metadata["history"]["fingerprint"] != history_fingerprint:
        raise ReferenceBundleError("P15 历史参考快照指纹不一致")
    return bundle


def _load_references(identity: dict | None):
    config = ReferenceBundleConfig.from_env(include_commentary=True)
    if bool(config.release_dir) == bool(config.published_dir) or not config.history_path:
        raise ReferenceBundleError("skill_openai 需要一个已发布 P23 来源及 CUSTOMS_HISTORY_RECORDS_PATH")

    history_file = Path(config.history_path).expanduser().absolute()
    direct_generation = history_file.parent.parent.name == SNAPSHOTS_DIR_NAME
    history_root = history_file.parents[2] if direct_generation else history_file.parent
    if identity is None:
        try:
            history_dir = history_file.parent if direct_generation else pin_history_output(history_root)
        except PublishError:
            raise ReferenceBundleError("P15 历史发布指针不可用") from None
        generation = history_dir.name if history_dir != history_root else ""
        _plain_reference_path(history_dir)
        bundle = ReferenceBundle.load(replace(config, history_path=history_dir / history_file.name))
        return bundle, generation

    if not valid_reference_identity(identity):
        raise ReferenceBundleError("Run 参考快照标识无效")
    if config.published_dir:
        release_dir = Path(config.published_dir).expanduser() / "releases" / identity["release_id"]
    else:
        release_dir = Path(config.release_dir).expanduser()
        if release_dir.name == "current":
            release_dir = release_dir.parent / "releases" / identity["release_id"]
        elif release_dir.name != identity["release_id"]:
            raise ReferenceBundleError("Run 绑定的 P23 发布版本不可用")
    generation = identity["history_generation"]
    history_dir = history_root / SNAPSHOTS_DIR_NAME / generation if generation else history_root
    _plain_reference_path(history_dir)
    pinned = replace(config, release_dir=release_dir, published_dir=None,
                     expected_fingerprint=identity["release_fingerprint"], history_path=history_dir / history_file.name)
    return _load_pinned(pinned, identity["history_fingerprint"]), generation


class _UnavailableRegulatoryStore:
    def load(self):
        raise SourceStoreNotConfigured("绑定的 P23 发布版本未提供监管条件")


class SkillOpenAIEngine:
    engine_version = "skill-openai-1"

    def __init__(self, *, reference_identity: dict | None = None):
        bundle, generation = _load_references(reference_identity)
        self.reference_identity = {
            "release_id": bundle.bundle_id,
            "release_fingerprint": bundle.fingerprint,
            "history_generation": generation,
            "history_fingerprint": bundle.source_metadata["history"]["fingerprint"],
        }
        model = OpenAICompletionModel()
        self.precheck = SkillPrecheckAdapter(model=model, reference_bundle=bundle)
        self.expert = ExpertCheckEngine(
            model=model, hs_source=bundle.hs_source, elements_source=bundle.elements_source,
            tax_source=bundle.tax_source, history_source=bundle.history_source,
            regulatory_source=bundle.regulatory_source or RegulatorySource(_UnavailableRegulatoryStore()),
            raise_model_errors=True, reference_tariff_version=bundle.version,
        )
        self.history_source = bundle.history_source
        prompt_hash = hashlib.sha256((self.precheck._prompt + "\0" + SYSTEM_PROMPT).encode()).hexdigest()
        rules_hash = self.precheck.skill["sha256"]
        self.prompt_version = f"{self.precheck.prompt_version}+{self.expert.prompt_version}:{prompt_hash}"
        self.rules_version = f"{self.precheck.rules_version}+{self.expert.rules_version}:{rules_hash}"

    def recommend(self, payload: RecommendInput) -> RecommendOutput:
        if not payload.query_basis:
            payload = payload.model_copy(update={"query_basis": {"tariff_version": self.precheck.bundle.version}})
        result = self.precheck.recommend(payload)
        # History details use the workbench's existing internal-only field.
        result.evidence = [entry for entry in result.evidence if entry.source_type != "history"]
        return result

    def compare(self, payload: CompareInput) -> CompareOutput:
        return self.precheck.compare(payload)

    def expert_check(self, payload: ExpertCheckInput) -> ExpertCheckOutput:
        context = payload.context.model_copy(update={
            "engine_version": self.expert.engine_version,
            "prompt_version": self.expert.prompt_version,
            "rules_version": self.expert.rules_version,
        })
        result = self.expert.expert_check(payload.model_copy(update={"context": context}))
        result.evidence = [entry for entry in result.evidence if entry.source_type != "history"]
        return result
