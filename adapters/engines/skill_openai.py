"""Workbench composition of P16 and P18 over a published reference bundle."""
from functools import lru_cache
import hashlib
from pathlib import Path
import re

from adapters.sources.history_publish import PublishError, SNAPSHOTS_DIR_NAME, pin_history_output
from adapters.sources.regulatory_lookup import RegulatorySource, SourceStoreNotConfigured

from .expert_check import ExpertCheckEngine, SYSTEM_PROMPT
from .openai import OpenAICompletionModel
from .protocols import CompareInput, CompareOutput, ExpertCheckInput, ExpertCheckOutput, RecommendInput, RecommendOutput
from .reference_bundle import (
    P23_FILE_MAP, ReferenceBundle, ReferenceBundleConfig, ReferenceBundleError,
    _RELEASE_ID, _plain_reference_path, _release_path,
)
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


def _file_signature(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise ReferenceBundleError("参考快照文件状态不可读") from None
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_file_attributes", 0))


def _reference_signature(release_dir: Path, history_path: Path) -> tuple:
    paths = (release_dir / ".current.json", release_dir / "release.json",
             *(release_dir / file for file in P23_FILE_MAP.values()), history_path)
    return tuple(_file_signature(path) for path in paths)


@lru_cache(maxsize=2)
def _load_pinned(release_dir: Path, history_path: Path, signature: tuple) -> ReferenceBundle:
    # Reuse only a verified load of the same files. Replacing or editing a
    # published artifact requires revalidation instead of silently serving it.
    bundle = ReferenceBundle.load(ReferenceBundleConfig(
        release_dir=release_dir, history_path=history_path, include_commentary=True,
    ))
    if _reference_signature(release_dir, history_path) != signature:
        raise ReferenceBundleError("参考快照在读取时发生变化")
    return bundle


def _load_references(identity: dict | None):
    config = ReferenceBundleConfig.from_env(include_commentary=True)
    if bool(config.release_dir) == bool(config.published_dir) or not config.history_path:
        raise ReferenceBundleError("skill_openai 需要一个已发布 P23 来源及 CUSTOMS_HISTORY_RECORDS_PATH")

    history_file = Path(config.history_path).expanduser().absolute()
    direct_generation = history_file.parent.parent.name == SNAPSHOTS_DIR_NAME
    history_root = history_file.parents[2] if direct_generation else history_file.parent
    current = False
    if identity is None:
        release_dir, current = _release_path(config)
        try:
            history_dir = history_file.parent if direct_generation else pin_history_output(history_root)
        except PublishError:
            raise ReferenceBundleError("P15 历史发布指针不可用") from None
        generation = history_dir.name if history_dir != history_root else ""
    else:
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
    _plain_reference_path(release_dir)
    _plain_reference_path(history_dir)
    release_dir = release_dir.absolute()
    history_path = history_dir / history_file.name
    if current and not (release_dir / ".current.json").is_file():
        raise ReferenceBundleError("当前 P23 发布缺少指针元数据")
    bundle = _load_pinned(release_dir, history_path, _reference_signature(release_dir, history_path))
    if identity is not None and (
        bundle.fingerprint != identity["release_fingerprint"]
        or bundle.source_metadata["history"]["fingerprint"] != identity["history_fingerprint"]
    ):
        raise ReferenceBundleError("Run 绑定的参考快照指纹不一致")
    return bundle, generation


class _UnavailableRegulatoryStore:
    def load(self):
        raise SourceStoreNotConfigured("绑定的 P23 发布版本未提供监管条件")


class SkillOpenAIEngine:
    engine_version = "skill-openai-3"

    def __init__(self, *, reference_identity: dict | None = None):
        bundle, generation = _load_references(reference_identity)
        self.reference_identity = {
            "release_id": bundle.bundle_id,
            "release_fingerprint": bundle.fingerprint,
            "history_generation": generation,
            "history_fingerprint": bundle.source_metadata["history"]["fingerprint"],
        }
        model = OpenAICompletionModel()
        self.precheck = SkillPrecheckAdapter(model=model, reference_bundle=bundle, workbench_facts=True)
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
        # The workbench attaches P15 once, after recommendation, in its internal-only field.
        return self.precheck.recommend(payload, include_history=False)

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
