"""Validate page objects; model/tool arguments never supply filesystem paths."""

from services.agent_audio_service import AudioJobError
from services.artifact_service import ArtifactAccessError, artifact_reference_for_path, owned_artifact_path
from utils.config import AUDIO_OUTPUT_FOLDER


def validate_page_context(owner, context):
    if context is None:
        return {}
    if (not isinstance(context, dict) or set(context) - {"page_type", "audio"}
            or not isinstance(context.get("page_type"), str) or not 0 < len(context["page_type"]) <= 40):
        raise AudioJobError("页面上下文无效")
    verified = {"page_type": context["page_type"]}
    audio = context.get("audio")
    if audio is None:
        return verified
    if (context["page_type"] != "local_audio" or not isinstance(audio, dict)
            or set(audio) - {"reference", "ready", "content", "original_filename"} or type(audio.get("ready")) is not bool
            or not isinstance(audio.get("original_filename", ""), str) or len(audio.get("original_filename", "")) > 255
            or not isinstance(audio.get("content", ""), str) or len(audio.get("content", "")) > 500000):
        raise AudioJobError("页面音频上下文无效")
    reference = audio.get("reference")
    if reference is not None:
        try:
            path = owned_artifact_path(AUDIO_OUTPUT_FOLDER, owner, reference)
            reference = artifact_reference_for_path(AUDIO_OUTPUT_FOLDER, owner, path)
        except (ArtifactAccessError, TypeError, ValueError) as exc:
            raise AudioJobError("页面音频不存在或无权访问，请重新上传", 404) from exc
    verified["audio"] = {"reference": reference, "ready": audio["ready"], "content": audio.get("content", ""),
                         "original_filename": audio.get("original_filename", "")}
    return verified
