"""Read approved validation suites from the deployment's private directory."""
from hashlib import sha256
from pathlib import Path
import re

from django.conf import settings
from pydantic import ValidationError

from adapters.engines.reference_bundle import ReferenceBundleError, _plain_reference_path
from apps.accounts.errors import ApiError
from evaluation.studio import ValidationSuite, smoke_suite

SUITE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,99}\Z")
MAX_BYTES = 4 * 1024 * 1024


def _root() -> Path | None:
    if not settings.STUDIO_SUITE_ROOT:
        return None
    root = Path(settings.STUDIO_SUITE_ROOT)
    if not root.is_absolute():
        raise ApiError(409, "suite_directory_unavailable", "验证集目录必须为绝对路径")
    try:
        _plain_reference_path(root)
    except ReferenceBundleError:
        raise ApiError(409, "suite_directory_unavailable", "验证集目录不可用") from None
    return root


def load_suite(suite_id: str, expected_hash: str | None = None) -> tuple[ValidationSuite, str]:
    if not SUITE_ID.fullmatch(suite_id):
        raise ApiError(422, "invalid_suite_id", "验证集标识无效")
    if suite_id == "studio-smoke":
        suite = smoke_suite()
        content = suite.model_dump_json().encode()
    else:
        root = _root()
        target = root / f"{suite_id}.json" if root is not None else None
        if target is None or target.is_symlink() or not target.is_file():
            raise ApiError(404, "suite_unavailable", "所选验证集不可用")
        try:
            with target.open("rb") as handle:
                content = handle.read(MAX_BYTES + 1)
            if len(content) > MAX_BYTES:
                raise ValueError
            suite = ValidationSuite.model_validate_json(content)
            if suite.id != suite_id:
                raise ValueError
        except (OSError, ValueError, ValidationError):
            raise ApiError(422, "invalid_suite", "验证集未通过格式或范围校验") from None
    fingerprint = sha256(content).hexdigest()
    if expected_hash is not None and fingerprint != expected_hash:
        raise ApiError(409, "suite_changed", "验证集版本已变化，请发起新评测")
    return suite, fingerprint


def suite_options() -> list[dict]:
    choices = ["studio-smoke"]
    root = _root()
    if root is not None:
        try:
            choices.extend(sorted(file.stem for file in root.glob("*.json")
                                  if SUITE_ID.fullmatch(file.stem) and file.stem != "studio-smoke"
                                  and file.is_file() and not file.is_symlink()))
        except OSError:
            raise ApiError(409, "suite_directory_unavailable", "验证集目录不可用") from None
    result = []
    for suite_id in choices:
        try:
            suite, fingerprint = load_suite(suite_id)
        except ApiError:
            result.append({"id": suite_id, "label": suite_id, "available": False})
        else:
            result.append({"id": suite_id, "label": suite.label, "available": True,
                           "synthetic": suite.synthetic, "sha256": fingerprint})
    return result
