"""有声书 / 播客 / 影视配音 REST API（挂载在 ``/api/audiobook``）。"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from wdnapps_audio_chat.cards.audiobook import dubbing as svc_dub
from wdnapps_audio_chat.cards.audiobook import service as svc

router = APIRouter(tags=["audiobook"])


class CreatePayload(BaseModel):
    model_config = {"extra": "ignore"}
    scenario: str = "audiobook"
    text: str = ""
    upload_id: str = ""
    title: str = ""
    owner: str = ""
    # 留空 = 交给后端按注册表回落
    narrator_voice: str = ""
    # True = 用户没动过旁白下拉，交给后端按旁白规则自动选
    narrator_auto: bool = False
    multi_voice: bool = True
    emotion_mode: str = "auto"
    unified_emotion: str = "contemplation"
    expressiveness: str = "auto"
    granularity: str = "run"
    run_max_chars: int = svc.RUN_MAX_CHARS_DEFAULT
    host_a_voice: str = ""
    host_b_voice: str = ""
    target_minutes: int = 0
    llm_model_id: str = ""
    tts_model_id: str = ""


class VoicesPayload(BaseModel):
    model_config = {"extra": "ignore"}
    owner: str = ""
    voices: dict = Field(default_factory=dict)


class StopPayload(BaseModel):
    model_config = {"extra": "ignore"}
    owner: str = ""


class SynthPayload(BaseModel):
    model_config = {"extra": "ignore"}
    owner: str = ""
    tts_model_id: str = ""


class SentenceEmotionPayload(BaseModel):
    model_config = {"extra": "ignore"}
    chapter: int
    index: int
    emotion: str
    owner: str = ""


class SentenceExpressivePayload(BaseModel):
    model_config = {"extra": "ignore"}
    chapter: int
    index: int
    expressive: str = ""
    owner: str = ""


class ScriptImportPayload(BaseModel):
    model_config = {"extra": "ignore"}
    export: dict = Field(default_factory=dict)
    owner: str = ""


class ScriptJobImportPayload(CreatePayload):
    export: dict = Field(default_factory=dict)


class DubbingJobPayload(BaseModel):
    model_config = {"extra": "ignore"}
    clip_id: str = ""
    owner: str = ""


class DubbingSynthPayload(BaseModel):
    model_config = {"extra": "ignore"}
    owner: str = ""
    force: bool = False
    tts_model_id: str = ""


class DubbingSentencePayload(BaseModel):
    model_config = {"extra": "ignore"}
    index: int = 0
    emotion: Optional[str] = None
    strength: Optional[str] = None
    prosody: Optional[list] = None
    voice: Optional[str] = None
    owner: str = ""


def _http_err(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail=str(exc).strip("'\""))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, RuntimeError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=500, detail="%s: %s" % (type(exc).__name__, exc))


@router.get("/")
async def get_info() -> dict:
    return {
        "card": "audiobook",
        "title": "有声书生成",
        "license_note": "版权提示：Higgs Audio v3 模型采用 boson-higgs-audio-v3-research-and-non-commercial-license（研究与非商业用途许可），仅限研究与非商业用途，禁止商业使用。如需商业授权，请联系 contact@boson.ai；详见 https://huggingface.co/bosonai/higgs-audio-v3-tts-4b/blob/main/LICENSE",
        "tts_model_id": svc.TTS_MODEL_ID,
        "higgs_running": svc._higgs_running(),
    }


@router.get("/voices")
async def get_voices(local_only: bool = False) -> dict:
    voices = svc.list_voices(local_only=local_only)
    try:
        dub_only = svc_dub.dubbing_voice_ids()
    except Exception:  # noqa: BLE001  读不到预置就不标，前端照旧全显示
        dub_only = set()
    for v in voices:
        if isinstance(v, dict) and v.get("id") in dub_only:
            v["dubbing_only"] = True
    return {"voices": voices}


@router.get("/voices/{voice_id}/preview")
async def get_voice_preview(voice_id: str, local_only: bool = False):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", voice_id or ""):
        raise HTTPException(status_code=400, detail="音色名不合法")
    p = svc.voice_preview_path(voice_id)
    if p is not None:
        return FileResponse(str(p), media_type="audio/wav")
    if not local_only:
        for base in svc._peer_higgs_base_urls():
            try:
                from app.core.compute.cluster import get_cluster_manager
                r = get_cluster_manager().infer_http.get(
                    f"{base}/api/audiobook/voices/{voice_id}/preview?local_only=1",
                    timeout=(2.0, 6.0),
                )
                if r.ok and r.content:
                    return Response(content=r.content, media_type="audio/wav")
            except Exception:  # noqa: BLE001
                continue
    raise HTTPException(status_code=404, detail="该音色没有试听样例")


@router.get("/emotions")
async def get_emotions() -> dict:
    return {
        "emotions": [{"id": e, "label": svc.EMOTION_LABELS.get(e, e)} for e in svc.EMOTIONS],
        "prosodies": [{"id": p, "label": svc.PROSODY_LABELS.get(p, p)} for p in svc.PROSODIES],
        "default_emotion": svc.DEFAULT_EMOTION,
    }


@router.get("/estimate")
async def get_estimate(chars: int = 0, scenario: str = "audiobook",
                       granularity: str = "run", run_max_chars: int = svc.RUN_MAX_CHARS_DEFAULT,
                       multi_voice: bool = True) -> dict:
    return svc.estimate(chars, scenario=scenario, granularity=granularity,
                        run_max_chars=run_max_chars, multi_voice=multi_voice)


@router.post("/jobs/upload")
async def post_upload(file: UploadFile = File(...)) -> dict:
    data = await file.read()
    try:
        return svc.save_upload(file.filename or "", data)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs")
async def post_create(payload: CreatePayload) -> dict:
    try:
        job = svc.create_job(payload.model_dump())
        return {"ok": True, "job": job}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/import-script")
async def post_import_script_job(payload: ScriptJobImportPayload) -> dict:
    try:
        return svc.import_script_job(payload.model_dump(), owner=payload.owner)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/jobs")
async def get_jobs() -> dict:
    return {"jobs": svc.list_jobs()}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict:
    try:
        return {"job": svc.get_job(job_id)}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.delete("/jobs/{job_id}")
async def delete_job(job_id: str) -> dict:
    try:
        ok = svc.delete_job(job_id)
        return {"ok": ok}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/script")
async def post_script(job_id: str) -> dict:
    try:
        return svc.start_analysis(job_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/jobs/{job_id}/script")
async def get_script(job_id: str) -> dict:
    try:
        return {"script": svc.get_script(job_id)}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/jobs/{job_id}/script/export")
async def get_script_export(job_id: str) -> dict:
    try:
        return svc.export_script(job_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/script/import")
async def post_script_import(job_id: str, payload: ScriptImportPayload) -> dict:
    try:
        return svc.import_script(job_id, {"export": payload.export})
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/sentences/emotion")
async def post_sentence_emotion(job_id: str, payload: SentenceEmotionPayload) -> dict:
    try:
        return svc.update_sentence_emotion(job_id, payload.chapter, payload.index,
                                           payload.emotion)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/sentences/expressive")
async def post_sentence_expressive(job_id: str, payload: SentenceExpressivePayload) -> dict:
    try:
        return svc.update_sentence_expressive(job_id, payload.chapter, payload.index,
                                              payload.expressive)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/jobs/{job_id}/timeline")
async def get_timeline(job_id: str) -> dict:
    try:
        return {"timeline": svc.get_timeline(job_id)}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/voices")
async def post_voices(job_id: str, payload: VoicesPayload) -> dict:
    try:
        return svc.update_voices(job_id, {"voices": payload.voices})
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/synthesize")
async def post_synthesize(job_id: str, payload: SynthPayload) -> dict:
    try:
        return svc.start_synthesis(job_id, owner=payload.owner,
                                   tts_model_id=payload.tts_model_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/stop")
async def post_stop(job_id: str, payload: StopPayload) -> dict:
    try:
        return svc.stop_job(job_id, owner=payload.owner)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/merge")
async def post_merge(job_id: str) -> dict:
    try:
        return svc.merge_job(job_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/jobs/{job_id}/files")
async def get_files(job_id: str) -> dict:
    try:
        svc._load_job(job_id)
        return {"files": svc._list_files(job_id),
                "report": svc.get_report(job_id)}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/jobs/{job_id}/report")
async def get_report(job_id: str) -> dict:
    try:
        return {"report": svc.get_report(job_id)}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/jobs/{job_id}/audio/{name}")
async def get_audio(job_id: str, name: str):
    if not re.match(r"^(ch\d{3}|merged)\.mp3$", name or ""):
        raise HTTPException(status_code=400, detail="文件名非法")
    from pathlib import Path
    try:
        svc._safe_job_id(job_id)
        svc._load_job(job_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc
    p = Path(svc._job_dir(job_id)) / "audio" / name
    if not p.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(str(p), media_type="audio/mpeg", filename=name)


# ---- 影视配音（第三场景）：片单 / 预置 / 任务 / 合成 / 成品 / 导出导入 ----
@router.get("/dubbing/clips")
async def get_dubbing_clips() -> dict:
    try:
        return {"ok": True, "clips": svc_dub.list_clips()}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/dubbing/clips/{clip_id}")
async def get_dubbing_clip(clip_id: str) -> dict:
    try:
        return {"ok": True, "clip": svc_dub.get_clip(clip_id)}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/dubbing/clips/{clip_id}/video")
async def get_dubbing_clip_video(clip_id: str):
    """原片视频（FileResponse 自带 Range 支持；clip_id 过正则 + 根目录闸）。"""
    try:
        p = svc_dub.clip_video_path(clip_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc
    return FileResponse(str(p), media_type="video/mp4",
                        filename=p.name, content_disposition_type="inline")


@router.get("/dubbing/clips/{clip_id}/poster")
async def get_dubbing_clip_poster(clip_id: str):
    try:
        p = svc_dub.clip_poster_path(clip_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc
    media = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    return FileResponse(str(p), media_type=media,
                        filename=p.name, content_disposition_type="inline")


@router.get("/dubbing/clips/{clip_id}/dubbed")
async def get_dubbing_clip_dubbed(clip_id: str):
    """预合成成品（只读，不触发合成；点开片段即可对比）。未预合成返回 404。"""
    try:
        p = svc_dub.clip_dubbed_paths(clip_id)[0]
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc
    return FileResponse(str(p), media_type="video/mp4",
                        filename="dubbed-%s.mp4" % clip_id, content_disposition_type="inline")


@router.get("/dubbing/clips/{clip_id}/dubbed/report")
async def get_dubbing_clip_dubbed_report(clip_id: str) -> dict:
    try:
        return {"ok": True, "report": svc_dub.clip_dubbed_report(clip_id)}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/dubbing/jobs")
async def post_dubbing_job(payload: DubbingJobPayload) -> dict:
    try:
        job = svc_dub.create_job(payload.clip_id, owner=payload.owner)
        return {"ok": True, "job": job}
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/dubbing/synthesize")
async def post_dubbing_synthesize(job_id: str, payload: DubbingSynthPayload) -> dict:
    try:
        return svc_dub.start_synthesis(job_id, owner=payload.owner, force=payload.force,
                                       tts_model_id=payload.tts_model_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/dubbing/stop")
async def post_dubbing_stop(job_id: str, payload: StopPayload) -> dict:
    try:
        return svc_dub.stop_job(job_id, owner=payload.owner)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.get("/jobs/{job_id}/dubbing/video")
async def get_dubbing_video(job_id: str):
    """成品 MP4。"""
    try:
        p = svc_dub.job_video_path(job_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc
    return FileResponse(str(p), media_type="video/mp4",
                        filename=p.name, content_disposition_type="inline")


@router.get("/jobs/{job_id}/dubbing/export")
async def get_dubbing_export(job_id: str) -> dict:
    try:
        return svc_dub.export_script(job_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/dubbing/import")
async def post_dubbing_import(job_id: str, payload: ScriptImportPayload) -> dict:
    try:
        return svc_dub.import_script(job_id, {"export": payload.export})
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


@router.post("/jobs/{job_id}/dubbing/sentences")
async def post_dubbing_sentence(job_id: str, payload: DubbingSentencePayload) -> dict:
    try:
        return svc_dub.update_sentence(job_id, payload.model_dump())
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


# ---- 离线资产包：上传 tar → 逐文件校验 sha256 → 导入板端资产目录 ----
#: 上传体积上限（防止误传大文件把磁盘撑爆）。
_ASSET_UPLOAD_MAX = 4 * 1024 * 1024 * 1024


def _parse_import_summary(text: str) -> dict:
    out: dict = {}
    m = re.search(r"资产包版本 (\S+)：片段 (\d+) 个，文件 (\d+) 个", text)
    if m:
        out.update(version=m.group(1), clips=int(m.group(2)), files=int(m.group(3)))
    m = re.search(r"新增 (\d+) / 更新 (\d+) / 未变 (\d+) / 失败 (\d+)", text)
    if m:
        out.update(added=int(m.group(1)), updated=int(m.group(2)),
                   unchanged=int(m.group(3)), failed=int(m.group(4)))
    m = re.search(r"预合成缓存按当前签名落盘 (\d+) 个", text)
    if m:
        out.update(rekeyed=int(m.group(1)))
    return out


async def _import_dubbing_assets(request: Request) -> dict:
    """把请求体（tar）流式落到资产目录同分区的 ``bundles/``，再调导入脚本。"""
    if svc_dub._DUB_ACTIVE:
        raise RuntimeError("有配音任务正在合成，请等它结束后再导入素材")
    root = svc_dub._dubbing_root()
    bundles = root.parent / "bundles"
    bundles.mkdir(parents=True, exist_ok=True)
    tmp = bundles / (".upload-%d-%s.tar" % (os.getpid(), time.strftime("%Y%m%d-%H%M%S")))

    declared = request.headers.get("content-length") or ""
    if declared.isdigit() and int(declared) > _ASSET_UPLOAD_MAX:
        raise ValueError("资产包太大（%.1f MB），上限 %.0f MB"
                         % (int(declared) / 1048576.0, _ASSET_UPLOAD_MAX / 1048576.0))
    size = 0
    try:
        with tmp.open("wb") as fh:
            async for chunk in request.stream():
                size += len(chunk)
                if size > _ASSET_UPLOAD_MAX:
                    raise ValueError("资产包太大（超过 %.0f MB）" % (_ASSET_UPLOAD_MAX / 1048576.0))
                fh.write(chunk)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    if size <= 0:
        tmp.unlink(missing_ok=True)
        raise ValueError("请求体为空：请上传 audiobook-dubbing-assets-*.tar")

    script = Path(__file__).resolve().parents[4] / "scripts" / "import_dubbing_assets.py"
    if not script.is_file():
        tmp.unlink(missing_ok=True)
        raise RuntimeError("导入脚本不存在：%s" % script)

    def _run():
        # 不传 --chown：服务以 root 运行，导入的文件与 jobs / 合成缓存一样是 root 属主。
        return subprocess.run(
            [sys.executable, "-B", str(script), "--bundle", str(tmp), "--root", str(root)],
            capture_output=True, text=True, timeout=3600)

    proc = await asyncio.to_thread(_run)
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    tail = "\n".join(text.splitlines()[-12:])
    if proc.returncode != 0:
        raise RuntimeError("导入失败（退出码 %s），上传的包保留在 %s：\n%s"
                           % (proc.returncode, tmp, tail))
    tmp.unlink(missing_ok=True)
    return {"ok": True, "root": str(root), "bytes": size,
            "counts": _parse_import_summary(text), "output": tail}


@router.post("/dubbing/assets/import")
async def post_dubbing_assets_import(request: Request) -> dict:
    """上传离线资产包（tar）并导入板端资产目录。

    请求体就是 tar 本身（``application/x-tar``），不走 multipart：边收边落盘，
    不占 ``/tmp``。导入由 ``scripts/import_dubbing_assets.py`` 逐文件校验 sha256
    后原子替换；成功即删除上传的临时包，失败则保留便于排查。
    """
    try:
        return await _import_dubbing_assets(request)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc
