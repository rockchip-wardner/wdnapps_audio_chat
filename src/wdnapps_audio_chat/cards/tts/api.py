"""TTS endpoints: REST control + WebSocket status stream.

Mirrors ``app/api/video_detection.py``:

* ``GET  /api/tts``         — current snapshot
* ``POST /api/tts/start``   — kick off a synthesis run
* ``POST /api/tts/stop``    — request graceful stop
* ``GET  /api/tts/history`` — recent output WAVs
* ``GET  /api/tts/output``  — stream the WAV produced by the latest run
* ``GET  /api/tts/higgs/voices`` — Higgs 克隆音色清单
* ``POST /api/tts/higgs/voices/upload`` — 上传 Higgs 克隆参考音频
* ``POST /api/tts/higgs/voices/upload-from-path`` — 从板端路径创建 Higgs 克隆音色
* ``POST /api/tts/higgs/voices/record-from-board`` — 板载麦克风录制 Higgs 克隆音色
* ``DELETE /api/tts/higgs/voices/{name}`` — 删除 Higgs 克隆音色
* ``WS   /api/tts/ws``      — pushes snapshots on state change
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from pathlib import Path
from typing import Optional

from fastapi import (
    APIRouter,
    Body,
    File,
    Form,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, Response

from wdnapps_audio_chat.cards.tts.service import (
    HIGGS_CLONE_SUBDIR,
    PLAY_BOTH,
    PLAY_DEVICE,
    PLAY_TARGETS,
    TTSRequest,
    TtsSession,
    VOICE_PREVIEW_DIR,
    default_ref_speaker,
    ensure_higgs_voice_local,
    get_session,
    higgs_default_voice,
    higgs_preview_path,
    higgs_voice_catalog,
    higgs_voice_full_meta,
    higgs_voice_ref_path,
    voice_catalog,
)


router = APIRouter(tags=["tts"])


# Plain-print so diagnostics land in uvicorn's stdout regardless of
# how the root logger is configured.
def _tts_log(msg: str) -> None:
    print(f"[tts_api] {msg}", flush=True)


@router.get("/")
async def get_tts() -> dict:
    return get_session().snapshot()


def _voice_catalog() -> dict:
    """音色 + 语种清单(取自 SDK 的表,不在前端硬编码)。"""
    try:
        return voice_catalog(get_session().model_dir)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"音色清单不可用: {e}")


@router.get("/voices")
async def tts_voices() -> dict:
    """可用音色 + 语种清单。前端下拉按这个渲染,不在页面里硬编码。"""
    return _voice_catalog()


def _tts_models() -> list:
    """本机可用的 TTS 模型清单（前端「TTS 模型」下拉的数据源）。

    ⚠️ **为什么要有**（2026-12-07 加）—— 板子上有两个 TTS ⇒ 卡片得让用户选；
    而且「按能力找会话」在两个模型都提供 ``swcap_text_to_speech`` 时会拿到
    **不确定**的那个 ⇒ 必须按 ``model_id`` 定向。
    """
    try:
        from app.core.audio.tts_bridge import tts_models
        return list(tts_models() or [])
    except Exception as e:  # noqa: BLE001 — core 没就绪 / 清单取不到
        _tts_log(f"模型清单不可用: {e}")
        return []


@router.get("/models")
async def tts_model_list() -> dict:
    """本机可用的 TTS 模型清单（id / 显示名 / 是否已启用 / 有没有音色与语种）。

    清单来自 worker manifest ⇒ **装了就有，没装就没有**。
    """
    return {"models": _tts_models()}


@router.get("/voice-preview/{name}")
async def tts_voice_preview(name: str):
    """自带音色的试听样例(WAV)。

    样例是离线生成的(见 ``scripts/gen_voice_previews.py``)。名字必须白名单
    校验,否则 ``../`` 能把目录外面的文件读出来。
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise HTTPException(status_code=400, detail="音色名不合法")
    path = VOICE_PREVIEW_DIR / (name + ".wav")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="该音色没有试听样例")
    return FileResponse(str(path), media_type="audio/wav")


def _peer_higgs_base_urls() -> list[str]:
    """返回局域网内在线且安装/运行 Higgs TTS 的远端节点 base_url 列表。"""
    urls: list[str] = []
    try:
        from app.core.compute.cluster import get_cluster_manager
        cm = get_cluster_manager()
        for peer in cm.list_peer_snapshots():
            if not peer.get("online"):
                continue
            has_higgs = any(
                "higgs" in str(x.get("model_id") or "").lower()
                for x in (peer.get("instances") or []) + (peer.get("services") or [])
            )
            if not has_higgs:
                continue
            base = cm.get_peer_base_url(str(peer.get("node_id") or ""))
            if base and base not in urls:
                urls.append(base)
    except Exception:  # noqa: BLE001
        pass
    return urls


def _merged_higgs_voice_catalog(local_only: bool = False) -> dict:
    """本机 Higgs 音色清单；若本机缺少音色则自动合并局域网 Higgs 节点的音色清单。"""
    cat = dict(higgs_voice_catalog() or {})
    if local_only:
        return cat
    voices = list(cat.get("voices") or [])
    seen = {str(v.get("id") or "") for v in voices if isinstance(v, dict)}
    for base in _peer_higgs_base_urls():
        try:
            from app.core.compute.cluster import get_cluster_manager
            r = get_cluster_manager().infer_http.get(
                f"{base}/api/tts/higgs/voices?local_only=1", timeout=(2.0, 4.0)
            )
            if not r.ok:
                continue
            pcat = r.json() or {}
            for v in (pcat.get("voices") or []):
                if not isinstance(v, dict):
                    continue
                vid = str(v.get("id") or "").strip()
                if not vid or vid in seen:
                    continue
                seen.add(vid)
                item = dict(v)
                item["remote_voice"] = True
                voices.append(item)
        except Exception:  # noqa: BLE001
            continue
    cat["voices"] = voices
    return cat


def _first_merged_higgs_voice() -> str:
    for mv in (_merged_higgs_voice_catalog().get("voices") or []):
        if (mv.get("kind") == "clone" and mv.get("status") == "ready"
                and not mv.get("dubbing_only") and mv.get("id")):
            return str(mv["id"])
    return ""


@router.get("/higgs/voices/{name}/ref")
async def tts_higgs_voice_ref(name: str, local_only: bool = False):
    """Higgs 参考音色原始 WAV（响应头附带元数据）。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise HTTPException(status_code=400, detail="音色名不合法")
    path = higgs_voice_ref_path(name)
    if path is not None:
        meta = higgs_voice_full_meta(name)
        headers = (
            {"X-Higgs-Voice-Meta": base64.b64encode(
                json.dumps(meta, ensure_ascii=False).encode("utf-8")).decode("ascii")}
            if meta else {}
        )
        return FileResponse(str(path), media_type="audio/wav", headers=headers)
    if not local_only:
        for base in _peer_higgs_base_urls():
            try:
                from app.core.compute.cluster import get_cluster_manager
                r = get_cluster_manager().infer_http.get(
                    f"{base}/api/tts/higgs/voices/{name}/ref?local_only=1",
                    timeout=(2.0, 10.0),
                )
                if r.ok and r.content:
                    hm = r.headers.get("X-Higgs-Voice-Meta")
                    return Response(
                        content=r.content,
                        media_type="audio/wav",
                        headers={"X-Higgs-Voice-Meta": hm} if hm else {},
                    )
            except Exception:  # noqa: BLE001
                continue
    raise HTTPException(status_code=404, detail="该音色参考音频不存在")


@router.get("/higgs/voice-preview/{name}")
async def tts_higgs_voice_preview(name: str, local_only: bool = False):
    """Higgs 音色试听样例（WAV）；本机缺失时自动向局域网 Higgs 节点代理拉取。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise HTTPException(status_code=400, detail="音色名不合法")
    path = higgs_preview_path(name)
    if path is not None:
        return FileResponse(str(path), media_type="audio/wav")
    if not local_only:
        for base in _peer_higgs_base_urls():
            try:
                from app.core.compute.cluster import get_cluster_manager
                r = get_cluster_manager().infer_http.get(
                    f"{base}/api/tts/higgs/voice-preview/{name}?local_only=1",
                    timeout=(2.0, 6.0),
                )
                if r.ok and r.content:
                    return Response(content=r.content, media_type="audio/wav")
            except Exception:  # noqa: BLE001
                continue
    raise HTTPException(status_code=404, detail="该音色没有试听样例")


# --------------------------------------------------------------------------- #
# 用户音色（上传参考音频 → 现场提取 x-vector）                                  #
# --------------------------------------------------------------------------- #
# 上传体积上限 —— 提取器只用前 5 秒,但先挡住离谱的大文件。
_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
# 参考音频的时长边界。
#   下限：太短的话 5 秒窗口里大半是补零,x-vector 没有意义
#         （实测 1.5 秒还能用,再短就开始不稳）。
#   上限：超过 30 秒基本是"传错文件"（整首歌/一段节目）—— 只取前
#         5 秒会提到伴奏或静音,不如直接报错让人裁。
_MIN_UPLOAD_SECONDS = 1.0
_MAX_UPLOAD_SECONDS = 30.0
# 提取走 NPU:开 RKNN 上下文(~0.45s)+ 推理(~20ms)。给 60s 余量。
_REGISTER_TIMEOUT_MS = 60_000
# WebSocket 发送超时(秒)。对端半开(CLOSE-WAIT 且写缓冲排不空)时 send 会
# 永远挂着 ⇒ 必须有上限。详见 image_editor 卡的同款说明。
_WS_SEND_TIMEOUT = 5.0


def _worker_rpc_session():
    """拿到 TTS worker 的 RPC session（app 进程侧）。

    和 :meth:`TtsSession._infer_one` 同一条路：算力配置页启用的实例。
    app 进程里 ``sess._backend`` 是 None（推理在 worker 进程），所以音色
    **提取**必须发到 worker 那边做。

    ⚠️⚠️ **只许本机**（2026-12-01 用户定案：**不用远端设备的服务**）——
    ⇒ 音色提取送上去的是**用户上传的音频** ⇒ 不发给对端板子。
    ⇒ 与 ``TtsSession._resolve_session`` 同一把开关。
    """
    from app.core.compute.registry import get_registry
    from wdnai import SoftwareCapability
    return get_registry().get_session(SoftwareCapability.TEXT_TO_SPEECH,
                                       include_remote=False)


def _sanitize_voice_name(raw: str) -> str:
    """把用户给的名字收拾成能当文件名的 slug。

    规则和 SDK 的 ``Qwen3TTSDriver.normalize_user_speaker_name`` 一致
    （Unicode 字母 / 数字 / 下划线 / 连字符，以字母数字开头，最长 32 字符），
    这里先收一道是为了在写盘之前就给出 400，而不是等 worker 报错。

    **允许中文** —— 名字是给人看的（「我的声音」比 ``my_voice`` 好认），
    要挡的是文件系统上危险的东西（路径分隔符、点、控制字符）。

    统一做 **NFC 归一化**：macOS 会把带音标的字母拆成「基字母 + 组合符号」
    （NFD），不归一化的话同一个名字有多种字节形态，就会「明明注册过却查不到」。
    """
    import re
    import unicodedata
    name = unicodedata.normalize("NFC", (raw or "").strip().lower())
    if not name:
        raise HTTPException(status_code=400, detail="音色名不能为空")
    if len(name) > 32:
        raise HTTPException(status_code=400, detail="音色名过长（最多 32 个字符）")
    # [^\W_] = 字母或数字（\w 在 str 模式下 Unicode 感知，会匹配汉字；
    # 排除 _ 是因为下划线不能开头）
    if not re.match(r"^[^\W_][\w-]*$", name, re.UNICODE):
        raise HTTPException(
            status_code=400,
            detail="音色名只能包含字母、数字、下划线、连字符（支持中文），"
                   "且必须以字母或数字开头",
        )
    return name


class _WavProbeError(Exception):
    """WAV 头探测失败 —— 对外一律 400（是用户传的文件不对，不是服务端坏了）。"""


def _probe_upload_wav(path: str, blob: bytes) -> dict:
    """探一下上传的音频 → 头部信息 + 时长（秒）。

    优先用 SDK 的 ``probe_wav_bytes``（只读头，不解码）—— 20 MB 的文件
    解成 float32 就是 80 MB 内存,没必要。SDK 版本太老没这个接口时
    退回 ``read_wav``（会解码整段,慢一点但结论一样）。
    """
    try:
        from wdnai.backends.speaker_encode import probe_wav_bytes
    except ImportError:
        probe_wav_bytes = None
    if probe_wav_bytes is not None:
        try:
            return probe_wav_bytes(blob)
        except Exception as exc:  # noqa: BLE001
            raise _WavProbeError(str(exc))
    try:
        from wdnai.backends.speaker_encode import read_wav
        pcm, sr = read_wav(path)
    except Exception as exc:  # noqa: BLE001
        raise _WavProbeError(str(exc))
    return {"duration": len(pcm) / float(sr or 1), "channels": 1,
            "sample_rate": sr, "bits": 16}


def _drop_wav(path) -> None:
    """把没验过的 .wav 从盘上删掉（失败的上传不留半成品）。"""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _discard_user_voice(voice_name: str, wav_path) -> None:
    """把一次没走完的上传彻底退回去。

    两条失败路径都会调它:
    * worker 提取失败 —— 盘上那半截 .wav 得删,worker 里也可能已经注册上了;
    * embedding 存盘失败 —— worker 里已经有了但盘上没有,两边不一致。

    宁可"这次上传什么都没发生",也不要留一个看不见的半成品音色:
    用户重传同名文件时会被静默顶掉,那种坑最难查。
    """
    try:
        Path(wav_path).unlink(missing_ok=True)
    except OSError:
        pass
    try:
        rpc = _worker_rpc_session()
        rpc.call_op(
            "unregister_speaker", {"name": voice_name}, timeout_ms=10_000
        )
    except Exception:  # noqa: BLE001
        pass  # worker 不在 / 正忙 —— 后面注册那步会自己报错,这里不重复报错


async def _register_voice(voice_name: str, blob: bytes, source: str) -> dict:
    """把一段音频注册成用户音色。

    两条入口共用这一段：

    * ``POST /voices/upload`` —— 浏览器拖进来的文件（multipart）
    * ``POST /voices/upload-from-path`` —— 板子上已有的文件（设备端
      文件浏览器选中的那条路）
    """
    from app.core.uploads import get_tts_user_voices_root
    voices_root = get_tts_user_voices_root()

    # 同名**报错**而不是覆盖 —— 用户辛苦传的声音被静默顶掉是最难查的坑。
    # 要换音色先删掉旧的。
    if (voices_root / f"{voice_name}.npy").is_file():
        raise HTTPException(
            status_code=409,
            detail=f"音色「{voice_name}」已存在，换个名字，或先把它删掉",
        )

    # 与已有音色重名同理；清单拿不到时不挡。
    try:
        catalog = voice_catalog(get_session().model_dir)
    except Exception:  # noqa: BLE001
        catalog = {}
    for v in catalog.get("voices", []):
        if v.get("id") == voice_name and v.get("kind") != "user":
            raise HTTPException(
                status_code=409,
                detail=f"音色「{voice_name}」与已有音色重名，换个名字",
            )

    wav_path = voices_root / f"{voice_name}.wav"

    if not blob:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(blob) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大（上限 {_MAX_UPLOAD_BYTES // (1024 * 1024)} MB）",
        )
    if blob[:4] != b"RIFF" or blob[8:12] != b"WAVE":
        raise HTTPException(
            status_code=400,
            detail="只支持 WAV/PCM 文件（RIFF/WAVE）；其它格式请先转成 WAV",
        )
    # 先把内容写盘 —— worker 要按路径读（同一块板、同一文件系统）。
    try:
        wav_path.write_bytes(blob)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"写入 {wav_path} 失败: {exc}")

    # 探一下音频头：结构不对 / 时长越界的在这里就挡掉 —— 别让 worker
    # 花 0.5s 开 NPU 上下文才发现白跑一趟。
    try:
        info = _probe_upload_wav(str(wav_path), blob)
    except _WavProbeError as exc:
        _drop_wav(wav_path)
        raise HTTPException(status_code=400, detail=f"无法解析音频: {exc}")
    dur = float(info.get("duration") or 0.0)
    if dur < _MIN_UPLOAD_SECONDS:
        _drop_wav(wav_path)
        raise HTTPException(
            status_code=400,
            detail=f"音频太短（{dur:.2f} 秒）：音色提取至少需要 "
                   f"{_MIN_UPLOAD_SECONDS:g} 秒有效人声",
        )
    if dur > _MAX_UPLOAD_SECONDS:
        _drop_wav(wav_path)
        raise HTTPException(
            status_code=400,
            detail=f"音频太长（{dur:.1f} 秒）：请裁到 {_MAX_UPLOAD_SECONDS:g} "
                   f"秒以内的片段（提取只用前 5 秒）",
        )

    # 让 worker 提取 + 注入音色表。
    try:
        rpc = _worker_rpc_session()
    except RuntimeError as exc:
        _drop_wav(wav_path)
        raise HTTPException(status_code=503, detail=f"算力未就绪: {exc}")
    try:
        reply = rpc.call_op(
            "register_speaker",
            {"name": voice_name, "path": str(wav_path)},
            timeout_ms=_REGISTER_TIMEOUT_MS,
        )
    except Exception as exc:  # noqa: BLE001
        _discard_user_voice(voice_name, wav_path)
        raise HTTPException(status_code=500, detail=f"音色提取失败: {exc}")

    key = str(reply.get("name") or voice_name)
    embedding = reply.get("embedding") or []
    dim = int(reply.get("dim") or 0)

    # 落盘：embedding + 元信息。worker 下次启动从这里恢复。
    import numpy as np
    try:
        vec = np.asarray(embedding, dtype=np.float32)
        np.save(voices_root / f"{key}.npy", vec)
        meta = {
            "name": key,
            "source": source or f"{key}.wav",
            "dim": int(dim or vec.shape[0]),
            "bytes": len(blob),
            "created": time.time(),
        }
        (voices_root / f"{key}.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        _discard_user_voice(voice_name, wav_path)
        raise HTTPException(status_code=500, detail=f"保存音色失败: {exc}")

    _tts_log(f"registered user voice '{key}' (dim={dim})")
    return {
        "status": "ok",
        "name": key,
        "dim": dim,
        "path": str(wav_path),
        "voices": voice_catalog(get_session().model_dir).get("voices", []),
    }


def _resolve_board_file(raw_path: str) -> Path:
    """把用户给的板子路径解析成**根目录内的普通文件**。

    越界 / 黑名单 / 不存在 / 是目录 / 太大 —— 一律拒。
    根目录限制和设备端文件浏览器（``/api/fs``）共用同一份实现。
    """
    from app.core.fs_paths import resolve_within_root
    target = resolve_within_root(raw_path)
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"不存在: {target}")
    if not target.is_file():
        raise HTTPException(status_code=400, detail=f"不是文件: {target}")
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取文件信息: {exc}")
    if size > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大（上限 {_MAX_UPLOAD_BYTES // (1024 * 1024)} MB）",
        )
    return target


@router.post("/voices/upload")
async def tts_voice_upload(
    file: UploadFile = File(..., description="参考音频（WAV/PCM）"),
    name: str = Form("", description="音色名；留空则取文件名"),
) -> dict:
    """上传一段参考音频 → 现场提取 x-vector → 注册成可用音色。

    提取在 **worker 进程**里做（app 进程没有 NPU 上下文）；embedding
    由 worker 算好后返回，本进程负责落盘（``<resource_dir>/tts_voices/``
    下的 ``<name>.npy`` + ``<name>.json`` + 原始 ``<name>.wav``）。

    worker 重启时会从这个目录把音色读回来，所以用户音色不会丢。

    这条是**浏览器拖进来的文件**那条路；板子上已有的文件走
    ``POST /voices/upload-from-path``。
    """
    raw = (file.filename or "").strip()
    stem = Path(raw).stem if raw else ""
    voice_name = _sanitize_voice_name(name or stem)
    try:
        blob = await file.read()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"读取上传文件失败: {exc}")
    return await _register_voice(voice_name, blob, source=raw or voice_name)


# --------------------------------------------------------------------------- #
# 板子麦克风录音（浏览器录音的兜底路）
# --------------------------------------------------------------------------- #
_RECORD_SR = 16000            # 录 16 kHz，板端会重采样到 24 kHz
_RECORD_MIN_SECONDS = 1.0
_RECORD_MAX_SECONDS = 15.0
_RECORD_DEFAULT_SECONDS = 6.0


def _capture_devices() -> list:
    """列出板子上可用的**采集**设备（跳过 HDMI IN —— 那是视频源的音频）。

    返回 ``[("hw:1,0", "dailink-multicodecs"), ...]``。

    失败时**把原因记进日志**：吞掉异常只会让用户看到一句
    「没有可用的麦克风采集设备」，根本不知道是 arecord 没装、
    还是权限不够、还是输出格式变了。
    """
    import re
    import subprocess
    try:
        proc = subprocess.run(["arecord", "-l"], capture_output=True,
                              text=True, timeout=10)
        out = proc.stdout or ""
        if not out.strip():
            _tts_log("arecord -l 没有输出 (rc={}): {}".format(
                proc.returncode, (proc.stderr or "")[:300]))
            return []
    except Exception as exc:  # noqa: BLE001
        _tts_log("arecord -l 调用失败: {!r}".format(exc))
        return []
    devs: list = []
    in_capture = False
    for line in out.splitlines():
        # arecord -l 的分段标题长这样：
        #   ---- List of CAPTURE Hardware Devices ----
        #   card 0: xxx, device 0: yyy
        # 设备行**本身不含 CAPTURE 这个词**，得靠标题判断当前在哪个段。
        if "List of" in line:
            in_capture = "CAPTURE" in line
            continue
        if not in_capture:
            continue
        if "hdmi" in line.lower():
            continue                  # HDMI IN 的音频是视频源，不是麦克风
        m = re.search(r"card (\d+):.*device (\d+):\s*(\S+)", line)
        if not m:
            continue
        devs.append(("hw:{},{}".format(m.group(1), m.group(2)), m.group(3)))
    return devs


def _write_wav_pcm16(path: Path, samples, sr: int, channels: int = 1) -> None:
    """把 ``[-1, 1]`` 的浮点采样写成 16 bit PCM 的 RIFF/WAVE。

    **必须自己乘 32767**：``np.astype("<i2")`` 是直接截断而不是换算，
    0.016 会被截成 0 —— 整段就成静音了（踩过一次：板子麦克风录出来
    的音色全是零，提取出来的 x-vector 其实是空 Audio 的）。
    """
    import struct

    import numpy as np
    data = np.clip(np.asarray(samples, dtype=np.float64) * 32767.0,
                   -32768.0, 32767.0).astype("<i2").tobytes()
    block_align = channels * 2
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, sr,
                                   sr * block_align, block_align, 16)
    header += b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(header)


def _normalize_wav(path: Path, target_rms: float = 0.05) -> None:
    """把录音的响度拉到一个合理区间。

    板子麦克风的增益很低（实测静音房间 RMS ≈ 0.0008，约 -62 dBFS），
    而 x-vector 对绝对电平敏感 —— 太安静的音频提出来的音色不可靠。
    最多放大 20 倍，避免把噪声底也一起抬上去。
    """
    import numpy as np
    from wdnai.backends.speaker_encode import read_wav
    pcm, sr = read_wav(str(path))
    if pcm.size == 0:
        return
    rms = float(np.sqrt((pcm.astype(np.float64) ** 2).mean()))
    if rms <= 1e-6:
        return                       # 全静音，没什么可归一化的
    gain = min(target_rms / rms, 20.0)
    if abs(gain - 1.0) < 0.2:
        return
    scaled = np.clip(pcm * gain, -1.0, 1.0)
    _write_wav_pcm16(path, scaled, sr, 1)


def _wav_probe(path: Path) -> tuple:
    """读 WAV 头 → ``(采样率, 秒数)``。解不了就返回 ``(0, 0.0)``。"""
    try:
        from wdnai.backends.speaker_encode import probe_wav_bytes
        info = probe_wav_bytes(Path(path).read_bytes())
        return int(info.get("sample_rate") or 0), float(info.get("duration") or 0.0)
    except Exception:  # noqa: BLE001
        return 0, 0.0


async def _record_board_wav(seconds: float, out_path: Path) -> None:
    """用板子的麦克风录一段音频到 ``out_path``（WAV/PCM16）。

    两个坑要挨个试：

    * **声道数**：ES8388 的采集只支持双声道（单声道会报
      ``Channels count non available``）。
    * **采样率不由我们定**：设备实际跑多少率取决于当前音频图（实测见过
      8k / 16k / 48k）。所以**不能用 arecord 的 ``-d``** —— 它是按
      *请求*的率数帧的：请求 16 kHz 而设备跑 48 kHz 时，3 秒的请求
      只录到 1 秒的音频（够不着提取器的 1 秒下限 → 400「音频太短」）。
      改成自己掐表、到点给 arecord 发 SIGINT（它会正常收尾并补齐
      WAV 头），这样录多长只取决于真实时间，和率无关。

    录完还要**核对实际时长**：对不上就重试，宁可报错也不要交一段
    时长不对的音频 —— 那种提取出来的是废音色，用户还听不出为什么。
    """
    import signal

    devs = _capture_devices()
    if not devs:
        raise RuntimeError("板子上没有可用的麦克风采集设备")
    last_err = ""
    for dev, _name in devs:
        for ch in (2, 1):
            cmd = ["arecord", "-D", dev, "-f", "S16_LE",
                   "-r", str(_RECORD_SR), "-c", str(ch), str(out_path)]
            t0 = time.monotonic()
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE)
            try:
                # 多等 0.3s：arecord 打开设备要一会儿，那段时间不采到东西
                await asyncio.sleep(seconds + 0.3)
            finally:
                try:
                    proc.send_signal(signal.SIGINT)
                except (ProcessLookupError, OSError):
                    pass            # 已经自己退出了
            _o, err = await proc.communicate()
            wall = time.monotonic() - t0
            if not (out_path.is_file() and out_path.stat().st_size > 44):
                last_err = (err or b"").decode("utf-8", "replace")[-200:]
                _tts_log("arecord 失败 (dev={} ch={}): {}".format(dev, ch, last_err))
                break           # 这个声道开不起来 → 换声道数
            sr, dur = _wav_probe(out_path)
            if seconds * 0.7 <= dur <= seconds * 1.6:
                _tts_log("板子录音完成: dev={} ch={} sr={} {:.2f}s（墙钟 {:.2f}s）"
                         .format(dev, ch, sr, dur, wall))
                return
            last_err = ("录到 {:.2f}s（要 {:.0f}s，采样率 {}，墙钟 {:.2f}s）"
                        .format(dur, seconds, sr, wall))
            _tts_log("arecord 时长对不上: " + last_err)
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
    raise RuntimeError("麦克风录制失败: {}".format(last_err or "未知原因"))


@router.post("/voices/record-from-board")
async def tts_voice_record_from_board(payload: Optional[dict] = None) -> dict:
    """用**板子自己的麦克风**录一段话 → 现场提取 x-vector → 注册音色。

    浏览器录音的兜底路：浏览器只在**安全上下文**（https 或
    http://localhost）里才有 ``navigator.mediaDevices``，明文
    ``http://<板子IP>:8000`` 这种局域网访问里它是 undefined，点了
    「开始录音」什么都不会发生（实测）。板子自己带麦克风（ES8388），
    这条路在明文 HTTP 下照样能录。

    Body: ``{"seconds": 6, "name": "rec_143052"}``
    """
    import tempfile
    payload = payload or {}
    try:
        seconds = float(payload.get("seconds") or _RECORD_DEFAULT_SECONDS)
    except (TypeError, ValueError):
        seconds = _RECORD_DEFAULT_SECONDS
    seconds = max(_RECORD_MIN_SECONDS + 0.5,
                  min(seconds, _RECORD_MAX_SECONDS))
    raw_name = str(payload.get("name") or "").strip()
    voice_name = _sanitize_voice_name(raw_name or "board_rec")

    fd, tmp_name = tempfile.mkstemp(prefix="tts_rec_", suffix=".wav")
    import os
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        try:
            await _record_board_wav(seconds, tmp)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=f"录不了：{exc}")
        _normalize_wav(tmp)
        blob = tmp.read_bytes()
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return await _register_voice(voice_name, blob, source="板子麦克风录音")


@router.post("/voices/upload-from-path")
async def tts_voice_upload_from_path(payload: Optional[dict] = None) -> dict:
    """从**板子上已有的文件**注册音色（设备端文件浏览器选中的那条路）。

    为什么要有这条：``<input type="file">`` 打开的是**浏览器所在机器**
    的文件对话框 —— 在板子自己的浏览器上（HDMI 演示那种用法）它要
    枚举板子的文件系统，慢到几十秒；远程访问时它又只能看到 PC 的
    文件、看不到板子上的。设备端文件浏览器（``/api/fs``）列的是板子
    上的真实文件，选中后直接把路径交给后端读，不经过浏览器。

    Body: ``{"path": "/userdata/xxx/a.wav", "name": "my_girl"}``
    """
    payload = payload or {}
    raw_path = str(payload.get("path") or "").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="缺少 path")
    target = _resolve_board_file(raw_path)
    voice_name = _sanitize_voice_name(
        str(payload.get("name") or "").strip() or Path(str(target)).stem
    )
    try:
        blob = target.read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"读取文件失败: {exc}")
    return await _register_voice(voice_name, blob, source=str(target))


@router.delete("/voices/{name}")
async def tts_voice_delete(name: str) -> dict:
    """注销一个用户音色（从音色表移除 + 删掉落盘的文件）。

    **先删盘上的文件，再去 worker 那边注销**，而且 worker 那步是
    *尽力而为*的：

    * 反过来（先 worker 后删文件）的话，worker 没就绪（模型还在
      加载）时整个删除会失败 —— 用户连"把音色删掉"都做不到，文件
      还赖在盘上。
    * 文件删了、worker 没同步成功的残留**是安全的**：清单是从盘上
      算的（`voice_catalog` → `_user_voice_entries`），用户再也看不到
      也用不了这个音色；worker 内存里那份下次重启就没了。反过来
      （worker 删了、文件还在）才会出事 —— 清单里还列着它，合成时
      SDK 在 `speaker_embeddings` 里查不到，**静默回落到默认音色**，
      用户听不出自己选的音色没了。
    """
    key = _sanitize_voice_name(name)

    from app.core.uploads import get_tts_user_voices_root
    voices_root = get_tts_user_voices_root()

    for suffix in (".npy", ".json", ".wav"):
        try:
            (voices_root / f"{key}{suffix}").unlink(missing_ok=True)
        except OSError:
            pass

    removed = False
    worker_synced = False
    worker_error = ""
    try:
        rpc = _worker_rpc_session()
        reply = rpc.call_op(
            "unregister_speaker", {"name": key}, timeout_ms=_REGISTER_TIMEOUT_MS
        )
        removed = bool(reply.get("removed"))
        worker_synced = True
    except Exception as exc:  # noqa: BLE001
        worker_error = str(exc)

    _tts_log(f"unregistered user voice '{key}' (removed={removed}, "
             f"worker_synced={worker_synced})")
    if not worker_synced:
        _tts_log(f"  worker 未同步（{worker_error}）—— 盘上文件已删，"
                 f"worker 内存里可能还有残留，重启后消失")
    return {
        "status": "ok",
        "name": key,
        "removed": removed,
        "worker_synced": worker_synced,
        "voices": voice_catalog(get_session().model_dir).get("voices", []),
    }


# --------------------------------------------------------------------------- #
# Higgs 音色库（克隆参考音频：24 kHz / 单声道 / float32，4 s 或 10 s）        #
# --------------------------------------------------------------------------- #
_HIGGS_ALLOWED_EXT = (".wav", ".flac", ".aiff", ".aif", ".mp3", ".m4a",
                      ".opus", ".ogg")
_HIGGS_MIN_SRC_SECONDS = 1.0
_HIGGS_MAX_SRC_SECONDS = 60.0
_HIGGS_SAMPLE_RATE = 24000
_HIGGS_REF_SAMPLES = {4: 96000, 10: 240000}


def _higgs_probe_audio(path: Path) -> dict:
    """只读音频头探测时长/采样率；未装 PyAV 时返回空。"""
    try:
        import av
    except Exception:  # noqa: BLE001
        return {}
    try:
        c = av.open(str(path))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"无法解析音频: {exc}")
    try:
        st = c.streams.audio[0]
        sr = int(st.codec_context.sample_rate or 0)
        dur = 0.0
        if st.duration and st.time_base:
            dur = float(st.duration * st.time_base)
        if not dur and getattr(c, "duration", None):
            dur = float(c.duration) / 1e6
        return {
            "codec": str(st.codec_context.name),
            "sample_rate": sr,
            "channels": int(st.codec_context.channels or 1),
            "duration": dur,
        }
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"无法解析音频: {exc}")
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


def _higgs_voices_root() -> Path:
    from app.core.uploads import get_tts_user_voices_root
    root = get_tts_user_voices_root() / HIGGS_CLONE_SUBDIR
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return root


def _higgs_ref_seconds(raw) -> int:
    """解析 Higgs 参考长度：仅 4 / 10 秒，默认 4 秒。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 4
    try:
        if isinstance(raw, bool):
            raise ValueError
        if isinstance(raw, float) and not raw.is_integer():
            raise ValueError
        val = int(str(raw).strip() if isinstance(raw, str) else raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="ref_seconds 只能是 4 或 10")
    if val not in _HIGGS_REF_SAMPLES:
        raise HTTPException(status_code=400, detail="ref_seconds 只能是 4 或 10")
    return val


def _higgs_decode_audio(path: Path):
    """PyAV 解码音频 -> (单声道 float32 采样, 原始采样率)。"""
    try:
        import av
        import numpy as np
    except Exception as exc:                   # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"音频解码组件不可用: {exc}")
    try:
        container = av.open(str(path))
    except Exception as exc:                   # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"无法解析音频: {exc}")
    try:
        if not container.streams.audio:
            raise HTTPException(status_code=400, detail="音频文件里没有音轨")
        stream = container.streams.audio[0]
        sr = int(stream.codec_context.sample_rate or stream.rate or 0)
        if sr <= 0:
            raise HTTPException(status_code=400, detail="无法解析音频采样率")
        resampler = av.AudioResampler(format="flt", layout="mono", rate=sr)
        chunks = []
        try:
            for frame in container.decode(stream):
                _outs = resampler.resample(frame)
                if _outs is None:
                    _outs = []
                elif not isinstance(_outs, (list, tuple)):
                    _outs = [_outs]
                for out in _outs:
                    chunks.append(
                        np.asarray(out.to_ndarray(), dtype=np.float32).reshape(-1))
            _outs = resampler.resample(None)
            if _outs is None:
                _outs = []
            elif not isinstance(_outs, (list, tuple)):
                _outs = [_outs]
            for out in _outs:
                chunks.append(
                    np.asarray(out.to_ndarray(), dtype=np.float32).reshape(-1))
        except HTTPException:
            raise
        except Exception as exc:               # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"无法解码音频: {exc}")
        if not chunks:
            raise HTTPException(status_code=400, detail="音频为空")
        x = np.concatenate(chunks) if len(chunks) > 1 else chunks[0]
        if x.size == 0:
            raise HTTPException(status_code=400, detail="音频为空")
        return x.astype(np.float32, copy=False), sr
    finally:
        try:
            container.close()
        except Exception:                      # noqa: BLE001
            pass


def _higgs_resample_24k(x, sr: int):
    """用 scipy.resample_poly 重采样到 24 kHz（延迟 import）。"""
    import numpy as np
    sr = int(sr)
    if sr == _HIGGS_SAMPLE_RATE:
        return np.asarray(x, dtype=np.float32)
    try:
        from math import gcd
        from scipy.signal import resample_poly
    except ImportError:
        n_out = int(round(len(x) * _HIGGS_SAMPLE_RATE / float(sr)))
        idx = np.linspace(0, len(x) - 1, n_out)
        return np.interp(idx, np.arange(len(x)), x).astype(np.float32)
    g = gcd(sr, _HIGGS_SAMPLE_RATE)
    y = resample_poly(x, _HIGGS_SAMPLE_RATE // g, sr // g)
    return np.asarray(y, dtype=np.float32)


def _higgs_make_ref(x, n: int):
    """按 _select_ref_window 语义生成定长参考采样（960 整数倍）。"""
    import numpy as np
    if len(x) <= n:
        out = np.zeros(n, dtype=np.float32)
        if len(x):
            out[:len(x)] = x
        return out
    hop = 480  # 20 ms @ 24 kHz
    n_frames = max(1, len(x) // hop)
    frames = x[:n_frames * hop].reshape(n_frames, hop)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
    p90 = float(np.percentile(rms, 90))
    if p90 <= 1e-6:
        active = np.ones(n_frames, dtype=np.float32)
        rms = np.ones(n_frames, dtype=np.float64)
    else:
        active = (rms >= p90 * 0.15).astype(np.float32)
    win = max(1, int(round(n / float(hop))))
    c_rms = np.concatenate([[0.0], np.cumsum(rms)])
    c_act = np.concatenate([[0.0], np.cumsum(active)])
    starts = np.arange(0, max(1, n_frames - win + 1))
    ends = np.minimum(starts + win, n_frames)
    cnt = np.maximum(1, ends - starts)
    score = (((c_rms[ends] - c_rms[starts]) / cnt)
             * ((c_act[ends] - c_act[starts]) / cnt))
    best_frame = int(starts[int(np.argmax(score))])
    start = best_frame * hop
    seg = np.array(x[start:start + n], dtype=np.float32, copy=True)
    if len(seg) < n:
        pad = np.zeros(n, dtype=np.float32)
        pad[:len(seg)] = seg
        seg = pad
    peak = float(np.max(np.abs(seg))) if seg.size else 0.0
    if peak > 1e-6:
        seg = (seg / peak * 0.95).astype(np.float32)
    return seg


def _higgs_write_wav_f32(path: Path, samples, sr: int = _HIGGS_SAMPLE_RATE) -> None:
    """写 24 kHz / 单声道 / float32 RIFF/WAVE（higgs_tts._read_wav 可直接读）。"""
    import struct
    import numpy as np
    data = np.asarray(samples, dtype="<f4").tobytes()
    block_align = 4
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    header += b"fmt " + struct.pack(
        "<IHHIIHH", 16, 3, 1, sr, sr * block_align, block_align, 32)
    header += b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(header)


def _higgs_convert_ref_src(src_path: Path, dst_path: Path, ref_seconds: int) -> float:
    """源音频 -> 24 kHz 单声道 float32 定长参考 WAV；返回源音频实际时长（秒）。"""
    x, sr = _higgs_decode_audio(src_path)
    dur = len(x) / float(sr) if sr else 0.0
    x = _higgs_resample_24k(x, sr)
    n = _HIGGS_REF_SAMPLES[int(ref_seconds)]
    ref = _higgs_make_ref(x, n)
    _higgs_write_wav_f32(dst_path, ref)
    return dur


def _higgs_available_voice_ids() -> list:
    """Higgs 可选音色 id：注册表里已就绪的音色（音色包 + 用户克隆）。"""
    ids: list = []
    try:
        for v in higgs_voice_catalog().get("voices", []):
            if v.get("kind") != "clone" or v.get("status") != "ready":
                continue
            vid = str(v.get("id") or "").strip()
            if vid and vid not in ids:
                ids.append(vid)
    except Exception:                          # noqa: BLE001
        pass
    return ids


def _higgs_register(voice_name: str, blob: bytes, source: str,
                    ref_seconds=4, ref_text: str = "",
                    ext: Optional[str] = None) -> dict:
    """登记一个 Higgs 克隆音色：校验 → 转 24 kHz 参考 WAV → 写元数据。

    只保存 24 kHz 参考 WAV + JSON（不做 NPU 编码、无 pending）。
    """
    if not blob:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(blob) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大（上限 {_MAX_UPLOAD_BYTES // (1024 * 1024)} MB）")
    root = _higgs_voices_root()
    if ((root / f"{voice_name}.json").is_file()
            or (root / f"{voice_name}.wav").is_file()):
        raise HTTPException(
            status_code=409,
            detail=f"音色「{voice_name}」已存在，换个名字，或先把它删掉")
    _clones = {v.get("id") for v in higgs_voice_catalog().get("voices", [])
               if v.get("kind") == "clone"}
    if voice_name in _clones:
        raise HTTPException(
            status_code=409,
            detail=f"音色「{voice_name}」已存在，换个名字，或先把它删掉")
    ext = (ext if ext is not None else Path(source or "").suffix).lower()
    if ext not in _HIGGS_ALLOWED_EXT:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的格式 {ext or '(无扩展名)'}；"
                   f"支持: {', '.join(_HIGGS_ALLOWED_EXT)}")
    ref_seconds = _higgs_ref_seconds(ref_seconds)
    src_path = root / f"{voice_name}.src{ext}"
    wav_path = root / f"{voice_name}.wav"
    json_path = root / f"{voice_name}.json"
    try:
        src_path.write_bytes(blob)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"写入 {src_path} 失败: {exc}")
    try:
        info = _higgs_probe_audio(src_path)
    except HTTPException:
        try:
            src_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    dur = float(info.get("duration") or 0.0)
    if dur and dur < _HIGGS_MIN_SRC_SECONDS:
        try:
            src_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(
            status_code=400,
            detail=f"音频太短（{dur:.2f} 秒）：至少要 {_HIGGS_MIN_SRC_SECONDS:g} 秒")
    if dur and dur > _HIGGS_MAX_SRC_SECONDS:
        try:
            src_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(
            status_code=400,
            detail=f"音频太长（{dur:.1f} 秒）：请裁到 {_HIGGS_MAX_SRC_SECONDS:g} 秒以内")
    try:
        actual_dur = _higgs_convert_ref_src(
            src_path, wav_path, int(ref_seconds))
    except HTTPException:
        for p in (src_path, wav_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    except Exception as exc:                   # noqa: BLE001
        for p in (src_path, wav_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise HTTPException(status_code=400, detail=f"音频转换失败: {exc}")
    if actual_dur and (actual_dur < _HIGGS_MIN_SRC_SECONDS
                       or actual_dur > _HIGGS_MAX_SRC_SECONDS):
        for p in (src_path, wav_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        if actual_dur < _HIGGS_MIN_SRC_SECONDS:
            raise HTTPException(
                status_code=400,
                detail=f"音频太短（{actual_dur:.2f} 秒）：至少要 "
                       f"{_HIGGS_MIN_SRC_SECONDS:g} 秒")
        raise HTTPException(
            status_code=400,
            detail=f"音频太长（{actual_dur:.1f} 秒）：请裁到 "
                   f"{_HIGGS_MAX_SRC_SECONDS:g} 秒以内")
    try:
        src_path.unlink(missing_ok=True)
    except OSError:
        pass
    if not dur:
        dur = actual_dur
    meta = {
        "id": voice_name,
        "status": "ready",
        "ref_seconds": int(ref_seconds),
        "source": source or f"{voice_name}.wav",
        "created": time.time(),
        "origin": "user",
        "label": voice_name,
        "group": "我的克隆音色",
    }
    _ref_text = str(ref_text or "").strip()
    if _ref_text:
        meta["ref_text"] = _ref_text
    try:
        json_path.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        for p in (wav_path, json_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise HTTPException(status_code=500, detail=f"保存音色失败: {exc}")
    detail = f"已保存 Higgs 克隆音色「{voice_name}」（{int(ref_seconds)} 秒参考）"
    if dur and dur < int(ref_seconds):
        detail += (f"；原音频 {dur:.2f} 秒不足 {int(ref_seconds)} 秒，"
                   f"已自动补静音")
    return {
        "status": "ok",
        "name": voice_name,
        "detail": detail,
        "voices": higgs_voice_catalog().get("voices", []),
    }


@router.get("/higgs/voices")
async def tts_higgs_voices(local_only: bool = False) -> dict:
    """Higgs 音色清单（本机注册表 + 局域网 Higgs 节点音色合并）。"""
    return _merged_higgs_voice_catalog(local_only=local_only)


@router.post("/higgs/voices/upload")
async def tts_higgs_voice_upload(
    file: UploadFile = File(..., description="参考音频（wav/flac/aiff/mp3/m4a/opus/ogg）"),
    name: str = Form("", description="音色名；留空则取文件名"),
    ref_seconds: str = Form("4", description="参考长度：4 或 10 秒"),
    ref_text: str = Form("", description="参考音频对应文本（可选）"),
) -> dict:
    raw = (file.filename or "").strip()
    stem = Path(raw).stem if raw else ""
    voice_name = _sanitize_voice_name(name or stem)
    try:
        blob = await file.read()
    except Exception as exc:                   # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"读取上传文件失败: {exc}")
    return _higgs_register(
        voice_name, blob, source=raw or f"{voice_name}.wav",
        ref_seconds=ref_seconds, ref_text=ref_text)


@router.post("/higgs/voices/upload-from-path")
async def tts_higgs_voice_upload_from_path(
        payload: Optional[dict] = None) -> dict:
    payload = payload or {}
    raw_path = str(payload.get("path") or "").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="缺少 path")
    target = _resolve_board_file(raw_path)
    voice_name = _sanitize_voice_name(
        str(payload.get("name") or "").strip() or Path(str(target)).stem)
    try:
        blob = target.read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"读取文件失败: {exc}")
    return _higgs_register(
        voice_name, blob, source=str(target),
        ref_seconds=payload.get("ref_seconds", 4),
        ref_text=str(payload.get("ref_text") or ""))


@router.post("/higgs/voices/record-from-board")
async def tts_higgs_voice_record_from_board(
        payload: Optional[dict] = None) -> dict:
    """用板载麦克风录一段参考音频，转换并保存为 Higgs 克隆音色。

    Body: ``{"seconds": 6, "name": "rec_143052",
    "ref_seconds": 4, "ref_text": ""}``
    """
    import os
    import tempfile
    payload = payload or {}
    raw_name = str(payload.get("name") or "").strip()
    voice_name = _sanitize_voice_name(raw_name or "board_rec")
    ref_seconds = _higgs_ref_seconds(payload.get("ref_seconds"))
    ref_text = str(payload.get("ref_text") or "")
    try:
        seconds = float(payload.get("seconds") or _RECORD_DEFAULT_SECONDS)
    except (TypeError, ValueError):
        seconds = _RECORD_DEFAULT_SECONDS
    seconds = max(_RECORD_MIN_SECONDS + 0.5,
                  min(seconds, _RECORD_MAX_SECONDS))
    fd, tmp_name = tempfile.mkstemp(prefix="tts_higgs_rec_", suffix=".wav")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        try:
            await _record_board_wav(seconds, tmp)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=f"录不了：{exc}")
        blob = tmp.read_bytes()
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return _higgs_register(
        voice_name, blob, source="板子麦克风录音",
        ref_seconds=ref_seconds, ref_text=ref_text, ext=".wav")


@router.delete("/higgs/voices/{name}")
async def tts_higgs_voice_delete(name: str) -> dict:
    """删除一个 Higgs 用户克隆音色（音色包音色由音色包管理，不可删）。

    盘上同名文件（参考 wav / json）与试听样例一并删除。
    """
    key = _sanitize_voice_name(name)
    _v = {v["id"]: v for v in higgs_voice_catalog().get("voices", [])}.get(key)
    if _v is not None and str(_v.get("origin") or "user") == "pack":
        raise HTTPException(
            status_code=400,
            detail=f"「{key}」是音色包音色，不能在这里删除（由音色包管理）")
    root = _higgs_voices_root()
    removed = []
    for p in sorted(root.glob(f"{key}.*")):
        try:
            p.unlink()
            removed.append(p.name)
        except OSError:
            pass
    _pv = higgs_preview_path(key)
    if _pv is not None:
        try:
            _pv.unlink()
            removed.append(_pv.name)
        except OSError:
            pass
    return {
        "status": "ok",
        "name": key,
        "removed": removed,
        "voices": higgs_voice_catalog().get("voices", []),
    }


@router.post("/start")
async def tts_start(payload: Optional[dict] = None) -> dict:
    """Body fields match ``TTSRequest``: ``text`` (required), ``language``,
    ``ref_speaker`` (default: the first bundled reference speaker；Higgs 可选
    ``<tts_voices>/higgs`` 注册表里的音色包 / 克隆音色，空则用动态默认音色),
    ``volume`` (0.0–1.0, default 0.1), ``play_to`` (``"device"`` /
    ``"browser"`` / ``"both"``, default ``"device"``), ``no_play``,
    ``non_streaming_mode``, ``output`` (auto-filled when empty),
    ``model_id``（不传则取第一个已启用的 TTS 模型）。

    ``instruct``（风格提示）：Higgs 用作情绪/指令前缀（见
    ``higgs_tts._emotion_prefix``，可填情绪名、``<|emotion:NAME|>`` 或自然
    语言）；其它模型仍只作 SDK 透传。

    When ``play_to`` contains ``"browser"`` the WAV written to ``output``
    is served back via ``GET /api/tts/output?path=...`` so the page can
    play it through a hidden ``<audio>`` element after generation."""
    payload = payload or {}
    text = (payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text 不能为空")

    # 选定 TTS 模型；未指定时取第一个已启用的；支持 local:: / peer:: 跨板 target_id。
    models = _tts_models()
    model_id = str(payload.get("model_id", "") or "").strip()
    from app.core.compute.remote_session import parse_target_id
    parsed_target = parse_target_id(model_id) if model_id else None
    raw_model_id = parsed_target.model_id if (parsed_target and parsed_target.model_id) else model_id
    is_explicit_target = bool(parsed_target is not None and parsed_target.is_remote is not None)
    if models:
        known = {m["id"] for m in models}
        if model_id and not is_explicit_target and raw_model_id not in known:
            raise HTTPException(
                status_code=400,
                detail=f"未知的 TTS 模型 {model_id!r}；本机可用: "
                       f"{', '.join(sorted(known))}",
            )
        if not model_id:
            running = [m["id"] for m in models if m.get("running")]
            if running:
                model_id = running[0]
                raw_model_id = model_id
    meta = next((m for m in models if m["id"] == raw_model_id), None)

    try:
        volume = float(payload.get("volume", 0.1))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="volume 必须为 0.0 ~ 1.0 之间的数")
    volume = max(0.0, min(1.0, volume))

    play_to = str(payload.get("play_to", "") or PLAY_DEVICE).strip().lower()
    if play_to not in PLAY_TARGETS:
        raise HTTPException(
            status_code=400,
            detail=f"play_to 必须是 {', '.join(PLAY_TARGETS)} 之一",
        )

    speaker = str(payload.get("speaker", "") or "").strip()
    if speaker:
        raise HTTPException(
            status_code=400,
            detail=f"内置音色已移除（speaker={speaker!r}）；请改用 ref_speaker",
        )
    ref_speaker = str(payload.get("ref_speaker", "") or "").strip()
    is_higgs = bool(
        (meta is not None and meta.get("kind") == "higgs_tts")
        or ("higgs" in (raw_model_id or "").lower())
    )
    if is_higgs:
        _is_remote_higgs = (
            (parsed_target is not None and parsed_target.is_remote is True)
            or bool(meta is not None and meta.get("remote_only"))
        )
        if not _is_remote_higgs:
            try:
                from app.core.compute.registry import get_registry
                _local_tts = get_registry().list_sessions(
                    "swcap_text_to_speech", include_remote=False
                )
                if not any(h.model_id == raw_model_id for h in _local_tts):
                    _is_remote_higgs = True
            except Exception:  # noqa: BLE001
                pass
        if _is_remote_higgs:
            # 远端 Higgs 节点自行解析参考音频；若本机未传 ref_speaker，尝试从合并清单取默认音色。
            if not ref_speaker:
                ref_speaker = _first_merged_higgs_voice()
        else:
            _avail_higgs = _higgs_available_voice_ids()
            if not ref_speaker:
                ref_speaker = higgs_default_voice() or _first_merged_higgs_voice()
                if not ref_speaker:
                    raise HTTPException(
                        status_code=400,
                        detail="Higgs 音色注册表为空（请先安装音色包）",
                    )
            if ref_speaker not in _avail_higgs or higgs_voice_ref_path(ref_speaker) is None:
                if ensure_higgs_voice_local(ref_speaker) is not None:
                    _avail_higgs = _higgs_available_voice_ids()
            if ref_speaker not in _avail_higgs:
                raise HTTPException(
                    status_code=400,
                    detail=(f"Higgs 没有音色 {ref_speaker!r}；可选: "
                            f"{', '.join(_avail_higgs)}"),
                )
            if higgs_voice_ref_path(ref_speaker) is None:
                raise HTTPException(
                    status_code=500,
                    detail=f"Higgs 参考音频文件缺失: {ref_speaker}.wav",
                )
    else:
        if not ref_speaker:
            ref_speaker = default_ref_speaker()

        avail = {v["id"] for v in _voice_catalog().get("voices", [])}
        if ref_speaker and ref_speaker not in avail:
            raise HTTPException(
                status_code=400,
                detail=f"本模型没有参考音色 {ref_speaker!r};"
                       f"当前可用: {', '.join(sorted(avail)) or '无'}",
            )

    req = TTSRequest(
        text=text,
        language=str(payload.get("language", "auto") or "auto"),
        ref_speaker=ref_speaker,
        instruct=str(payload.get("instruct", "") or ""),
        volume=volume,
        no_play=bool(payload.get("no_play", False)),
        play_to=play_to,
        output=str(payload.get("output", "") or ""),
        non_streaming_mode=bool(payload.get("non_streaming_mode", False)),
        model_id=model_id,
        # ⚠️ **首窗帧数**（诊断用）—— 0 = SDK 默认（见
        # ``wdnai.backends.tts.FIRST_WINDOW_FRAMES``）。50 = 上游行为。
        first_window_frames=int(payload.get("first_window_frames", 0) or 0),
    )

    try:
        return get_session().start(req)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        # Service unavailable (upstream missing / busy)
        raise HTTPException(status_code=503, detail=str(e))


@router.post("/stop")
async def tts_stop() -> dict:
    """停掉**这张卡自己发起的那一轮**。

    ⚠️⚠️ **owner="card"**（2026-12-01）—— ``TtsSession`` 是**共享单例** ⇒
    同传队列 / **配音导出** 也用同一个 session ⇒ 无条件停会把**别人的活**
    停掉。
    ⇒ **真机实测的故障**：配音导出跑到一半，用户离开**另一个标签页**的
    语音生成卡 ⇒ 前端 ``DemoGuard``（因为看到共享的 ``busy=true``）
    POST ``/api/tts/stop`` ⇒ 配音导出报
    ``RuntimeError: generation stopped`` ⇒ **整单作废**。

    ⇒ 现在这个端点**只停 owner=card 的那一轮** ⇒ 别人的活不受影响。
    （响应里带 ``stopped=False`` + ``note`` 说明「没停、为什么没停」。）
    """
    return get_session().stop(owner=TtsSession.OWNER_CARD)


# --------------------------------------------------------------------------- #
# 同传队列（2026-11-21）
# --------------------------------------------------------------------------- #
#
# ⚠️ 这 4 个路由**只给同传用**；TTS 卡自己的页面**不用**（继续走
# ``/start`` 单发）。同传是**另一个卡片**在调 ⇒ 它必须经宿主
# ``app.core.audio.tts_bridge`` 过来（卡片之间不能直接 import）。

@router.post("/queue/submit")
async def tts_queue_submit(payload: Optional[dict] = Body(None)) -> dict:
    """把一句译文排队（同传引擎的唯一入口）。

    Body: ``{text, language, ref_speaker, volume, tempo,
    src_end_ts, src_start_sec, stream_id, play_to, cache_key}`` ⇒
    ``{seq, queued, est_audio_sec, depth}``。

    ⚠️ **``cache_key``**（2026-11-26）—— 非空 ⇒ 这句进**预合成缓存**
    （按「媒体时间轴上的位置」索引）⇒ 文件 / 视频源可以「后台一直处理」，
    播放时**按字幕位置直接取缓存播** ⇒ 拖动进度条也能立刻跟上。
    """
    payload = payload or {}
    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text 不能为空")
    _legacy_speaker = str(payload.get("speaker") or "").strip()
    if _legacy_speaker:
        raise HTTPException(
            status_code=400,
            detail=f"内置音色已移除（speaker={_legacy_speaker!r}）；请改用 ref_speaker",
        )
    from wdnapps_audio_chat.cards.tts import queue as q

    # ⚠️ **不传 tempo ⇒ 继承队列当前的变速**（``/queue/tempo`` 设的那个值）
    # ⇒ 传了才覆盖。给了 1.0 会被当成「显式覆盖成原速」。
    _tempo = payload.get("tempo")
    try:
        # ⚠️ **音量 0 是「静音」**（合法）⇒ 不能用 ``or 0.5`` 那种写法
        # （会把 0 变成 0.5）。
        _vol = payload.get("volume")
        try:
            _vol = 0.5 if _vol is None else float(_vol)
        except (TypeError, ValueError):
            _vol = 0.5
        # ⚠️ **位置**（媒体时间轴上的秒）—— 播放时钟靠它对齐。
        _pos = payload.get("src_start_sec")
        try:
            _pos = -1.0 if _pos is None else float(_pos)
        except (TypeError, ValueError):
            _pos = -1.0
        return q.submit_queued(
            text=text,
            language=str(payload.get("language") or "auto"),
            ref_speaker=str(payload.get("ref_speaker") or ""),
            volume=_vol,
            tempo=(float(_tempo) if _tempo is not None else None),
            src_end_ts=float(payload.get("src_end_ts", 0.0) or 0.0),
            src_start_sec=_pos,
            stream_id=str(payload.get("stream_id") or ""),
            play_to=str(payload.get("play_to") or PLAY_BOTH),
            cache_key=str(payload.get("cache_key") or ""),
            # ⚠️⚠️ **首窗帧数必须透传**（2026-12-02 修）——
            # 之前这个端点**没带**它 ⇒ 无论调用方传什么，
            # 队列都用 SDK 默认的 25 帧 ⇒
            #   * 探针 ``tools/probes/interp/m32_first_window_ab.py``
            #     的「12 帧 vs 25 帧」A/B **一直是空跑**（两组完全一样）
            #   * 「12 帧更差」（历史 commit cd62ff4）的结论**不成立**
            # ⇒ 现在补上 ⇒ A/B 才测得到真东西。
            first_window_frames=int(payload.get("first_window_frames", 0) or 0),
        )
    except ValueError as exc:
        # 目标语不可出声 ⇒ 400（调用方据此降级为仅字幕）
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/queue/status")
async def tts_queue_status() -> dict:
    """队列快照：深度 / 积压秒数 / 当前变速 / 滞后统计。"""
    from wdnapps_audio_chat.cards.tts import queue as q

    return q.snapshot()


@router.get("/queue/cache")
async def tts_queue_cache() -> dict:
    """**预合成音频缓存**的统计（2026-11-26）。

    ⚠️ **用途**：文件 / 视频源「后台一直处理」⇒ 面板与回归脚本要看
    「已经合成好多少段 / 拖动后命中了多少次」⇒ 这是「拖动也能立刻跟上」的
    直接证据。
    """
    from wdnapps_audio_chat.cards.tts import queue as q

    return q.cache_stats()


@router.post("/queue/clear")
async def tts_queue_clear() -> dict:
    """清空**未开始**的 job（正在合成的那句跑完）。"""
    from wdnapps_audio_chat.cards.tts import queue as q

    return q.clear()


@router.post("/queue/tempo")
async def tts_queue_tempo(payload: Optional[dict] = Body(None)) -> dict:
    """改**未开始** job 的变速（积压一降就自动回落 1.0）。"""
    payload = payload or {}
    from wdnapps_audio_chat.cards.tts import queue as q

    try:
        tempo = float(payload.get("tempo", 1.0) or 1.0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="tempo 必须是数字") from None
    return q.set_tempo(tempo)


@router.get("/history")
async def tts_history() -> dict:
    return {"items": get_session().history()}


@router.get("/output")
async def tts_output(path: str) -> FileResponse:
    """Stream the WAV the most recent (or any historical) run wrote.

    Constrained to the TTS output directory so this endpoint can't be
    turned into an arbitrary-file proxy. The path is canonicalised
    and must resolve under ``<resource_dir>/tts``(典型设备端
    ``/userdata/test/tts``,off-device ``<HOME>/test/tts``;由
    :func:`app.core.uploads.get_tts_output_root` 解析,**不**走 repo
    内的 ``app/uploads/tts/`` —— 那个在 emmc 上,TTS 生成的音频写多了
    会踩爆 emmc 寿命)。"""
    if not path:
        raise HTTPException(status_code=400, detail="path 必填")

    from app.core.uploads import get_tts_output_root
    uploads_root = get_tts_output_root().resolve()
    target = Path(path).resolve()
    try:
        target.relative_to(uploads_root)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"path 必须在 {uploads_root} 之下",
        )

    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {path}")
    if target.stat().st_size == 0:
        raise HTTPException(status_code=404, detail="输出为空")

    return FileResponse(
        path=str(target),
        media_type="audio/wav",
        filename=target.name,
        headers={"Cache-Control": "no-store"},
    )


# --------------------------------------------------------------------- #
# WebSocket status stream
# --------------------------------------------------------------------- #
@router.websocket("/ws")
async def tts_ws(ws: WebSocket) -> None:
    """Push TTS session snapshots on state change.

    Audio stream is opt-in: client sends ``{"type":"subscribe_audio"}``
    after connecting, then receives one ``audio_start`` JSON frame,
    followed by binary frames of 12-byte header
    ``(sr:u32, ch:u32, n:u32 little-endian)`` + ``n*ch*4`` bytes of
    float32 LE PCM, terminated by an ``audio_end`` JSON frame. The
    server's pump runs as a per-subscription background task; on
    pump exit it clears ``sub_id`` so the next ``subscribe_audio``
    always builds a fresh pump."""
    await ws.accept()
    sess = get_session()
    last_state: Optional[str] = None
    last_frames = -1
    last_msg: Optional[str] = None
    # capability_ready 单独记一份:模型被启用/停用时**会话状态不变**
    # (state 仍是 idle),原来的变化判据看不到 → 前端拿不到新快照 →
    # 启动按钮一直是 disabled,直到下一次 5s 轮询才恢复。
    # 把「能力就绪」也纳入推送判据,这一拍延迟就没了。
    last_cap: Optional[bool] = None

    sub_id: Optional[str] = None
    audio_q: Optional[asyncio.Queue] = None
    # ⚠️ **只是个提示值**（2026-12-07 补）—— 真正的采样率在**每个二进制分片
    # 的头里**（``(sr, ch, n)``）⇒ 前端以分片头为准建 buffer。这里给的是
    # 「默认那个」。
    audio_sr = 24000
    audio_ch = 1
    stop_event = asyncio.Event()
    pump_task: Optional[asyncio.Task] = None

    async def _pump_audio() -> None:
        nonlocal sub_id, audio_q
        assert audio_q is not None
        try:
            await asyncio.wait_for(
                ws.send_json({
                    "type": "audio_start",
                    "sample_rate": audio_sr,
                    "channels": audio_ch,
                }),
                timeout=_WS_SEND_TIMEOUT,
            )
            chunks_sent = 0
            while not stop_event.is_set():
                data = await audio_q.get()
                if data == b"EOF":
                    break
                try:
                    # ⚠️ send 必须加超时：对端半开时写缓冲排不空 ⇒ 永远挂着
                    await asyncio.wait_for(ws.send_bytes(data),
                                          timeout=_WS_SEND_TIMEOUT)
                    chunks_sent += 1
                except Exception:
                    return
            try:
                await asyncio.wait_for(
                    ws.send_json({"type": "audio_end"}),
                    timeout=_WS_SEND_TIMEOUT,
                )
            except Exception:
                pass
            _tts_log(f"ws[{id(ws)}] audio_end ({chunks_sent} chunks)")
        finally:
            # Clear the sub so the NEXT subscribe_audio creates a
            # fresh pump; without this, the ``and sub_id is None``
            # guard in ``_client_msg_loop`` would short-circuit.
            if sub_id is not None:
                sess.unsubscribe_audio(sub_id)
            sub_id = None
            audio_q = None

    async def _client_msg_loop() -> None:
        nonlocal sub_id, audio_q, pump_task
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                mtype = (msg or {}).get("type")
                if mtype == "ping":
                    try:
                        await asyncio.wait_for(ws.send_json({"type": "pong"}),
                                              timeout=_WS_SEND_TIMEOUT)
                    except Exception:
                        return
                elif mtype == "subscribe_audio" and sub_id is None:
                    sub_id = f"ws-{id(ws)}"
                    audio_q = sess.subscribe_audio(
                        sub_id, asyncio.get_running_loop())
                    stop_event.clear()
                    _tts_log(f"ws[{id(ws)}] subscribe_audio sub_id={sub_id}")
                    pump_task = asyncio.create_task(_pump_audio())
                elif mtype == "unsubscribe_audio" and sub_id is not None:
                    stop_event.set()
                    sess.unsubscribe_audio(sub_id)
                    _tts_log(f"ws[{id(ws)}] unsubscribe")
                    sub_id = None
                    audio_q = None
        except WebSocketDisconnect:
            return

    def _push_snap() -> dict:
        snap = sess.snapshot()
        snap["type"] = "status"
        return snap

    async def _push_loop() -> None:
        """状态变化时推快照。

        ⚠️ **状态不变时不 send** ⇒ 一条已经死掉但没关闭的连接永远等不到
        一次 send ⇒ 也就永远发现不了它死了 ⇒ 必须靠「只读」的
        ``_client_msg_loop`` 感知断开，由下面的 FIRST_COMPLETED 收尾。
        """
        nonlocal last_state, last_frames, last_msg, last_cap
        snap0 = sess.snapshot()
        last_state = snap0["state"]
        last_frames = snap0["frames"]
        last_msg = snap0["error"]
        last_cap = snap0.get("capability_ready")
        while True:
            snap = sess.snapshot()
            changed = (
                snap["state"] != last_state
                or snap["frames"] != last_frames
                or (snap["error"] or "") != (last_msg or "")
                or snap.get("capability_ready") != last_cap
            )
            if changed:
                try:
                    # ⚠️ send 必须加超时：对端半开时写缓冲排不空 ⇒ 永远挂着
                    await asyncio.wait_for(ws.send_json(_push_snap()),
                                          timeout=_WS_SEND_TIMEOUT)
                except (asyncio.TimeoutError, WebSocketDisconnect):
                    return
                except Exception:             # noqa: BLE001
                    return
                last_state = snap["state"]
                last_frames = snap["frames"]
                last_msg = snap["error"]
                last_cap = snap.get("capability_ready")
            await asyncio.sleep(0.2)

    client_task = asyncio.create_task(_client_msg_loop())
    push_task = asyncio.create_task(_push_loop())

    try:
        try:
            await asyncio.wait_for(ws.send_json(_push_snap()),
                                   timeout=_WS_SEND_TIMEOUT)
        except (asyncio.TimeoutError, WebSocketDisconnect):
            return
        except Exception:                     # noqa: BLE001
            return
        # 推送协程与「只读」client_task 赛跑：客户端断开 ⇒ client_task 先
        # 结束 ⇒ 这里立刻收尾（否则推送协程会一直空转，handler 永不退出）
        await asyncio.wait({push_task, client_task},
                           return_when=asyncio.FIRST_COMPLETED)
    except WebSocketDisconnect:
        return
    except Exception as e:                       # pragma: no cover
        try:
            await ws.send_json({"type": "error", "detail": str(e)})
        except Exception:
            pass
    finally:
        stop_event.set()
        if sub_id is not None:
            sess.unsubscribe_audio(sub_id)
        _tts_log(f"ws[{id(ws)}] closed")
        for t in (push_task, client_task):
            t.cancel()
        if pump_task is not None:
            pump_task.cancel()
        await asyncio.gather(push_task, client_task,
                             *([pump_task] if pump_task is not None else []),
                             return_exceptions=True)