"""影视配音场景（有声书卡第三场景）：预置片段 / 逐句合成 / 拼装 / 封装 / 缓存。

* 素材红线：原片仅限内部演示、成品不外传；原片与成品只放板端资产/产物目录，不进 git。
* 音色：自制/授权干声克隆（非原片演员声音），不可用时回落音色包。
* 时间对齐：全局统一变速比 + 不叠音落位（禁止逐句各自变速），末尾补零到源时长。
* 封装：原片视频流原样拷贝（不重编码）+ PyAV AAC 音轨；不烧字幕。
* 变速：按文件路径加载 qwen3_asr 卡的 ``tempo.py`` / ``video_burn.py``（不 import 该包）。
* 缓存：键 = 脚本内容哈希 + 原片文件大小/mtime + 模型 id；命中直接返回成品，``force=true`` 跳过。
* 断点续跑：逐句 checkpoint 落 ``dub/sent%04d.npz`` + ``dub/runs.json``。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

try:  # 包内导入（卡片运行时）
    from . import service as svc
except ImportError:  # 独立脚本按文件路径加载 dubbing.py 时
    import importlib.util as _ilu

    _spec = _ilu.spec_from_file_location(
        "audiobook_service_for_dubbing",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "service.py"))
    svc = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(svc)

_LOG = logging.getLogger("apps.audiobook.dubbing")

SCRIPT_EXPORT_KIND = "dubbing-script"
SCRIPT_EXPORT_VERSION = 1
SAMPLE_RATE = int(svc.SAMPLE_RATE)
MAX_SPEAKERS = 3
CLIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DUBBING_API = "/api/audiobook"
COPYRIGHT_NOTICE = "内部演示 · 版权素材，禁止外传"
TRIM_THRESH_DB = -45.0
TRIM_MARGIN_MS = 25

_QWEN_DIR = Path(__file__).resolve().parent.parent / "qwen3_asr"

_DUB_LOCK = threading.RLock()
#: 同一时刻只允许一个配音任务在合成（Higgs 本板只有一份实例）。
_DUB_ACTIVE: set = set()

_TEMPO_MOD = None
_VIDEO_BURN_MOD = None


# --------------------------------------------------------------------------- #
# 延迟加载 qwen3_asr 的纯工具模块（按文件路径，避免包 __init__ 拉起 app 依赖）
# --------------------------------------------------------------------------- #
def _load_qwen_module(name: str):
    path = _QWEN_DIR / (name + ".py")
    if not path.is_file():
        raise RuntimeError("找不到配音引擎模块：%s" % path)
    modname = "audiobook_dubbing_%s" % name
    spec = importlib.util.spec_from_file_location(modname, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载配音引擎模块：%s" % path)
    mod = importlib.util.module_from_spec(spec)
    # 必须先登记到 sys.modules：dataclass 装饰器会按 __module__ 回查模块命名空间
    sys.modules[modname] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(modname, None)
        raise
    return mod


def _tempo():
    global _TEMPO_MOD
    if _TEMPO_MOD is None:
        _TEMPO_MOD = _load_qwen_module("tempo")
    return _TEMPO_MOD


def _video_burn():
    global _VIDEO_BURN_MOD
    if _VIDEO_BURN_MOD is None:
        _VIDEO_BURN_MOD = _load_qwen_module("video_burn")
    return _VIDEO_BURN_MOD


def _render_copy_video(source: Path, out_path: Path, *,
                       audio_pcm: bytes = b"",
                       audio_sample_rate: int = 24000,
                       fps: int = 25,
                       progress: Optional[Callable[[float, str], None]] = None,
                       cancel: Optional[Callable[[], bool]] = None):
    """配音成品封装：原片视频流原样拷贝（不重编码）+ 新音轨。

    配音场景不烧字幕，画面无需改动；``video_burn.render_dubbed_video`` 走硬解→硬编，
    宽度不是 16 的倍数时整幅花屏，故这里只做容器级 remux：视频按源流模板建流后原样
    mux，音频用 ``video_burn._mux_audio``（PyAV AAC）。音轨比画面长时不补帧，
    播放器会停在最后一帧（调用方记一条日志）。
    """
    import av

    burn = _video_burn()
    result = burn.BurnResult()
    source = Path(source)
    out_path = Path(out_path)

    container = av.open(str(source), timeout=(5.0, 15.0))
    try:
        vstream = next((s for s in container.streams if s.type == "video"), None)
        if vstream is None:
            raise RuntimeError("源文件里没有视频轨")
        result.width = int(vstream.width)
        result.height = int(vstream.height)
        src_tb = vstream.time_base
        fps = int(burn._nominal_fps(vstream, default=int(fps)))
        result.fps = fps

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_suffix(out_path.suffix + ".part")
        try:
            tmp_path.unlink()
        except OSError:
            pass

        outc = av.open(str(tmp_path), "w", format="mp4")
        try:
            vs = outc.add_stream_from_template(vstream)
            # 先封音频再封视频（见 video_burn._mux_audio）
            if audio_pcm:
                n_audio = burn._mux_audio(outc, audio_pcm, audio_sample_rate)
                result.audio_sec = len(audio_pcm) / 4.0 / float(
                    max(1, audio_sample_rate))
                if not n_audio:
                    _LOG.warning("dubbing: 音轨没有封进容器")

            total_pkts = int(vstream.frames or 0)
            if total_pkts <= 0:
                total_pkts = max(1, int((vstream.duration or 0) *
                                        float(src_tb) * float(max(1, fps))))
            n = 0
            last_sec = 0.0
            for pkt in container.demux(vstream):
                if cancel is not None and cancel():
                    raise RuntimeError("用户取消了")
                if pkt.dts is None:      # demux 收尾的 flush 包没有时间戳
                    continue
                pkt.stream = vs
                outc.mux(pkt)
                n += 1
                if pkt.pts is not None:
                    last_sec = max(last_sec, float(pkt.pts) * float(src_tb))
                if progress is not None and (n % 50 == 0):
                    progress(min(0.99, n / float(total_pkts)),
                             "拷贝视频包 %d/%d" % (n, total_pkts))
            result.frames = n
            result.duration_sec = last_sec
            result.last_sec = last_sec
        finally:
            try:
                outc.close()
            except Exception:  # noqa: BLE001
                pass
    finally:
        try:
            container.close()
        except Exception:  # noqa: BLE001
            pass

    shutil.move(str(tmp_path), str(out_path))
    if progress is not None:
        progress(1.0, "完成")
    return result


# --------------------------------------------------------------------------- #
# 路径
# --------------------------------------------------------------------------- #
def _dubbing_root() -> Path:
    """板端配音资产根（原片 / 封面 / 预合成缓存 / 预置脚本）。

    默认在宿主的资源根下；``AB_DUBBING_ASSETS`` 可整体改位置（沙箱测试用）。
    """
    root = Path(os.environ.get("AB_DUBBING_ASSETS")
                or (svc._resource_root() / "audiobook" / "dubbing"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def presets_dir() -> Path:
    """预置脚本目录：随资产包投递到板端资产目录，**不进 git**。"""
    return _dubbing_root() / "presets"


def _clip_dir(clip_id: str) -> Path:
    if not CLIP_ID_RE.match(clip_id or ""):
        raise ValueError("clip_id 非法：%r" % (clip_id,))
    return _dubbing_root() / clip_id


def _cache_dir(clip_id: str) -> Path:
    return _clip_dir(clip_id) / "cache"


def _preset_path(clip_id: str) -> Path:
    if not CLIP_ID_RE.match(clip_id or ""):
        raise ValueError("clip_id 非法：%r" % (clip_id,))
    return presets_dir() / (clip_id + ".json")


def _asset_video_path(preset: dict) -> Path:
    """预置视频在板端资产目录里的路径（只拼路径，不检查存在性）。"""
    cid = str(preset.get("clip_id") or "")
    fname = str((preset.get("video") or {}).get("file") or "video.mp4").strip()
    if not fname or "/" in fname or "\\" in fname or fname.startswith("."):
        raise ValueError("video.file 非法：%r" % (fname,))
    return _clip_dir(cid) / fname


def _resolve_inside(path: Path) -> Path:
    """resolve 后必须仍在配音资产根目录内（防路径穿越/软链接越界）。"""
    root = _dubbing_root().resolve()
    rp = Path(path).resolve()
    if rp != root and root not in rp.parents:
        raise PermissionError("路径越界：%s" % path)
    return rp


def _poster_path(clip_id: str) -> Optional[Path]:
    base = _clip_dir(clip_id)
    for name in ("poster.jpg", "poster.jpeg", "poster.png"):
        p = base / name
        try:
            if p.is_file():
                return _resolve_inside(p)
        except OSError:
            continue
    return None


def clip_video_path(clip_id: str) -> Path:
    preset = _load_preset(clip_id)
    try:
        p = _resolve_inside(_asset_video_path(preset))
    except PermissionError:
        raise
    if not p.is_file():
        raise KeyError("原片视频不存在：%s" % clip_id)
    return p


def clip_poster_path(clip_id: str) -> Path:
    _load_preset(clip_id)
    p = _poster_path(clip_id)
    if p is None:
        raise KeyError("封面不存在：%s" % clip_id)
    return p


def clip_dubbed_paths(clip_id: str) -> Tuple[Path, Path]:
    """预合成成品：按当前预置签名取 ``<clip>/cache/<sig>.{mp4,json}``。

    只读，不创建任务、不触发合成；用于「点开片段即可对比原片与成品」。
    """
    preset = _load_preset(clip_id)
    sig = script_signature(_script_from_preset(preset))
    mp4, js = _cache_paths(clip_id, sig)
    if not mp4.is_file():
        raise KeyError("该片段尚未预合成：%s" % clip_id)
    return _resolve_inside(mp4), _resolve_inside(js)


def clip_dubbed_report(clip_id: str) -> dict:
    """预合成成品的报告（缓存 JSON）；报告文件缺失或损坏时返回空 dict。"""
    _mp4, js = clip_dubbed_paths(clip_id)
    try:
        return svc._read_json(js) or {}
    except Exception:  # noqa: BLE001
        return {}


def job_video_path(job_id: str) -> Path:
    svc._safe_job_id(job_id)
    job = svc._load_job(job_id)
    if job.get("scenario") != "dubbing":
        raise ValueError("不是影视配音任务：%s" % job_id)
    p = svc._job_dir(job_id) / "dub" / "final.mp4"
    if not p.is_file():
        raise KeyError("成品视频尚未生成")
    return p


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
def _num(v: Any, label: str) -> float:
    if isinstance(v, bool):
        raise ValueError("%s 必须是数字" % label)
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是数字：%r" % (label, v))
    if x != x or x in (float("inf"), float("-inf")):
        raise ValueError("%s 不是有限数字：%r" % (label, v))
    return x


def _is_clone_voice(vid: str) -> bool:
    """不在音色包清单里的音色按「克隆音色」做额外校验。"""
    try:
        for e in svc._load_pack_manifest():
            if e.get("id") == vid:
                return False
    except Exception:  # noqa: BLE001
        pass
    return True


def _check_voice(vid: str, valid: set, where: str,
                 voices_root: Optional[Path] = None) -> None:
    """音色校验：名字正则 + 在可用列表内 + 克隆音色额外字段校验。

    ``voices_root`` 仅供校验脚本注入临时 higgs 目录；正常调用走注册表。
    """
    if not svc._SAFE_ID_RE.match(vid or ""):
        raise ValueError("%s 音色名非法：%r" % (where, vid))
    if vid not in valid:
        raise ValueError("%s 音色不存在：%r" % (where, vid))
    if voices_root is None and not _is_clone_voice(vid):
        return
    root = Path(voices_root) if voices_root is not None else (svc._voices_root() / "higgs")
    wav = root / (vid + ".wav")
    meta = svc._read_json(root / (vid + ".json"))
    if not isinstance(meta, dict):
        meta = {}
    if not wav.is_file():
        raise ValueError("%s 克隆音色缺少参考音：%s" % (where, vid))
    if str(meta.get("status") or "") != "ready":
        raise ValueError("%s 克隆音色未就绪（status=%r）：%s" % (
            where, meta.get("status"), vid))
    try:
        rs = int(meta.get("ref_seconds") or 0)
    except (TypeError, ValueError):
        rs = 0
    if rs not in (4, 10):
        raise ValueError("%s 克隆音色 ref_seconds 非法：%r" % (where, meta.get("ref_seconds")))
    if not str(meta.get("ref_text") or "").strip():
        raise ValueError("%s 克隆音色缺少 ref_text：%s" % (where, vid))


def _validate_preset(data: Any, *, check_voice: bool = True,
                     voices_root: Optional[Path] = None) -> dict:
    """校验 dubbing-script（预置加载与导入共用）；不合法抛 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError("preset 必须是 JSON 对象")
    if data.get("kind") != SCRIPT_EXPORT_KIND:
        raise ValueError("preset kind 必须是 %s（实际 %r）" % (
            SCRIPT_EXPORT_KIND, data.get("kind")))
    if data.get("version") != SCRIPT_EXPORT_VERSION:
        raise ValueError("preset version 不支持：%r（当前只支持 %d）" % (
            data.get("version"), SCRIPT_EXPORT_VERSION))
    clip_id = str(data.get("clip_id") or "").strip()
    if not CLIP_ID_RE.match(clip_id):
        raise ValueError("clip_id 非法：%r" % (data.get("clip_id"),))
    title = str(data.get("title") or "").strip()
    if not title:
        raise ValueError("preset 缺少 title")
    source = data.get("source")
    if not isinstance(source, dict):
        raise ValueError("preset 缺少 source（作品/来源/授权记录）")
    video = data.get("video")
    if not isinstance(video, dict):
        raise ValueError("preset 缺少 video")
    fname = str(video.get("file") or "").strip()
    if (not fname or "/" in fname or "\\" in fname or fname.startswith(".")
            or not fname.lower().endswith((".mp4", ".mov", ".mkv"))):
        raise ValueError("video.file 非法：%r" % (video.get("file"),))
    dur = _num(video.get("duration_sec"), "video.duration_sec")
    if not (0.0 < dur <= 3600.0):
        raise ValueError("video.duration_sec 超出范围：%r" % (video.get("duration_sec"),))
    speakers = data.get("speakers")
    if not isinstance(speakers, list) or not (1 <= len(speakers) <= MAX_SPEAKERS):
        n = len(speakers) if isinstance(speakers, list) else speakers
        raise ValueError("speakers 必须是 1–%d 人（实际 %r）" % (MAX_SPEAKERS, n))
    spk_ids: List[str] = []
    spk_voices: Dict[str, str] = {}
    for pos, sp in enumerate(speakers):
        if not isinstance(sp, dict):
            raise ValueError("第 %d 个 speaker 格式不对" % (pos + 1))
        sid = str(sp.get("id") or "").strip()
        if not sid or not svc._SAFE_ID_RE.match(sid):
            raise ValueError("第 %d 个 speaker id 非法：%r" % (pos + 1, sp.get("id")))
        if sid in spk_ids:
            raise ValueError("speaker id 重复：%s" % sid)
        spk_ids.append(sid)
        v = str(sp.get("voice") or "").strip()
        if not v:
            raise ValueError("角色 %s 缺少 voice" % sid)
        spk_voices[sid] = v
    valid = svc._valid_voice_ids() if check_voice else set()
    if check_voice:
        for sid in spk_ids:
            _check_voice(spk_voices[sid], valid, "角色 %s" % sid, voices_root=voices_root)
    sents = data.get("sentences")
    if not isinstance(sents, list) or not sents:
        raise ValueError("sentences 不能为空")
    seen_i = set()
    prev_end = -1.0
    for pos, s in enumerate(sents):
        if not isinstance(s, dict):
            raise ValueError("第 %d 句格式不对" % (pos + 1))
        i = s.get("i", pos)
        if isinstance(i, bool) or not isinstance(i, int) or i < 0:
            raise ValueError("第 %d 句 i 非法：%r" % (pos + 1, s.get("i")))
        if i in seen_i:
            raise ValueError("句子 i 重复：%d" % i)
        seen_i.add(i)
        spk = str(s.get("speaker") or "").strip()
        if spk not in spk_ids:
            raise ValueError("第 %d 句 speaker %r 不在 speakers 里" % (pos + 1, spk))
        text = str(s.get("text") or "").strip()
        if not text:
            raise ValueError("第 %d 句 text 为空" % (pos + 1))
        start = _num(s.get("start"), "第 %d 句 start" % (pos + 1))
        end = _num(s.get("end"), "第 %d 句 end" % (pos + 1))
        if start < 0 or end <= start:
            raise ValueError("第 %d 句时间戳非法：start=%.3f end=%.3f" % (pos + 1, start, end))
        if end > dur + 1e-3:
            raise ValueError("第 %d 句 end=%.3f 超出视频时长 %.3f" % (pos + 1, end, dur))
        if prev_end >= 0 and start < prev_end - 1e-3:
            raise ValueError("第 %d 句与上一句重叠：start=%.3f < 上一句 end=%.3f" % (
                pos + 1, start, prev_end))
        prev_end = end
        emo = s.get("emotion")
        if emo not in svc.EMOTIONS:
            raise ValueError("第 %d 句情绪无效：%r" % (pos + 1, emo))
        st = s.get("strength")
        if st is not None and st != "":
            if not isinstance(st, str) or st.strip().lower() not in svc.STRENGTH_CHOICES:
                raise ValueError("第 %d 句强弱无效：%r" % (pos + 1, st))
        exp = s.get("expressive")
        if exp is not None and exp != "":
            if not isinstance(exp, str) or exp.strip() not in ("none",) + tuple(svc.EXPRESSIVE_TAGS):
                raise ValueError("第 %d 句强弱档无效：%r" % (pos + 1, exp))
        pros = s.get("prosody")
        if pros is None:
            pros = []
        if not isinstance(pros, list):
            raise ValueError("第 %d 句 prosody 必须是数组" % (pos + 1))
        if len(pros) > 2:
            raise ValueError("第 %d 句 prosody 最多 2 个标签" % (pos + 1))
        bad = [x for x in pros if not isinstance(x, str) or x not in svc.SENTENCE_PROSODIES]
        if bad:
            raise ValueError("第 %d 句韵律标签无效：%s" % (pos + 1, "、".join(map(str, bad))))
        v = str(s.get("voice") or "").strip()
        if v and check_voice:
            _check_voice(v, valid, "第 %d 句" % (pos + 1), voices_root=voices_root)
    return data


def _load_preset(clip_id: str) -> dict:
    p = _preset_path(clip_id)
    if not p.is_file():
        raise KeyError("片段不存在: %s" % clip_id)
    data = svc._read_json(p)
    if not isinstance(data, dict):
        raise ValueError("preset 无法解析: %s" % p.name)
    _validate_preset(data)
    if str(data.get("clip_id") or "") != clip_id:
        raise ValueError("preset clip_id 与文件名不一致：%s != %s" % (data.get("clip_id"), clip_id))
    return data


def probe_video_meta(path: Path) -> dict:
    """读容器头取时长 / 帧率 / 宽高（读不到返回空 dict，不抛异常）。"""
    try:
        import av
        with av.open(str(path), timeout=(5.0, 15.0)) as c:
            vs = next((s for s in c.streams if s.type == "video"), None)
            if vs is None:
                return {}
            dur = 0.0
            try:
                if vs.duration and vs.time_base:
                    dur = float(vs.duration * vs.time_base)
            except Exception:  # noqa: BLE001
                dur = 0.0
            if dur <= 0:
                try:
                    dur = float(c.duration or 0) / 1_000_000.0
                except Exception:  # noqa: BLE001
                    dur = 0.0
            fps = 0.0
            try:
                fps = float(vs.average_rate or 0)
            except Exception:  # noqa: BLE001
                fps = 0.0
            if fps < 1 or fps > 120:
                try:
                    fps = float(vs.guessed_rate or 0)
                except Exception:  # noqa: BLE001
                    fps = 0.0
            return {
                "duration_sec": round(dur, 3),
                "fps": int(round(fps)) if 1 <= fps <= 120 else 0,
                "width": int(getattr(vs, "width", 0) or 0),
                "height": int(getattr(vs, "height", 0) or 0),
            }
    except Exception:  # noqa: BLE001
        return {}


# --------------------------------------------------------------------------- #
# 脚本模型
# --------------------------------------------------------------------------- #
def _all_sentences(script: dict) -> List[dict]:
    out: List[dict] = []
    for ch in (script or {}).get("chapters") or []:
        for s in ch.get("sentences") or []:
            if isinstance(s, dict):
                out.append(s)
    return out


def _speaker_voice_map(script: dict) -> Dict[str, str]:
    out: Dict[str, str] = {}
    dub = (script or {}).get("dubbing") or {}
    for sp in (dub.get("speakers") or (script or {}).get("speakers") or []):
        if isinstance(sp, dict) and sp.get("id") and sp.get("voice"):
            out[str(sp["id"])] = str(sp["voice"])
    voices = (script or {}).get("voices") or {}
    if isinstance(voices, dict):
        for k, cfg in voices.items():
            if isinstance(cfg, dict) and cfg.get("voice"):
                out[str(k)] = str(cfg["voice"])
    return out


def _effective_voice(script: dict, s: dict) -> str:
    v = str((s or {}).get("voice") or "").strip()
    if v:
        return v
    return _speaker_voice_map(script).get(str((s or {}).get("speaker") or ""), "")


def _script_from_preset(preset: dict) -> dict:
    """预置 preset → 任务的 script.json 结构（chapters/sentences + dubbing 元信息）。"""
    clip_id = str(preset["clip_id"])
    title = str(preset.get("title") or clip_id)
    source = dict(preset.get("source") or {})
    video = dict(preset.get("video") or {})
    speakers = [dict(sp) for sp in preset.get("speakers") or []]
    spk_voice = {str(sp.get("id")): str(sp.get("voice") or "") for sp in speakers}
    sents: List[dict] = []
    for pos, raw in enumerate(preset.get("sentences") or []):
        spk = str(raw.get("speaker") or "")
        s = {
            "i": int(raw.get("i", pos)),
            "speaker": spk,
            "text": str(raw.get("text") or ""),
            "start": round(float(raw.get("start") or 0.0), 3),
            "end": round(float(raw.get("end") or 0.0), 3),
            "emotion": raw.get("emotion") or svc.DEFAULT_EMOTION,
            "strength": str(raw.get("strength") or "").strip().lower(),
            "prosody": [p for p in (raw.get("prosody") or []) if p in svc.SENTENCE_PROSODIES][:2],
            "voice": str(raw.get("voice") or "").strip() or spk_voice.get(spk, ""),
        }
        if raw.get("expressive"):
            s["expressive"] = str(raw["expressive"]).strip()
        sents.append(s)
    voices: Dict[str, dict] = {}
    for sp in speakers:
        sid = str(sp.get("id"))
        voices[sid] = {"voice": spk_voice.get(sid, ""), "emotion": svc.DEFAULT_EMOTION,
                       "source": "preset"}
    return {
        "kind": SCRIPT_EXPORT_KIND,
        "version": SCRIPT_EXPORT_VERSION,
        "scenario": "dubbing",
        "clip_id": clip_id,
        "title": title,
        "source": source,
        "video": video,
        "speakers": speakers,
        "voices": voices,
        "dubbing": {"clip_id": clip_id, "title": title, "source": source,
                    "video": video, "speakers": speakers},
        "chapters": [{"idx": 1, "title": title, "sentences": sents}],
        "mode": "preset",
    }


def script_signature(script: dict) -> str:
    """缓存键：脚本内容（逐句文本/情绪/音色/时间戳）+ 原片文件 + 模型 id。"""
    dub = (script or {}).get("dubbing") or script or {}
    clip_id = str(dub.get("clip_id") or (script or {}).get("clip_id") or "")
    video = dub.get("video") or (script or {}).get("video") or {}
    vstat: Dict[str, Any] = {"file": video.get("file") or "", "duration_sec": video.get("duration_sec")}
    try:
        if clip_id and CLIP_ID_RE.match(clip_id):
            p = _clip_dir(clip_id) / str(video.get("file") or "video.mp4")
            if p.is_file():
                st = p.stat()
                vstat["size"] = int(st.st_size)
                vstat["mtime_ns"] = int(st.st_mtime_ns)
    except OSError:
        pass
    speakers = dub.get("speakers") or (script or {}).get("speakers") or []
    payload = {
        "v": 1,
        "model": svc.TTS_MODEL_ID,
        "clip_id": clip_id,
        "video": vstat,
        "speakers": [
            {"id": sp.get("id"), "voice": sp.get("voice")}
            for sp in speakers if isinstance(sp, dict)
        ],
        "voices": _speaker_voice_map(script),
        "sentences": [
            {
                "i": s.get("i"),
                "speaker": s.get("speaker"),
                "text": s.get("text") or "",
                "start": round(float(s.get("start") or 0.0), 3),
                "end": round(float(s.get("end") or 0.0), 3),
                "emotion": s.get("emotion") or svc.DEFAULT_EMOTION,
                "strength": str(s.get("strength") or "").strip().lower(),
                "expressive": str(s.get("expressive") or "").strip(),
                "prosody": list(s.get("prosody") or []),
                "voice": _effective_voice(script, s),
            }
            for s in _all_sentences(script)
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _sentence_prompt_hash(prompt: str, voice: str, model: str) -> str:
    raw = (prompt + "\x00" + voice + "\x00" + model).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# 片单 / 预置
# --------------------------------------------------------------------------- #
def _clip_public(preset: dict) -> dict:
    cid = str(preset["clip_id"])
    video = preset.get("video") or {}
    source = preset.get("source") or {}
    speakers = preset.get("speakers") or []
    sents = preset.get("sentences") or []
    sig = script_signature(_script_from_preset(preset))
    try:
        has_video = _asset_video_path(preset).is_file()
    except Exception:  # noqa: BLE001
        has_video = False
    poster = None
    try:
        poster = _poster_path(cid)
    except Exception:  # noqa: BLE001
        poster = None
    cached = (_cache_dir(cid) / (sig + ".mp4")).is_file()
    return {
        "clip_id": cid,
        "title": str(preset.get("title") or cid),
        "duration_sec": round(float(video.get("duration_sec") or 0.0), 2),
        "fps": int(video.get("fps") or 0),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "speaker_count": len(speakers),
        "speakers": [{"id": sp.get("id"), "name": sp.get("name") or sp.get("id")}
                     for sp in speakers],
        "sentence_count": len(sents),
        "license": str(source.get("license") or "内部演示，不对外分发"),
        "work": str(source.get("work") or ""),
        "year": source.get("year"),
        "internal_only": True,
        "copyright_note": COPYRIGHT_NOTICE,
        "has_video": bool(has_video),
        "has_poster": poster is not None,
        "poster_url": ("%s/dubbing/clips/%s/poster" % (DUBBING_API, cid)) if poster else "",
        "video_url": "%s/dubbing/clips/%s/video" % (DUBBING_API, cid),
        "signature": sig,
        "cached": bool(cached),
        "dubbed_url": ("%s/dubbing/clips/%s/dubbed" % (DUBBING_API, cid)) if cached else "",
        "dubbed_report_url": ("%s/dubbing/clips/%s/dubbed/report" % (DUBBING_API, cid)) if cached else "",
    }


def _hidden_clips() -> set:
    """资产目录 ``presets/_hidden.json`` 里标记为「已下线」的 clip_id 集合。

    下线只影响片单：preset 与原片保留，``get_clip`` / ``/video`` / ``/dubbed`` 仍可按
    clip_id 访问，历史任务页面不受影响。文件缺失或格式非法时视为空集合。
    """
    p = presets_dir() / "_hidden.json"
    if not p.is_file():
        return set()
    try:
        data = svc._read_json(p)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("dubbing: 读取 _hidden.json 失败: %s", exc)
        return set()
    if isinstance(data, dict):
        data = data.get("clips") or []
    if not isinstance(data, list):
        return set()
    return {str(x).strip() for x in data if str(x).strip()}


def dubbing_voice_ids() -> set:
    """预置里引用到的音色 id（角色音色 + 逐句音色）。

    这些克隆音色是给影视配音用的：有声小说 / 播客对谈 / 语音生成的音色选择里不暴露
    （``/voices`` 按这个集合标 ``dubbing_only``）。读不到预置就返回空集合 —— 宁可多显示，
    不误藏。
    """
    out: set = set()
    root = presets_dir()
    if not root.is_dir():
        return out
    for p in sorted(root.glob("*.json")):
        if p.name.startswith("_"):
            continue
        try:
            data = svc._read_json(p)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("dubbing: 读取 %s 失败: %s", p.name, exc)
            continue
        if not isinstance(data, dict):
            continue
        for group in ("speakers", "sentences"):
            for it in data.get(group) or []:
                if isinstance(it, dict):
                    vid = str(it.get("voice") or "").strip()
                    if vid:
                        out.add(vid)
    return out


def list_clips() -> List[dict]:
    """片单：扫描资产目录 ``presets/*.json``（``_*.json`` 为配置跳过；非法预设跳过并告警）。"""
    out: List[dict] = []
    root = presets_dir()
    if not root.is_dir():
        return out
    hidden = _hidden_clips()
    for p in sorted(root.glob("*.json")):
        if p.name.startswith("_") or p.stem in hidden:
            continue
        try:
            preset = _load_preset(p.stem)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("dubbing: 跳过非法预置 %s: %s", p.name, exc)
            continue
        out.append(_clip_public(preset))
    out.sort(key=lambda x: x["clip_id"])
    return out


def get_clip(clip_id: str) -> dict:
    preset = _load_preset(clip_id)
    info = _clip_public(preset)
    out = dict(preset)
    out["video_url"] = info["video_url"]
    out["poster_url"] = info["poster_url"]
    out["has_video"] = info["has_video"]
    out["cached"] = info["cached"]
    out["signature"] = info["signature"]
    out["dubbed_url"] = info["dubbed_url"]
    out["dubbed_report_url"] = info["dubbed_report_url"]
    out["copyright_note"] = COPYRIGHT_NOTICE
    spk_voice = {str(sp.get("id")): str(sp.get("voice") or "") for sp in preset.get("speakers") or []}
    out["sentences"] = [
        dict(s, voice=str(s.get("voice") or "").strip() or spk_voice.get(str(s.get("speaker")), ""))
        for s in preset.get("sentences") or []
    ]
    return out


def create_job(clip_id: str, owner: str = "") -> dict:
    """由预置片段创建配音任务（不经 LLM 分析，直接落 script.json + job.json）。"""
    clip_id = str(clip_id or "").strip()
    if not CLIP_ID_RE.match(clip_id):
        raise ValueError("clip_id 非法")
    preset = _load_preset(clip_id)
    video_path = _asset_video_path(preset)
    if not video_path.is_file():
        raise RuntimeError("片段原片尚未放置：%s（请先运行 scripts/prepare_dubbing_clip.py 放入原片）" % clip_id)
    script = _script_from_preset(preset)
    sents = _all_sentences(script)
    job_id = svc._new_job_id()
    d = svc._job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    svc._save_json(d / "script.json", script)
    title = str(preset.get("title") or clip_id)
    video = preset.get("video") or {}
    job = {
        "id": job_id,
        "created": time.time(),
        "updated": time.time(),
        "owner": owner or "default",
        "scenario": "dubbing",
        "clip_id": clip_id,
        "title": title,
        "params": {
            "expressiveness": "auto",
            "granularity": "sentence",
            "run_max_chars": svc.RUN_MAX_CHARS_DEFAULT,
            "narrator_voice": "",
            "narrator_auto": False,
            "multi_voice": True,
            "emotion_mode": "manual",
            "unified_emotion": svc.DEFAULT_EMOTION,
            "host_a_voice": "",
            "host_b_voice": "",
            "target_minutes": 0,
        },
        "status": "script_ready",
        "error": "",
        "degraded": False,
        "degrade_reason": "",
        "chars": sum(len(str(s.get("text") or "")) for s in sents),
        "duration_sec": round(float(video.get("duration_sec") or 0.0), 2),
        "chapters": [{"idx": 1, "title": title,
                      "chars": sum(len(str(s.get("text") or "")) for s in sents)}],
        "progress": {"total_runs": 0, "done_runs": 0, "failed_runs": 0,
                     "current": "", "total_sentences": len(sents),
                     "done_sentences": 0, "stage": "script_ready"},
        "files": [],
        "report_summary": {},
        "license_note": _license_note(),
        "copyright_note": COPYRIGHT_NOTICE,
    }
    svc._save_json(d / "job.json", job)
    return job


def _license_note() -> str:
    return svc._LICENSE_NOTE


# --------------------------------------------------------------------------- #
# 纯函数：裁静音 / 落位 / 全局变速规划 / 写 WAV
# --------------------------------------------------------------------------- #
def _trim_silence(arr: np.ndarray, rate: int, thresh_db: float = TRIM_THRESH_DB,
                  margin_ms: int = TRIM_MARGIN_MS) -> np.ndarray:
    """裁掉 TTS 音频首尾静音（中间停顿保留）；与 qwen3_asr dub 同语义。"""
    if arr is None or len(arr) == 0:
        return arr
    a = np.asarray(arr, dtype=np.float32).reshape(-1)
    peak = float(np.abs(a).max())
    if peak <= 1e-6:
        return a
    thr = peak * (10.0 ** (thresh_db / 20.0))
    nz = np.nonzero(np.abs(a) >= thr)[0]
    if nz.size == 0:
        return a
    margin = int(rate * margin_ms / 1000.0)
    start = max(0, int(nz[0]) - margin)
    end = min(len(a), int(nz[-1]) + margin)
    return a[start:end]


def _layout(orig_starts: Sequence[float], durs: Sequence[float]
            ) -> Tuple[List[float], float]:
    """「钉在原句起点 + 不叠音」：``start = max(原句起点, 上一句结束)``。"""
    positions: List[float] = []
    cursor = 0.0
    for o, d in zip(orig_starts, durs):
        start = max(float(o), cursor)
        positions.append(start)
        cursor = start + float(d)
    return positions, cursor


def _plan_global_tempo(items: Sequence[Tuple[float, float, float, Any]],
                       target_len: float) -> Tuple[float, Dict[str, Any]]:
    """解出全局统一变速比（与 qwen3_asr ``_plan_global_tempo`` 同语义）。

    ``items`` 为 ``(orig_start, orig_end, dur, arr)`` 序列。
    """
    tempo_mod = _tempo()
    tmin = float(getattr(tempo_mod, "TEMPO_MIN", 0.85))
    tmax = float(getattr(tempo_mod, "TEMPO_MAX", 1.35))
    starts = [float(it[0]) for it in items]
    durs = [float(it[2]) for it in items]
    info: Dict[str, Any] = {}
    _pos, natural_total = _layout(starts, durs)
    info["natural_sec"] = round(float(natural_total), 3)
    if target_len <= 0 or natural_total <= target_len:
        info["ratio"] = 1.0
        info["planned_sec"] = round(float(natural_total), 3)
        return 1.0, info
    dub_total = float(sum(durs))
    orig_union = float(tempo_mod.union_length(
        [(float(it[0]), float(it[1])) for it in items]))
    content = (dub_total / orig_union) if orig_union > 0 else 1.0
    info["dub_total_sec"] = round(dub_total, 3)
    info["orig_union_sec"] = round(orig_union, 3)
    info["content_ratio"] = round(float(content), 4)
    ratio = float(min(max(content, tmin), tmax))
    _pos, total = _layout(starts, [d / ratio for d in durs])
    if total > target_len:
        lo, hi = ratio, tmax
        _p, t_hi = _layout(starts, [d / hi for d in durs])
        if hi > lo and t_hi <= target_len:
            for _ in range(24):
                mid = (lo + hi) / 2.0
                _p, t = _layout(starts, [d / mid for d in durs])
                if t <= target_len:
                    hi = mid
                else:
                    lo = mid
            ratio = hi
        else:
            ratio = hi
        _pos, total = _layout(starts, [d / ratio for d in durs])
    info["ratio"] = round(float(ratio), 4)
    info["planned_sec"] = round(float(total), 3)
    info["target_sec"] = round(float(target_len), 3)
    info["capped"] = bool(abs(ratio - tmax) <= 1e-9 and total > target_len + 0.05)
    return ratio, info


def _write_wav(path: Path, pcm: np.ndarray, rate: int = SAMPLE_RATE) -> None:
    """16-bit 单声道 WAV（track.wav，便于排查）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.clip(np.asarray(pcm, dtype=np.float32).reshape(-1), -1.0, 1.0)
    s16 = (arr * 32767.0).astype("<i2")
    tmp = path.with_suffix(path.suffix + ".tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(rate))
        wf.writeframes(s16.tobytes())
    tmp.replace(path)


def _atomic_npz(path: Path, pcm: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.stem + ".tmp.npz")
    np.savez_compressed(tmp, pcm=np.asarray(pcm, dtype=np.float32).reshape(-1),
                        sample_rate=np.int32(SAMPLE_RATE))
    tmp.replace(path)


def _load_npz_pcm(path: Path) -> Optional[np.ndarray]:
    if not path.is_file():
        return None
    try:
        with np.load(path) as z:
            arr = np.asarray(z["pcm"], dtype=np.float32).reshape(-1)
        return arr if arr.size else None
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# 失效与清理
# --------------------------------------------------------------------------- #
def _remove_job_outputs(d: Path) -> None:
    dub_dir = d / "dub"
    for name in ("final.mp4", "final.tmp.mp4", "final.mp4.part", "track.wav"):
        try:
            (dub_dir / name).unlink()
        except OSError:
            pass
    try:
        (d / "report.json").unlink()
    except OSError:
        pass


def _invalidate_sentence_checkpoint(d: Path, index: int) -> None:
    npz = d / "dub" / ("sent%04d.npz" % index)
    try:
        npz.unlink()
    except OSError:
        pass
    runs_path = d / "dub" / "runs.json"
    meta = svc._read_json(runs_path)
    if isinstance(meta, dict) and isinstance(meta.get("sentences"), dict):
        if str(index) in meta["sentences"]:
            meta["sentences"].pop(str(index), None)
            meta["updated"] = time.time()
            try:
                svc._save_json(runs_path, meta)
            except OSError:
                pass


def _reset_job_script_ready(job_id: str, script: dict, **extra) -> None:
    n = len(_all_sentences(script))
    svc._update_job(
        job_id,
        status="script_ready",
        script_summary=svc._script_summary(script),
        files=[],
        report_summary={},
        progress={"total_runs": 0, "done_runs": 0, "failed_runs": 0, "current": "",
                  "total_sentences": n, "done_sentences": 0, "stage": "script_ready"},
        error="",
        **extra,
    )


# --------------------------------------------------------------------------- #
# 导出 / 导入 / 单句编辑
# --------------------------------------------------------------------------- #
def export_script(job_id: str) -> dict:
    job = svc._load_job(job_id)
    if job.get("scenario") != "dubbing":
        raise ValueError("不是影视配音任务")
    script = svc._read_json(svc._job_dir(job_id) / "script.json")
    if not script:
        raise KeyError("脚本尚未生成")
    dub = script.get("dubbing") or {}
    voice_map = _speaker_voice_map(script)
    speakers_out: List[dict] = []
    for sp in (dub.get("speakers") or script.get("speakers") or []):
        if not isinstance(sp, dict):
            continue
        sid = str(sp.get("id") or "")
        speakers_out.append({
            "id": sid,
            "name": str(sp.get("name") or ""),
            "gender": str(sp.get("gender") or ""),
            "age_group": str(sp.get("age_group") or ""),
            "voice": voice_map.get(sid) or str(sp.get("voice") or ""),
        })
    sents_out: List[dict] = []
    for pos, s in enumerate(_all_sentences(script)):
        rec = {
            "i": int(s.get("i", pos)),
            "speaker": str(s.get("speaker") or ""),
            "text": str(s.get("text") or ""),
            "start": round(float(s.get("start") or 0.0), 3),
            "end": round(float(s.get("end") or 0.0), 3),
            "emotion": s.get("emotion") or svc.DEFAULT_EMOTION,
            "strength": str(s.get("strength") or "").strip().lower(),
            "prosody": list(s.get("prosody") or []),
            "voice": _effective_voice(script, s),
        }
        if s.get("expressive"):
            rec["expressive"] = s["expressive"]
        sents_out.append(rec)
    clip_id = str(dub.get("clip_id") or script.get("clip_id") or "")
    payload = {
        "kind": SCRIPT_EXPORT_KIND,
        "version": SCRIPT_EXPORT_VERSION,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "job_id": job_id,
        "clip_id": clip_id,
        "title": str(dub.get("title") or script.get("title") or ""),
        "source": dict(dub.get("source") or script.get("source") or {}),
        "video": dict(dub.get("video") or script.get("video") or {}),
        "speakers": speakers_out,
        "sentences": sents_out,
    }
    return {"ok": True, "filename": "dubbing-script-%s-%s.json" % (clip_id or "clip", job_id),
            "export": payload}


def import_script(job_id: str, payload: dict) -> dict:
    """导入 dubbing-script：整份校验通过才应用；文本/说话人/时间戳必须一致，只改情绪/强弱/韵律/音色。"""
    if svc._thread_alive(job_id):
        raise RuntimeError("任务正在运行中，不能导入")
    job = svc._load_job(job_id)
    if job.get("scenario") != "dubbing":
        raise ValueError("不是影视配音任务")
    if job.get("status") in ("analyzing", "synthesizing", "merging"):
        raise RuntimeError("任务正在合成中，不能导入")
    d = svc._job_dir(job_id)
    script = svc._read_json(d / "script.json")
    if not script:
        raise KeyError("脚本尚未生成")
    data = (payload.get("export")
            if isinstance(payload, dict) and isinstance(payload.get("export"), dict)
            else payload)
    _validate_preset(data)
    dub = script.get("dubbing") or {}
    cur_clip = str(dub.get("clip_id") or script.get("clip_id") or "")
    if str(data.get("clip_id") or "") != cur_clip:
        raise ValueError("片段不一致：导入文件是 %s，当前任务是 %s" % (
            data.get("clip_id"), cur_clip))
    cur_video_dur = float((dub.get("video") or script.get("video") or {}).get("duration_sec") or 0.0)
    new_video_dur = float((data.get("video") or {}).get("duration_sec") or 0.0)
    if cur_video_dur > 0 and abs(cur_video_dur - new_video_dur) > 1e-3:
        raise ValueError("视频时长不一致：导入文件 %.3f ≠ 当前任务 %.3f" % (
            new_video_dur, cur_video_dur))
    cur_sents = _all_sentences(script)
    in_sents = data["sentences"]
    if len(in_sents) != len(cur_sents):
        raise ValueError("句子数不一致：导入文件 %d 句，当前任务 %d 句" % (
            len(in_sents), len(cur_sents)))
    cur_speakers = {str(sp.get("id")): sp for sp in
                    (dub.get("speakers") or script.get("speakers") or []) if isinstance(sp, dict)}
    in_speakers = {str(sp.get("id")): sp for sp in data["speakers"]}
    if set(cur_speakers) != set(in_speakers):
        raise ValueError("说话人集合不一致：导入文件 %s，当前任务 %s" % (
            sorted(in_speakers), sorted(cur_speakers)))
    updates: List[dict] = []
    for pos, (es, cs) in enumerate(zip(in_sents, cur_sents)):
        no = pos + 1
        if str(es.get("speaker")) != str(cs.get("speaker")):
            raise ValueError("第 %d 句说话人不一致：导入文件 %s ≠ 当前任务 %s" % (
                no, es.get("speaker"), cs.get("speaker")))
        if str(es.get("text")) != str(cs.get("text")):
            raise ValueError("第 %d 句文本不一致：导入文件「%s」≠ 当前任务「%s」" % (
                no, svc._clip_text(es.get("text")), svc._clip_text(cs.get("text"))))
        if (abs(float(es.get("start")) - float(cs.get("start"))) > 1e-3
                or abs(float(es.get("end")) - float(cs.get("end"))) > 1e-3):
            raise ValueError("第 %d 句时间戳不一致：导入文件 %.3f–%.3f ≠ 当前任务 %.3f–%.3f" % (
                no, float(es.get("start")), float(es.get("end")),
                float(cs.get("start")), float(cs.get("end"))))
        v = str(es.get("voice") or "").strip() or str(in_speakers[str(es["speaker"])].get("voice") or "")
        updates.append({
            "emotion": es["emotion"],
            "strength": str(es.get("strength") or "").strip().lower(),
            "prosody": list(es.get("prosody") or [])[:2],
            "expressive": str(es.get("expressive") or "").strip(),
            "voice": v,
        })
    # 全部校验通过 → 应用
    voices = dict(script.get("voices") or {})
    new_spk_voice: Dict[str, str] = {}
    for sid, sp in in_speakers.items():
        v = str(sp.get("voice") or "").strip()
        new_spk_voice[sid] = v
        cur = dict(voices.get(sid) or {})
        cur["voice"] = v
        cur["source"] = "manual"
        voices[sid] = cur
    speakers_new: List[dict] = []
    for sp in (dub.get("speakers") or script.get("speakers") or []):
        if not isinstance(sp, dict):
            continue
        sid = str(sp.get("id") or "")
        rec = dict(sp)
        isp = in_speakers.get(sid) or {}
        for k in ("name", "gender", "age_group"):
            if k in isp:
                rec[k] = isp.get(k)
        rec["voice"] = new_spk_voice.get(sid, str(sp.get("voice") or ""))
        speakers_new.append(rec)
    script["speakers"] = speakers_new
    dub["speakers"] = speakers_new
    script["dubbing"] = dub
    for cs, up in zip(cur_sents, updates):
        cs["emotion"] = up["emotion"]
        if up["strength"]:
            cs["strength"] = up["strength"]
        else:
            cs.pop("strength", None)
        cs["prosody"] = up["prosody"]
        if up["expressive"]:
            cs["expressive"] = up["expressive"]
        else:
            cs.pop("expressive", None)
        cs["voice"] = up["voice"]
    script["voices"] = voices
    svc._save_json(d / "script.json", script)
    _remove_job_outputs(d)
    _reset_job_script_ready(job_id, script)
    summary = svc._script_summary(script)
    return {"ok": True,
            "applied": {"sentences": len(cur_sents), "speakers": len(in_speakers)},
            "script_summary": summary, "signature": script_signature(script)}


def update_sentence(job_id: str, payload: dict) -> dict:
    """改单句情绪/强弱/韵律/音色：只失效这一句的 checkpoint，其余句子保留。"""
    if svc._thread_alive(job_id):
        raise RuntimeError("任务正在运行中，不能修改台词")
    job = svc._load_job(job_id)
    if job.get("scenario") != "dubbing":
        raise ValueError("不是影视配音任务")
    if job.get("status") in ("analyzing", "synthesizing", "merging"):
        raise RuntimeError("任务正在合成中，不能修改台词")
    d = svc._job_dir(job_id)
    script = svc._read_json(d / "script.json")
    if not script:
        raise KeyError("脚本尚未生成")
    sents = _all_sentences(script)
    try:
        idx = int((payload or {}).get("index"))
    except (TypeError, ValueError):
        raise ValueError("index 非法")
    if idx < 0 or idx >= len(sents):
        raise KeyError("句子不存在: %s" % idx)
    s = sents[idx]
    changed: Dict[str, Any] = {}
    if payload.get("emotion") not in (None, ""):
        e = str(payload.get("emotion"))
        if e not in svc.EMOTIONS:
            raise ValueError("未知情绪: %r" % (payload.get("emotion"),))
        changed["emotion"] = e
    if payload.get("strength") is not None:
        st = str(payload.get("strength")).strip().lower()
        if st and st not in svc.STRENGTH_CHOICES:
            raise ValueError("未知强弱: %r" % (payload.get("strength"),))
        changed["strength"] = st
    if payload.get("prosody") is not None:
        pros = payload.get("prosody")
        if not isinstance(pros, list):
            raise ValueError("prosody 必须是数组")
        if len(pros) > 2:
            raise ValueError("prosody 最多 2 个标签")
        bad = [p for p in pros if p not in svc.SENTENCE_PROSODIES]
        if bad:
            raise ValueError("韵律标签无效：%s" % "、".join(map(str, bad)))
        changed["prosody"] = list(pros)
    if payload.get("voice") not in (None, ""):
        v = str(payload.get("voice")).strip()
        _check_voice(v, svc._valid_voice_ids(), "第 %d 句" % (idx + 1))
        changed["voice"] = v
    actual: Dict[str, Any] = {}
    for k, v in changed.items():
        cur = s.get(k)
        if k == "strength":
            cur = str(cur or "").strip().lower()
        elif k == "prosody":
            cur = list(cur or [])
        else:
            cur = str(cur or "").strip()
        if cur != v:
            actual[k] = v
    if not actual:
        return {"ok": True, "changed": False, "sentence": dict(s),
                "script_summary": svc._script_summary(script)}
    for k, v in actual.items():
        if k == "strength" and not v:
            s.pop("strength", None)
        else:
            s[k] = v
    svc._save_json(d / "script.json", script)
    _invalidate_sentence_checkpoint(d, idx)
    _remove_job_outputs(d)
    _reset_job_script_ready(job_id, script)
    summary = svc._script_summary(script)
    return {"ok": True, "changed": True, "sentence": dict(s),
            "script_summary": summary, "signature": script_signature(script)}


# --------------------------------------------------------------------------- #
# 合成 / 拼装 / 封装 worker
# --------------------------------------------------------------------------- #
def _cache_paths(clip_id: str, sig: str) -> Tuple[Path, Path]:
    base = _cache_dir(clip_id)
    return base / (sig + ".mp4"), base / (sig + ".json")


def _job_files(job_id: str, video_path: Path, duration_sec: float, cached: bool) -> List[dict]:
    return [{
        "name": "final.mp4",
        "url": "%s/jobs/%s/dubbing/video" % (DUBBING_API, job_id),
        "bytes": int(video_path.stat().st_size) if video_path.is_file() else 0,
        "duration_sec": round(float(duration_sec or 0.0), 2),
        "kind": "video",
        "cached": bool(cached),
    }]


def _apply_cache_hit(job_id: str, script: dict, sig: str,
                     cache_mp4: Path, cache_json: Path) -> dict:
    d = svc._job_dir(job_id)
    dub_dir = d / "dub"
    dub_dir.mkdir(parents=True, exist_ok=True)
    final = dub_dir / "final.mp4"
    tmp = dub_dir / "final.tmp.mp4"
    shutil.copyfile(cache_mp4, tmp)
    tmp.replace(final)
    report = svc._read_json(cache_json) or {}
    report = dict(report)
    report["job_id"] = job_id
    report["cached"] = True
    report["cache_signature"] = sig
    report["generated"] = report.get("generated") or time.time()
    svc._save_json(d / "report.json", report)
    video_meta = report.get("video") or {}
    dur = float(video_meta.get("duration_sec") or (script.get("video") or {}).get("duration_sec") or 0.0)
    n = len(_all_sentences(script))
    files = _job_files(job_id, final, dur, True)
    svc._update_job(
        job_id,
        status="done",
        error="",
        files=files,
        report_summary=svc._report_summary(report),
        synth_started=time.time(),
        progress={"total_runs": n, "done_runs": n, "failed_runs": 0, "current": "",
                  "total_sentences": n, "done_sentences": n, "stage": "done"},
    )
    return {"ok": True, "job_id": job_id, "cached": True, "signature": sig,
            "video": {"file": "final.mp4", "bytes": files[0]["bytes"],
                      "duration_sec": round(dur, 2)}}


def start_synthesis(job_id: str, owner: str = "", force: bool = False,
                    tts_model_id: str = "") -> dict:
    """一键合成配音：缓存优先；force=true 跳过缓存并重做全部句子。"""
    job = svc._load_job(job_id)
    if owner and job.get("owner") and owner != job.get("owner"):
        raise PermissionError("只有任务创建者可以开始/停止该任务")
    if job.get("scenario") != "dubbing":
        raise ValueError("不是影视配音任务")
    if svc._thread_alive(job_id):
        t = svc._THREADS.get(job_id)
        ev = svc._STOP.get(job_id)
        if t is not None and ev is not None and ev.is_set():
            t.join(timeout=5.0)
        if svc._thread_alive(job_id):
            if ev is not None and ev.is_set():
                raise RuntimeError("上一次合成正在停止中，请稍候再试")
            raise RuntimeError("任务正在运行中")
    d = svc._job_dir(job_id)
    script = svc._read_json(d / "script.json")
    if not script:
        raise RuntimeError("脚本尚未生成")
    dub_meta = script.get("dubbing") or {}
    clip_id = str(dub_meta.get("clip_id") or script.get("clip_id") or "")
    if not clip_id or not CLIP_ID_RE.match(clip_id):
        raise RuntimeError("脚本缺少合法的 clip_id")
    sig = script_signature(script)
    force = bool(force)
    if not force:
        cache_mp4, cache_json = _cache_paths(clip_id, sig)
        if cache_mp4.is_file() and cache_json.is_file():
            return _apply_cache_hit(job_id, script, sig, cache_mp4, cache_json)
    with _DUB_LOCK:
        if _DUB_ACTIVE:
            raise RuntimeError("已有配音任务正在合成中，请稍候再试")
        _DUB_ACTIVE.add(job_id)
    n = len(_all_sentences(script))
    svc._update_job(
        job_id,
        status="synthesizing",
        error="",
        synth_started=time.time(),
        force=force,
        signature=sig,
        tts_model_id=str(tts_model_id or "").strip(),
        files=[],
        report_summary={},
        progress={"total_runs": n, "done_runs": 0, "failed_runs": 0,
                  "current": "准备配音合成…", "total_sentences": n,
                  "done_sentences": 0, "stage": "synthesizing"},
    )
    if not svc._start_thread(job_id, _worker_entry, "ab-dub-" + job_id):
        with _DUB_LOCK:
            _DUB_ACTIVE.discard(job_id)
        raise RuntimeError("任务正在运行中")
    return {"ok": True, "job_id": job_id, "cached": False, "signature": sig}


def stop_job(job_id: str, owner: str = "") -> dict:
    return svc.stop_job(job_id, owner=owner)


def _worker_entry(job_id: str, stop_event: threading.Event) -> None:
    try:
        _synthesize_worker(job_id, stop_event)
    finally:
        with _DUB_LOCK:
            _DUB_ACTIVE.discard(job_id)


def _mark_stopped(job_id: str) -> None:
    try:
        cur = svc._load_job(job_id)
        prog = dict(cur.get("progress") or {})
        prog["current"] = "已停止"
        svc._update_job(job_id, status="stopped", error="", progress=prog)
    except Exception:  # noqa: BLE001
        pass


def _synthesize_worker(job_id: str, stop_event: threading.Event) -> None:
    t_started = time.time()
    try:
        d = svc._job_dir(job_id)
        job = svc._load_job(job_id)
        script = svc._read_json(d / "script.json")
        if not script:
            raise RuntimeError("脚本尚未生成")
        dub_meta = script.get("dubbing") or {}
        clip_id = str(dub_meta.get("clip_id") or script.get("clip_id") or "")
        title = str(dub_meta.get("title") or script.get("title") or clip_id)
        sents = _all_sentences(script)
        if not sents:
            raise RuntimeError("脚本没有句子")
        source = clip_video_path(clip_id)
        force = bool(job.get("force"))
        sig = script_signature(script)
        model = svc.TTS_MODEL_ID
        video_meta = dict(dub_meta.get("video") or script.get("video") or {})
        probed = probe_video_meta(source)
        target_len = float(probed.get("duration_sec") or video_meta.get("duration_sec") or 0.0)

        dub_dir = d / "dub"
        dub_dir.mkdir(parents=True, exist_ok=True)
        runs_path = dub_dir / "runs.json"
        runs_meta = svc._read_json(runs_path) or {}
        if not isinstance(runs_meta, dict):
            runs_meta = {}
        sent_meta = runs_meta.get("sentences")
        if not isinstance(sent_meta, dict):
            sent_meta = {}

        total = len(sents)
        done = 0
        failed: List[dict] = []
        reused_flags: List[bool] = [False] * total

        def _prog(current: str, stage: str = "synthesizing", **kw) -> None:
            if svc._is_deleted(job_id):
                return
            prog = {
                "total_runs": total, "done_runs": done, "failed_runs": len(failed),
                "current": current, "total_sentences": total,
                "done_sentences": done, "stage": stage,
            }
            prog.update(kw)
            svc._update_job(job_id, progress=prog)

        tts_model_id = str(job.get("tts_model_id") or "").strip()
        session = svc._ensure_higgs_session(stop_event=stop_event, tts_model_id=tts_model_id)
        with svc._JOBS_LOCK:
            svc._ACTIVE_SESS[job_id] = session
        valid_voices = svc._valid_voice_ids()
        fallback = svc._fallback_default_voice(valid_voices)

        consecutive_failed = 0
        for seq, s in enumerate(sents):
            if stop_event.is_set() or svc._is_deleted(job_id):
                if not svc._is_deleted(job_id):
                    _mark_stopped(job_id)
                return
            key = str(seq)
            voice = _effective_voice(script, s)
            if voice not in valid_voices:
                fb = fallback
                if fb:
                    _LOG.warning("dubbing: 音色 %r 不在注册表，回落默认音色 %r", voice, fb)
                    voice = fb
            prompt = svc.run_text_for_sentences([s], "auto")
            h = _sentence_prompt_hash(prompt, voice, model)
            npz = dub_dir / ("sent%04d.npz" % seq)
            meta = sent_meta.get(key) if isinstance(sent_meta.get(key), dict) else {}
            reuse = (not force and meta.get("status") == "done"
                     and meta.get("hash") == h and meta.get("voice") == voice)
            if reuse:
                arr = _load_npz_pcm(npz)
                if arr is not None:
                    done += 1
                    consecutive_failed = 0
                    reused_flags[seq] = True
                    _prog("第 %d/%d 句（复用）" % (seq + 1, total))
                    continue
            _prog("第 %d/%d 句 · %s" % (seq + 1, total, svc._clip_text(s.get("text") or "", 20)))
            try:
                pcm, sr = svc._synth_text(session, prompt, voice, wait_sec=900.0,
                                          stop_event=stop_event, model_id=tts_model_id)
                if stop_event.is_set() or svc._is_deleted(job_id):
                    raise RuntimeError("已停止")
                if int(sr) != SAMPLE_RATE:
                    raise RuntimeError("采样率异常: %s（期望 %d）" % (sr, SAMPLE_RATE))
                pcm = np.asarray(pcm, dtype=np.float32).reshape(-1)
                pcm = _trim_silence(pcm, SAMPLE_RATE)
                if pcm.size == 0:
                    raise RuntimeError("合成音频为空")
                if svc._is_deleted(job_id):
                    return
                _atomic_npz(npz, pcm)
                sent_meta[key] = {
                    "status": "done", "n": int(pcm.size), "voice": voice,
                    "hash": h, "i": int(s.get("i", seq)),
                    "text_chars": len(str(s.get("text") or "")),
                }
                runs_meta = {"sig": sig, "model": model, "sentences": sent_meta,
                             "updated": time.time()}
                svc._save_json(runs_path, runs_meta)
                done += 1
                consecutive_failed = 0
                reused_flags[seq] = False
            except Exception as exc:  # noqa: BLE001
                if stop_event.is_set():
                    _mark_stopped(job_id)
                    return
                if svc._is_deleted(job_id):
                    return
                err = "%s: %s" % (type(exc).__name__, exc)
                _LOG.warning("dubbing sentence %s failed: %s", seq, err)
                failed.append({"index": seq, "i": int(s.get("i", seq)),
                               "error": err[:240],
                               "preview": (s.get("text") or "")[:40]})
                sent_meta[key] = {"status": "failed", "hash": h, "voice": voice,
                                  "error": err[:200]}
                runs_meta = {"sig": sig, "model": model, "sentences": sent_meta,
                             "updated": time.time()}
                svc._save_json(runs_path, runs_meta)
                consecutive_failed += 1
                _prog("第 %d/%d 句（失败）" % (seq + 1, total))
                if consecutive_failed >= 3:
                    raise RuntimeError("连续 %d 句合成失败（最后错误：%s）" % (
                        consecutive_failed, err[:160]))

        if stop_event.is_set() or svc._is_deleted(job_id):
            if not svc._is_deleted(job_id):
                _mark_stopped(job_id)
            return

        # ---------- 拼装：全局统一变速 + 钉原句起点 + 不叠音 + 补零到源时长 ----------
        _prog("拼装音轨…", stage="assembling")
        items: List[Tuple[float, float, float, Any]] = []
        for seq, s in enumerate(sents):
            arr = _load_npz_pcm(dub_dir / ("sent%04d.npz" % seq))
            if arr is None:
                arr = np.zeros(0, dtype=np.float32)
            items.append((float(s.get("start") or 0.0), float(s.get("end") or 0.0),
                          float(arr.size) / float(SAMPLE_RATE), arr))
        ratio, plan_info = _plan_global_tempo(items, target_len)
        tempo = _tempo().GlobalTempo(workdir=dub_dir / "tempo_tmp")
        try:
            ratio = tempo.set_ratio(ratio)
            squeezed: List[Tuple[float, float, float, Any]] = []
            for (os_, oe_, dur, arr) in items:
                out = tempo.apply(arr, SAMPLE_RATE) if arr.size else arr
                squeezed.append((os_, oe_, float(out.size) / float(SAMPLE_RATE), out))
            positions, total_planned = _layout(
                [it[0] for it in squeezed], [it[2] for it in squeezed])
            tempo_summary = tempo.summary()
            tempo_human = tempo.human()
        finally:
            tempo.close()

        track_sec = max(target_len, total_planned) if target_len > 0 else total_planned
        n_track = max(1, int(round(track_sec * SAMPLE_RATE)))
        track = np.zeros(n_track, dtype=np.float32)
        placements: List[dict] = []
        drift_n = 0
        drift_max = 0.0
        for seq, (s, it, start) in enumerate(zip(sents, squeezed, positions)):
            os_, oe_, dur, arr = it
            off = int(round(start * SAMPLE_RATE))
            if arr.size and off < n_track:
                end = min(n_track, off + arr.size)
                if end > off:
                    track[off:end] += arr[:end - off]
            dub_end = start + dur
            drift = start - os_
            if drift > 0.05:
                drift_n += 1
                drift_max = max(drift_max, drift)
            placements.append({
                "index": seq,
                "i": int(s.get("i", seq)),
                "speaker": str(s.get("speaker") or ""),
                "voice": _effective_voice(script, s),
                "text": str(s.get("text") or ""),
                "start_sec": round(os_, 3),
                "end_sec": round(oe_, 3),
                "dub_start_sec": round(start, 3),
                "dub_end_sec": round(dub_end, 3),
                "drift_sec": round(drift, 3),
                "tempo": round(float(ratio), 4),
                "natural_sec": round(float(items[seq][2]), 3),
                "audio_sec": round(float(dur), 3),
                "reused": reused_flags[seq],
                "missing": bool(items[seq][3].size == 0),
            })

        if tempo_human:
            _LOG.info("dubbing[%s]: %s", job_id, tempo_human)
        if drift_n:
            _LOG.info("dubbing[%s]: 有 %d 句被前面的句子往后挤（最多 %.2f 秒）",
                      job_id, drift_n, drift_max)
        if target_len > 0 and total_planned > target_len + 0.05:
            _LOG.warning("dubbing[%s]: 变速比顶到上限仍比原片长 %.2f 秒，超出部分不截断",
                         job_id, total_planned - target_len)

        _write_wav(dub_dir / "track.wav", track, SAMPLE_RATE)

        # ---------- 封装视频（原片视频流拷贝 + PyAV AAC；不烧字幕） ----------
        _prog("封装视频…", stage="video", video_pct=0)
        tmp_mp4 = dub_dir / "final.tmp.mp4"
        final_mp4 = dub_dir / "final.mp4"
        last_upd = [0.0]

        def _on_render_progress(pct: float, msg: str) -> None:
            now = time.time()
            if now - last_upd[0] < 0.5 and pct < 0.999:
                return
            last_upd[0] = now
            _prog("封装视频 %d%% · %s" % (int(max(0.0, min(1.0, pct)) * 100), msg),
                  stage="video", video_pct=int(max(0.0, min(1.0, pct)) * 100))

        try:
            result = _render_copy_video(
                source, tmp_mp4,
                audio_pcm=track.astype("<f4").tobytes(),
                audio_sample_rate=SAMPLE_RATE,
                fps=int(video_meta.get("fps") or 25),
                progress=_on_render_progress,
                cancel=stop_event.is_set,
            )
        except Exception:
            if stop_event.is_set():
                _mark_stopped(job_id)
                return
            raise
        if svc._is_deleted(job_id):
            return
        if stop_event.is_set():
            _mark_stopped(job_id)
            return
        if int(getattr(result, "frames", 0) or 0) <= 0:
            raise RuntimeError("视频封装失败：未写出任何视频包（已保留 track.wav 便于排查）")
        if (float(getattr(result, "audio_sec", 0.0) or 0.0)
                > float(getattr(result, "duration_sec", 0.0) or 0.0) + 0.5):
            _LOG.warning("dubbing[%s]: 音轨比画面长 %.1f 秒，播放器会停在最后一帧",
                         job_id, float(result.audio_sec) - float(result.duration_sec))
        tmp_mp4.replace(final_mp4)

        # ---------- 报告 + 缓存 ----------
        speaker_counts: Dict[str, int] = {}
        emo_counts: Dict[str, int] = {}
        for s in sents:
            spk = str(s.get("speaker") or "")
            speaker_counts[spk] = speaker_counts.get(spk, 0) + 1
            emo = s.get("emotion") or svc.DEFAULT_EMOTION
            emo_counts[emo] = emo_counts.get(emo, 0) + 1
        video_out_meta = {
            "file": "final.mp4",
            "duration_sec": round(float(getattr(result, "duration_sec", 0.0) or 0.0), 2),
            "width": int(getattr(result, "width", 0) or 0),
            "height": int(getattr(result, "height", 0) or 0),
            "fps": int(getattr(result, "fps", 0) or 0),
            "frames": int(getattr(result, "frames", 0) or 0),
            "audio_sec": round(float(getattr(result, "audio_sec", 0.0) or 0.0), 2),
        }
        report = {
            "job_id": job_id,
            "scenario": "dubbing",
            "generated": time.time(),
            "clip_id": clip_id,
            "title": title,
            "cached": False,
            "force": bool(force),
            "signature": sig,
            "internal_only": True,
            "copyright_note": COPYRIGHT_NOTICE,
            "source_duration_sec": round(float(probed.get("duration_sec") or target_len), 2),
            "track_duration_sec": round(float(len(track)) / float(SAMPLE_RATE), 2),
            "total_duration_sec": round(float(video_out_meta["duration_sec"] or target_len), 2),
            "video": video_out_meta,
            "tempo": dict(tempo_summary, plan=plan_info, human=tempo_human),
            "placements": placements,
            "failed_runs": failed,
            "chapters": [{"idx": 1, "title": title, "mp3": "",
                          "duration_sec": round(float(target_len), 2),
                          "runs": total}],
            "speakers": speaker_counts,
            "emotions": emo_counts,
            "voices": script.get("voices") or {},
            "degraded": False,
            "degrade_reason": "",
            "synth_sec": round(time.time() - t_started, 1),
            "license_note": _license_note(),
        }
        svc._save_json(d / "report.json", report)
        try:
            cache_mp4, cache_json = _cache_paths(clip_id, sig)
            cache_mp4.parent.mkdir(parents=True, exist_ok=True)
            ctmp = cache_mp4.with_name(cache_mp4.name + ".tmp")
            shutil.copyfile(final_mp4, ctmp)
            ctmp.replace(cache_mp4)
            svc._save_json(cache_json, report)
        except OSError:
            _LOG.warning("dubbing: 写缓存失败: %s/%s", clip_id, sig, exc_info=True)
        files = _job_files(job_id, final_mp4, video_out_meta["duration_sec"], False)
        svc._update_job(
            job_id, status="done", error="", files=files,
            report_summary=svc._report_summary(report),
            progress={"total_runs": total, "done_runs": done, "failed_runs": len(failed),
                      "current": "", "total_sentences": total, "done_sentences": done,
                      "stage": "done"},
        )
    except Exception as exc:  # noqa: BLE001
        if stop_event.is_set():
            _mark_stopped(job_id)
        elif not svc._is_deleted(job_id):
            _LOG.exception("audiobook dubbing failed: %s", job_id)
            try:
                svc._update_job(job_id, status="failed",
                                error="%s: %s" % (type(exc).__name__, exc))
            except Exception:  # noqa: BLE001
                pass
