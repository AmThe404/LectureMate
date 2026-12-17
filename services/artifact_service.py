"""User-scoped resolver for every persisted upload and output reference."""

from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlparse


class ArtifactAccessError(ValueError):
    """A reference is malformed or is outside the requesting user's root."""


def normalize_artifact_reference(value):
    text = str(value or "").strip()
    parsed = urlparse(text)
    path = unquote(parsed.path or text).replace("\\", "/")
    for prefix in ("/uploads/", "/outputs/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    path = path.lstrip("/")
    candidate = PurePosixPath(path)
    if not path or candidate.is_absolute() or any(part in {"", ".", ".."} for part in candidate.parts):
        raise ArtifactAccessError("音频文件信息无效")
    return candidate.as_posix()


def _owner_prefix(owner_user_id):
    owner = str(owner_user_id or "").strip()
    if not owner or "/" in owner or "\\" in owner or owner in {".", ".."}:
        raise ArtifactAccessError("音频文件信息无效")
    return PurePosixPath("users") / owner


def owned_artifact_path(root, owner_user_id, reference, *, require_file=True):
    """Resolve a reference only when it is physically within its owner's root."""
    normalized = normalize_artifact_reference(reference)
    prefix = _owner_prefix(owner_user_id)
    relative = PurePosixPath(normalized)
    if relative.parts[:len(prefix.parts)] != prefix.parts:
        raise ArtifactAccessError("音频文件信息无效")

    resolved_root = Path(root).resolve()
    owner_root = (resolved_root / prefix).resolve()
    candidate = (resolved_root / relative).resolve()
    try:
        candidate.relative_to(owner_root)
    except ValueError as exc:
        raise ArtifactAccessError("音频文件信息无效") from exc
    if require_file and (not candidate.exists() or not candidate.is_file()):
        raise ArtifactAccessError("音频文件信息无效")
    return candidate


def artifact_reference_for_path(root, owner_user_id, path):
    resolved_root = Path(root).resolve()
    resolved_path = Path(path).resolve()
    try:
        reference = resolved_path.relative_to(resolved_root).as_posix()
    except ValueError as exc:
        raise ArtifactAccessError("音频文件信息无效") from exc
    owned_artifact_path(resolved_root, owner_user_id, reference, require_file=False)
    return reference


def delete_owned_artifact(root, owner_user_id, reference):
    try:
        path = owned_artifact_path(root, owner_user_id, reference)
    except ArtifactAccessError:
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True
