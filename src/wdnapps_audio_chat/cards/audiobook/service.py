"""audiobook card service — 小说→有声书 / 采访稿→播客（Higgs TTS + 情绪）。

仅内部评估用途：Higgs TTS 采用 Boson 非商业许可，本卡生成的音频不得向第三方提供或变现。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np

try:
    from . import podcast_split as _ps
except ImportError:  # noqa: BLE001
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location(
        "audiobook_podcast_split",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "podcast_split.py"))
    _ps = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_ps)

_LOG = logging.getLogger("apps.audiobook")

TTS_MODEL_ID = "higgs-tts"
TTS_OWNER = "audiobook"
CHAT_CAPABILITY = "swcap_text_chat"
SAMPLE_RATE = 24000
MP3_BITRATE = 128000
PEAK_TARGET = 0.95
TARGET_ACTIVE_RMS = 0.13         # 分 run 活跃语音目标 RMS
GAP_MS = 450
CHAPTER_GAP_MS = 1000
RUN_MAX_CHARS_DEFAULT = 300      # 默认控制在约 300 字内，降低长 run prompt 情绪漂移风险
# 播客：说话人由「标识 + 确定性脚本」分配，LLM 只识别标识与逐句情绪。
PODCAST_MARKER_HEAD_CHARS = 600
PODCAST_EMOTION_WINDOW_CHARS = 450

MEASURED_CHARS_PER_SEC = 5.0
MEASURED_GEN_RTF = 0.85
MEASURED_LOAD_SEC = 0.0
# 播客几乎每句一个 run；/estimate 只拿得到字数 ⇒ 按实测 ~40 输入字符/句估算。
PODCAST_CHARS_PER_RUN = 40

# 音色来自 Higgs 注册表（<tts_voices>/higgs），由 preinstall_pack() 幂等安装。
# 没有写死的默认音色：默认一律取注册表里排序后的第一个（见 _fallback_default_voice）。
CLONE_VOICE_GROUP = "我的克隆音色"
VOICE_PREVIEW_API = "/api/audiobook/voices/%s/preview"
PACK_ID_RE = re.compile(r"^ab_[a-z0-9_]{2,24}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PACK_LOCK = threading.Lock()
_PACK_WARNED: set = set()

EMOTIONS: Tuple[str, ...] = (
    "affection", "amusement", "anger", "arousal", "awe", "bitterness",
    "confusion", "contemplation", "contentment", "determination", "disgust",
    "elation", "enthusiasm", "fear", "helplessness", "longing", "pride",
    "relief", "sadness", "shame", "surprise",
)
# 官方 PROMPTING.md：speed_* / pitch_* / expressive_* 是句首（sentence-level）
# 标签；pause / long_pause 必须内联（inline）在句中位置，不能拼在句首。
SENTENCE_PROSODIES: Tuple[str, ...] = (
    "expressive_high", "expressive_low", "pitch_high", "pitch_low",
    "speed_fast", "speed_slow", "speed_very_fast", "speed_very_slow",
)
INLINE_PROSODIES: Tuple[str, ...] = ("pause", "long_pause")
PROSODIES: Tuple[str, ...] = SENTENCE_PROSODIES + INLINE_PROSODIES
DEFAULT_EMOTION = "contemplation"
DEFAULT_PODCAST_EMOTION = "enthusiasm"

# 情绪唤醒度：high 唤醒情绪自动追加 expressive_low 抑制「用力过猛」；
# mid / low 保持自然。模型没有 per-emotion 强度参数，只有这两档表达强度。
EMOTION_AROUSAL: Dict[str, str] = {
    "anger": "high", "fear": "high", "arousal": "high", "elation": "high",
    "enthusiasm": "high", "disgust": "high", "surprise": "high",
    "amusement": "high", "awe": "high", "pride": "high",
    "determination": "mid", "longing": "mid", "affection": "mid",
    "relief": "mid", "confusion": "mid", "bitterness": "mid",
    "contemplation": "low", "contentment": "low", "sadness": "low",
    "shame": "low", "helplessness": "low",
}
EXPRESSIVE_TAGS = ("expressive_high", "expressive_low")
# LLM 分句时显式判断的句子强弱；auto 档映射为 expressive token。
STRENGTH_CHOICES: Tuple[str, ...] = ("strong", "normal", "weak")
STRENGTH_TO_EXPRESSIVE: Dict[str, str] = {
    "strong": "expressive_high",
    "normal": "",
    "weak": "expressive_low",
}

EMOTION_LABELS = {
    "affection": "亲昵", "amusement": "愉悦", "anger": "愤怒", "arousal": "激动",
    "awe": "惊叹", "bitterness": "苦涩", "confusion": "困惑",
    "contemplation": "沉思", "contentment": "满足", "determination": "坚定",
    "disgust": "厌恶", "elation": "兴高采烈", "enthusiasm": "热情",
    "fear": "恐惧", "helplessness": "无奈", "longing": "思念", "pride": "自豪",
    "relief": "释然", "sadness": "悲伤", "shame": "羞愧", "surprise": "惊讶",
}
PROSODY_LABELS = {
    "expressive_high": "高表现力", "expressive_low": "低表现力",
    "long_pause": "长停顿", "pause": "停顿", "pitch_high": "高音调",
    "pitch_low": "低音调", "speed_fast": "稍快", "speed_slow": "稍慢",
    "speed_very_fast": "很快", "speed_very_slow": "很慢",
}
EXPRESSIVENESS_PROSODY = {
    "auto": "",
    "restrained": "expressive_low",
    "natural": "",
    "exaggerated": "expressive_high",
}
# LLM 的 prosody 不再列 expressive_*（强弱由 strength 单独表达）。
PROSODY_CHOICES: Tuple[str, ...] = tuple(
    p for p in SENTENCE_PROSODIES if p not in EXPRESSIVE_TAGS)

DEFAULT_PARAMS: Dict[str, Any] = {
    # 三个音色留空 = 交给 _normalize_params() 按注册表回落
    "narrator_voice": "",
    # True = 用户没动过旁白下拉，由 cast_roles() 按旁白规则自动选；False = 尊重 narrator_voice
    "narrator_auto": False,
    "multi_voice": True,
    "emotion_mode": "auto",
    "unified_emotion": DEFAULT_EMOTION,
    "expressiveness": "auto",
    "granularity": "run",
    "run_max_chars": RUN_MAX_CHARS_DEFAULT,
    "llm_model_id": "",
    "tts_model_id": "",
    "host_a_voice": "",
    "host_b_voice": "",
    "target_minutes": 0,
}

_TRANSIENT_STATUSES = ("analyzing", "synthesizing", "merging")

_JOBS_LOCK = threading.RLock()
_THREADS: Dict[str, threading.Thread] = {}
_STOP: Dict[str, threading.Event] = {}
# job_id → 正在用的 TtsSession；tts_sessions() 每次新建对象，对新对象 stop() 是空操作。
_ACTIVE_SESS: Dict[str, Any] = {}
# 已删除任务墓碑：在飞的合成线程醒来后不得把任务目录写回来。
_DELETED: set = set()
_RECOVERED = False


_LICENSE_NOTE = ("版权提示：Higgs Audio v3 模型采用 boson-higgs-audio-v3-research-and-non-commercial-license（研究与非商业用途许可），仅限研究与非商业用途，禁止商业使用。如需商业授权，请联系 contact@boson.ai；详见 https://huggingface.co/bosonai/higgs-audio-v3-tts-4b/blob/main/LICENSE")


def _resource_root() -> Path:
    from app.core.uploads import get_tts_output_root
    return Path(get_tts_output_root()).parent


def _jobs_root() -> Path:
    root = _resource_root() / "audiobook" / "jobs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _uploads_root() -> Path:
    root = _resource_root() / "audiobook" / "_uploads"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _voices_root() -> Path:
    from app.core.uploads import get_tts_user_voices_root
    return Path(get_tts_user_voices_root())


def _job_dir(job_id: str) -> Path:
    if not re.match(r"^[A-Za-z0-9_-]{4,64}$", job_id or ""):
        raise ValueError("job_id 非法")
    return _jobs_root() / job_id


def _safe_job_id(job_id: str) -> str:
    if not re.match(r"^[A-Za-z0-9_-]{4,64}$", job_id or ""):
        raise ValueError("job_id 非法")
    return job_id


def _read_json(path: Path) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def _load_job(job_id: str) -> dict:
    job = _read_json(_job_dir(job_id) / "job.json")
    if not job:
        raise KeyError("任务不存在: %s" % job_id)
    return job


def _is_deleted(job_id: str) -> bool:
    with _JOBS_LOCK:
        return job_id in _DELETED


def _update_job(job_id: str, **fields) -> dict:
    with _JOBS_LOCK:
        if job_id in _DELETED:
            return {}
        job = _read_job_raw(job_id)
        job.update(fields)
        job["updated"] = time.time()
        _save_json(_job_dir(job_id) / "job.json", job)
        return job


def _read_job_raw(job_id: str) -> dict:
    job = _read_json(_job_dir(job_id) / "job.json")
    if not job:
        raise KeyError("任务不存在: %s" % job_id)
    return job


def _user_voice_ids() -> List[str]:
    out: List[str] = []
    try:
        root = _voices_root() / "higgs"
        if root.is_dir():
            for p in sorted(root.glob("*.wav")):
                if p.stem and p.stem not in out:
                    out.append(p.stem)
    except OSError:
        pass
    return out


def _pack_dirs() -> List[Path]:
    """音色包候选目录（只读，不 mkdir）：板端资产目录优先，其次卡片目录。"""
    out: List[Path] = []
    try:
        out.append(_resource_root() / "audiobook" / "voice_pack")
    except Exception:  # noqa: BLE001
        pass
    try:
        out.append(Path(__file__).resolve().parent / "assets" / "voices")
    except Exception:  # noqa: BLE001
        pass
    return out


def _load_pack_manifest() -> List[Dict[str, Any]]:
    """读取音色包清单 voices.json（坏条目跳过；同 id 先到先得）。"""
    entries: List[Dict[str, Any]] = []
    seen: set = set()
    for d in _pack_dirs():
        try:
            if not d.is_dir():
                continue
            man = _read_json(d / "voices.json")
        except OSError:
            continue
        if not isinstance(man, dict):
            continue
        for it in man.get("voices") or []:
            if not isinstance(it, dict):
                continue
            vid = str(it.get("id") or "").strip()
            if not PACK_ID_RE.match(vid) or vid in seen:
                continue
            fname = str(it.get("file") or (vid + ".wav")).strip()
            if not fname or "/" in fname or "\\" in fname or fname.startswith("."):
                continue
            try:
                if not (d / fname).is_file():
                    continue
            except OSError:
                continue
            try:
                rs = int(it.get("ref_seconds") or 4)
            except (TypeError, ValueError):
                rs = 4
            if rs not in (4, 10):
                rs = 4
            e = dict(it)
            e["id"] = vid
            e["file"] = fname
            e["ref_seconds"] = rs
            e["_dir"] = str(d)
            seen.add(vid)
            entries.append(e)
    return entries


def _pack_source_str(entry: Dict[str, Any]) -> str:
    src = entry.get("source")
    if isinstance(src, str) and src.strip():
        return src.strip()
    if isinstance(src, dict):
        spk = str(src.get("speaker") or "").strip()
        ds = str(src.get("dataset") or "voice_pack").strip()
        return ("%s:%s" % (ds, spk)) if spk else ds
    return "voice_pack"


def _pack_meta(entry: Dict[str, Any]) -> Dict[str, Any]:
    """音色包条目 → 注册表 json 元数据（不含 created）。"""
    vid = entry["id"]
    tags = entry.get("tags")
    meta: Dict[str, Any] = {
        "id": vid,
        "status": "ready",
        "ref_seconds": int(entry.get("ref_seconds") or 4),
        "source": _pack_source_str(entry),
        "origin": "pack",
        "label": str(entry.get("label") or vid),
        "group": str(entry.get("group") or "扩展音色"),
        "gender": str(entry.get("gender") or ""),
        "age": str(entry.get("age") or ""),
        "accent": str(entry.get("accent") or ""),
        "tags": [str(t) for t in tags] if isinstance(tags, list) else [],
    }
    rt = str(entry.get("ref_text") or "").strip()
    if rt:
        meta["ref_text"] = rt
    return meta


def _install_pack_voice(entry: Dict[str, Any]) -> bool:
    """幂等登记为 Higgs 注册表音色；失败返回 False 并只告警一次。"""
    vid = entry["id"]
    src = Path(entry["_dir"]) / entry["file"]
    dst_dir = _voices_root() / "higgs"
    wav_dst = dst_dir / (vid + ".wav")
    json_dst = dst_dir / (vid + ".json")
    meta = _pack_meta(entry)
    try:
        try:
            st_src = src.stat()
            st_dst = wav_dst.stat() if wav_dst.is_file() else None
            wav_ok = (st_dst is not None
                      and st_dst.st_size == st_src.st_size
                      and st_dst.st_mtime_ns >= st_src.st_mtime_ns)
        except OSError:
            wav_ok = False
        if wav_ok:
            existing = _read_json(json_dst)
            if isinstance(existing, dict):
                ex = {k: v for k, v in existing.items() if k != "created"}
                if ex == meta:
                    return True
                meta["created"] = existing.get("created", time.time())
            else:
                meta["created"] = time.time()
        else:
            meta["created"] = time.time()
        dst_dir.mkdir(parents=True, exist_ok=True)
        if not wav_ok:
            tmp = dst_dir / (vid + ".wav.tmp")
            shutil.copyfile(src, tmp)
            os.replace(tmp, wav_dst)
        tmpj = dst_dir / (vid + ".json.tmp")
        tmpj.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        os.replace(tmpj, json_dst)
        return True
    except OSError as exc:
        if vid not in _PACK_WARNED:
            _PACK_WARNED.add(vid)
            _LOG.warning("audiobook: 安装音色包音色 %s 失败: %s", vid, exc)
        return False


def _entry_f0(entry: dict) -> Optional[float]:
    """manifest stats.f0_med（参考音频基频中位数）；缺失返回 None。"""
    try:
        v = float(((entry.get("stats") or {}).get("f0_med")))
    except (TypeError, ValueError, AttributeError):
        return None
    return v if v > 0 else None


def _pack_voices() -> List[Dict[str, Any]]:
    """已成功登记到克隆目录的音色包音色（每次调用触发一次幂等安装）。"""
    out: List[Dict[str, Any]] = []
    try:
        with _PACK_LOCK:
            entries = _load_pack_manifest()
            for e in entries:
                if not _install_pack_voice(e):
                    continue
                vid = e["id"]
                tags = e.get("tags")
                out.append({
                    "id": vid,
                    "label": str(e.get("label") or vid),
                    "kind": "pack",
                    "group": str(e.get("group") or "扩展音色"),
                    "gender": str(e.get("gender") or ""),
                    "age": str(e.get("age") or ""),
                    "accent": str(e.get("accent") or ""),
                    "tags": list(tags) if isinstance(tags, list) else [],
                    "pool": bool(e.get("pool", True)),
                    # 角色音色匹配用：离线属性表 + 参考音频基频（区分度）
                    "profile": e.get("profile") if isinstance(e.get("profile"), dict) else None,
                    "f0_med": _entry_f0(e),
                    "preview": VOICE_PREVIEW_API % vid,
                })
    except Exception:  # noqa: BLE001
        _LOG.warning("audiobook: 读取音色包失败", exc_info=True)
    return out


def preinstall_pack() -> None:
    """启动时预安装一次音色包（幂等；失败不影响启动）。"""
    try:
        _pack_voices()
    except Exception:  # noqa: BLE001
        _LOG.warning("audiobook: 预安装音色包失败", exc_info=True)


def _preview_demo_dirs() -> List[Path]:
    """固定句试听目录（只读）：<tts_voices>/higgs_previews 优先，其次卡片自带。"""
    out: List[Path] = []
    try:
        out.append(_voices_root() / "higgs_previews")
    except Exception:  # noqa: BLE001
        pass
    try:
        out.append(Path(__file__).resolve().parent / "assets" / "voice_previews")
    except Exception:  # noqa: BLE001
        pass
    return out


def _voice_demo_path(voice_id: str) -> Optional[Path]:
    """固定演示句的预生成 wav（全部音色共用同一句，便于横向试听对比）。"""
    vid = str(voice_id or "").strip()
    if not _SAFE_ID_RE.match(vid):
        return None
    for d in _preview_demo_dirs():
        try:
            p = d / (vid + ".wav")
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def voice_preview_path(voice_id: str) -> Optional[Path]:
    """试听文件路径：固定句演示 → 包内 wav → 克隆 wav；非法/无样例 → None。"""
    vid = str(voice_id or "").strip()
    if not _SAFE_ID_RE.match(vid):
        return None
    demo = _voice_demo_path(vid)
    if demo is not None:
        return demo
    try:
        for e in _load_pack_manifest():
            if e["id"] == vid:
                p = Path(e["_dir"]) / e["file"]
                if p.is_file():
                    return p
    except OSError:
        pass
    p = _voices_root() / "higgs" / (vid + ".wav")
    try:
        return p if p.is_file() else None
    except OSError:
        return None


def _peer_higgs_base_urls() -> List[str]:
    urls: List[str] = []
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


def list_voices(local_only: bool = False) -> List[Dict[str, Any]]:
    """在本卡可选的音色：本机注册表音色 + 局域网 Higgs 节点音色（本机缺失时自动合并）。"""
    out: List[Dict[str, Any]] = []
    pack = _pack_voices()
    pack_ids = {p["id"] for p in pack}
    out.extend(pack)
    for vid in _user_voice_ids():
        if vid in pack_ids:
            continue
        safe = bool(_SAFE_ID_RE.match(vid))
        meta = _read_json(_voices_root() / "higgs" / (vid + ".json"))
        if not isinstance(meta, dict):
            meta = {}
        label = str(meta.get("label") or "").strip()
        is_synced_pack = str(meta.get("origin") or "") == "pack"
        tags = meta.get("tags")
        entry = {
            "id": vid,
            "label": label or (vid if is_synced_pack else ("克隆:" + vid)),
            "kind": "pack" if is_synced_pack else "clone",
            "group": str(meta.get("group") or "扩展音色") if is_synced_pack else CLONE_VOICE_GROUP,
            "gender": str(meta.get("gender") or ""),
            "age": str(meta.get("age") or ""),
            "accent": str(meta.get("accent") or "") if is_synced_pack else "",
            "tags": [str(t) for t in tags] if (is_synced_pack and isinstance(tags, list)) else [],
            "preview": (VOICE_PREVIEW_API % vid) if safe else "",
        }
        if is_synced_pack:
            entry["pool"] = bool(meta.get("pool", True))
        out.append(entry)
    if local_only:
        return out
    by_id = {str(v.get("id") or ""): v for v in out}
    for base in _peer_higgs_base_urls():
        try:
            from app.core.compute.cluster import get_cluster_manager
            r = get_cluster_manager().infer_http.get(
                f"{base}/api/audiobook/voices?local_only=1", timeout=(2.0, 4.0)
            )
            if not r.ok:
                continue
            for pv in ((r.json() or {}).get("voices") or []):
                if not isinstance(pv, dict):
                    continue
                vid = str(pv.get("id") or "").strip()
                if not vid:
                    continue
                if vid in by_id:
                    cur = by_id[vid]
                    for fk in ("profile", "f0_med", "pool"):
                        if cur.get(fk) is None and pv.get(fk) is not None:
                            cur[fk] = pv[fk]
                    continue
                item = dict(pv)
                item["remote_voice"] = True
                by_id[vid] = item
                out.append(item)
        except Exception:  # noqa: BLE001
            continue
    return out


def _valid_voice_ids() -> set:
    try:
        return {v["id"] for v in list_voices() if _SAFE_ID_RE.match(v["id"])}
    except Exception:  # noqa: BLE001
        return set()


def _fallback_default_voice(valid: Iterable[str]) -> str:
    """默认音色：注册表里排序后的第一个；注册表为空返回空串。"""
    vs = sorted(set(valid))
    return vs[0] if vs else ""


def _host_fallback(valid: Iterable[str], other: str) -> str:
    """播客另一位主持的回落音色：避开 other，优先异性，再退回轮转池。"""
    vs = set(valid)
    host = _fallback_default_voice(vs)
    if host and host != other:
        return host
    try:
        info = {v["id"]: v for v in list_voices() if v["id"] in vs}
    except Exception:  # noqa: BLE001
        info = {}
    g = (info.get(other) or {}).get("gender") or ""
    want = {"male": "female", "female": "male"}.get(g, "")
    for vid, v in info.items():
        if vid != other and want and v.get("gender") == want and v.get("pool", True):
            return vid
    for vid in _extra_voice_pool(vs):
        if vid != other:
            return vid
    return host


def _extra_voice_pool(valid: Iterable[str]) -> List[str]:
    """多角色自动分配的轮转池：从注册表动态生成（男/女交替；顺序跟 manifest）。"""
    vs = set(valid)
    try:
        entries = [v for v in list_voices() if v["id"] in vs]
    except Exception:  # noqa: BLE001
        entries = []
    entries = [v for v in entries if v.get("pool", True)]
    males = [v["id"] for v in entries if v.get("gender") == "male"]
    females = [v["id"] for v in entries if v.get("gender") == "female"]
    others = [v["id"] for v in entries
              if v.get("gender") not in ("male", "female")]
    pool: List[str] = []
    for i in range(max(len(males), len(females))):
        if i < len(males):
            pool.append(males[i])
        if i < len(females) and females[i] not in pool:
            pool.append(females[i])
    for vid in others:
        if vid not in pool:
            pool.append(vid)
    return pool


_HEADING_PATTERNS = [
    re.compile(r"^第\s*[0-9零一二三四五六七八九十百千万两]+\s*[章回节卷集].*$"),
    re.compile(r"^(序章|楔子|前言|引子|尾声|后记|番外).*$"),
    re.compile(r"^Chapter\s+\d+.*$", re.I),
    re.compile(r"^#{1,3}\s+\S.*$"),
]
_END_CHARS = set("。！？!?；;…")
_CLOSERS = set("”’」』）)]】\"'")
_COMMA_CHARS = set("，、：,:;")
_QUOTE_PAIRS = {"“": "”", "‘": "’", "「": "」", "『": "』", '"': '"'}
_OUTER_CLOSERS = set("”’」』）)]】")


def normalize_text(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in text.split("\n")]
    out: List[str] = []
    blank = 0
    for ln in lines:
        if not ln.strip():
            blank += 1
            if blank <= 1:
                out.append("")
            continue
        blank = 0
        out.append(ln.strip())
    return "\n".join(out).strip()


def _quote_step(stack: List[str], ch: str) -> None:
    """推进引号栈：匹配当前期望的闭合符则出栈，否则遇到开引号则入栈。"""
    if stack and stack[-1] == ch:
        stack.pop()
        return
    closer = _QUOTE_PAIRS.get(ch)
    if closer is not None:
        stack.append(closer)


def split_quote_segments(text: str) -> List[Tuple[str, bool]]:
    """按引号把一个句子拆成 (片段, 是否对白) 序列，保留引号与所有字符。

    引号内（支持 “”/「」/『』/‘’/\" 及嵌套）为对白，引号外为旁白；
    未闭合的引号从开引号起到句末按对白处理；无开引号的孤立闭合引号按文字保留。
    """
    text = text or ""
    segs: List[Tuple[str, bool]] = []
    stack: List[str] = []
    buf: List[str] = []
    for ch in text:
        if not stack and ch in _QUOTE_PAIRS:
            seg = "".join(buf).strip()
            if seg:
                segs.append((seg, False))
            buf = [ch]
            stack.append(_QUOTE_PAIRS[ch])
            continue
        buf.append(ch)
        if stack and ch == stack[-1]:
            stack.pop()
            if not stack:
                seg = "".join(buf).strip()
                if seg:
                    segs.append((seg, True))
                buf = []
        elif ch in _QUOTE_PAIRS:
            stack.append(_QUOTE_PAIRS[ch])
    seg = "".join(buf).strip()
    if seg:
        segs.append((seg, bool(stack)))
    return segs


def _join_wrapped_lines(parts: List[str]) -> str:
    out = parts[0] if parts else ""
    for p in parts[1:]:
        if (out and p and out[-1].isascii() and out[-1].isalnum()
                and p[0].isascii() and p[0].isalnum()):
            out += " " + p
        else:
            out += p
    return out


def _logical_lines(text: str) -> List[str]:
    """按换行拆逻辑行；引号跨行折行合并，未闭合引号不向后吞并。"""
    raw = [ln.strip() for ln in text.split("\n")]
    logical: List[str] = []
    i = 0
    while i < len(raw):
        ln = raw[i]
        if not ln:
            i += 1
            continue
        st: List[str] = []
        for ch in ln:
            _quote_step(st, ch)
        if not st:
            logical.append(ln)
            i += 1
            continue
        parts = [ln]
        j = i + 1
        steps = 0
        closed = False
        while j < len(raw) and steps < 4:
            nxt = raw[j]
            if not nxt:
                j += 1
                continue
            steps += 1
            for ch in nxt:
                _quote_step(st, ch)
            if not st:
                parts.extend(x for x in raw[i + 1:j + 1] if x)
                closed = True
                i = j + 1
                break
            j += 1
        if not closed:
            i += 1
        logical.append(_join_wrapped_lines(parts))
    return logical


def _split_line_quote_aware(line: str) -> List[str]:
    """单行内按句末标点切句；引号内不切，闭合引号后按引号内末尾标点决定是否切。"""
    out: List[str] = []
    buf: List[str] = []
    stack: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        buf.append(ch)
        if stack and ch == stack[-1]:
            stack.pop()
            if not stack:
                k = len(buf) - 2
                while k >= 0 and buf[k] in _OUTER_CLOSERS:
                    k -= 1
                if k >= 0 and buf[k] in _END_CHARS:
                    while i + 1 < n and (line[i + 1] in _END_CHARS
                                         or line[i + 1] in _CLOSERS):
                        if line[i + 1] in _QUOTE_PAIRS:
                            break
                        i += 1
                        buf.append(line[i])
                    s = "".join(buf).strip()
                    if s:
                        out.append(s)
                    buf = []
        elif not stack and ch in _END_CHARS:
            while i + 1 < n and (line[i + 1] in _END_CHARS
                                 or line[i + 1] in _CLOSERS):
                if line[i + 1] in _QUOTE_PAIRS:
                    break
                i += 1
                buf.append(line[i])
            s = "".join(buf).strip()
            if s:
                out.append(s)
            buf = []
        elif ch in _QUOTE_PAIRS:
            stack.append(_QUOTE_PAIRS[ch])
        i += 1
    s = "".join(buf).strip()
    if s:
        out.append(s)
    return out


def _split_sentences_with_breaks(text: str) -> List[Tuple[str, str]]:
    """切句并标注句尾边界：'para' 或 'sent'。"""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")

    def _has_quote(s: str) -> bool:
        return any(c in "「」『』“”\"'\"" for c in s)

    def _merge_short(parts: List[str]) -> List[str]:
        merged: List[str] = []
        for s in parts:
            if (merged and len(merged[-1]) < 12
                    and not _has_quote(merged[-1]) and not _has_quote(s)):
                merged[-1] = merged[-1] + s
            else:
                merged.append(s)
        if (len(merged) >= 2 and len(merged[-1]) < 12
                and not _has_quote(merged[-1]) and not _has_quote(merged[-2])):
            merged[-2] = merged[-2] + merged[-1]
            merged.pop()
        return merged

    result: List[Tuple[str, str]] = []
    for line in _logical_lines(text):
        out = _split_line_quote_aware(line)
        fixed: List[str] = []
        for s in out:
            fixed.extend(_split_long_sentence(s, max_len=150))
        line_sents = [s for s in _merge_short(fixed) if s]
        for idx_l, s in enumerate(line_sents):
            brk = "para" if idx_l == len(line_sents) - 1 else "sent"
            result.append((s, brk))
    return result


def split_sentences(text: str) -> List[str]:
    """按 ``。！？!?；;…`` 与换行切句（与 Higgs 后端 ``_SENT_END`` 一致）。

    - 换行是硬边界（标题/段落不跨行合并）；但引号跨行折行时（开引号在本行、
      闭合引号在后续行）合并为同一句，避免把对白与旁白拆碎。
    - 引号内标点不切句；闭合引号且引号内容以句末标点结尾时，在闭合引号后切句。
    - 短句合并只在同一逻辑行内进行，且含引号的句子不合并。
    """
    return [s for s, _brk in _split_sentences_with_breaks(text)]


def _split_long_sentence(s: str, max_len: int = 150) -> List[str]:
    if len(s) <= max_len:
        return [s]
    parts: List[str] = []
    cur = ""
    stack: List[str] = []
    for ch in s:
        cur += ch
        _quote_step(stack, ch)
        if not stack and ch in _COMMA_CHARS and len(cur) >= max_len // 2:
            parts.append(cur)
            cur = ""
    if cur:
        if parts and len(cur) < 12:
            parts[-1] += cur
        else:
            parts.append(cur)
    out: List[str] = []
    for p in parts:
        if len(p) <= max_len * 2:
            out.append(p)
        elif any(ch in _QUOTE_PAIRS or ch in _OUTER_CLOSERS for ch in p):
            # 含引号的长片段保持完整，避免把一段对白切成无引号的残片
            out.append(p)
        else:
            for k in range(0, len(p), max_len):
                out.append(p[k:k + max_len])
    return out


def split_chapters(text: str) -> List[dict]:
    """按章节标题切分；没识别到标题时按定长（约 4000 字）兜底。"""
    lines = text.split("\n")
    chapters: List[dict] = []
    cur_title = ""
    cur_lines: List[str] = []

    def _flush():
        body = "\n".join(cur_lines).strip()
        if body:
            chapters.append({"title": cur_title or ("第%d部分" % (len(chapters) + 1)),
                             "text": body})
        cur_lines.clear()

    headings = 0
    for ln in lines:
        s = ln.strip()
        if s and len(s) <= 60 and any(p.match(s) for p in _HEADING_PATTERNS):
            headings += 1
            _flush()
            cur_title = re.sub(r"^#{1,3}\s*", "", s).strip()
            continue
        cur_lines.append(ln)
    _flush()

    if headings == 0 or not chapters:
        # 无章标题时按段落分块，仅超长单行退回按句切
        units: List[str] = []
        for ln in _logical_lines(text):
            if len(ln) <= 4000:
                units.append(ln)
            else:
                units.extend(split_sentences(ln))
        chapters = []
        cur: List[str] = []
        total = 0
        for u in units:
            if cur and total + len(u) > 4000:
                chapters.append({"title": "第%d部分" % (len(chapters) + 1),
                                 "text": "\n".join(cur)})
                cur = []
                total = 0
            cur.append(u)
            total += len(u)
        if cur:
            chapters.append({"title": "第%d部分" % (len(chapters) + 1),
                             "text": "\n".join(cur)})

    out = []
    for i, ch in enumerate(chapters, start=1):
        out.append({"idx": i, "title": ch["title"], "text": ch["text"]})
    if not out:
        raise ValueError("文本为空")
    return out


def emotion_tag(emotion: str) -> str:
    emo = emotion if emotion in EMOTIONS else DEFAULT_EMOTION
    return "<|emotion:%s|>" % emo


def prosody_tags(prosody: Iterable[str]) -> str:
    out = []
    for p in prosody or []:
        if isinstance(p, str) and p in SENTENCE_PROSODIES and p not in out:
            out.append(p)
        if len(out) >= 2:
            break
    return "".join("<|prosody:%s|>" % p for p in out)


def _emotion_for_auto(emotion: str, prev_emotion: Optional[str]) -> str:
    """auto 档的情绪惯性：同说话人相邻两句都是 high 唤醒且情绪不同时，
    后一句沿用前一句情绪，避免高唤醒情绪逐句跳变。"""
    if prev_emotion is None:
        return emotion
    if (emotion != prev_emotion
            and EMOTION_AROUSAL.get(emotion) == "high"
            and EMOTION_AROUSAL.get(prev_emotion) == "high"):
        return prev_emotion
    return emotion


def _auto_expressive(s: dict, emo: str) -> str:
    """auto 档下某句的强弱：优先用分句时 LLM 判定的 strength；
    旧脚本没有 strength 时退回情绪唤醒度兜底（high 唤醒 -> expressive_low）。"""
    st = str(s.get("strength") or "").strip().lower()
    if st in STRENGTH_TO_EXPRESSIVE:
        return STRENGTH_TO_EXPRESSIVE[st]
    return "expressive_low" if EMOTION_AROUSAL.get(emo) == "high" else ""


def _sentence_tag_plan(sents: List[dict], expressiveness: str) -> List[dict]:
    """每句实际生效的 prompt 标签计划（与 run_text_for_sentences 同源）。

    句子上可选的 expressive（逐句强弱）：
      ""                 -> 跟随任务级档位 / auto 判定
      "expressive_high"  -> 逐句强制「强」
      "expressive_low"   -> 逐句强制「弱」
      "none"             -> 不加强弱 token

    plan 里的 auto_expressive 是「下拉选自动」时的结论（未计逐句覆盖），
    get_script 用它给前端展示自动档实际强弱。
    """
    exp = EXPRESSIVENESS_PROSODY.get(expressiveness, "")
    auto = expressiveness == "auto"
    out: List[dict] = []
    prev_emo: Optional[str] = None
    prev_spk: Optional[str] = None
    for s in sents:
        emo = s.get("emotion") if s.get("emotion") in EMOTIONS else DEFAULT_EMOTION
        spk = str(s.get("speaker") or "")
        if auto and prev_spk == spk:
            emo = _emotion_for_auto(emo, prev_emo)
        pros = [p for p in (s.get("prosody") or []) if p in SENTENCE_PROSODIES][:2]
        pros = [p for p in pros if p not in EXPRESSIVE_TAGS]
        inherit = exp or (_auto_expressive(s, emo) if auto else "")
        ov = str(s.get("expressive") or "").strip()
        if ov == "none":
            e = ""
        elif ov in EXPRESSIVE_TAGS:
            e = ov
        else:
            e = inherit
        out.append({"emotion": emo, "expressive": e, "prosody": pros,
                    "auto_expressive": inherit})
        prev_emo, prev_spk = emo, spk
    return out


def _plan_tags(plan: dict) -> str:
    head = emotion_tag(plan.get("emotion") or DEFAULT_EMOTION)
    e = plan.get("expressive") or ""
    if e:
        head += prosody_tags([e])
    head += prosody_tags(plan.get("prosody") or [])
    return head


def _higgs_run_text(sents: List[dict], expressiveness: str) -> str:
    """生成送给 Higgs 的推理文本（半角逗号 + 分级停顿标签，不改原文）。"""
    plans = _sentence_tag_plan(sents, expressiveness)
    items: List[Tuple[dict, dict, str]] = []
    for s, plan in zip(sents, plans):
        raw_t = str(s.get("text") or "").strip()
        if raw_t:
            items.append((s, plan, raw_t))
    parts: List[str] = []
    n = len(items)
    for k, (s, plan, raw_t) in enumerate(items):
        txt = raw_t.replace("，", ",").replace("【", "").replace("】", "")
        brk = str(s.get("break_after") or "")
        core_end = txt.rstrip("”’」』\"')）]】")[-1:]
        if brk == "para" and core_end and core_end not in "。！？!?；;…—-":
            txt += "。"
        tail = ""
        if k < n - 1:
            if brk == "para":
                tail = "<|prosody:long_pause|>"
            elif brk != "none":
                tail = "<|prosody:pause|>"
        if plan.get("prosody"):
            plan = dict(plan, prosody=[
                pr for pr in plan["prosody"] if pr not in ("pitch_high", "pitch_low")
            ])
        parts.append(_plan_tags(plan) + txt + tail)
    return "".join(parts)


def run_text_for_sentences(sents: List[dict], expressiveness: str) -> str:
    """把若干句拼成一个请求文本：每句句首内联情绪 token（不设 instruct）。

    标签顺序固定为 emotion -> expressive -> 其它 sentence-level prosody；
    强弱优先级：逐句 expressive 覆盖 > 任务级档位（auto 时按分句 strength
    映射 strong/normal/weak -> expressive_high/不加/expressive_low；缺
    strength 的旧脚本退回 high 唤醒兜底）> 不加。LLM 选的 expressive_* 
    不作为强弱来源，也不会被 prosody 上限挤掉。
    """
    parts: List[str] = []
    for s, plan in zip(sents, _sentence_tag_plan(sents, expressiveness)):
        parts.append(_plan_tags(plan) + str(s.get("text") or ""))
    return "\n".join(p for p in parts if p.strip())


def _chat_model_ids() -> List[str]:
    ids: List[str] = []
    try:
        raw = json.loads((Path(__file__).resolve().parent / "static" / "wizard.json")
                         .read_text(encoding="utf-8"))
        pin = ((raw or {}).get("swcap_to_model") or {}).get(CHAT_CAPABILITY) or {}
        mid = pin.get("model_id")
        if isinstance(mid, str) and mid:
            ids.append(mid)
        for m in pin.get("models") or []:
            if isinstance(m, str) and m and m not in ids:
                ids.append(m)
    except (OSError, ValueError):
        pass
    try:
        from app.core.compute.registry import get_registry
        for m in get_registry().list_supported_models() or []:
            mid = m.get("id")
            if (mid and CHAT_CAPABILITY in (m.get("capability_types") or [])
                    and mid not in ids):
                ids.append(mid)
    except Exception:  # noqa: BLE001
        pass
    return ids


# 不带本系统提示且 max_new_tokens ≤ 1024 时，模型会先写英文 Thinking Process，
# token 用光前到不了 JSON。
_LLM_SYSTEM_JSON = ("你是一个只输出 JSON 的机器。收到请求后直接输出 JSON，"
                    "不要输出任何思考过程、Thinking Process、解释或代码块。")


_THREAD_MODELS = threading.local()


def _call_llm(prompt: str, *, max_new_tokens: int = 0,
              stop_event: Optional[threading.Event] = None,
              model_id: Optional[str] = None) -> str:
    from app.core.compute.registry import get_registry
    from app.core.chat.agent import run_chat_with_tools
    from app.core.chat.serial import get_chat_run_lock
    try:
        from app.core.chat.runner import MAX_NEW_TOKENS as _HOST_MAX_NEW_TOKENS
    except Exception:  # noqa: BLE001
        _HOST_MAX_NEW_TOKENS = 2048
    if not max_new_tokens or max_new_tokens < _HOST_MAX_NEW_TOKENS:
        max_new_tokens = _HOST_MAX_NEW_TOKENS

    reg = get_registry()
    sess = None
    last: Optional[Exception] = None
    req_mid = (model_id or getattr(_THREAD_MODELS, "llm_model_id", "") or "").strip()
    if req_mid:
        sess = reg.get_session_for_model(
            CHAT_CAPABILITY, req_mid, include_remote=True)
    else:
        for mid in _chat_model_ids():
            try:
                sess = reg.get_session_for_model(
                    CHAT_CAPABILITY, mid, include_remote=True)
                break
            except RuntimeError as exc:
                last = exc
        if sess is None:
            try:
                sess = reg.get_session(CHAT_CAPABILITY, include_remote=True)
            except RuntimeError as exc:
                last = exc
    if sess is None:
        raise RuntimeError("功能未启用: %s（请到「算力配置」页启动对话模型）"
                           % CHAT_CAPABILITY) from last
    spec = getattr(sess, "spec", None)
    context_limit = int(getattr(spec, "max_context_len", 0) or 0) or 4096
    with get_chat_run_lock():
        if stop_event is not None and stop_event.is_set():
            raise RuntimeError("已停止")
        out = run_chat_with_tools(
            sess, [{"role": "system", "content": _LLM_SYSTEM_JSON}], prompt,
            context_limit=context_limit,
            max_new_tokens=max_new_tokens,
            enable_thinking=False,
            tool_names=[],
            stop_event=stop_event,
            max_iters=1,
            retry_empty_answer=True,
            channel="web",
        )
    if out.get("interrupted"):
        raise RuntimeError("已停止")
    if out.get("error"):
        raise RuntimeError(str(out.get("error")))
    ans = str(out.get("answer") or "").strip()
    if not ans:
        raise RuntimeError("LLM 未返回内容")
    return ans


def _parse_json_loose(raw: str):
    """从模型输出里抠出第一个合法 JSON 对象/数组（模型可能先写一段 Thinking Process）。"""
    s = (raw or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```\s*$", "", s)
    dec = json.JSONDecoder()
    fallback = None
    for i, ch in enumerate(s):
        if ch not in "{[":
            continue
        try:
            obj, _end = dec.raw_decode(s[i:])
        except ValueError:
            continue
        if isinstance(obj, dict) and ("items" in obj or "speaker" in obj):
            return obj
        if isinstance(obj, list) and (not obj or isinstance(obj[0], dict)):
            return obj
        if fallback is None:
            fallback = obj
    if fallback is not None:
        return fallback
    raise ValueError("模型输出里没有 JSON")


# schema 里不要放 enum：4B 模型会改回输出思考文本；非法值由 _valid_item 兜底。
_ASSIGN_SCHEMA = (
    "{'type': 'object', 'properties': {'items': {'type': 'array', 'items': "
    "{'type': 'object', 'properties': {'i': {'type': 'integer'}, "
    "'speaker': {'type': 'string'}, 'emotion': {'type': 'string'}, "
    "'strength': {'type': 'string'}, "
    "'prosody': {'type': 'array', 'items': {'type': 'string'}}}, "
    "'required': ['i', 'speaker', 'emotion', 'strength', 'prosody']}}}, 'required': ['items']}"
)
_EMOTION_SCHEMA = (
    "{'type': 'object', 'properties': {'items': {'type': 'array', 'items': "
    "{'type': 'object', 'properties': {'i': {'type': 'integer'}, "
    "'emotion': {'type': 'string'}, 'strength': {'type': 'string'}, "
    "'prosody': {'type': 'array', 'items': {'type': 'string'}}}, "
    "'required': ['i', 'emotion', 'strength', 'prosody']}}}, 'required': ['items']}"
)

_LLM_ASSIGN_PROMPT = """你是配音导演。为下列每个句子分配 speaker、emotion、strength、prosody。
规则：
1. 行首 [旁白] 表示引号外叙述，speaker 固定为 narrator；[对白] 表示引号内台词/独白，必须结合前文参考、同句旁白、同句后旁白与下句旁白判断真正说话的角色名。
2. 对白开头的称呼通常是「被说话对象」（如“张三，还不快住手！”是对张三说话，不是张三在说话），「看向X」「对X说」中 X 也是对象而非说话人，严禁把被称呼者或动作对象误判为 speaker；要看同句旁白、同句后旁白或下句旁白的动作主语（如“黑衣人高声呵斥”“护卫难以置信惊呼”“众人脸色骤变”）。
3. 只要引号内是人物台词或心里话，必须归属到说话角色（无法确认名字时用原文中文称呼如 护卫/长老/路人/角色1，禁止偷懒归为 narrator）；只有书名、功法名或纯强调词才用 narrator。
4. 同一人物必须保持同一中文名，优先复用「已知角色」里的名字；除 narrator 外，speaker 必须使用中文，严禁输出任何英文单词或拼音。
5. [旁白] 叙述句应平稳克制：默认 strength="normal"、prosody=[]，仅在极少数真正高潮爆发句才给 strong，避免频繁加 speed_*；强情绪和语速变化主要留给 [对白] 台词。
emotion 从以下选 1 个：{emotions}（贴合实际语气：呵斥/讥讽/挑衅选 anger/disgust/pride，震惊选 surprise，不要一律填 contemplation）
strength 从 strong / normal / weak 选 1 个：strong=情绪强烈、爆发、呵斥或激烈冲突；normal=自然叙述；weak=低声、压抑、自语、虚弱或低落。
prosody 从以下选 0-2 个：{prosodies}（无明显语速变化时给 []；避免使用 pitch_high/pitch_low，以免破坏角色克隆音色）
{context_block}
待标注句子：
{lines}

# 输出格式
只输出 JSON 本身，第一个字符必须是 {{，不要输出任何文字、Thinking Process、思考过程、解释或代码块。
格式：
{{"items":[{{"i":1,"speaker":"narrator","emotion":"contemplation","strength":"normal","prosody":[]}}]}}
必须覆盖 1..{n}。

Please strictly follow the JSON Schema below to return the result. **Output JSON only, no other text**:
```json
{schema}
```"""

_LLM_EMOTION_PROMPT = """你是播客配音导演。下面每一句的说话人已经定好（A=主持人，B=嘉宾），请只为每一句选择 emotion、strength 和 prosody。
严禁改写、合并、拆分或增删句子，也不要重新分配说话人。
emotion 从以下选 1 个：{emotions}
strength 表示这句话情绪表达的强弱，从 strong / normal / weak 选 1 个：strong=情绪强烈、爆发、高声或激烈冲突；normal=自然叙述；weak=低声、压抑、内心独白、虚弱或低落。
prosody 从以下选 0-2 个：{prosodies}（无明显语速变化时给 []，避免使用 pitch_high/pitch_low）

台词：
{lines}

# 输出格式
只输出 JSON 本身，第一个字符必须是 {{，不要输出任何文字、Thinking Process、思考过程、解释或代码块。
格式：
{{"items":[{{"i":1,"emotion":"enthusiasm","strength":"normal","prosody":[]}}]}}
必须覆盖 1..{n}。

Please strictly follow the JSON Schema below to return the result. **Output JSON only, no other text**:
```json
{schema}
```"""


def _windows(items: List[dict], max_chars: int = 500) -> Iterable[List[dict]]:
    win: List[dict] = []
    total = 0
    for it in items:
        L = len(str(it.get("text") or "")) + 8
        if win and total + L > max_chars:
            yield win
            win = []
            total = 0
        win.append(it)
        total += L
    if win:
        yield win


def _valid_strength(a: dict) -> str:
    st = a.get("strength")
    if not isinstance(st, str):
        return ""
    st = st.strip().lower()
    return st if st in STRENGTH_CHOICES else ""


def _valid_item(a: dict, *, allow_no_speaker: bool = False) -> Tuple[str, str, List[str], str]:
    spk = a.get("speaker")
    if not isinstance(spk, str) or not spk.strip() or allow_no_speaker:
        spk = "narrator"
    spk = spk.strip()[:24]
    emo = a.get("emotion")
    if emo not in EMOTIONS:
        emo = DEFAULT_EMOTION
    pros = a.get("prosody") or []
    if not isinstance(pros, list):
        pros = []
    pros = [p for p in pros if isinstance(p, str) and p in SENTENCE_PROSODIES][:2]
    return spk, emo, pros, _valid_strength(a)


def _assign_audiobook_window(items: List[dict], *, multi_voice: bool,
                             prev_ctx: Optional[List[dict]] = None,
                             known_speakers: Optional[List[str]] = None,
                             stop_event=None) -> List[dict]:
    n = len(items)
    def _line(i: int, it: dict) -> str:
        dlg = it.get("dialogue")
        if dlg is True:
            hints: List[str] = []
            lead = str(it.get("lead") or "").strip()
            trail = str(it.get("trail") or "").strip()
            after = str(it.get("after") or "").strip()
            if lead:
                hints.append("同句旁白：%s" % lead[-40:])
            if trail:
                hints.append("同句后旁白：%s" % trail[:40])
            elif after:
                hints.append("下句旁白：%s" % after[:40])
            tag = ("[对白｜%s] " % "｜".join(hints)) if hints else "[对白] "
        elif dlg is False:
            tag = "[旁白] "
        else:
            tag = ""
        return "%d. %s%s" % (i + 1, tag, it["text"])

    ctx_parts: List[str] = []
    if multi_voice and known_speakers:
        ctx_parts.append("已知角色（优先复用）：" + "、".join(known_speakers[:12]))
    if prev_ctx:
        ref_lines = "\n".join(
            "  - [%s] %s" % (c.get("speaker") or "narrator", str(c.get("text") or "")[:60])
            for c in prev_ctx[-3:]
        )
        ctx_parts.append("前文参考（只读，不要输出到 items）：\n" + ref_lines)
    context_block = ("\n" + "\n".join(ctx_parts) + "\n") if ctx_parts else ""

    lines = "\n".join(_line(i, it) for i, it in enumerate(items))
    prompt = _LLM_ASSIGN_PROMPT.format(
        emotions=", ".join(EMOTIONS),
        prosodies=", ".join(PROSODY_CHOICES),
        context_block=context_block,
        n=n, lines=lines, schema=_ASSIGN_SCHEMA,
    )
    raw = _call_llm(prompt, stop_event=stop_event)
    try:
        obj = _parse_json_loose(raw)
        arr = obj.get("items") if isinstance(obj, dict) else obj
        if not isinstance(arr, list) or not arr:
            raise ValueError("items 为空")
        by_i: Dict[int, dict] = {}
        for it in arr:
            if not isinstance(it, dict):
                continue
            try:
                idx = int(it.get("i"))
            except (TypeError, ValueError):
                continue
            by_i[idx] = it
        out: List[dict] = []
        for k in range(1, n + 1):
            a = by_i.get(k)
            if a is None:
                raise ValueError("缺少编号 %d" % k)
            if multi_voice:
                spk, emo, pros, strength = _valid_item(a)
            else:
                _, emo, pros, strength = _valid_item(a, allow_no_speaker=True)
                spk = "narrator"
            if spk.lower() in ("narrator", "旁白", "叙述", "旁白者"):
                spk = "narrator"
            out.append({"speaker": spk, "emotion": emo, "prosody": pros,
                        "strength": strength})
        return out
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("audiobook LLM assign raw output (%d chars): %r", len(raw), raw[:600])
        raise ValueError("%s | raw=%s" % (exc, raw[:220].replace("\n", " "))) from exc


def _assign_audiobook_window_retry(items: List[dict], *, multi_voice: bool,
                                   prev_ctx: Optional[List[dict]] = None,
                                   known_speakers: Optional[List[str]] = None,
                                   stop_event=None) -> List[dict]:
    """解析/缺项错误重试 1 次；RuntimeError（未启用 / 已停止）不重试。"""
    try:
        return _assign_audiobook_window(
            items, multi_voice=multi_voice, prev_ctx=prev_ctx,
            known_speakers=known_speakers, stop_event=stop_event)
    except RuntimeError:
        raise
    except ValueError as exc:
        _LOG.warning("audiobook assign window retry after: %s", str(exc)[:200])
        return _assign_audiobook_window(
            items, multi_voice=multi_voice, prev_ctx=prev_ctx,
            known_speakers=known_speakers, stop_event=stop_event)


def _identify_markers(text: str, stop_event=None) -> dict:
    """识别「主持人 / 嘉宾」的说话人标识；用全文校验，无效时重试 1 次。"""
    if not any(c in text for c in "：:"):
        return {"valid": False, "host": "", "guest": "",
                "reason": "全文没有任何冒号，不可能有说话人标识"}
    prompt = _ps.MARKER_PROMPT.replace("{text}", _ps.head_text(text, PODCAST_MARKER_HEAD_CHARS))
    reason = ""
    for attempt in (1, 2):
        raw = _call_llm(prompt, stop_event=stop_event)
        out = _ps.parse_markers(raw, text)
        if out.get("valid"):
            return out
        reason = "第%d次识别无效（host=%r guest=%r）| raw=%s" % (
            attempt, out.get("host"), out.get("guest"),
            (raw or "")[:160].replace("\n", " "))
        _LOG.warning("audiobook podcast marker identify failed: %s", reason)
    return {"valid": False, "host": "", "guest": "", "reason": reason[:200]}


def _emotion_window(items: List[dict], stop_event=None) -> List[dict]:
    """让 LLM 只给「已定好说话人」的句子打 emotion / prosody（不改写文本、不重分说话人）。"""
    n = len(items)
    lines = "\n".join("%d. [%s] %s" % (i + 1, it.get("speaker") or "A", it["text"])
                      for i, it in enumerate(items))
    prompt = _LLM_EMOTION_PROMPT.format(
        emotions=", ".join(EMOTIONS),
        prosodies=", ".join(PROSODY_CHOICES),
        n=n, lines=lines, schema=_EMOTION_SCHEMA,
    )
    raw = _call_llm(prompt, stop_event=stop_event)
    try:
        obj = _parse_json_loose(raw)
        arr = obj.get("items") if isinstance(obj, dict) else obj
        if not isinstance(arr, list) or not arr:
            raise ValueError("items 为空")
        by_i: Dict[int, dict] = {}
        for it in arr:
            if not isinstance(it, dict):
                continue
            try:
                idx = int(it.get("i"))
            except (TypeError, ValueError):
                continue
            by_i[idx] = it
        out: List[dict] = []
        for k in range(1, n + 1):
            a = by_i.get(k)
            if a is None:
                raise ValueError("缺少编号 %d" % k)
            emo = a.get("emotion")
            if emo not in EMOTIONS:
                emo = DEFAULT_PODCAST_EMOTION
            pros = a.get("prosody") or []
            if not isinstance(pros, list):
                pros = []
            pros = [p for p in pros if isinstance(p, str) and p in SENTENCE_PROSODIES][:2]
            out.append({"emotion": emo, "prosody": pros,
                        "strength": _valid_strength(a)})
        return out
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("audiobook LLM emotion raw output (%d chars): %r", len(raw), raw[:600])
        raise ValueError("%s | raw=%s" % (exc, raw[:220].replace("\n", " "))) from exc


def _emotion_window_retry(items: List[dict], stop_event=None) -> List[dict]:
    """失败重试 1 次；RuntimeError（未启用 / 已停止 / 空回答）不重试。"""
    try:
        return _emotion_window(items, stop_event)
    except RuntimeError:
        raise
    except ValueError as exc:
        _LOG.warning("audiobook emotion window retry after: %s", str(exc)[:200])
        return _emotion_window(items, stop_event)


def _default_voice_map(speakers: Iterable[str], params: dict, scenario: str) -> Dict[str, dict]:
    valid = _valid_voice_ids()
    narrator = params.get("narrator_voice")
    if narrator not in valid:
        narrator = _fallback_default_voice(valid)
    extras = [v for v in _extra_voice_pool(valid) if v != narrator]
    if not extras:
        extras = [narrator]
    host_a = params.get("host_a_voice")
    if host_a not in valid:
        host_a = _fallback_default_voice(valid)
    host_b = params.get("host_b_voice")
    if host_b not in valid:
        host_b = _host_fallback(valid, host_a)
    mapping: Dict[str, dict] = {}
    k = 0
    for spk in speakers:
        if spk == "narrator":
            mapping[spk] = {"voice": narrator,
                            "emotion": params.get("unified_emotion") or DEFAULT_EMOTION}
        elif spk == "A":
            mapping[spk] = {"voice": host_a,
                            "emotion": DEFAULT_PODCAST_EMOTION}
        elif spk == "B":
            mapping[spk] = {"voice": host_b,
                            "emotion": DEFAULT_PODCAST_EMOTION}
        else:
            mapping[spk] = {"voice": extras[k % len(extras)] if extras else narrator,
                            "emotion": DEFAULT_EMOTION if scenario != "podcast" else DEFAULT_PODCAST_EMOTION}
            k += 1
    return mapping


# ---------------------------------------------------------------------------
# 角色画像 + 音色属性匹配
# 设计见 work/review/voice58/role_voice_mapping_redesign.md：
#   角色画像（LLM，失败退规则画像）→ 属性打分（性别/年龄/气质/区分度/稳定性）
#   → 硬约束淘汰 → 按优先级贪心指派（角色间不撞声）→ 主选 + 备选。
# 旁白与播客 A/B 逻辑不变；`_default_voice_map` 保留为最终兜底。
# ---------------------------------------------------------------------------
AGE_GROUPS: Tuple[str, ...] = ("儿童", "少年", "青年", "中年", "老年")
PROFILE_GENDERS: Tuple[str, ...] = ("男", "女", "中性")
CAST_WEIGHTS: Dict[str, float] = {"gender": 0.30, "age": 0.25, "trait": 0.25,
                                  "distinct": 0.10, "stability": 0.10}
_AGE_INDEX = {g: i for i, g in enumerate(AGE_GROUPS)}
_AGE_GROUP_BY_CODE = {"A": "儿童", "B": "青年", "C": "中年", "D": "老年"}
_ROLE_GENDER = {"男": "male", "女": "female"}
_NARRATOR_PROFILE: Dict[str, Any] = {
    "gender": "中性", "age_group": "中年", "identity": "叙述者",
    "traits": [], "evidence": [], "role_category": "叙述声线",
    "profile_source": "fixed",
}
_RULE_MALE_WORDS = ("哥哥", "大哥", "弟弟", "父亲", "爹", "叔", "伯", "爷爷", "兄",
                    "少爷", "公子", "将军", "儿子", "爸爸", "丈夫")
_RULE_FEMALE_WORDS = ("姐姐", "妹妹", "母亲", "娘", "婶", "姨", "奶奶", "小姐",
                      "姑娘", "夫人", "女儿", "妈妈", "妻子")
_RULE_AGE_WORDS = (
    ("儿童", ("小孩", "孩童", "男童", "女童", "三岁", "四岁", "五岁", "六岁",
              "七岁", "八岁", "九岁", "十岁", "十一岁", "十二岁")),
    ("少年", ("少年", "少女", "十三", "十四", "十五", "十六", "十七",
              "小男孩", "小女孩")),
    ("青年", ("青年", "二十", "小伙", "学生")),
    ("中年", ("中年", "三十", "四十", "大叔", "大婶")),
    ("老年", ("五十", "六十", "七十", "花甲", "老态", "老人")),
)
_RULE_TRAIT_WORDS = ("倔强", "热血", "严厉", "颓废", "温婉", "灵动", "活泼", "沉稳",
                     "冷静", "霸道", "温柔", "搞笑", "嚣张", "傲娇", "纯真", "冷淡",
                     "病娇", "清脆", "温暖", "不羁", "真诚", "精英", "青涩", "甜美",
                     "成熟", "妩媚", "俏皮")
_PROFILE_SCHEMA = (
    "{'type': 'object', 'properties': {'profiles': {'type': 'object', "
    "'additionalProperties': {'type': 'object', 'properties': {"
    "'gender': {'type': 'string'}, 'age_group': {'type': 'string'}, "
    "'identity': {'type': 'string'}, 'traits': {'type': 'array', 'items': {'type': 'string'}}, "
    "'evidence': {'type': 'array', 'items': {'type': 'string'}}, "
    "'role_category': {'type': 'string'}}, "
    "'required': ['gender', 'age_group', 'identity', 'traits', 'evidence', 'role_category']}}}, "
    "'required': ['profiles']}"
)
_LLM_PROFILE_PROMPT = """你是配音导演。根据原文片段，为每个角色做「声音画像」。
角色列表：{roles}

原文片段（每段前标注角色名与来源）：
{lines}

要求：
gender 从 男 / 女 / 中性 选 1 个（原文没有明确依据时用 中性）；
age_group 从 儿童 / 少年 / 青年 / 中年 / 老年 选 1 个（原文若明确提到“十三~十七岁/少年/少女”须选 少年；父亲/母亲/长老/师父/前辈等通常选 中年 或 老年）；
identity 用 2–6 个字描述身份（如 主角 / 父亲 / 母亲 / 义妹 / 反派 / 师父）；
traits 给 2–4 个气质词，优先从以下音色气质词表中选择：{trait_vocab}；
evidence 给 1–3 条原文短句，必须逐字摘自上面的片段，不得改写；
role_category 从 主要角色 / 次要角色 / 特殊 选 1 个。
只输出 JSON 本身，第一个字符必须是 {{，不要输出任何文字、思考过程或代码块。
格式：
{{"profiles":{{"角色名":{{"gender":"男","age_group":"少年","identity":"主角","traits":["率真","沉稳"],"evidence":["方才十四岁的孩子"],"role_category":"主要角色"}}}}}}
JSON schema：{schema}"""

_NON_TRAIT_TOKENS = {
    "儿童", "少年", "青年", "中年", "老年", "童", "少女",
    "电台", "播报", "新闻", "卡通", "机械", "萌兽", "港普", "南方",
}
# 角色气质近义词映射
_TRAIT_SYNONYMS: Dict[str, Tuple[str, ...]] = {
    "温婉": ("温柔", "温暖", "柔和", "成熟", "淡雅", "温润"),
    "慈爱": ("温柔", "温暖", "柔和", "成熟"),
    "贤惠": ("温柔", "温暖", "成熟", "柔和"),
    "和蔼": ("温暖", "温润", "柔和", "成熟"),
    "冷酷": ("冷淡", "沉稳", "霸道", "高管"),
    "阴险": ("冷淡", "沉稳", "霸道", "高管"),
    "严厉": ("沉稳", "高管", "霸道", "冷淡"),
    "威严": ("沉稳", "高管", "霸道", "成熟"),
    "冷峻": ("冷淡", "沉稳", "精英"),
    "狠辣": ("冷淡", "霸道", "傲娇", "沉稳"),
    "嚣张": ("傲娇", "霸道", "少爷", "不羁", "冷淡"),
    "骄纵": ("傲娇", "少爷", "霸道", "不羁"),
    "跋扈": ("霸道", "傲娇", "少爷", "冷淡"),
    "阴冷": ("冷淡", "沉稳", "霸道", "高管"),
    "嘲讽": ("傲娇", "冷淡", "霸道", "不羁"),
    "狠毒": ("冷淡", "霸道", "沉稳", "高管"),
    "狂傲": ("霸道", "不羁", "少爷", "傲娇"),
    "冷静": ("沉稳", "冷淡", "精英", "高管"),
    "谦逊": ("温润", "真诚", "温暖", "沉稳"),
    "傲慢": ("傲娇", "霸道", "少爷", "不羁", "冷淡"),
    "轻蔑": ("傲娇", "霸道", "冷淡", "不羁"),
    "狂妄": ("霸道", "不羁", "少爷", "傲娇"),
    "讥讽": ("傲娇", "霸道", "冷淡", "不羁"),
    "好斗": ("不羁", "霸道", "傲娇"),
    "坚韧": ("沉稳", "率真", "真诚", "不羁", "嘴硬"),
    "倔强": ("嘴硬", "不羁", "率真", "沉稳"),
    "热血": ("率真", "不羁", "真诚"),
    "不屈": ("沉稳", "不羁", "率真", "真诚"),
    "隐忍": ("沉稳", "冷淡", "成熟"),
    "悲怆": ("沉稳", "冷淡", "抒情"),
    "沧桑": ("沉稳", "成熟", "老年"),
    "活泼": ("俏皮", "清脆", "甜心", "纯真"),
    "调皮": ("俏皮", "甜心", "纯真", "清脆"),
    "灵动": ("俏皮", "清脆", "清澈", "甜美"),
    "孝顺": ("真诚", "纯真", "温暖", "率真"),
    "温和": ("温润", "温柔", "温暖", "柔和"),
    "霸气": ("霸道", "沉稳", "御姐", "高管"),
}


def _voice_trait_vocab() -> str:
    """收集音色库气质词表供画像 prompt 对齐。"""
    toks: List[str] = []
    seen: set = set()
    try:
        for v in list_voices():
            p = _voice_profile(v)
            if float(p.get("stability") or 0.0) <= 0.0:
                continue
            for t in (p.get("style_tokens") or []):
                t = str(t or "").strip()
                if t and t not in _NON_TRAIT_TOKENS and t not in seen:
                    seen.add(t)
                    toks.append(t)
    except Exception:  # noqa: BLE001
        pass
    if not toks:
        toks = ["沉稳", "冷淡", "霸道", "不羁", "傲娇", "精英", "温润",
                "温柔", "温暖", "成熟", "御姐", "率真", "真诚", "俏皮", "纯真"]
    return "、".join(toks[:36])


def _voice_profile(v: dict) -> dict:
    """音色属性：优先用 manifest 的离线 profile；缺失时按现有字段派生。"""
    p = v.get("profile")
    if isinstance(p, dict) and p.get("age_group") is not None:
        out = dict(p)
        out.setdefault("gender", "neutral")
        out.setdefault("style_tokens", [])
        out.setdefault("usage", "角色")
        out.setdefault("narrator_ok", True)
        out.setdefault("stability", 1.0)
        out.setdefault("archetype", str(v.get("label") or v.get("id") or ""))
        out["derived"] = False
        return out
    group = str(v.get("group") or "")
    pool = bool(v.get("pool", True))
    age_group = _AGE_GROUP_BY_CODE.get(str(v.get("age") or ""), "")
    special = (not pool) or group in ("卡通", "特殊音色")
    gender = v.get("gender") if v.get("gender") in ("male", "female") else "neutral"
    return {
        "gender": gender,
        "age_group": age_group,
        "archetype": str(v.get("label") or v.get("id") or ""),
        "style_tokens": [],
        "usage": "特殊" if special else "角色",
        "narrator_ok": bool(pool) and group != "童声" and age_group != "儿童" and not special,
        "narrator_rank": 0,
        "stability": 0.0 if not pool else (0.3 if group in ("卡通", "特殊音色") else 1.0),
        "derived": True,
    }


def _voice_profiles() -> Dict[str, dict]:
    return {v["id"]: _voice_profile(v) for v in list_voices()}


_MENTION_HINT_WORDS = (
    "岁", "少年", "少女", "孩童", "小孩", "青年", "中年", "老年", "老人",
    "父亲", "母亲", "爹", "娘", "长老", "师父", "客卿", "弟子", "妹妹",
    "哥哥", "大哥", "小姐", "少爷", "夫人", "前辈",
)


def _role_context(roles: Iterable[str], chapters: List[dict]) -> Dict[str, dict]:
    """收集角色台词与旁白提及（优先含年龄/身份线索）。"""
    ctx: Dict[str, dict] = {r: {"lines": [], "mentions": [], "count": 0} for r in roles}
    all_mentions: Dict[str, List[str]] = {r: [] for r in roles}
    for ch in chapters or []:
        for s in ch.get("sentences") or []:
            spk = s.get("speaker") or "narrator"
            text = str(s.get("text") or "").strip()
            if not text:
                continue
            if spk == "narrator":
                for name in ctx:
                    if name != "narrator" and name in text and len(all_mentions[name]) < 12:
                        all_mentions[name].append(text[:120])
                continue
            c = ctx.setdefault(spk, {"lines": [], "mentions": [], "count": 0})
            c["count"] += 1
            if len(c["lines"]) < 3:
                c["lines"].append(text[:200])
    for name, ms in all_mentions.items():
        hinted = [m for m in ms if any(w in m for w in _MENTION_HINT_WORDS)]
        plain = [m for m in ms if m not in hinted]
        ctx[name]["mentions"] = (hinted[:2] + plain)[:4]
    return ctx


def _full_text(chapters: List[dict]) -> str:
    return "\n".join(str(s.get("text") or "")
                     for ch in chapters or [] for s in (ch.get("sentences") or []))


def _valid_profile(a: dict, full_text: str) -> dict:
    """校验 LLM 画像：枚举归一、字段截断、证据必须是原文子串。"""
    g = a.get("gender")
    g = g if g in PROFILE_GENDERS else "中性"
    ag = a.get("age_group")
    ag = ag if ag in AGE_GROUPS else "青年"
    ident = str(a.get("identity") or "").strip()[:12]
    traits: List[str] = []
    for t in (a.get("traits") or []):
        if isinstance(t, str) and t.strip():
            t = t.strip()[:8]
            if t not in traits:
                traits.append(t)
    ev: List[str] = []
    for x in (a.get("evidence") or []):
        if isinstance(x, str) and x.strip() and x.strip() in full_text:
            x = x.strip()[:60]
            if x not in ev:
                ev.append(x)
    rc = a.get("role_category")
    rc = rc if rc in ("主要角色", "次要角色", "特殊") else "次要角色"
    return {"gender": g, "age_group": ag, "identity": ident, "traits": traits[:4],
            "evidence": ev[:3], "role_category": rc, "profile_source": "llm"}


def _rule_profile_one(role: str, ctx: dict, full_text: str) -> dict:
    """规则画像（LLM 不可用时的兜底）：称谓词 / 年龄词 / 气质词。"""
    lines = list(ctx.get("lines") or [])
    mentions = list(ctx.get("mentions") or [])
    blob = "\n".join(lines + mentions)
    male_hits = sum(blob.count(w) for w in _RULE_MALE_WORDS) + blob.count("他")
    female_hits = sum(blob.count(w) for w in _RULE_FEMALE_WORDS) + blob.count("她")
    if male_hits >= 2 and male_hits > female_hits:
        gender = "男"
    elif female_hits >= 2 and female_hits > male_hits:
        gender = "女"
    else:
        gender = "中性"
    age_group = "青年"
    age_hit: List[str] = []
    for g, words in _RULE_AGE_WORDS:
        hits = [w for w in words if w in blob]
        if hits:
            age_group = g
            age_hit = hits
            break
    traits = [w for w in _RULE_TRAIT_WORDS if w in blob][:4]
    matched = traits + age_hit + [w for w in _RULE_MALE_WORDS + _RULE_FEMALE_WORDS if w in blob]
    ev: List[str] = []
    for t in lines + mentions:
        if t and t in full_text and (not matched or any(w in t for w in matched)):
            if t[:60] not in ev:
                ev.append(t[:60])
        if len(ev) >= 2:
            break
    if not ev:
        ev = [t[:60] for t in lines[:1] if t and t in full_text]
    count = int(ctx.get("count") or 0)
    return {"gender": gender, "age_group": age_group, "identity": "",
            "traits": traits, "evidence": ev[:2],
            "role_category": "主要角色" if count >= 5 else "次要角色",
            "profile_source": "rule"}


def _rule_profiles(roles: Iterable[str], chapters: List[dict]) -> Dict[str, dict]:
    ctx = _role_context(roles, chapters)
    full_text = _full_text(chapters)
    return {r: _rule_profile_one(r, ctx.get(r) or {}, full_text) for r in roles}


def _profile_speakers(roles: Iterable[str], chapters: List[dict],
                      stop_event=None) -> Dict[str, dict]:
    """LLM 角色画像；缺角色时用规则画像补齐（profile_source=rule）。"""
    roles = [r for r in roles if r and r != "narrator"]
    if not roles:
        return {}
    ctx = _role_context(roles, chapters)
    full_text = _full_text(chapters)
    blocks = []
    for r in roles:
        c = ctx.get(r) or {}
        seg = ["【%s·台词】%s" % (r, t) for t in (c.get("lines") or [])]
        seg += ["【%s·旁白提及】%s" % (r, t) for t in (c.get("mentions") or [])]
        blocks.append("\n".join(seg) or ("【%s】（无台词片段）" % r))
    prompt = _LLM_PROFILE_PROMPT.format(roles="、".join(roles),
                                        lines="\n".join(blocks),
                                        trait_vocab=_voice_trait_vocab(),
                                        schema=_PROFILE_SCHEMA)
    raw = _call_llm(prompt, stop_event=stop_event)
    obj = _parse_json_loose(raw)
    profs = obj.get("profiles") if isinstance(obj, dict) else None
    if not isinstance(profs, dict) or not profs:
        raise ValueError("profiles 为空 | raw=%s" % (raw or "")[:200].replace("\n", " "))
    out: Dict[str, dict] = {}
    for r in roles:
        a = profs.get(r)
        if isinstance(a, dict):
            out[r] = _valid_profile(a, full_text)
        else:
            out[r] = _rule_profile_one(r, ctx.get(r) or {}, full_text)
    return out


def _gender_score(role: dict, vp: dict) -> float:
    rg = role.get("gender")
    vg = vp.get("gender")
    if rg in _ROLE_GENDER and vg in ("male", "female"):
        return 1.0 if _ROLE_GENDER[rg] == vg else 0.0
    return 0.5


def _age_score(role: dict, vp: dict) -> float:
    a = _AGE_INDEX.get(role.get("age_group") or "")
    b = _AGE_INDEX.get(vp.get("age_group") or "")
    if a is None or b is None:
        return 0.5
    d = abs(a - b)
    return 1.0 if d == 0 else (0.5 if d == 1 else 0.0)


def _trait_score(role: dict, vp: dict) -> float:
    ts = [str(t) for t in (role.get("traits") or []) if t]
    vs = [str(t) for t in (vp.get("style_tokens") or []) if t]
    if not ts:
        return 0.5
    if not vs:
        return 0.0
    score = 0.0
    for t in ts:
        if any(t == v or t in v or v in t for v in vs):
            score += 1.0
            continue
        syns = _TRAIT_SYNONYMS.get(t)
        if syns and any(s == v or s in v or v in s for s in syns for v in vs):
            score += 0.7
    return min(1.0, score / float(len(ts)))


def _distinct_score(vp: dict, f0: Optional[float], assigned: List[tuple]) -> float:
    """与已选音色的最小差异度：同性别同年龄 0.2 / 同性别不同年龄 0.6 / 不同性别 1.0。"""
    if not assigned:
        return 1.0
    worst = 1.0
    for _vid, p, f in assigned:
        same_g = vp.get("gender") in ("male", "female") and p.get("gender") == vp.get("gender")
        same_a = bool(p.get("age_group")) and p.get("age_group") == vp.get("age_group")
        s = 0.2 if (same_g and same_a) else (0.6 if same_g else 1.0)
        if f and f0:
            s = 0.5 * s + 0.5 * min(1.0, abs(float(f0) - float(f)) / 60.0)
        worst = min(worst, s)
    return worst


def _hard_ok(role: dict, cand: dict, strict: bool = False) -> bool:
    """硬约束：性别不匹配、旁白用了不可旁白的音色、稳定性为 0 的特殊音色默认不参与。"""
    vp = cand["profile"]
    rg = role.get("gender")
    if rg in _ROLE_GENDER and vp.get("gender") in ("male", "female") \
            and _ROLE_GENDER[rg] != vp["gender"]:
        return False
    if role.get("role_category") == "叙述声线" and not vp.get("narrator_ok"):
        return False
    if float(vp.get("stability") or 0.0) <= 0.0:
        toks = [str(t) for t in (vp.get("style_tokens") or []) if t]
        traits = [str(t) for t in (role.get("traits") or []) if t]
        if not any(t == v or t in v or v in t for t in traits for v in toks):
            return False
    if strict and (cand.get("accent") in ("hk", "south") or vp.get("usage") == "特殊"):
        return False
    return True


def _reuse_ok(cand: dict, assigned: List[tuple]) -> bool:
    """池耗尽时允许复用：必须与「其它」已选音色不同性别，或同性别但年龄档不同。

    候选自身已在 assigned 里，比较时跳过自己。
    """
    vp = cand["profile"]
    for vid, p, _f in assigned:
        if vid == cand["id"]:
            continue
        if vp.get("gender") in ("male", "female") and p.get("gender") == vp.get("gender"):
            a = _AGE_INDEX.get(vp.get("age_group") or "")
            b = _AGE_INDEX.get(p.get("age_group") or "")
            if a is None or b is None or abs(a - b) < 1:
                return False
    return True


def _score_role(role: dict, cand: dict, assigned: List[tuple]) -> float:
    vp = cand["profile"]
    w = CAST_WEIGHTS
    s = (w["gender"] * _gender_score(role, vp)
         + w["age"] * _age_score(role, vp)
         + w["trait"] * _trait_score(role, vp)
         + w["distinct"] * _distinct_score(vp, cand.get("f0"), assigned)
         + w["stability"] * float(vp.get("stability") or 0.0))
    # 非旁白角色避开旁白专用声线
    if role.get("role_category") != "叙述声线" and vp.get("usage") == "旁白":
        s -= 0.08
    return max(0.0, min(1.0, s))


def _unknown_profile() -> Dict[str, Any]:
    return {"gender": "中性", "age_group": "青年", "identity": "", "traits": [],
            "evidence": [], "role_category": "次要角色", "profile_source": "unknown"}


def _public_profile(prof: dict) -> dict:
    return {k: prof.get(k) for k in ("gender", "age_group", "identity", "traits",
                                    "role_category", "profile_source") if prof.get(k) is not None}


NO_CANDIDATES_NOTE = "没有可用于角色指派的音色，已退回顺序轮转"


def _cast_candidates(valid: Optional[Iterable[str]] = None,
                     voices: Optional[List[dict]] = None) -> List[dict]:
    """参与角色指派的候选音色（已带属性 / f0 / 顺序号）；读取失败时视为没有候选。"""
    try:
        valid_set = set(valid) if valid is not None else _valid_voice_ids()
        vs = list(voices) if voices is not None else list_voices()
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("audiobook cast candidates unavailable: %s", str(exc)[:160])
        return []
    cands: List[dict] = []
    for v in vs:
        if v.get("id") not in valid_set:
            continue
        cands.append({"id": v["id"], "profile": _voice_profile(v), "f0": v.get("f0_med"),
                      "accent": v.get("accent"), "order": len(cands)})
    return cands


def cast_roles(speakers: Iterable[str], profiles: Dict[str, dict], params: dict,
               scenario: str = "audiobook", *, strict: bool = False,
               valid: Optional[Iterable[str]] = None,
               voices: Optional[List[dict]] = None,
               line_counts: Optional[Dict[str, int]] = None
               ) -> Tuple[Dict[str, dict], List[str]]:
    """按画像给每个 speaker 指派音色：返回 (mapping, notes)。

    mapping[spk] = {voice, emotion, source, alts, profile, evidence, score, reused?}
    优先级：旁白 → 台词多的角色 → 先出现的角色；已用音色不再分配。
    没有任何可用候选时退回 `_default_voice_map`（顺序轮转），不抛异常。
    """
    speakers = list(speakers)
    cands = _cast_candidates(valid, voices)
    if not cands:
        return _default_voice_map(speakers, params, scenario), [NO_CANDIDATES_NOTE]
    counts = dict(line_counts or {})
    first = {s: i for i, s in enumerate(speakers)}
    order = (["narrator"] if "narrator" in speakers else [])
    order += sorted((s for s in speakers if s != "narrator"),
                    key=lambda s: (-int(counts.get(s) or 0), first.get(s, 0)))
    unified = params.get("unified_emotion") or DEFAULT_EMOTION
    default_emo = DEFAULT_EMOTION if scenario != "podcast" else DEFAULT_PODCAST_EMOTION
    mapping: Dict[str, dict] = {}
    notes: List[str] = []
    used: set = set()
    assigned: List[tuple] = []
    assign_count: Dict[str, int] = {}
    for role in order:
        prof = dict(profiles.get(role) or (_NARRATOR_PROFILE if role == "narrator"
                                           else _unknown_profile()))
        if role == "narrator" and not params.get("narrator_auto"):
            nv = params.get("narrator_voice")
            c = next((x for x in cands if x["id"] == nv), None)
            if c is not None:
                mapping[role] = {"voice": nv, "emotion": unified, "source": "explicit",
                                 "alts": [], "profile": _public_profile(prof),
                                 "evidence": list(prof.get("evidence") or []), "score": None}
                used.add(nv)
                assigned.append((nv, c["profile"], c.get("f0")))
                assign_count[nv] = assign_count.get(nv, 0) + 1
                continue
        scored: List[Tuple[float, dict]] = []
        for c in cands:
            if c["id"] in used or not _hard_ok(prof, c, strict):
                continue
            scored.append((_score_role(prof, c, assigned), c))
        reused = False
        conflict = False
        if not scored:
            # 池耗尽：复用。优先「与其它已选音色不同性别或不同年龄档」，
            # 其次已被分配次数最少的音色（避免多个角色堆到同一个音色上），再按得分。
            pool2 = [c for c in cands if _hard_ok(prof, c, strict)] or cands
            pool2.sort(key=lambda c: (0 if _reuse_ok(c, assigned) else 1,
                                      assign_count.get(c["id"], 0),
                                      -round(_score_role(prof, c, assigned), 4),
                                      c["order"]))
            main = pool2[0]
            main_score = _score_role(prof, main, assigned)
            conflict = not _reuse_ok(main, assigned)
            reused = True
            scored = [(main_score, main)] + [(_score_role(prof, c, assigned), c)
                                             for c in pool2[1:4]]
        is_narr = role == "narrator"
        scored.sort(key=lambda x: (-round(x[0], 4),
                                   0 if (is_narr and x[1]["profile"].get("usage") == "旁白") else 1,
                                   (x[1]["profile"].get("narrator_rank") or 99) if is_narr else 0,
                                   x[1]["order"]))
        main = scored[0][1]
        rec = {"voice": main["id"], "emotion": unified if is_narr else default_emo,
               "source": "auto", "alts": [c["id"] for _s, c in scored[1:4]],
               "profile": _public_profile(prof),
               "evidence": list(prof.get("evidence") or []),
               "score": round(scored[0][0], 4)}
        if reused:
            rec["reused"] = True
            if conflict:
                rec["reuse_conflict"] = True
            notes.append("角色 %s 没有可用新音色，复用了 %s%s" % (
                role, main["id"], "（与其它角色同性别同年龄档）" if conflict else ""))
        mapping[role] = rec
        used.add(main["id"])
        assigned.append((main["id"], main["profile"], main.get("f0")))
        assign_count[main["id"]] = assign_count.get(main["id"], 0) + 1
    return mapping, notes


def _resolve_voice_map(speakers: List[str], chapters: List[dict], params: dict,
                       scenario: str, stop_event=None) -> Tuple[Dict[str, dict], dict]:
    """有声书：画像 → cast_roles；播客：沿用 _default_voice_map。返回 (mapping, cast)。"""
    if scenario == "podcast":
        return _default_voice_map(speakers, params, scenario), {"mode": "podcast_fixed", "notes": []}
    if not _cast_candidates():
        # 没有任何可用音色（有效音色集合与音色表无交集 / 音色表读不到）：
        # 退回顺序轮转，与旧行为一致；只是音色指派方式变了，不算情绪降级。
        return _default_voice_map(speakers, params, scenario), {
            "mode": "rotation_fallback", "notes": [NO_CANDIDATES_NOTE]}
    roles = [s for s in speakers if s != "narrator"]
    counts: Dict[str, int] = {}
    for ch in chapters or []:
        for s in ch.get("sentences") or []:
            spk = s.get("speaker") or "narrator"
            counts[spk] = counts.get(spk, 0) + 1
    profiles: Dict[str, dict] = {"narrator": dict(_NARRATOR_PROFILE)}
    mode = "profile_llm"
    notes: List[str] = []
    if roles:
        try:
            got = _profile_speakers(roles, chapters, stop_event)
            profiles.update(got)
            n_rule = sum(1 for p in got.values() if p.get("profile_source") == "rule")
            if n_rule:
                notes.append("%d 个角色缺少 LLM 画像，已用规则画像补齐" % n_rule)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)[:160]
            _LOG.warning("audiobook role profile LLM failed: %s", msg)
            try:
                profiles.update(_rule_profiles(roles, chapters))
                mode = "profile_rule"
                notes.append("对话模型画像不可用，已用规则画像：%s" % msg)
            except Exception as exc2:  # noqa: BLE001
                _LOG.warning("audiobook role profile rule failed: %s", str(exc2)[:160])
                return _default_voice_map(speakers, params, scenario), {
                    "mode": "rotation",
                    "notes": ["角色画像失败，已退回顺序轮转：%s" % str(exc2)[:120]]}
    try:
        mapping, cast_notes = cast_roles(speakers, profiles, params, scenario, line_counts=counts)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("audiobook cast_roles failed: %s", str(exc)[:160])
        return _default_voice_map(speakers, params, scenario), {
            "mode": "rotation",
            "notes": ["角色音色指派失败，已退回顺序轮转：%s" % str(exc)[:120]]}
    if NO_CANDIDATES_NOTE in cast_notes:  # 候选在两次读取之间消失：如实标注
        return mapping, {"mode": "rotation_fallback", "notes": notes + cast_notes}
    notes.extend(cast_notes)
    return mapping, {"mode": mode, "notes": notes}


_VOCATIVE_KINSHIP = ("哥", "兄", "弟", "姐", "妹", "叔", "伯", "爷", "姨", "婶", "师父", "长老")


def _matches_vocative(head: str, spk: str) -> bool:
    if not head or not spk or spk == "narrator":
        return False
    if head == spk:
        return True
    if len(spk) >= 2 and any(head == spk[-1] + suf for suf in _VOCATIVE_KINSHIP):
        return True
    return False


_VOCATIVE_RE = re.compile(r"^([\u4e00-\u9fff]{1,4})[，,、!！：:]")


def _leading_vocative(text: str) -> str:
    m = _VOCATIVE_RE.match(str(text or "").lstrip("“\"「『‘' "))
    return m.group(1) if m else ""


def _fix_vocative_self_attribution(sents: List[dict], items: List[dict]) -> None:
    """纠正对白开头称呼与 speaker 冲突的自归属误判。"""
    if len(sents) != len(items):
        return
    uniq_known = list(dict.fromkeys(
        str(s.get("speaker") or "") for s in sents
        if s.get("speaker") and s.get("speaker") != "narrator"
    ))
    if len(uniq_known) < 2:
        return
    for idx, (rec, it) in enumerate(zip(sents, items)):
        if it.get("dialogue") is not True:
            continue
        spk = str(rec.get("speaker") or "")
        head = _leading_vocative(rec.get("text") or "")
        if not head or not _matches_vocative(head, spk):
            continue
        ctx_blob = " ".join(str(it.get(k) or "") for k in ("lead", "trail", "after"))
        alt = next((c for c in uniq_known if c != spk and c in ctx_blob), "")
        if not alt:
            for back in range(idx - 1, max(-1, idx - 6), -1):
                bspk = str(sents[back].get("speaker") or "")
                if bspk and bspk != "narrator" and bspk != spk:
                    alt = bspk
                    break
        if not alt:
            for back in range(idx - 1, max(-1, idx - 4), -1):
                if sents[back].get("speaker") == spk:
                    bhead = _leading_vocative(sents[back].get("text") or "")
                    if bhead:
                        alt = next((c for c in uniq_known
                                    if c != spk and _matches_vocative(bhead, c)), "")
                    if alt:
                        break
        if alt:
            rec["speaker"] = alt


_TARGET_GAZE_RE = re.compile(
    r"(?:看向|望着|盯着|瞧向|转向|朝|向|对着|对)([^，。！？；：\s]{1,6})"
)
_REACT_BEAT_RE = re.compile(
    r"(?:脸色骤变|脸色大变|惊呼|大骇|愕然|震惊|不敢置信|难以置信|骇然|齐声|厉声|怒喝|喝道)"
)
_BEAT_SPEECH_RE = re.compile(
    r"(?:高声呵斥|呵斥|冷笑|笑道|大笑|轻笑|苦笑|喝道|怒喝|怒道|怒斥|说道|道|问道|叹道|"
    r"低声道|沉声道|冷声道|轻声道|高声道|开口|惊呼|低呼|喊道|叫道|咆哮|嘶吼|讥讽|嘲讽|"
    r"冷哼|回应|反问|质问|自语|嘀咕|喃喃|厉声|冷冷道|淡淡道)"
)
_BEAT_ACTION_SPLIT_RE = re.compile(
    r"(?:高声|低声|沉声|冷声|轻声|厉声|难以置信|不敢置信|缓步|缓缓|微微|轻轻|慢慢|冷冷|"
    r"猛地|突然|冷笑|笑道|大笑|轻笑|苦笑|呵斥|喝道|怒喝|怒道|说道|问道|叹道|惊呼|低呼|"
    r"喊道|叫道|开口|冷哼|收剑|拔剑|握剑|挥手|抬头|低头|转身|起身|站起|上前|看着|望着|"
    r"盯着|皱眉|摇头|点头|咬牙|目光|眼中|脸色|嘴角|面色|神色|身形|双手|单手)"
)
_BEAT_PREFIX_MOD_RE = re.compile(
    r"^(?:那(?:名|个|位)?|这(?:名|个|位)?|一(?:名|个|位)?|为首(?:的)?|领头(?:的)?|"
    r"带头(?:的)?|外姓|内门|外门|黑衣|白衣|青衣|红衣|紫衣|灰衣|中年|年轻|年迈|年长)+"
)
_BEAT_STOP_SUBJECTS = frozenset((
    "他", "她", "它", "我", "你", "其", "此人", "那人", "这人", "众人", "旁人",
    "人们", "世人", "大家", "有人", "无人", "对方", "来人", "三人", "两人", "一人",
    "此时", "此刻", "这时", "此时此刻", "就在这时", "话音刚落", "声音", "四周", "周围",
))
_STRONG_EMO_RULES = (
    ("disgust", re.compile(r"讥讽|冷笑|嘲讽|轻蔑|不屑|废人|废物|打废|斩草除根|痴心妄想|不自量力|可笑")),
    ("anger", re.compile(r"呵斥|怒喝|怒斥|暴怒|咆哮|厉喝|不客气|找死|放肆|混账|滚开")),
    ("surprise", re.compile(r"惊呼|震惊|骇然|脸色骤变|不可能|什么[？！!?]|怎么会|难以置信")),
    ("pride", re.compile(r"傲然|狂笑|大笑|哈哈|区区|不过如此|手下败将")),
    ("determination", re.compile(r"绝不|岂会|终结|踏出|必将|休想|誓")),
)


def _extract_beat_speaker(narr_text: str, require_speech_verb: bool) -> str:
    """从紧邻对白的旁白动作句提取明确主语（如「客卿冷笑一声：」→「客卿」、「为首弟子高声呵斥」→「弟子」）。"""
    t = str(narr_text or "").strip()
    if not t:
        return ""
    if require_speech_verb and not _BEAT_SPEECH_RE.search(t):
        return ""
    head_clause = re.split(r"[，,。！？!?;；：:]", t)[0].strip()
    if not head_clause:
        return ""
    m = _BEAT_ACTION_SPLIT_RE.search(head_clause)
    subj = head_clause[:m.start()].strip() if m else ""
    if not subj or not re.fullmatch(r"[\u4e00-\u9fff]{2,6}", subj):
        return ""
    stripped = _BEAT_PREFIX_MOD_RE.sub("", subj).strip()
    if len(stripped) >= 2:
        subj = stripped
    if (not (2 <= len(subj) <= 4)
            or subj in _BEAT_STOP_SUBJECTS
            or subj.startswith(("他", "她", "它", "我", "你", "这", "那", "三名", "两名", "几名", "数名"))):
        return ""
    return subj


def _postprocess_audiobook_dialogues(sents: List[dict], items: List[dict]) -> None:
    """纠正 4B 模型三类对白误差：旁白提示语主语漏提、指向对象反转、strong 句误回落 contemplation。"""
    if len(sents) != len(items):
        return
    # 0) 优先按紧邻旁白提示语（前句冒号/逗号引语、后句明确说话动词）恢复确定说话人
    for idx, (rec, it) in enumerate(zip(sents, items)):
        if it.get("dialogue") is not True:
            continue
        txt = str(rec.get("text") or "").strip()
        if txt.startswith(("《", "【")) and txt.endswith(("》", "】")):
            continue
        cand = ""
        if idx > 0 and items[idx - 1].get("dialogue") is False:
            pt = str(sents[idx - 1].get("text") or "").strip()
            pbrk = str(sents[idx - 1].get("break_after") or "")
            if pbrk == "none" or pt.endswith(("：", ":", "，", ",")):
                cand = _extract_beat_speaker(pt, require_speech_verb=False)
        if not cand and idx + 1 < len(sents) and items[idx + 1].get("dialogue") is False:
            nt = str(sents[idx + 1].get("text") or "").strip()
            cand = _extract_beat_speaker(nt, require_speech_verb=True)
        cur_spk = str(rec.get("speaker") or "")
        if cand and (cur_spk in ("", "narrator") or (cand not in cur_spk and cur_spk not in cand)):
            rec["speaker"] = cand

    uniq_known = list(dict.fromkeys(
        str(x.get("speaker") or "") for x in sents
        if x.get("speaker") and x.get("speaker") != "narrator"
    ))
    for idx, (rec, it) in enumerate(zip(sents, items)):
        if it.get("dialogue") is not True:
            continue
        spk = str(rec.get("speaker") or "")
        # 1) 下句旁白为「众人/来人惊呼/脸色骤变…看向 spk」→ spk 是被看对象而非说话人
        if spk and spk != "narrator" and len(uniq_known) >= 2 and idx + 1 < len(sents):
            nxt_it = items[idx + 1]
            nxt_txt = str(sents[idx + 1].get("text") or "")
            if (nxt_it.get("dialogue") is False
                    and _REACT_BEAT_RE.search(nxt_txt)
                    and any(spk in m.group(1) for m in _TARGET_GAZE_RE.finditer(nxt_txt))
                    and not nxt_txt.lstrip().startswith(spk)):
                alt = next((c for c in uniq_known if c != spk and c in nxt_txt), "")
                if not alt:
                    for back in range(idx - 1, max(-1, idx - 12), -1):
                        bspk = str(sents[back].get("speaker") or "")
                        if bspk and bspk != "narrator" and bspk != spk:
                            alt = bspk
                            break
                if alt:
                    rec["speaker"] = alt
                    spk = alt
        # 2) strong 对白误标默认 contemplation 时，结合台词与邻近旁白动作词纠偏
        if (spk and spk != "narrator"
                and rec.get("emotion") == DEFAULT_EMOTION
                and str(rec.get("strength") or "").strip().lower() == "strong"):
            prev_n = (str(sents[idx - 1].get("text") or "")
                      if idx > 0 and items[idx - 1].get("dialogue") is False else "")
            next_n = (str(sents[idx + 1].get("text") or "")
                      if idx + 1 < len(sents) and items[idx + 1].get("dialogue") is False else "")
            blob = " ".join(x for x in (
                str(rec.get("text") or ""),
                str(it.get("lead") or ""),
                str(it.get("trail") or ""),
                str(it.get("after") or ""),
                prev_n,
                next_n,
            ) if x)
            for emo, pat in _STRONG_EMO_RULES:
                if pat.search(blob):
                    rec["emotion"] = emo
                    break


def _build_script(job: dict, stop_event: Optional[threading.Event],
                  on_progress: Optional[Callable[[dict], None]] = None
                  ) -> Tuple[dict, bool, List[str]]:
    d = _job_dir(job["id"])
    src = _read_json(d / "source.json") or {}
    chapters_src = src.get("chapters") or []
    params = job.get("params") or {}
    scenario = job.get("scenario") or "audiobook"
    emo_mode = params.get("emotion_mode") or "auto"
    multi = bool(params.get("multi_voice"))
    unified = params.get("unified_emotion") or DEFAULT_EMOTION
    degraded = False
    reasons: List[str] = []
    llm_ok = True

    def _unified_sents(ch: dict) -> List[dict]:
        out = []
        for s in split_sentences(ch["text"]):
            out.append({"speaker": "narrator", "emotion": unified, "prosody": [], "text": s})
        return out

    script_chapters: List[dict] = []
    marker_report: List[dict] = []
    emo_llm_warned = False
    chapters_n = len(chapters_src)
    total_chars = max(1, sum(len(ch.get("text") or "") for ch in chapters_src))
    done_chars = 0.0
    last_progress = None
    known_spk_counts: Dict[str, int] = {}

    def _emit_progress(frac: float, text: str) -> None:
        nonlocal last_progress
        if on_progress is None:
            return
        pct = int(max(0.0, min(0.99, frac)) * 100)
        key = (pct, text)
        if key == last_progress:
            return
        last_progress = key
        try:
            on_progress({"analyze_pct": pct, "current": text})
        except Exception:  # noqa: BLE001
            pass

    for ci, ch in enumerate(chapters_src, start=1):
        ch_text = ch.get("text") or ""
        ch_len = len(ch_text)
        base_frac = done_chars / total_chars
        _emit_progress(base_frac, "第 %d/%d 章 · 正在分句" % (ci, chapters_n))
        sents_pairs = _split_sentences_with_breaks(ch_text)
        sents_raw = [s for s, _brk in sents_pairs]
        sents: List[dict] = []
        if scenario == "podcast":
            mk = {"valid": False, "host": "", "guest": "", "reason": "对话模型不可用"}
            if llm_ok:
                _emit_progress(base_frac, "第 %d/%d 章 · 识别说话人标识" % (ci, chapters_n))
                try:
                    mk = _identify_markers(ch_text, stop_event)
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc)
                    if "未启用" in msg or "未返回" in msg:
                        llm_ok = False
                    mk = {"valid": False, "host": "", "guest": "", "reason": msg[:160]}
                    _LOG.warning("audiobook podcast marker identify error: %s", msg[:200])
            if mk.get("valid"):
                pairs, summ = _ps.assign(ch_text, mk["host"], mk["guest"], default_speaker="A")
                base = [{"speaker": p["speaker"], "text": p["text"]} for p in pairs]
                marker_report.append({"idx": ch["idx"], "found": True,
                                      "host": mk["host"], "guest": mk["guest"],
                                      "hits": summ["marker_hits"], "turns": summ["turns"]})
            else:
                base = [{"speaker": "A", "text": s} for s in sents_raw]
                marker_report.append({"idx": ch["idx"], "found": False,
                                      "reason": (mk.get("reason") or "未识别到说话人标识")[:160]})
            if emo_mode == "auto" and llm_ok:
                wins = list(_windows(base, PODCAST_EMOTION_WINDOW_CHARS))
                nwin = len(wins)
                lead = 1.0 / (nwin + 1) if nwin else 1.0
                if nwin:
                    _emit_progress((done_chars + ch_len * lead) / total_chars,
                                   "第 %d/%d 章 · 情绪标注 0/%d 批" % (ci, chapters_n, nwin))
                for wi, win in enumerate(wins, start=1):
                    if stop_event is not None and stop_event.is_set():
                        raise RuntimeError("已停止")
                    _emit_progress(
                        (done_chars + ch_len * (lead + (1.0 - lead) * (wi - 1) / nwin)) / total_chars,
                        "第 %d/%d 章 · 正在标注第 %d/%d 批" % (ci, chapters_n, wi, nwin))
                    try:
                        tags = _emotion_window_retry(win, stop_event)
                        for it, tg in zip(win, tags):
                            sents.append({"speaker": it["speaker"], "text": it["text"],
                                          "emotion": tg["emotion"], "prosody": tg["prosody"],
                                          "strength": tg.get("strength") or ""})
                    except Exception as exc:  # noqa: BLE001
                        msg = str(exc)
                        degraded = True
                        reasons.append("第%d章情绪标注降级: %s" % (ch["idx"], msg[:120]))
                        if "未启用" in msg or "未返回" in msg:
                            llm_ok = False
                        for it in win:
                            sents.append({"speaker": it["speaker"], "text": it["text"],
                                          "emotion": unified, "prosody": []})
                    _emit_progress(
                        (done_chars + ch_len * (lead + (1.0 - lead) * wi / nwin)) / total_chars,
                        "第 %d/%d 章 · 已标注 %d/%d 批" % (ci, chapters_n, wi, nwin))
            else:
                if emo_mode == "auto" and not emo_llm_warned:
                    emo_llm_warned = True
                    degraded = True
                    reasons.append("对话模型不可用，情绪未逐句标注（已用统一情绪）")
                for it in base:
                    sents.append({"speaker": it["speaker"], "text": it["text"],
                                  "emotion": unified, "prosody": []})
        else:
            use_llm = (emo_mode == "auto" or multi)
            if use_llm and llm_ok:
                if multi:
                    items: List[dict] = []
                    for s, brk in sents_pairs:
                        segs = split_quote_segments(s) or [(s, False)]
                        for k_seg, (seg, is_dialog) in enumerate(segs):
                            seg_brk = brk if k_seg == len(segs) - 1 else "none"
                            it: Dict[str, Any] = {"text": seg, "dialogue": is_dialog,
                                                  "break_after": seg_brk}
                            if is_dialog:
                                leads = [x for x, d in segs[:k_seg] if not d]
                                trails = [x for x, d in segs[k_seg + 1:] if not d]
                                if leads:
                                    it["lead"] = " ".join(leads)
                                if trails:
                                    it["trail"] = " ".join(trails)
                            items.append(it)
                    # 独立对白借下句旁白作归属线索
                    for m_it, it in enumerate(items):
                        if (it.get("dialogue") is True
                                and not it.get("lead") and not it.get("trail")
                                and m_it + 1 < len(items)
                                and items[m_it + 1].get("dialogue") is False):
                            it["after"] = items[m_it + 1]["text"][:40]
                else:
                    items = [{"text": s, "break_after": brk} for s, brk in sents_pairs]
                wins = list(_windows(items, 500))
                nwin = len(wins)
                prev_ctx: List[dict] = []
                for wi, win in enumerate(wins, start=1):
                    if stop_event is not None and stop_event.is_set():
                        raise RuntimeError("已停止")
                    _emit_progress(
                        (done_chars + ch_len * (wi - 1) / nwin) / total_chars,
                        "第 %d/%d 章 · 正在标注第 %d/%d 批" % (ci, chapters_n, wi, nwin))
                    known_list = [sp for sp, _cnt in sorted(
                        known_spk_counts.items(), key=lambda kv: (-kv[1], kv[0]))]
                    try:
                        assigned = _assign_audiobook_window_retry(
                            win, multi_voice=multi, prev_ctx=prev_ctx,
                            known_speakers=known_list, stop_event=stop_event)
                        win_recs: List[dict] = []
                        for it, a in zip(win, assigned):
                            rec = dict(a, text=it["text"])
                            if it.get("break_after"):
                                rec["break_after"] = it["break_after"]
                            if multi and it.get("dialogue") is False:
                                rec["speaker"] = "narrator"
                            elif multi and rec["speaker"] != "narrator":
                                spk_n = rec["speaker"]
                                known_spk_counts[spk_n] = known_spk_counts.get(spk_n, 0) + 1
                            sents.append(rec)
                            win_recs.append(rec)
                        prev_ctx = win_recs[-3:]
                    except Exception as exc:  # noqa: BLE001
                        msg = str(exc)
                        degraded = True
                        reasons.append("第%d章配音脚本降级: %s" % (ch["idx"], msg[:120]))
                        if "未启用" in msg or "未返回" in msg:
                            llm_ok = False
                        win_recs = []
                        for it in win:
                            rec = {"speaker": "narrator", "emotion": unified,
                                   "prosody": [], "text": it["text"]}
                            if it.get("break_after"):
                                rec["break_after"] = it["break_after"]
                            sents.append(rec)
                            win_recs.append(rec)
                        prev_ctx = win_recs[-3:]
                    _emit_progress(
                        (done_chars + ch_len * wi / nwin) / total_chars,
                        "第 %d/%d 章 · 已标注 %d/%d 批" % (ci, chapters_n, wi, nwin))
                if multi and sents:
                    _postprocess_audiobook_dialogues(sents, items)
                    _fix_vocative_self_attribution(sents, items)
            else:
                for s, brk in sents_pairs:
                    sents.append({"speaker": "narrator", "emotion": unified,
                                  "prosody": [], "text": s, "break_after": brk})

        if sents:
            for s in sents:
                if s.get("emotion") not in EMOTIONS:
                    s["emotion"] = unified
                st = s.get("strength")
                if isinstance(st, str) and st.strip().lower() in STRENGTH_CHOICES:
                    s["strength"] = st.strip().lower()
                else:
                    s.pop("strength", None)
                pros = [p for p in (s.get("prosody") or []) if p in SENTENCE_PROSODIES][:2]
                if scenario != "podcast" and (s.get("speaker") or "narrator") == "narrator":
                    # 旁白仅感叹句保留 strong，并收敛极端倍速
                    if s.get("strength") == "strong" and "！" not in str(s.get("text") or "") and "!" not in str(s.get("text") or ""):
                        s["strength"] = "normal"
                    pros = [
                        ("speed_fast" if p == "speed_very_fast"
                         else ("speed_slow" if p == "speed_very_slow" else p))
                        for p in pros
                    ]
                    pros = list(dict.fromkeys(pros))[:2]
                s["prosody"] = pros
                if not s.get("speaker"):
                    s["speaker"] = "narrator" if scenario != "podcast" else "A"
                s["speaker"] = "A" if (scenario == "podcast" and s["speaker"] not in ("A", "B")) else s["speaker"]

            script_chapters.append({"idx": ch["idx"], "title": ch.get("title") or "",
                                    "sentences": sents})
        done_chars += ch_len
        _emit_progress(done_chars / total_chars,
                       "第 %d/%d 章完成" % (ci, chapters_n))

    if not script_chapters:
        raise ValueError("没有可合成的文本")
    _emit_progress(0.99, "正在整理角色与音色映射…")

    speakers: List[str] = []
    for ch in script_chapters:
        for s in ch["sentences"]:
            if s["speaker"] not in speakers:
                speakers.append(s["speaker"])
    voice_map, cast = _resolve_voice_map(speakers, script_chapters, params, scenario, stop_event)
    if cast.get("mode") == "rotation":
        degraded = True
        reasons.append((cast.get("notes") or ["角色画像失败，已退回顺序轮转"])[0])
    for ch in script_chapters:
        for i, s in enumerate(ch["sentences"]):
            s["i"] = i
            s["voice"] = voice_map[s["speaker"]]["voice"]
            if s.get("emotion") not in EMOTIONS:
                s["emotion"] = voice_map[s["speaker"]]["emotion"]

    if scenario == "podcast":
        mode = "llm" if (not degraded and llm_ok and emo_mode == "auto") else "unified"
    else:
        mode = "llm" if (not degraded and llm_ok and (emo_mode == "auto" or multi)) else "unified"
    script = {
        "version": 1,
        "scenario": scenario,
        "mode": mode,
        "chapters": script_chapters,
        "voices": voice_map,
        "speakers": speakers,
        "cast": cast,
    }
    if scenario == "podcast":
        actual_chars = sum(len(s.get("text") or "")
                           for ch in script_chapters
                           for s in ch.get("sentences") or [])
        tm = int(params.get("target_minutes") or 0)
        target = {
            "minutes": tm,
            "actual_chars": actual_chars,
            "actual_minutes": round(actual_chars / 250.0, 1),
        }
        if tm > 0:
            target_chars = tm * 250
            target["target_chars"] = target_chars
            target["deviation_pct"] = round(
                (actual_chars - target_chars) * 100.0 / target_chars, 1)
        script["target"] = target
        script["markers"] = marker_report
        notes: List[str] = []
        if any(not m.get("found") for m in marker_report):
            notes.append("未在稿子里识别到主持人/嘉宾的说话人标识，整篇已按主持人 A 朗读；"
                         "如需双人对话，请在每段开头加上如“主持人：”“嘉宾：”的标识。")
        if tm > 0:
            notes.append("现在按原文朗读、不再改写篇幅，目标时长不再生效。")
        if notes:
            script["notice"] = " ".join(notes)
    if degraded:
        script["degraded"] = True
        script["degrade_reason"] = "; ".join(reasons)[:500]
    return script, degraded, reasons


def _script_summary(script: dict) -> dict:
    sents = [s for ch in script.get("chapters", []) for s in ch.get("sentences", [])]
    emo_dist: Dict[str, int] = {}
    spk_count: Dict[str, int] = {}
    for s in sents:
        emo_dist[s.get("emotion") or DEFAULT_EMOTION] = emo_dist.get(s.get("emotion") or DEFAULT_EMOTION, 0) + 1
        spk_count[s.get("speaker") or "narrator"] = spk_count.get(s.get("speaker") or "narrator", 0) + 1
    out = {
        "sentences": len(sents),
        "chars": sum(len(s.get("text") or "") for s in sents),
        "emotions": emo_dist,
        "speakers": spk_count,
    }
    if script.get("target"):
        out["target"] = script["target"]
    return out


def _normalize_params(raw: Optional[dict]) -> dict:
    p = dict(DEFAULT_PARAMS)
    for k, v in (raw or {}).items():
        if k in p and v is not None:
            p[k] = v
    valid = _valid_voice_ids()
    if p["narrator_voice"] not in valid:
        p["narrator_voice"] = _fallback_default_voice(valid)
    if p["host_a_voice"] not in valid:
        p["host_a_voice"] = _fallback_default_voice(valid)
    if p["host_b_voice"] not in valid:
        p["host_b_voice"] = _host_fallback(valid, p["host_a_voice"])
    if p["emotion_mode"] not in ("auto", "unified", "manual"):
        p["emotion_mode"] = "auto"
    if p["unified_emotion"] not in EMOTIONS:
        p["unified_emotion"] = DEFAULT_EMOTION
    if p["expressiveness"] not in EXPRESSIVENESS_PROSODY:
        p["expressiveness"] = "auto"
    if p["granularity"] not in ("run", "sentence"):
        p["granularity"] = "run"
    try:
        p["run_max_chars"] = max(80, min(900, int(p["run_max_chars"])))
    except (TypeError, ValueError):
        p["run_max_chars"] = RUN_MAX_CHARS_DEFAULT
    try:
        p["target_minutes"] = max(0, int(p.get("target_minutes") or 0))
    except (TypeError, ValueError):
        p["target_minutes"] = 0
    p["multi_voice"] = bool(p.get("multi_voice"))
    p["narrator_auto"] = bool(p.get("narrator_auto"))
    return p


def _new_job_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


TITLE_MAX_CHARS = 60


def _clean_title(raw: Any) -> str:
    """规范化作品标题：折叠空白、去首尾空白、限长。"""
    s = re.sub(r"\s+", " ", str(raw or "")).strip()
    return s[:TITLE_MAX_CHARS].strip()


def _export_script_filename(job: dict) -> str:
    """导出分析结果的文件名：有标题用「标题-script.json」，否则沿用 job_id 兜底。"""
    title = _clean_title(job.get("title"))
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", title).strip(" ._")
    if safe:
        return "%s-script.json" % safe
    return "audiobook-script-%s.json" % job.get("id", "")


def create_job(payload: dict, owner: str = "") -> dict:
    owner = owner or payload.get("owner") or "default"
    scenario = payload.get("scenario") or "audiobook"
    if scenario == "dubbing":
        raise ValueError("影视配音任务请使用 /api/audiobook/dubbing/jobs 创建")
    if scenario not in ("audiobook", "podcast"):
        raise ValueError("scenario 必须是 audiobook 或 podcast（影视配音请用 /dubbing/jobs）")
    text = payload.get("text")
    upload_id = payload.get("upload_id")
    if (not text) and upload_id:
        if not re.match(r"^[A-Za-z0-9_-]{4,64}$", str(upload_id)):
            raise ValueError("upload_id 非法")
        up = _uploads_root() / (upload_id + ".txt")
        if not up.is_file():
            raise ValueError("上传文件不存在或已过期")
        text = up.read_text(encoding="utf-8", errors="replace")
    text = normalize_text(str(text or ""))
    if not text:
        raise ValueError("文本为空")
    if len(text) > 2_000_000:
        raise ValueError("文本过大（上限 200 万字符）")
    if scenario == "podcast":
        # 播客全文作为一章：split_chapters 的定长兜底会把行首标识挪到句中，跨章还会错分说话人。
        chapters = [{"idx": 1, "title": "第1部分", "text": text}]
    else:
        chapters = split_chapters(text)
    title = _clean_title(payload.get("title"))
    job_id = _new_job_id()
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    params = _normalize_params(payload.get("params") if isinstance(payload.get("params"), dict) else payload)
    job = {
        "id": job_id,
        "created": time.time(),
        "updated": time.time(),
        "owner": owner,
        "title": title,
        "scenario": scenario,
        "params": params,
        "status": "created",
        "error": "",
        "degraded": False,
        "degrade_reason": "",
        "chars": len(text),
        "chapters": [{"idx": c["idx"], "title": c["title"], "chars": len(c["text"])}
                     for c in chapters],
        "progress": {"total_runs": 0, "done_runs": 0, "failed_runs": 0, "current": ""},
        "files": [],
        "license_note": _LICENSE_NOTE,
    }
    _save_json(d / "source.json", {"chapters": chapters})
    _save_json(d / "job.json", job)
    return _job_public(job)


def _job_public(job: dict) -> dict:
    out = dict(job)
    return out


def list_jobs() -> List[dict]:
    _recover_jobs()
    out: List[dict] = []
    root = _jobs_root()
    for d in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        if not d.is_dir():
            continue
        job = _read_json(d / "job.json")
        if not job:
            continue
        try:
            rs = job.get("report_summary") or {}
            ss = job.get("script_summary") or {}
            dur = float(rs.get("total_duration_sec") or 0.0) if isinstance(rs, dict) else 0.0
            if dur <= 0:
                files = [f for f in (job.get("files") or []) if isinstance(f, dict)]
                chap = [f for f in files if str(f.get("kind") or "chapter") == "chapter"]
                use = chap or files
                dur = sum(float(f.get("duration_sec") or 0.0) for f in use) if use else 0.0
            sentences = int(ss.get("sentences") or 0) if isinstance(ss, dict) else 0
        except Exception:  # noqa: BLE001
            dur, sentences = 0.0, 0
        out.append({
            "id": job.get("id"),
            "created": job.get("created"),
            "updated": job.get("updated"),
            "title": job.get("title") or "",
            "scenario": job.get("scenario"),
            "status": job.get("status"),
            "chars": job.get("chars"),
            "degraded": bool(job.get("degraded")),
            "progress": job.get("progress") or {},
            "error": job.get("error") or "",
            "duration_sec": round(dur, 2),
            "sentences": sentences,
        })
    return out


def get_job(job_id: str) -> dict:
    _recover_jobs()
    job = _load_job(job_id)
    job["eta_sec"] = _eta_sec(job)
    job["elapsed_sec"] = _elapsed_sec(job)
    return job


def _abort_active_tts(job_id: str) -> None:
    """尽力中止本卡正在飞的那一轮 TTS（只停 owner=audiobook 的）。"""
    with _JOBS_LOCK:
        active = _ACTIVE_SESS.get(job_id)
    try:
        if active is not None:
            try:
                active.stop(owner=TTS_OWNER)
            except Exception:  # noqa: BLE001
                pass
        from app.core.audio import tts_bridge
        for s in tts_bridge.tts_sessions() or []:
            if s is active:
                continue
            try:
                s.stop(owner=TTS_OWNER)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass


def delete_job(job_id: str) -> bool:
    d = _job_dir(job_id)
    existed = d.is_dir()
    with _JOBS_LOCK:
        _DELETED.add(job_id)
    _abort_active_tts(job_id)
    _stop_job_thread(job_id)
    shutil.rmtree(d, ignore_errors=True)
    t = _THREADS.get(job_id)
    if t is not None and t.is_alive():
        # 线程仍卡在在飞的推理里：醒来后看 _DELETED 不再写盘；再清一次兜住窄竞态。
        time.sleep(0.15)
        shutil.rmtree(d, ignore_errors=True)
    with _JOBS_LOCK:
        _STOP.pop(job_id, None)
        _ACTIVE_SESS.pop(job_id, None)
    return existed


def _recover_jobs() -> None:
    """服务重启后把悬空的中间态任务标成 stopped（可继续）。"""
    global _RECOVERED
    if _RECOVERED:
        return
    with _JOBS_LOCK:
        if _RECOVERED:
            return
        try:
            root = _jobs_root()
            for d in root.iterdir():
                if not d.is_dir():
                    continue
                job = _read_json(d / "job.json")
                if not job:
                    continue
                if job.get("status") in _TRANSIENT_STATUSES:
                    tid = job.get("id")
                    t = _THREADS.get(tid)
                    if t is None or not t.is_alive():
                        job["status"] = "stopped"
                        job["error"] = job.get("error") or "服务重启中断，可点击「继续合成」续跑"
                        job["updated"] = time.time()
                        _save_json(d / "job.json", job)
        except OSError:
            pass
        _RECOVERED = True


def _eta_sec(job: dict) -> float:
    status = job.get("status")
    if status == "synthesizing":
        prog = job.get("progress") or {}
        done = int(prog.get("done_runs") or 0)
        total = int(prog.get("total_runs") or 0)
        t0 = float(job.get("synth_started") or 0)
        if done > 0 and total > done and t0 > 0:
            per = (time.time() - t0) / done
            return max(0.0, per * (total - done))
    if status == "analyzing":
        prog = job.get("progress") or {}
        pct = float(prog.get("analyze_pct") or 0)
        t0 = float(job.get("analyze_started") or 0)
        if pct >= 2 and pct < 100 and t0 > 0:
            elapsed = max(0.0, time.time() - t0)
            return max(0.0, elapsed * (100.0 - pct) / pct)
    return 0.0


def _elapsed_sec(job: dict) -> float:
    if job.get("status") == "analyzing":
        t0 = float(job.get("analyze_started") or job.get("created") or 0)
        return max(0.0, time.time() - t0) if t0 else 0.0
    t0 = float(job.get("synth_started") or job.get("created") or 0)
    if job.get("status") in ("synthesizing", "merging"):
        return max(0.0, time.time() - t0)
    t1 = float(job.get("updated") or 0)
    return max(0.0, t1 - t0) if t0 else 0.0


def _thread_alive(job_id: str) -> bool:
    t = _THREADS.get(job_id)
    return bool(t and t.is_alive())


def _start_thread(job_id: str, target, name: str) -> bool:
    with _JOBS_LOCK:
        if _thread_alive(job_id):
            return False
        ev = threading.Event()
        _STOP[job_id] = ev

        def _runner(_jid=job_id, _ev=ev, _target=target):
            try:
                _target(_jid, _ev)
            finally:
                with _JOBS_LOCK:
                    _ACTIVE_SESS.pop(_jid, None)

        t = threading.Thread(target=_runner, name=name, daemon=True)
        _THREADS[job_id] = t
        t.start()
        return True


def _stop_job_thread(job_id: str) -> None:
    ev = _STOP.get(job_id)
    if ev is not None:
        ev.set()
    t = _THREADS.get(job_id)
    if t is not None and t.is_alive():
        t.join(timeout=2.0)


def start_analysis(job_id: str) -> dict:
    job = _load_job(job_id)
    _require_not_dubbing(job, "分析脚本")
    if _thread_alive(job_id):
        raise RuntimeError("任务正在运行中")
    if job.get("status") in ("synthesizing", "merging"):
        raise RuntimeError("任务正在合成中，不能重新分析")
    prev_status = job.get("status") or "created"
    prev_error = job.get("error") or ""
    prev_progress = job.get("progress") or {}
    prev_started = job.get("analyze_started")
    _update_job(job_id, status="analyzing", error="", analyze_started=time.time(),
                progress={"total_runs": 0, "done_runs": 0, "failed_runs": 0,
                          "analyze_pct": 0, "current": "准备分析脚本…"})
    if not _start_thread(job_id, _analyze_worker, "ab-analyze-" + job_id):
        _update_job(job_id, status=prev_status, error=prev_error,
                    progress=prev_progress, analyze_started=prev_started)
        raise RuntimeError("任务正在运行中")
    return {"ok": True, "job_id": job_id}


def _analyze_worker(job_id: str, stop_event: threading.Event) -> None:
    try:
        job = _load_job(job_id)

        def _on_progress(info: dict) -> None:
            _update_job(job_id, progress={
                "total_runs": 0, "done_runs": 0, "failed_runs": 0,
                "analyze_pct": int(info.get("analyze_pct") or 0),
                "current": str(info.get("current") or ""),
            })

        _THREAD_MODELS.llm_model_id = str(
            (job.get("params") or {}).get("llm_model_id") or ""
        ).strip()
        try:
            script, degraded, reasons = _build_script(job, stop_event, on_progress=_on_progress)
        finally:
            _THREAD_MODELS.llm_model_id = ""
        if _is_deleted(job_id):
            return
        # 重新分析后脚本变了：旧音频缓存/成品全部失效，避免复用到旧 run
        _clear_checkpoints(job_id)
        _save_json(_job_dir(job_id) / "script.json", script)
        _update_job(
            job_id,
            status="script_ready",
            degraded=bool(degraded),
            degrade_reason="; ".join(reasons)[:500],
            script_summary=_script_summary(script),
            files=[],
            report_summary={},
            progress={"total_runs": 0, "done_runs": 0, "failed_runs": 0, "current": ""},
            error="",
        )
    except Exception as exc:  # noqa: BLE001
        if stop_event.is_set():
            try:
                prog = dict((_load_job(job_id).get("progress") or {}))
            except Exception:  # noqa: BLE001
                prog = {}
            prog["current"] = "已停止"
            _update_job(job_id, status="stopped", error="", progress=prog)
        else:
            _LOG.exception("audiobook analyze failed: %s", job_id)
            _update_job(job_id, status="failed",
                        error="%s: %s" % (type(exc).__name__, exc))


def get_script(job_id: str) -> dict:
    job = _load_job(job_id)
    script = _read_json(_job_dir(job_id) / "script.json")
    if not script:
        raise KeyError("脚本尚未生成")
    script["voices"] = script.get("voices") or {}
    exp_mode = (job.get("params") or {}).get("expressiveness") or "auto"
    script["expressiveness"] = exp_mode
    # 每句实际生效的 prompt 标签（不落盘，供分句面板展示）
    for ch in script.get("chapters", []):
        sents = ch.get("sentences") or []
        for s, plan in zip(sents, _sentence_tag_plan(sents, exp_mode)):
            s["effective"] = {
                "emotion": plan["emotion"],
                "expressive": plan["expressive"],
                "auto_expressive": plan["auto_expressive"],
                "prosody": plan["prosody"],
                "tags": _plan_tags(plan),
            }
    return script


def update_voices(job_id: str, payload: dict) -> dict:
    if _thread_alive(job_id):
        raise RuntimeError("任务正在运行中，不能修改音色映射")
    job = _load_job(job_id)
    _require_not_dubbing(job, "修改音色映射")
    if job.get("status") in ("synthesizing", "merging"):
        raise RuntimeError("任务正在合成中，不能修改音色映射")
    script = _read_json(_job_dir(job_id) / "script.json")
    if not script:
        raise KeyError("脚本尚未生成")
    incoming = payload.get("voices") if isinstance(payload.get("voices"), dict) else payload
    if not isinstance(incoming, dict):
        raise ValueError("voices 必须是对象")
    valid = _valid_voice_ids()
    voices = script.get("voices") or {}
    # 只有「默认情绪本身被改动」才覆写该角色全部句子。
    prev_emotion = {spk: (voices.get(spk) or {}).get("emotion") for spk in incoming}
    changed_emotion = set()
    for spk, cfg in incoming.items():
        if not isinstance(cfg, dict):
            continue
        cur = dict(voices.get(spk) or {})
        v = cfg.get("voice")
        if isinstance(v, str) and v in valid:
            if v != cur.get("voice"):
                # 人工改动：标记 manual，重新分析时不被自动重算覆盖
                cur["source"] = "manual"
            cur["voice"] = v
        e = cfg.get("emotion")
        if isinstance(e, str) and e in EMOTIONS:
            if e != prev_emotion.get(spk):
                changed_emotion.add(spk)
            cur["emotion"] = e
        if cur:
            voices[spk] = cur
    narrator_cfg = voices.get("narrator") or {}
    fallback_voice = narrator_cfg.get("voice") or _fallback_default_voice(valid)
    fallback_emo = narrator_cfg.get("emotion") or DEFAULT_EMOTION
    for ch in script.get("chapters", []):
        for s in ch.get("sentences", []):
            spk = s.get("speaker") or "narrator"
            cfg = voices.get(spk)
            if cfg is None:
                cfg = {"voice": fallback_voice if spk != "A" and spk != "B" else (
                    voices.get(spk, {}).get("voice") or fallback_voice),
                    "emotion": fallback_emo, "source": "fallback"}
                voices[spk] = cfg
            s["voice"] = cfg.get("voice") or fallback_voice
            if spk in changed_emotion:
                s["emotion"] = cfg.get("emotion") or DEFAULT_EMOTION
    script["voices"] = voices
    _save_json(_job_dir(job_id) / "script.json", script)
    _clear_checkpoints(job_id)
    summary = _script_summary(script)
    # 音频已清空：回到「脚本就绪」，避免前端留着失效的下载链接。
    _update_job(
        job_id,
        status="script_ready",
        script_summary=summary,
        files=[],
        report_summary={},
        progress={"total_runs": 0, "done_runs": 0, "failed_runs": 0, "current": ""},
        error="",
    )
    return {"ok": True, "script_summary": summary, "voices": voices}


SCRIPT_EXPORT_KIND = "audiobook-script"
SCRIPT_EXPORT_VERSION = 1
_SCENARIO_LABELS = {"audiobook": "有声书", "podcast": "播客", "dubbing": "影视配音"}


def _require_not_dubbing(job: dict, what: str) -> None:
    """影视配音任务走 /dubbing 接口，禁走有声书/播客链路。"""
    if (job or {}).get("scenario") == "dubbing":
        raise RuntimeError("影视配音任务不支持「%s」，请使用配音场景接口" % what)
_EXPORT_VOICE_KEYS = ("alts", "profile", "evidence", "score", "reused", "reuse_conflict")


def _clip_text(s: Any, n: int = 24) -> str:
    t = str(s or "").replace("\n", " ")
    return t if len(t) <= n else (t[:n] + "…")


def export_script(job_id: str) -> dict:
    """导出分析结果：分句（说话人/文本）、角色映射（音色/默认情绪）、每句情绪/强弱/韵律。"""
    job = _load_job(job_id)
    _require_not_dubbing(job, "导出分析结果")
    script = _read_json(_job_dir(job_id) / "script.json")
    if not script:
        raise KeyError("脚本尚未生成")
    voices_out: Dict[str, dict] = {}
    for spk, cfg in (script.get("voices") or {}).items():
        if not isinstance(cfg, dict):
            continue
        rec: Dict[str, Any] = {"voice": cfg.get("voice") or "",
                               "emotion": cfg.get("emotion") or DEFAULT_EMOTION}
        for k in ("source",) + _EXPORT_VOICE_KEYS:
            if k in cfg:
                rec[k] = cfg[k]
        voices_out[spk] = rec
    chapters_out: List[dict] = []
    for ch in script.get("chapters") or []:
        sents_out: List[dict] = []
        for pos, s in enumerate(ch.get("sentences") or []):
            rec = {"i": s.get("i", pos),
                   "speaker": s.get("speaker") or "narrator",
                   "text": s.get("text") or "",
                   "emotion": s.get("emotion") or DEFAULT_EMOTION}
            st = str(s.get("strength") or "").strip().lower()
            if st:
                rec["strength"] = st
            exp = str(s.get("expressive") or "").strip()
            if exp:
                rec["expressive"] = exp
            pros = [p for p in (s.get("prosody") or []) if p in SENTENCE_PROSODIES]
            if pros:
                rec["prosody"] = pros
            brk = str(s.get("break_after") or "").strip()
            if brk in ("para", "sent", "none"):
                rec["break_after"] = brk
            sents_out.append(rec)
        chapters_out.append({"idx": ch.get("idx"), "title": ch.get("title") or "",
                             "sentences": sents_out})
    payload = {
        "kind": SCRIPT_EXPORT_KIND,
        "version": SCRIPT_EXPORT_VERSION,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "job_id": job_id,
        "scenario": job.get("scenario") or script.get("scenario") or "audiobook",
        "title": job.get("title") or "",
        "voices": voices_out,
        "cast": script.get("cast") or {},
        "chapters": chapters_out,
    }
    return {"ok": True, "filename": _export_script_filename(job), "export": payload}


def import_script(job_id: str, payload: dict) -> dict:
    """导入分析结果（仅已分析的任务）：整份校验通过才应用，任何一处对不上都不改动现有脚本。"""
    if _thread_alive(job_id):
        raise RuntimeError("任务正在运行中，不能导入分析结果")
    job = _load_job(job_id)
    _require_not_dubbing(job, "导入分析结果")
    if job.get("status") in ("analyzing", "synthesizing", "merging"):
        raise RuntimeError("任务正在分析或合成中，不能导入分析结果")
    script = _read_json(_job_dir(job_id) / "script.json")
    if not script:
        raise KeyError("脚本尚未生成，请先分析脚本再导入")
    data = (payload.get("export")
            if isinstance(payload, dict) and isinstance(payload.get("export"), dict)
            else payload)
    if not isinstance(data, dict):
        raise ValueError("导入内容必须是 JSON 对象")
    kind = data.get("kind")
    if kind and kind != SCRIPT_EXPORT_KIND:
        raise ValueError("不是分析结果文件（kind=%r）" % (kind,))
    if data.get("version") != SCRIPT_EXPORT_VERSION:
        raise ValueError("导入文件版本不支持：%r（当前只支持 %d）" % (
            data.get("version"), SCRIPT_EXPORT_VERSION))
    job_scenario = job.get("scenario") or "audiobook"
    file_scenario = data.get("scenario")
    if file_scenario and file_scenario != job_scenario:
        raise ValueError("场景不一致：导入文件是%s，当前任务是%s" % (
            _SCENARIO_LABELS.get(str(file_scenario), str(file_scenario)),
            _SCENARIO_LABELS.get(job_scenario, job_scenario)))
    cur_chapters = script.get("chapters") or []
    exp_chapters = data.get("chapters")
    if not isinstance(exp_chapters, list) or not exp_chapters:
        raise ValueError("导入文件缺少 chapters")
    if len(exp_chapters) != len(cur_chapters):
        raise ValueError("章节数不一致：导入文件 %d 章，当前任务 %d 章" % (
            len(exp_chapters), len(cur_chapters)))
    valid = _valid_voice_ids()
    raw_voices = data.get("voices")
    if not isinstance(raw_voices, dict) or not raw_voices:
        raise ValueError("导入文件缺少 voices（角色映射）")
    voices_in: Dict[str, dict] = {}
    for spk, cfg in raw_voices.items():
        if not isinstance(cfg, dict):
            raise ValueError("角色 %s 的映射格式不对（应为对象）" % spk)
        v = cfg.get("voice")
        if not isinstance(v, str) or v not in valid:
            raise ValueError("角色 %s 的音色无效：%r" % (spk, v))
        e = cfg.get("emotion")
        if e is not None and e != "" and e not in EMOTIONS:
            raise ValueError("角色 %s 的默认情绪无效：%r" % (spk, e))
        voices_in[str(spk)] = {"voice": v, "emotion": e if e in EMOTIONS else "", "raw": cfg}
    cur_by_idx = {ch.get("idx"): ch for ch in cur_chapters if isinstance(ch, dict)}
    updates: List[Tuple[dict, dict]] = []
    for pos, ech in enumerate(exp_chapters):
        if not isinstance(ech, dict):
            raise ValueError("第 %d 个章节格式不对" % (pos + 1))
        idx = ech.get("idx")
        cch = cur_by_idx.get(idx) if idx is not None else cur_chapters[pos]
        if cch is None:
            raise ValueError("导入文件的章节 idx=%r 在当前任务中不存在" % (idx,))
        ch_no = idx if idx is not None else (pos + 1)
        esents = ech.get("sentences")
        if not isinstance(esents, list):
            raise ValueError("第 %s 章缺少 sentences" % (ch_no,))
        csents = cch.get("sentences") or []
        if len(esents) != len(csents):
            raise ValueError("第 %s 章句子数不一致：导入文件 %d 句，当前任务 %d 句" % (
                ch_no, len(esents), len(csents)))
        for k, (es, cs) in enumerate(zip(esents, csents)):
            if not isinstance(es, dict):
                raise ValueError("第 %s 章第 %d 句格式不对" % (ch_no, k + 1))
            et, ct = es.get("text") or "", cs.get("text") or ""
            if et != ct:
                raise ValueError("第 %s 章第 %d 句文本不一致：导入文件「%s」≠ 当前任务「%s」" % (
                    ch_no, k + 1, _clip_text(et), _clip_text(ct)))
            emo = es.get("emotion")
            if emo not in EMOTIONS:
                raise ValueError("第 %s 章第 %d 句情绪无效：%r" % (ch_no, k + 1, emo))
            st = es.get("strength")
            st = str(st).strip().lower() if isinstance(st, str) else ""
            if st and st not in STRENGTH_CHOICES:
                raise ValueError("第 %s 章第 %d 句强弱无效：%r" % (ch_no, k + 1, es.get("strength")))
            exp = es.get("expressive")
            exp = str(exp).strip() if isinstance(exp, str) else ""
            if exp and exp not in ("none",) + EXPRESSIVE_TAGS:
                raise ValueError("第 %s 章第 %d 句强弱档无效：%r" % (ch_no, k + 1, es.get("expressive")))
            pros = es.get("prosody")
            if pros is None:
                pros = []
            if not isinstance(pros, list):
                raise ValueError("第 %s 章第 %d 句 prosody 必须是数组" % (ch_no, k + 1))
            bad_pros = [x for x in pros if x not in SENTENCE_PROSODIES]
            if bad_pros:
                raise ValueError("第 %s 章第 %d 句韵律标签无效：%s" % (
                    ch_no, k + 1, "、".join(map(str, bad_pros))))
            spk = es.get("speaker")
            if not isinstance(spk, str) or not spk:
                raise ValueError("第 %s 章第 %d 句缺少 speaker" % (ch_no, k + 1))
            if spk not in voices_in:
                raise ValueError("第 %s 章第 %d 句的说话人 %s 不在角色映射里" % (ch_no, k + 1, spk))
            updates.append((cs, {"speaker": spk, "emotion": emo, "strength": st,
                                 "expressive": exp, "prosody": list(pros)[:2]}))
    # 全部校验通过，才写入角色映射与句子（先校验后应用，失败时脚本保持原样）
    prev_voices = script.get("voices") or {}
    voices: Dict[str, dict] = {}
    for spk, info in voices_in.items():
        cur = dict(prev_voices.get(spk) or {})
        for key in _EXPORT_VOICE_KEYS:
            if key not in cur and key in info["raw"]:
                cur[key] = info["raw"][key]
        changed = cur.get("voice") != info["voice"]
        cur["voice"] = info["voice"]
        if changed or not cur.get("source"):
            cur["source"] = "manual"
        if info["emotion"]:
            cur["emotion"] = info["emotion"]
        elif not cur.get("emotion"):
            cur["emotion"] = DEFAULT_EMOTION
        voices[spk] = cur
    for cs, up in updates:
        cs["speaker"] = up["speaker"]
        cs["emotion"] = up["emotion"]
        cs["prosody"] = up["prosody"]
        if up["strength"]:
            cs["strength"] = up["strength"]
        else:
            cs.pop("strength", None)
        if up["expressive"]:
            cs["expressive"] = up["expressive"]
        else:
            cs.pop("expressive", None)
        if up.get("break_after"):
            cs["break_after"] = up["break_after"]
        cs["voice"] = voices[up["speaker"]]["voice"]
    script["voices"] = voices
    _save_json(_job_dir(job_id) / "script.json", script)
    _clear_checkpoints(job_id)
    summary = _script_summary(script)
    _update_job(
        job_id,
        status="script_ready",
        script_summary=summary,
        files=[],
        report_summary={},
        progress={"total_runs": 0, "done_runs": 0, "failed_runs": 0, "current": ""},
        error="",
    )
    return {"ok": True,
            "applied": {"chapters": len(exp_chapters), "sentences": len(updates),
                        "speakers": len(voices)},
            "script_summary": summary, "voices": voices}


def import_script_job(payload: dict, owner: str = "") -> dict:
    """没有任务时导入「导出分析结果」JSON：直接创建 script_ready 任务（不重新分析）。"""
    data = payload.get("export") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ValueError("导入内容必须是 JSON 对象")
    kind = data.get("kind")
    if kind and kind != SCRIPT_EXPORT_KIND:
        raise ValueError("不是分析结果文件（kind=%r）" % (kind,))
    if data.get("version") != SCRIPT_EXPORT_VERSION:
        raise ValueError("导入文件版本不支持：%r（当前只支持 %d）" % (
            data.get("version"), SCRIPT_EXPORT_VERSION))
    scenario = str(data.get("scenario") or payload.get("scenario") or "audiobook")
    if scenario not in ("audiobook", "podcast"):
        raise ValueError("导入文件的场景不支持：%r（仅支持有声书 / 播客）" % (scenario,))
    exp_chapters = data.get("chapters")
    if not isinstance(exp_chapters, list) or not exp_chapters:
        raise ValueError("导入文件缺少 chapters")
    valid = _valid_voice_ids()
    raw_voices = data.get("voices")
    if not isinstance(raw_voices, dict) or not raw_voices:
        raise ValueError("导入文件缺少 voices（角色映射）")
    voices: Dict[str, dict] = {}
    for spk, cfg in raw_voices.items():
        if not isinstance(cfg, dict):
            raise ValueError("角色 %s 的映射格式不对（应为对象）" % spk)
        v = cfg.get("voice")
        if not isinstance(v, str) or v not in valid:
            raise ValueError("角色 %s 的音色无效：%r" % (spk, v))
        e = cfg.get("emotion")
        if e is not None and e != "" and e not in EMOTIONS:
            raise ValueError("角色 %s 的默认情绪无效：%r" % (spk, e))
        rec: Dict[str, Any] = {"voice": v, "emotion": e if e in EMOTIONS else DEFAULT_EMOTION}
        for key in _EXPORT_VOICE_KEYS:
            if key in cfg:
                rec[key] = cfg[key]
        if not rec.get("source"):
            rec["source"] = "imported"
        voices[str(spk)] = rec
    script_chapters: List[dict] = []
    speakers: List[str] = []
    seen_idx = set()
    total_sents = 0
    for pos, ech in enumerate(exp_chapters):
        if not isinstance(ech, dict):
            raise ValueError("第 %d 个章节格式不对" % (pos + 1))
        raw_idx = ech.get("idx")
        try:
            idx = int(raw_idx) if raw_idx is not None else (pos + 1)
        except (TypeError, ValueError):
            raise ValueError("第 %d 个章节的 idx 不合法：%r" % (pos + 1, raw_idx))
        if idx <= 0:
            raise ValueError("第 %d 个章节的 idx 不合法：%r" % (pos + 1, raw_idx))
        if idx in seen_idx:
            raise ValueError("章节 idx 重复：%d" % idx)
        seen_idx.add(idx)
        esents = ech.get("sentences")
        if not isinstance(esents, list) or not esents:
            raise ValueError("第 %d 章缺少 sentences 或没有句子" % idx)
        sents: List[dict] = []
        for k, es in enumerate(esents):
            if not isinstance(es, dict):
                raise ValueError("第 %d 章第 %d 句格式不对" % (idx, k + 1))
            text = str(es.get("text") or "")
            if not text.strip():
                raise ValueError("第 %d 章第 %d 句文本为空" % (idx, k + 1))
            emo = es.get("emotion")
            if emo not in EMOTIONS:
                raise ValueError("第 %d 章第 %d 句情绪无效：%r" % (idx, k + 1, emo))
            stv = es.get("strength")
            stv = str(stv).strip().lower() if isinstance(stv, str) else ""
            if stv and stv not in STRENGTH_CHOICES:
                raise ValueError("第 %d 章第 %d 句强弱无效：%r" % (idx, k + 1, es.get("strength")))
            exp = es.get("expressive")
            exp = str(exp).strip() if isinstance(exp, str) else ""
            if exp and exp not in ("none",) + EXPRESSIVE_TAGS:
                raise ValueError("第 %d 章第 %d 句强弱档无效：%r" % (idx, k + 1, es.get("expressive")))
            pros = es.get("prosody")
            if pros is None:
                pros = []
            if not isinstance(pros, list):
                raise ValueError("第 %d 章第 %d 句 prosody 必须是数组" % (idx, k + 1))
            bad_pros = [x for x in pros if x not in SENTENCE_PROSODIES]
            if bad_pros:
                raise ValueError("第 %d 章第 %d 句韵律标签无效：%s" % (
                    idx, k + 1, "、".join(map(str, bad_pros))))
            spk = es.get("speaker")
            if not isinstance(spk, str) or not spk:
                raise ValueError("第 %d 章第 %d 句缺少 speaker" % (idx, k + 1))
            if spk not in voices:
                raise ValueError("第 %d 章第 %d 句的说话人 %s 不在角色映射里" % (idx, k + 1, spk))
            sent: Dict[str, Any] = {
                "i": len(sents), "speaker": spk, "text": text, "emotion": emo,
                "prosody": list(pros)[:2], "voice": voices[spk]["voice"],
            }
            if stv:
                sent["strength"] = stv
            if exp:
                sent["expressive"] = exp
            brk = str(es.get("break_after") or "").strip()
            if brk in ("para", "sent", "none"):
                sent["break_after"] = brk
            sents.append(sent)
            if spk not in speakers:
                speakers.append(spk)
        total_sents += len(sents)
        script_chapters.append({"idx": idx, "title": str(ech.get("title") or ""), "sentences": sents})
    script: Dict[str, Any] = {
        "version": 1,
        "scenario": scenario,
        "mode": "imported",
        "chapters": script_chapters,
        "voices": voices,
        "speakers": speakers,
        "cast": data.get("cast") if isinstance(data.get("cast"), dict) else {},
    }
    if scenario == "podcast":
        actual_chars = sum(len(s["text"]) for ch in script_chapters for s in ch["sentences"])
        script["target"] = {
            "minutes": 0,
            "actual_chars": actual_chars,
            "actual_minutes": round(actual_chars / 250.0, 1),
        }
    params = _normalize_params(payload)
    title = _clean_title(payload.get("title")) or _clean_title(data.get("title"))
    job_id = _new_job_id()
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    summary = _script_summary(script)
    chapters_meta = []
    source_chapters = []
    for ch in script_chapters:
        ctext = "".join(s["text"] for s in ch["sentences"])
        chapters_meta.append({"idx": ch["idx"], "title": ch["title"], "chars": len(ctext)})
        source_chapters.append({"idx": ch["idx"], "title": ch["title"], "text": ctext})
    job = {
        "id": job_id,
        "created": time.time(),
        "updated": time.time(),
        "owner": owner or payload.get("owner") or "default",
        "title": title,
        "scenario": scenario,
        "params": params,
        "status": "script_ready",
        "error": "",
        "degraded": False,
        "degrade_reason": "",
        "chars": summary.get("chars", 0),
        "chapters": chapters_meta,
        "progress": {"total_runs": 0, "done_runs": 0, "failed_runs": 0, "current": ""},
        "files": [],
        "report_summary": {},
        "script_summary": summary,
        "license_note": _LICENSE_NOTE,
    }
    _save_json(d / "source.json", {"chapters": source_chapters})
    _save_json(d / "script.json", script)
    _save_json(d / "job.json", job)
    return {"ok": True, "job": _job_public(job),
            "applied": {"chapters": len(script_chapters), "sentences": total_sents,
                        "speakers": len(voices)}}


def _clear_checkpoints(job_id: str) -> None:
    d = _job_dir(job_id)
    shutil.rmtree(d / "pcm", ignore_errors=True)
    for f in ("runs.json", "report.json"):
        try:
            (d / f).unlink()
        except OSError:
            pass
    for old in (d / "audio").glob("*.mp3") if (d / "audio").is_dir() else []:
        try:
            old.unlink()
        except OSError:
            pass


def _find_sentence(script: dict, chapter_idx: int, sent_i: int) -> Tuple[dict, dict]:
    """按 (章 idx, 句 i) 定位句子；返回 (chapter, sentence)。"""
    for ch in script.get("chapters", []):
        if ch.get("idx") != chapter_idx:
            continue
        for pos, s in enumerate(ch.get("sentences") or []):
            si = s.get("i")
            if (si is not None and si == sent_i) or (si is None and pos == sent_i):
                return ch, s
        raise KeyError("句子不存在: %d:%d" % (chapter_idx, sent_i))
    raise KeyError("章节不存在: %d" % chapter_idx)


def _clear_audio_outputs(job_id: str) -> None:
    """删掉已编码 MP3 与 report.json（内容已过期，重合成时 _encode_all 重建）。"""
    d = _job_dir(job_id)
    try:
        (d / "report.json").unlink()
    except OSError:
        pass
    audio_dir = d / "audio"
    if audio_dir.is_dir():
        for old in audio_dir.glob("*.mp3"):
            try:
                old.unlink()
            except OSError:
                pass


def _invalidate_sentence_run(job_id: str, job: dict, ch: dict,
                             sent: dict) -> List[str]:
    """只失效包含该句的那个 run：删 npz 与 runs.json 条目，其余 run 保留。"""
    params = job.get("params") or {}
    granularity = params.get("granularity") or "run"
    run_max = int(params.get("run_max_chars") or RUN_MAX_CHARS_DEFAULT)
    runs = build_runs(ch.get("sentences") or [], granularity, run_max)
    target = None
    for ri, run in enumerate(runs):
        if any(s is sent for s in run):
            target = ri
            break
    if target is None:
        return []
    ch_idx = int(ch["idx"])
    key = _run_key(ch_idx, target)
    d = _job_dir(job_id)
    npz = _run_npz_path(job_id, ch_idx, target)
    try:
        npz.unlink()
    except OSError:
        pass  # 不存在/删不掉：runs.json 条目删掉后，重合成会覆盖它
    runs_meta = _read_json(d / "runs.json") or {}
    if key in runs_meta:
        runs_meta.pop(key, None)
        _save_json(d / "runs.json", runs_meta)
    _clear_audio_outputs(job_id)
    return [key]


def _update_sentence_field(job_id: str, chapter_idx: int, sent_i: int, field: str,
                           value: str, label: str) -> dict:
    """改单句的 emotion / expressive：只失效包含该句的 run，其余合成缓存保留。"""
    if _thread_alive(job_id):
        raise RuntimeError("任务正在运行中，不能修改句子%s" % label)
    job = _load_job(job_id)
    _require_not_dubbing(job, "修改句子%s" % label)
    if job.get("status") in ("analyzing", "synthesizing", "merging"):
        raise RuntimeError("任务正在分析或合成中，不能修改句子%s" % label)
    val = str(value or "").strip()
    if field == "emotion":
        if val not in EMOTIONS:
            raise ValueError("未知情绪: %r" % (value,))
    else:
        if val == "auto":
            val = ""
        if val not in ("", "none") + EXPRESSIVE_TAGS:
            raise ValueError("未知强弱档: %r" % (value,))
    script = _read_json(_job_dir(job_id) / "script.json")
    if not script:
        raise KeyError("脚本尚未生成")
    ch, sent = _find_sentence(script, chapter_idx, sent_i)
    if str(sent.get(field) or "") == val:
        return {"ok": True, "changed": False, "sentence": dict(sent),
                "invalidated_runs": [], "audio_cleared": False,
                "status": job.get("status") or "",
                "script_summary": _script_summary(script)}
    if val:
        sent[field] = val
    else:
        sent.pop(field, None)
    _save_json(_job_dir(job_id) / "script.json", script)
    invalidated = _invalidate_sentence_run(job_id, job, ch, sent)
    summary = _script_summary(script)
    _update_job(
        job_id,
        status="script_ready",
        script_summary=summary,
        files=[],
        report_summary={},
        progress={"total_runs": 0, "done_runs": 0, "failed_runs": 0, "current": ""},
        error="",
    )
    return {"ok": True, "changed": True, "sentence": dict(sent),
            "invalidated_runs": invalidated, "audio_cleared": True,
            "status": "script_ready", "script_summary": summary}


def update_sentence_emotion(job_id: str, chapter_idx: int, sent_i: int,
                            emotion: str) -> dict:
    """改单句情绪（立即生效）：只失效包含该句的 run，其余合成缓存保留。"""
    return _update_sentence_field(job_id, chapter_idx, sent_i, "emotion", emotion, "情绪")


def update_sentence_expressive(job_id: str, chapter_idx: int, sent_i: int,
                               expressive: str) -> dict:
    """改单句情绪强弱（expressive_high/low/none/跟随），只失效该句所在 run。"""
    return _update_sentence_field(job_id, chapter_idx, sent_i, "expressive", expressive, "强弱")


_SPEED_PROSODY_FACTOR = {
    "speed_very_slow": 1.6, "speed_slow": 1.25,
    "speed_fast": 0.8, "speed_very_fast": 0.65,
}
_SYNC_SPAN_CACHE: Dict[Tuple[str, int, int, int], List[List[int]]] = {}


def _sentence_weights(run: List[dict]) -> List[float]:
    """按字数、句末标点和语速标签估算每句时长权重。"""
    out: List[float] = []
    for s in run:
        txt = str(s.get("text") or "")
        chars = sum(1 for c in txt
                    if not c.isspace() and c not in "“”‘’「」『』\"'()（）[]【】")
        chars = max(1, chars)
        factor = 1.0
        for p in s.get("prosody") or []:
            if p in _SPEED_PROSODY_FACTOR:
                factor *= _SPEED_PROSODY_FACTOR[p]
                break
        last = txt.rstrip()[-1:]
        if last and last in "。！？!?；;…":
            chars += 2
        out.append(max(1.0, chars * factor))
    return out


def _silence_gaps(pcm: np.ndarray, sr: int = SAMPLE_RATE,
                  min_gap_ms: float = 80.0) -> List[Tuple[float, float]]:
    """返回 PCM 中低于语音能量阈值的停顿区间 (start_sec, end_sec)。"""
    arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    frame = int(sr * 0.02)
    hop = int(sr * 0.01)
    if arr.size < frame * 2:
        return []
    x2 = arr.astype(np.float64) ** 2
    cs = np.concatenate(([0.0], np.cumsum(x2)))
    starts = np.arange(0, arr.size - frame + 1, hop, dtype=np.int64)
    rms = np.sqrt(np.maximum((cs[starts + frame] - cs[starts]) / float(frame), 0.0))
    peak = float(np.percentile(rms, 95.0))
    if peak <= 0:
        return []
    quiet = rms < max(peak * 0.03, 1e-5)
    gaps: List[Tuple[float, float]] = []
    i = 0
    nq = len(quiet)
    while i < nq:
        if not quiet[i]:
            i += 1
            continue
        j = i
        while j + 1 < nq and quiet[j + 1]:
            j += 1
        g0 = float(starts[i]) / sr
        g1 = float(starts[j] + frame) / sr
        if g1 - g0 >= min_gap_ms / 1000.0:
            if gaps and g0 - gaps[-1][1] < 0.03:
                gaps[-1] = (gaps[-1][0], g1)
            else:
                gaps.append((g0, g1))
        i = j + 1
    return gaps


def _spans_valid(spans, n: int, k: int) -> bool:
    if not isinstance(spans, list) or len(spans) != k or n <= 0:
        return False
    prev = 0
    try:
        for idx, pair in enumerate(spans):
            a, b = int(pair[0]), int(pair[1])
            if idx == 0 and a != 0:
                return False
            if a < prev or b <= a:
                return False
            prev = b
    except Exception:  # noqa: BLE001
        return False
    return prev == n


def _align_sentence_spans(pcm: np.ndarray, run: List[dict],
                          sr: int = SAMPLE_RATE) -> List[List[int]]:
    """把 run 内各句边界对齐到静音停顿上（动态规划），返回样本区间。

    先用字数/语速估算每句边界，再在容差窗口内吸附到最近的停顿中心；
    没有可用停顿的边界保留估算值。比纯字数比例更贴合实际语速。
    """
    arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    n = int(arr.size)
    k = len(run)
    if k <= 0:
        return []
    if k == 1 or n <= 0:
        return [[0, n]] if k == 1 else [[0, 0] for _ in range(k)]
    weights = _sentence_weights(run)
    total_w = sum(weights) or 1.0
    est: List[float] = []
    acc = 0.0
    for w in weights[:-1]:
        acc += w
        est.append(n * acc / total_w)
    est.append(float(n))
    gaps = _silence_gaps(arr, sr)
    centers = [int(round((a + b) * 0.5 * sr)) for a, b in gaps]
    min_dur = max(1, int(sr * 0.12))
    cands: List[List[Tuple[int, float]]] = []
    prev_est = 0.0
    for i in range(k - 1):
        e = est[i]
        dur_l = max(0.3, (e - prev_est) / sr)
        dur_r = max(0.3, (est[i + 1] - e) / sr)
        tol = min(1.5, max(0.35, 0.35 * min(dur_l, dur_r))) * sr
        cs: List[Tuple[int, float]] = []
        for c in centers:
            if abs(c - e) <= tol and c > min_dur and c < n - min_dur:
                cs.append((c, abs(c - e) / tol))
        cs.append((int(round(e)), 1.2))
        cs.sort(key=lambda x: x[0])
        dedup: List[Tuple[int, float]] = []
        for c, cost in cs:
            if dedup and abs(dedup[-1][0] - c) < int(sr * 0.02):
                if cost < dedup[-1][1]:
                    dedup[-1] = (c, cost)
            else:
                dedup.append((c, cost))
        cands.append(dedup)
        prev_est = e
    inf = float("inf")
    dp = [cost for _, cost in cands[0]]
    back: List[List[int]] = []
    for i in range(1, k - 1):
        cur: List[float] = []
        bk: List[int] = []
        for p, cost in cands[i]:
            best = inf
            bi = -1
            for pi, (pp, _) in enumerate(cands[i - 1]):
                if p - pp >= min_dur and dp[pi] < best:
                    best = dp[pi]
                    bi = pi
            if best >= inf:
                cur.append(inf)
                bk.append(-1)
            else:
                cur.append(best + cost)
                bk.append(bi)
        back.append(bk)
        dp = cur
    best_i = min(range(len(dp)), key=lambda j: dp[j])
    if dp[best_i] >= inf:
        bounds = [0] + [int(round(x)) for x in est[:-1]] + [n]
    else:
        chosen: List[int] = []
        ci = best_i
        for b in range(k - 2, -1, -1):
            chosen.append(cands[b][ci][0])
            if b > 0:
                ci = back[b - 1][ci]
        chosen.reverse()
        bounds = [0] + chosen + [n]
    return [[bounds[i], bounds[i + 1]] for i in range(k)]


def _cached_align_spans(npz: Path, n: int, run: List[dict]) -> Optional[List[List[int]]]:
    try:
        st = npz.stat()
    except OSError:
        return None
    ckey = (str(npz), int(st.st_mtime_ns), int(n), len(run))
    hit = _SYNC_SPAN_CACHE.get(ckey)
    if hit is not None:
        return hit
    try:
        with np.load(npz) as z:
            pcm = np.asarray(z["pcm"], dtype=np.float32).reshape(-1)
    except Exception:  # noqa: BLE001
        return None
    if len(pcm) != n:
        return None
    spans = _align_sentence_spans(pcm, run)
    if len(_SYNC_SPAN_CACHE) > 128:
        _SYNC_SPAN_CACHE.clear()
    _SYNC_SPAN_CACHE[ckey] = spans
    return spans


def _timeline_sentence(ch_idx: int, ri: int, s: dict, missing: bool,
                       s0: float, s1: float, sr: float) -> dict:
    """时间轴里的一句；_samples 供 merged 偏移计算，用完即删。"""
    return {"chapter": ch_idx, "speaker": s.get("speaker") or "narrator",
            "voice": s.get("voice") or "", "emotion": s.get("emotion") or DEFAULT_EMOTION,
            "prosody": list(s.get("prosody") or []), "text": s.get("text") or "",
            "run": ri, "i": s.get("i"), "missing": missing,
            "start_sec": round(s0 / sr, 3), "end_sec": round(s1 / sr, 3),
            "_samples": (s0, s1)}


def _run_gap_ms(prev_run: Optional[List[dict]]) -> int:
    """按上一段末句边界与标点决定 run 间停顿毫秒数（缺边界时保持默认 GAP_MS）。"""
    if not prev_run:
        return GAP_MS
    last = prev_run[-1]
    core = str(last.get("text") or "").strip()
    brk = str(last.get("break_after") or "").strip()
    if brk == "none" or core.endswith(("：", ":", "，", ",")):
        return 180
    if brk == "para":
        core_end = core.rstrip("”’」』\"')）]】")[-1:]
        if core.endswith("——") or (len(core) <= 10 and core_end not in "。？！?!"):
            return 800
        return 680
    return GAP_MS


def _timeline_from_runs(plans: List[Tuple[int, List[List[dict]]]],
                        run_lengths: Dict[str, Optional[int]],
                        run_spans: Optional[Dict[str, Optional[List[List[int]]]]] = None) -> dict:
    """按 _load_chapter_pcm / _encode_all 的拼接规则算出声书时间轴。

    plans: [(ch_idx, [run, ...]), ...]；run_lengths: {run key: 样本数 或 None(缺失)}；
    run_spans: {run key: 每句 [start_sample, end_sample]}（静音停顿对齐结果）。
    run 级精确；句内优先用 spans，旧任务没有 spans 时退回字数比例估算。
    """
    sr = float(SAMPLE_RATE)
    ch_gap_samples = int(SAMPLE_RATE * CHAPTER_GAP_MS / 1000.0)
    chapters_out: List[dict] = []
    merged_cursor = 0
    nonempty = 0
    for ch_idx, runs in plans:
        cursor = 0
        prev_emitted: Optional[List[dict]] = None
        runs_out: List[dict] = []
        sents_out: List[dict] = []
        for ri, run in enumerate(runs):
            key = _run_key(ch_idx, ri)
            n = run_lengths.get(key)
            n = int(n) if isinstance(n, (int, float)) and n > 0 else 0
            if n <= 0:
                t0 = round(cursor / sr, 3)
                runs_out.append({"ri": ri, "key": key, "start_sec": t0,
                                 "end_sec": t0, "missing": True, "aligned": False})
                sents_out.extend(_timeline_sentence(ch_idx, ri, s, True, cursor, cursor, sr)
                                 for s in run)
                continue
            if prev_emitted is not None:
                cursor += int(SAMPLE_RATE * _run_gap_ms(prev_emitted) / 1000.0)
            prev_emitted = run
            start = cursor
            cursor += n
            spans = None
            if run_spans:
                cand = run_spans.get(key)
                if _spans_valid(cand, n, len(run)):
                    spans = cand
            runs_out.append({"ri": ri, "key": key,
                             "start_sec": round(start / sr, 3),
                             "end_sec": round(cursor / sr, 3), "missing": False,
                             "aligned": bool(spans)})
            if spans:
                sents_out.extend(_timeline_sentence(ch_idx, ri, s, False, start + s0, start + s1, sr)
                                 for s, (s0, s1) in zip(run, spans))
            else:
                weights = [max(1, len(str(s.get("text") or "").strip())) for s in run]
                total_w = sum(weights) or 1
                acc = 0
                for s, w in zip(run, weights):
                    s0 = start + n * (acc / float(total_w))
                    acc += w
                    s1 = start + n * (acc / float(total_w))
                    sents_out.append(_timeline_sentence(ch_idx, ri, s, False, s0, s1, sr))
        ch_len = cursor
        if ch_len > 0:
            if nonempty > 0:
                merged_cursor += ch_gap_samples
            merged_base: Optional[int] = merged_cursor
            merged_cursor += ch_len
            nonempty += 1
        else:
            merged_base = None
        for it in sents_out:
            s0, s1 = it.pop("_samples")
            if merged_base is None:
                it["merged_start_sec"] = None
                it["merged_end_sec"] = None
            else:
                it["merged_start_sec"] = round((merged_base + s0) / sr, 3)
                it["merged_end_sec"] = round((merged_base + s1) / sr, 3)
        chapters_out.append({
            "idx": ch_idx,
            "file": "ch%03d.mp3" % ch_idx,
            "duration_sec": round(ch_len / sr, 3),
            "merged_start_sec": (round(merged_base / sr, 3)
                                 if merged_base is not None else None),
            "runs": runs_out,
            "sentences": sents_out,
        })
    return {
        "ok": True,
        "sample_rate": SAMPLE_RATE,
        "approximate": True,
        "chapters": chapters_out,
        "merged": {"file": "merged.mp3", "duration_sec": round(merged_cursor / sr, 3)},
    }


def get_timeline(job_id: str) -> dict:
    """成品音频时间轴（只读）：run 级精确；句内用静音停顿对齐（旧任务退回字数比例）。"""
    job = _load_job(job_id)
    script = _read_json(_job_dir(job_id) / "script.json")
    if not script:
        raise KeyError("脚本尚未生成")
    params = job.get("params") or {}
    granularity = params.get("granularity") or "run"
    run_max = int(params.get("run_max_chars") or RUN_MAX_CHARS_DEFAULT)
    runs_meta = _read_json(_job_dir(job_id) / "runs.json") or {}
    plans: List[Tuple[int, List[List[dict]]]] = []
    run_lengths: Dict[str, Optional[int]] = {}
    run_spans: Dict[str, Optional[List[List[int]]]] = {}
    for ch in script.get("chapters", []):
        ch_idx = int(ch["idx"])
        runs = build_runs(ch.get("sentences") or [], granularity, run_max)
        plans.append((ch_idx, runs))
        for ri, run in enumerate(runs):
            key = _run_key(ch_idx, ri)
            meta = runs_meta.get(key) or {}
            n: Optional[int] = None
            spans = meta.get("spans")
            npz = _run_npz_path(job_id, ch_idx, ri)
            if npz.is_file():
                meta_n = meta.get("n")
                if isinstance(meta_n, (int, float)) and meta_n > 0:
                    n = int(meta_n)
                else:
                    try:
                        with np.load(npz) as z:
                            n = int(len(np.asarray(z["pcm"]).reshape(-1)))
                    except Exception:  # noqa: BLE001
                        n = None
                if n and not _spans_valid(spans, n, len(run)):
                    spans = _cached_align_spans(npz, n, run)
                if n and _spans_valid(spans, n, len(run)):
                    run_spans[key] = spans
            run_lengths[key] = n
    return _timeline_from_runs(plans, run_lengths, run_spans)


def _tts_models() -> List[dict]:
    from app.core.audio import tts_bridge
    try:
        return tts_bridge.tts_models() or []
    except Exception:  # noqa: BLE001
        return []


def _higgs_running() -> bool:
    for m in _tts_models():
        if m.get("id") == TTS_MODEL_ID and m.get("running"):
            return True
    try:
        from app.core.compute.registry import peek_registry
        reg = peek_registry()
        if reg is not None:
            handles = reg.list_sessions("swcap_text_to_speech", include_remote=True)
            if any(getattr(h, "model_id", "") == TTS_MODEL_ID for h in handles):
                return True
            if handles:
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _ensure_higgs_session(wait_sec: float = 60.0,
                          stop_event: Optional[threading.Event] = None,
                          tts_model_id: str = ""):
    from app.core.audio import tts_bridge
    req_mid = str(tts_model_id or "").strip()
    if req_mid:
        from app.core.compute.registry import get_registry
        raw_sess = get_registry().get_session_for_model(
            "swcap_text_to_speech", req_mid, include_remote=True)
        tts_cls = type(tts_bridge.get_session())
        bound = tts_cls(session=raw_sess)
        bound._bound_model_id = req_mid
        return bound
    if not _higgs_running():
        res = tts_bridge.start_model(TTS_MODEL_ID)
        if not res.get("ok"):
            raise RuntimeError(
                "Higgs 未启动且自动启动失败：%s（请到「算力配置」页启动 [TTS]Higgs 语音合成）"
                % res.get("detail", ""))
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError("已停止")
            if _higgs_running():
                break
            time.sleep(1.0)
    sessions = []
    try:
        sessions = tts_bridge.tts_sessions() or []
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("TTS 会话不可用: %s" % exc) from exc
    for s in sessions:
        if getattr(s, "_bound_model_id", "") == TTS_MODEL_ID:
            return s
    if sessions:
        return sessions[0]
    raise RuntimeError(
        "找不到可用的 TTS 会话（请确认算力页中 TTS 模型已启动）")


class _SynthJob:
    """run_queued 的 job 载体（按属性读取）。"""

    def __init__(self, text: str, voice: str, model_id: str = "",
                 extra_ref_voices: Optional[List[str]] = None,
                 seed: Optional[int] = None):
        self.text = text
        self.language = "auto"
        self.ref_speaker = voice
        self.volume = 0.5
        self.tempo = 1.0
        self.first_window_frames = 0
        self.model_id = str(model_id or "").strip() or TTS_MODEL_ID
        # 情绪 token 已内联进 text ⇒ instruct 必须留空
        self.instruct = ""
        # 离线整段落盘：统一首尾轻裁与分级停顿封顶
        self.non_streaming_mode = True
        self.extra_ref_voices = list(extra_ref_voices or [])
        self.higgs_overrides = {
            "trim_silence": True,
            "trim_keep_ms": 60.0,
            "max_pause_ms": 750.0,
            "gap_ms": 300.0,
            "para_gap_ms": 580.0,
        }
        if seed is not None:
            self.higgs_overrides["seed"] = int(seed)


def _synth_text(session, text: str, voice: str, *,
                wait_sec: float = 900.0,
                stop_event: Optional[threading.Event] = None,
                model_id: str = "",
                extra_ref_voices: Optional[List[str]] = None,
                seed: Optional[int] = None) -> Tuple[np.ndarray, int]:
    chunks: List[np.ndarray] = []
    rates: List[int] = []

    def _sink(audio, sr):
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size:
            chunks.append(arr)
            rates.append(int(sr))

    job = _SynthJob(text, voice, model_id=model_id,
                    extra_ref_voices=extra_ref_voices, seed=seed)
    busy_deadline = time.monotonic() + 90.0
    snap = None
    while True:
        if stop_event is not None and stop_event.is_set():
            raise RuntimeError("已停止")
        try:
            snap = session.run_queued(job, sink=_sink, wait_sec=wait_sec,
                                      owner=TTS_OWNER)
        except RuntimeError as exc:
            msg = str(exc)
            if ("正在运行" in msg or "正在清理" in msg) and time.monotonic() < busy_deadline:
                time.sleep(0.4)
                continue
            raise
        err = str((snap or {}).get("error") or "")
        state = str((snap or {}).get("state") or "")
        if ("正在运行" in err or "正在清理" in err) and time.monotonic() < busy_deadline:
            time.sleep(0.4)
            continue
        if state in ("loading", "running"):
            raise RuntimeError("合成超时（返回时状态仍为 %s）" % state)
        if err:
            raise RuntimeError("合成失败: %s" % err)
        break
    if not chunks:
        raise RuntimeError("合成没有产出音频")
    sr = rates[0] if rates else SAMPLE_RATE
    if sr != SAMPLE_RATE:
        raise RuntimeError("采样率异常: %s（期望 %d）" % (sr, SAMPLE_RATE))
    pcm = np.concatenate(chunks) if len(chunks) > 1 else chunks[0]
    if not np.all(np.isfinite(pcm)):
        raise RuntimeError("音频含 NaN/Inf")
    return pcm.astype(np.float32), sr


_QA_MAX_RETRIES = 2
_QA_BASE_SEED = 1234
_QA_SEED_STEP = 997


def _audio_quality_issue(pcm: np.ndarray, sr: int, plain_chars: int,
                         n_para_breaks: int = 0) -> Tuple[float, str]:
    """轻量声学质检：返回 (严重度, 原因)，0.0 表示正常通过。"""
    x = np.asarray(pcm, dtype=np.float32).reshape(-1)
    dur = float(x.size) / float(sr or SAMPLE_RATE)
    if x.size == 0 or dur < 0.12:
        return 5.0, "音频过短(%.2fs)" % dur
    hop = max(1, int(sr * 0.02))
    nf = x.size // hop
    if nf < 1:
        return 5.0, "帧数不足"
    frames = x[:nf * hop].reshape(nf, hop)
    fr = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
    p95 = float(np.percentile(fr, 95))
    act_mask = fr >= max(1e-4, p95 * 0.10)
    arms = float(np.sqrt(np.mean(fr[act_mask] ** 2))) if np.any(act_mask) else 1e-6
    arms_db = 20.0 * float(np.log10(max(arms, 1e-6)))
    if arms_db < -29.5:
        return 4.0, "能量过低(%.1fdB)" % arms_db
    voiced = frames[act_mask]
    zcr_med = 0.0
    if voiced.shape[0] > 0 and voiced.shape[1] > 1:
        zc = np.mean((voiced[:, :-1] >= 0) != (voiced[:, 1:] >= 0), axis=1) * sr
        zcr_med = float(np.median(zc))
    if arms_db > -12.0 and zcr_med < 400.0:
        return 5.0, "低频轰鸣(%.1fdB/%.0fHz)" % (arms_db, zcr_med)
    clip_frac = float(np.mean(np.abs(x) >= 0.985))
    if arms_db > -10.5 or clip_frac > 0.015:
        return 3.5, "过载爆音(%.1fdB/clip=%.1f%%)" % (arms_db, clip_frac * 100.0)
    hwin = max(2, int(sr * 0.25))
    nh = x.size // hwin
    if nh >= 6:
        hw = x[:nh * hwin].reshape(nh, hwin)
        hrms = 20.0 * np.log10(np.sqrt(np.mean(hw.astype(np.float64) ** 2, axis=1) + 1e-12))
        hzcr = np.mean((hw[:, :-1] >= 0) != (hw[:, 1:] >= 0), axis=1) * sr
        hiss = (hrms > -40.0) & (hrms < -20.0) & (hzcr > 6500.0)
        cur_run = max_run = 0
        for flag in hiss:
            cur_run = (cur_run + 1) if flag else 0
            if cur_run > max_run:
                max_run = cur_run
        if max_run >= 6:
            return 3.5, "持续高频底噪(%.2fs)" % (max_run * 0.25)
    if plain_chars >= 6:
        min_dur = max(0.45, plain_chars / 10.5)
        max_dur = max(6.5, plain_chars / 1.50 + n_para_breaks * 0.70)
        if dur < min_dur:
            return 3.0, "语速过快疑似漏字(%.2fs/%d字)" % (dur, plain_chars)
        if dur > max_dur:
            return 2.5, "时长过长疑似拖拍(%.2fs/%d字)" % (dur, plain_chars)
    return 0.0, ""


def _trim_tail_blip(pcm: np.ndarray, sr: int, last_clause_chars: int) -> np.ndarray:
    """裁掉句末长静音后残留的孤立短音节/爆音（Higgs AR 尾幻觉）。"""
    if last_clause_chars < 2:
        return pcm
    x = np.asarray(pcm, dtype=np.float32).reshape(-1)
    hop = max(1, int((sr or SAMPLE_RATE) * 0.02))
    nf = x.size // hop
    if nf < 60:  # < 1.2s
        return x
    frames = x[:nf * hop].reshape(nf, hop)
    frms = 20.0 * np.log10(np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12))
    act = np.where(frms > -35.0)[0]
    if act.size == 0:
        return x
    last_act = int(act[-1])
    s = last_act
    while s > 0 and frms[s - 1] > -38.0:
        s -= 1
    island_dur = (last_act - s + 1) * 0.02
    g = s - 1
    while g >= 0 and frms[g] <= -38.0:
        g -= 1
    gap_dur = (s - 1 - g) * 0.02
    if g >= 0 and island_dur <= 0.18 and gap_dur >= 0.38:
        keep = min(x.size, (g + 1) * hop + int((sr or SAMPLE_RATE) * 0.03))
        out = x[:keep].copy()
        fade = min(out.size, int((sr or SAMPLE_RATE) * 0.015))
        if fade > 1:
            out[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
        return out
    return x


def _synth_run_guarded(session, text: str, voice: str, run: List[dict], *,
                       wait_sec: float = 900.0,
                       stop_event: Optional[threading.Event] = None,
                       model_id: str = "",
                       extra_ref_voices: Optional[List[str]] = None) -> Tuple[np.ndarray, int]:
    """带声学质检的离线合成：裁除尾幻觉并在异常时换 seed 自动重试。"""
    plain_chars = sum(len(re.sub(r"[\s\W_]+", "", str(s.get("text") or ""))) for s in run)
    n_para = sum(1 for s in run[:-1] if s.get("break_after") == "para")
    last_txt = str(run[-1].get("text") or "") if run else ""
    clauses = [re.sub(r"[\s\W_]+", "", c) for c in re.split(r"[，,、：:；;—…\-\s]+", last_txt)]
    clauses = [c for c in clauses if c]
    last_clause_chars = len(clauses[-1]) if clauses else 0
    best_pcm: Optional[np.ndarray] = None
    best_sr = SAMPLE_RATE
    best_sev = 1e9
    for attempt in range(_QA_MAX_RETRIES + 1):
        seed = None if attempt == 0 else (_QA_BASE_SEED + attempt * _QA_SEED_STEP)
        pcm, sr = _synth_text(
            session, text, voice, wait_sec=wait_sec, stop_event=stop_event,
            model_id=model_id,
            extra_ref_voices=(extra_ref_voices if attempt == 0 else None),
            seed=seed,
        )
        if stop_event is not None and stop_event.is_set():
            return pcm, sr
        pcm = _trim_tail_blip(pcm, sr, last_clause_chars)
        sev, reason = _audio_quality_issue(pcm, sr, plain_chars, n_para)
        if sev < best_sev:
            best_pcm, best_sr, best_sev = pcm, sr, sev
        if sev <= 0.0:
            return pcm, sr
        _LOG.warning("audiobook QA retry (%d/%d) voice=%s seed=%s: %s",
                     attempt + 1, _QA_MAX_RETRIES + 1, voice, seed or _QA_BASE_SEED, reason)
    assert best_pcm is not None
    return best_pcm, best_sr


def build_runs(sentences: List[dict], granularity: str, max_chars: int) -> List[List[dict]]:
    if granularity == "sentence":
        return [[s] for s in sentences]
    runs: List[List[dict]] = []
    cur: List[dict] = []
    cur_chars = 0
    for s in sentences:
        L = len(s.get("text") or "")
        if cur and (s.get("voice") != cur[-1].get("voice")
                    or s.get("speaker") != cur[-1].get("speaker")
                    or cur_chars + L > max_chars):
            runs.append(cur)
            cur = []
            cur_chars = 0
        cur.append(s)
        cur_chars += L
    if cur:
        runs.append(cur)
    return runs


def _run_key(ch_idx: int, run_idx: int) -> str:
    return "%d:%d" % (ch_idx, run_idx)


def _run_npz_path(job_id: str, ch_idx: int, run_idx: int) -> Path:
    return _job_dir(job_id) / "pcm" / ("ch%03d" % ch_idx) / ("r%04d.npz" % run_idx)


def start_synthesis(job_id: str, owner: str = "", tts_model_id: str = "") -> dict:
    job = _load_job(job_id)
    _require_not_dubbing(job, "有声书合成")
    if owner and job.get("owner") and owner != job.get("owner"):
        raise PermissionError("只有任务创建者可以开始/停止该任务")
    if _thread_alive(job_id):
        t = _THREADS.get(job_id)
        ev = _STOP.get(job_id)
        if t is not None and ev is not None and ev.is_set():
            # 上一次停止的线程可能还在等推理返回：等它退出。
            t.join(timeout=5.0)
        if _thread_alive(job_id):
            if ev is not None and ev.is_set():
                raise RuntimeError("上一次合成正在停止中，请稍候再试")
            raise RuntimeError("任务正在运行中")
    script = _read_json(_job_dir(job_id) / "script.json")
    if not script:
        raise RuntimeError("脚本尚未生成，请先分析脚本")
    if job.get("status") in ("analyzing",):
        raise RuntimeError("脚本正在分析中")
    _update_job(job_id, status="synthesizing", error="", synth_started=time.time(),
                tts_model_id=str(tts_model_id or "").strip())
    if not _start_thread(job_id, _synthesize_worker, "ab-synth-" + job_id):
        raise RuntimeError("任务正在运行中")
    return {"ok": True, "job_id": job_id}


def merge_job(job_id: str) -> dict:
    job = _load_job(job_id)
    _require_not_dubbing(job, "合并整本")
    if _thread_alive(job_id):
        raise RuntimeError("任务正在运行中")
    script = _read_json(_job_dir(job_id) / "script.json")
    if not script:
        raise RuntimeError("脚本尚未生成")
    if job.get("status") not in ("done", "merging"):
        raise RuntimeError("合成尚未完成，无法合并")
    if not _start_thread(job_id, _merge_worker, "ab-merge-" + job_id):
        raise RuntimeError("任务正在运行中")
    _update_job(job_id, status="merging", error="")
    return {"ok": True, "job_id": job_id}


def stop_job(job_id: str, owner: str = "") -> dict:
    job = _load_job(job_id)
    if owner and job.get("owner") and owner != job.get("owner"):
        raise PermissionError("只有任务创建者可以停止该任务")
    ev = _STOP.get(job_id)
    if ev is not None:
        ev.set()
    _abort_active_tts(job_id)
    if job.get("status") in ("analyzing", "synthesizing", "merging"):
        _update_job(job_id, status="stopped", error="")
    return {"ok": True, "job_id": job_id, "status": "stopped"}


def _synthesize_worker(job_id: str, stop_event: threading.Event) -> None:
    try:
        job = _load_job(job_id)
        script = _read_json(_job_dir(job_id) / "script.json")
        if not script:
            raise RuntimeError("脚本尚未生成")
        params = job.get("params") or {}
        expressiveness = params.get("expressiveness") or "auto"
        granularity = params.get("granularity") or "run"
        run_max = int(params.get("run_max_chars") or RUN_MAX_CHARS_DEFAULT)

        tts_model_id = str(
            job.get("tts_model_id") or params.get("tts_model_id") or ""
        ).strip()
        session = _ensure_higgs_session(stop_event=stop_event, tts_model_id=tts_model_id)
        with _JOBS_LOCK:
            _ACTIVE_SESS[job_id] = session

        plan: List[Tuple[int, int, List[dict]]] = []
        for ch in script.get("chapters", []):
            runs = build_runs(ch.get("sentences") or [], granularity, run_max)
            for ri, run in enumerate(runs):
                plan.append((int(ch["idx"]), ri, run))

        runs_meta = _read_json(_job_dir(job_id) / "runs.json") or {}
        failed: List[dict] = []
        done = 0
        total = len(plan)
        synth_started = time.time()
        valid_voices = _valid_voice_ids()
        fallback_voice = _fallback_default_voice(valid_voices)
        # 首次推理批量预编码全部待用音色
        pending_voices: List[str] = []
        for _ci, _ri, _run in plan:
            _k = _run_key(_ci, _ri)
            if (runs_meta.get(_k) or {}).get("status") == "done" and _run_npz_path(job_id, _ci, _ri).is_file():
                continue
            _v = _run[0].get("voice") or fallback_voice
            if _v not in valid_voices:
                _v = fallback_voice
            if _v and _v not in pending_voices:
                pending_voices.append(_v)
        preencoded_sent = False

        for ch_idx, ri, run in plan:
            if stop_event.is_set() or _is_deleted(job_id):
                if not _is_deleted(job_id):
                    _update_job(job_id, status="stopped", error="",
                                progress={"total_runs": total, "done_runs": done,
                                          "failed_runs": len(failed), "current": ""})
                return
            key = _run_key(ch_idx, ri)
            npz = _run_npz_path(job_id, ch_idx, ri)
            if (runs_meta.get(key) or {}).get("status") == "done" and npz.is_file():
                done += 1
                continue
            voice = run[0].get("voice") or _fallback_default_voice(valid_voices)
            if voice not in valid_voices:
                fb = _fallback_default_voice(valid_voices)
                _LOG.warning("audiobook: 音色 %r 不在注册表，回落默认音色 %r", voice, fb)
                voice = fb
            text = _higgs_run_text(run, expressiveness)
            _update_job(job_id, progress={
                "total_runs": total, "done_runs": done,
                "failed_runs": len(failed),
                "current": "第%d章 · %d/%d" % (ch_idx, ri + 1, total),
            })
            pcm: Optional[np.ndarray] = None
            sent_spans: Optional[List[List[int]]] = None
            err = ""
            extra_vs = ([v for v in pending_voices if v != voice]
                        if not preencoded_sent else None)
            preencoded_sent = True
            try:
                pcm, sr = _synth_run_guarded(session, text, voice, run, wait_sec=900.0,
                                             stop_event=stop_event, model_id=tts_model_id,
                                             extra_ref_voices=extra_vs)
                if stop_event.is_set() or _is_deleted(job_id):
                    raise RuntimeError("已停止")
                if sr != SAMPLE_RATE:
                    raise RuntimeError("采样率异常: %s" % sr)
            except Exception as exc:  # noqa: BLE001
                if stop_event.is_set():
                    _update_job(job_id, status="stopped", error="")
                    return
                err = str(exc)
                _LOG.warning("audiobook run %s failed: %s", key, err)
                if len(run) > 1:
                    parts: List[np.ndarray] = []
                    fb_spans: List[List[int]] = []
                    ok = True
                    gap = np.zeros(int(SAMPLE_RATE * GAP_MS / 1000.0), dtype=np.float32)
                    cursor = 0
                    for s in run:
                        if stop_event.is_set() or _is_deleted(job_id):
                            if not _is_deleted(job_id):
                                _update_job(job_id, status="stopped", error="")
                            return
                        try:
                            p, sr2 = _synth_run_guarded(
                                session, _higgs_run_text([s], expressiveness),
                                s.get("voice") or voice, [s], wait_sec=900.0,
                                stop_event=stop_event, model_id=tts_model_id)
                            if stop_event.is_set() or _is_deleted(job_id):
                                if not _is_deleted(job_id):
                                    _update_job(job_id, status="stopped", error="")
                                return
                            parts.append(p)
                            fb_spans.append([cursor, cursor + len(p)])
                            cursor += len(p)
                            parts.append(gap)
                            cursor += len(gap)
                        except Exception as exc2:  # noqa: BLE001
                            if stop_event.is_set():
                                _update_job(job_id, status="stopped", error="")
                                return
                            err = "逐句重试失败: %s" % exc2
                            ok = False
                            break
                    if ok and parts:
                        pcm = np.concatenate(parts[:-1]) if len(parts) > 1 else parts[0]
                        sent_spans = fb_spans
            if pcm is not None and sent_spans is None:
                # 正常整段合成：按静音停顿把句子边界对齐到音频
                sent_spans = _align_sentence_spans(pcm, run)
            if pcm is None:
                if _is_deleted(job_id):
                    return
                failed.append({"chapter": ch_idx, "run": ri, "error": err[:200],
                               "preview": (run[0].get("text") or "")[:40]})
                runs_meta[key] = {"status": "failed", "error": err[:200]}
                _save_json(_job_dir(job_id) / "runs.json", runs_meta)
                _update_job(job_id, progress={
                    "total_runs": total, "done_runs": done,
                    "failed_runs": len(failed),
                    "current": "第%d章 · %d/%d（失败）" % (ch_idx, ri + 1, total),
                })
                continue
            if _is_deleted(job_id):
                return
            npz.parent.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(npz, pcm=pcm.astype(np.float32),
                                sample_rate=np.int32(SAMPLE_RATE))
            meta_done = {"status": "done", "n": int(len(pcm)), "voice": voice}
            if sent_spans and _spans_valid(sent_spans, len(pcm), len(run)):
                meta_done["spans"] = sent_spans
            runs_meta[key] = meta_done
            _save_json(_job_dir(job_id) / "runs.json", runs_meta)
            done += 1

        if stop_event.is_set() or _is_deleted(job_id):
            if not _is_deleted(job_id):
                _update_job(job_id, status="stopped", error="")
            return
        _update_job(job_id, status="merging",
                    progress={"total_runs": total, "done_runs": done,
                              "failed_runs": len(failed), "current": "编码 MP3…"})
        report = _encode_all(job_id, script, plan, failed, synth_started)
        _save_json(_job_dir(job_id) / "report.json", report)
        files = _list_files(job_id)
        all_failed = bool(total > 0 and done == 0 and failed)
        err_msg = (
            "合成失败（%d/%d 个片段失败）：%s"
            % (len(failed), total, str(failed[0].get("error") or "未知错误").strip())
            if all_failed else ""
        )
        _update_job(job_id, status="failed" if all_failed else "done", error=err_msg,
                    progress={"total_runs": total, "done_runs": done,
                              "failed_runs": len(failed), "current": ""},
                    files=files, report_summary=_report_summary(report))
    except Exception as exc:  # noqa: BLE001
        if stop_event.is_set():
            _update_job(job_id, status="stopped", error="")
        else:
            _LOG.exception("audiobook synth failed: %s", job_id)
            _update_job(job_id, status="failed",
                        error="%s: %s" % (type(exc).__name__, exc))


def _merge_worker(job_id: str, stop_event: threading.Event) -> None:
    try:
        job = _load_job(job_id)
        script = _read_json(_job_dir(job_id) / "script.json")
        params = job.get("params") or {}
        granularity = params.get("granularity") or "run"
        run_max = int(params.get("run_max_chars") or RUN_MAX_CHARS_DEFAULT)
        plan: List[Tuple[int, int, List[dict]]] = []
        for ch in script.get("chapters", []):
            runs = build_runs(ch.get("sentences") or [], granularity, run_max)
            for ri, run in enumerate(runs):
                plan.append((int(ch["idx"]), ri, run))
        old_report = _read_json(_job_dir(job_id) / "report.json") or {}
        failed = old_report.get("failed_runs") or []
        if stop_event.is_set() or _is_deleted(job_id):
            return
        report = _encode_all(job_id, script, plan, failed, time.time())
        if _is_deleted(job_id):
            return
        _save_json(_job_dir(job_id) / "report.json", report)
        files = _list_files(job_id)
        merge_failed = bool(not files and failed)
        err_msg = (
            "合并失败（无可用音频）：%s" % str(failed[0].get("error") or "未知错误").strip()
            if merge_failed else ""
        )
        _update_job(job_id, status="failed" if merge_failed else "done", error=err_msg,
                    files=files, report_summary=_report_summary(report))
    except Exception as exc:  # noqa: BLE001
        _LOG.exception("audiobook merge failed: %s", job_id)
        _update_job(job_id, status="failed",
                    error="%s: %s" % (type(exc).__name__, exc))


def _equalize_run_pcm(arr: np.ndarray, sr: int = SAMPLE_RATE,
                      target_rms: float = TARGET_ACTIVE_RMS,
                      peak_ceiling: float = PEAK_TARGET,
                      fade_ms: float = 10.0) -> np.ndarray:
    """分 run 响度均衡、软限幅与首尾淡变。"""
    x = np.asarray(arr, dtype=np.float32).reshape(-1)
    if x.size == 0:
        return x
    x = x - np.float32(np.mean(x, dtype=np.float64))
    hop = max(1, int(sr * 0.01))
    nf = x.size // hop
    if nf >= 2:
        fr = np.sqrt(np.mean(x[:nf * hop].reshape(nf, hop).astype(np.float64) ** 2, axis=1))
        p95 = float(np.percentile(fr, 95))
        act = fr[fr >= max(1e-4, p95 * 0.10)]
        active_rms = float(np.sqrt(np.mean(act ** 2))) if act.size else 0.0
    else:
        active_rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))
    if active_rms > 1e-4 and target_rms > 0:
        gain = float(np.clip(target_rms / active_rms, 0.35, 3.0))
        x = (x * np.float32(gain)).astype(np.float32)
    # 软拐点限幅（0.86 -> peak_ceiling）
    knee = 0.86
    headroom = max(0.01, float(peak_ceiling) - knee)
    ax = np.abs(x)
    over = ax > knee
    if np.any(over):
        x[over] = np.sign(x[over]) * (
            knee + headroom * np.tanh((ax[over] - knee) / headroom)
        ).astype(np.float32)
    fade_n = min(int(sr * fade_ms / 1000.0), x.size // 4)
    if fade_n > 1:
        ramp = np.linspace(0.0, 1.0, fade_n, dtype=np.float32)
        x[:fade_n] *= ramp
        x[-fade_n:] *= ramp[::-1]
    return np.ascontiguousarray(x, dtype=np.float32)


def _load_chapter_pcm(job_id: str, ch_idx: int, runs: List[List[dict]]) -> np.ndarray:
    parts: List[np.ndarray] = []
    prev_run: Optional[List[dict]] = None
    for ri, run in enumerate(runs):
        npz = _run_npz_path(job_id, ch_idx, ri)
        if not npz.is_file():
            continue
        try:
            with np.load(npz) as z:
                arr = np.asarray(z["pcm"], dtype=np.float32).reshape(-1)
        except Exception:  # noqa: BLE001
            continue
        arr = _equalize_run_pcm(arr, SAMPLE_RATE)
        if prev_run is not None:
            gap_n = int(SAMPLE_RATE * _run_gap_ms(prev_run) / 1000.0)
            if gap_n > 0:
                parts.append(np.zeros(gap_n, dtype=np.float32))
        parts.append(arr)
        prev_run = run
    if not parts:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(parts)


def _encode_mp3_stream(chunks: Iterable[np.ndarray], out_path: Path) -> None:
    """把若干 float32 PCM 片段编码成 24 kHz mono 128 kbps MP3（PyAV，失败退回 sox）。"""
    from app.core.uploads import get_tts_output_root  # noqa: F401
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import av
        with av.open(str(out_path), "w", format="mp3") as container:
            stream = container.add_stream("mp3", rate=SAMPLE_RATE)
            stream.layout = "mono"
            stream.bit_rate = MP3_BITRATE
            step = SAMPLE_RATE
            for pcm in chunks:
                arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
                for k in range(0, len(arr), step):
                    seg = arr[k:k + step].astype(np.float32).reshape(1, -1)
                    fr = av.AudioFrame.from_ndarray(seg, format="flt", layout="mono")
                    fr.sample_rate = SAMPLE_RATE
                    for pkt in stream.encode(fr):
                        container.mux(pkt)
            for pkt in stream.encode(None):
                container.mux(pkt)
        return
    except Exception:  # noqa: BLE001
        _LOG.warning("PyAV mp3 encode failed, falling back to sox: %s", out_path)
    import subprocess
    raw = b"".join(np.asarray(c, dtype="<f4").tobytes() for c in chunks)
    r = subprocess.run(
        ["sox", "-t", "raw", "-r", str(SAMPLE_RATE), "-e", "floating-point",
         "-b", "32", "-c", "1", "-", "-t", "mp3", "-C",
         str(MP3_BITRATE // 1000), str(out_path)],
        input=raw, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("MP3 编码失败: %s" % r.stderr.decode("utf-8", "replace")[:200])


def _audio_duration(pcm: np.ndarray) -> float:
    return float(len(pcm)) / float(SAMPLE_RATE)


def _encode_all(job_id: str, script: dict, plan, failed: List[dict],
                synth_started: float) -> dict:
    d = _job_dir(job_id)
    audio_dir = d / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    by_ch: Dict[int, List[Tuple[int, List[dict]]]] = {}
    for ch_idx, ri, run in plan:
        by_ch.setdefault(ch_idx, []).append((ri, run))
    chapters_report: List[dict] = []
    chapter_arrays: List[Tuple[int, str, np.ndarray, float]] = []

    for ch in script.get("chapters", []):
        ch_idx = int(ch["idx"])
        runs = [r for _, r in sorted(by_ch.get(ch_idx, []), key=lambda x: x[0])]
        pcm = _load_chapter_pcm(job_id, ch_idx, runs)
        if pcm.size == 0:
            chapters_report.append({"idx": ch_idx, "title": ch.get("title"),
                                    "mp3": "", "duration_sec": 0.0,
                                    "runs": len(runs), "missing": True})
            continue
        peak = float(np.max(np.abs(pcm)))
        factor = (PEAK_TARGET / peak) if peak > PEAK_TARGET else 1.0
        pcm_n = (pcm * factor).astype(np.float32)
        out = audio_dir / ("ch%03d.mp3" % ch_idx)
        _encode_mp3_stream([pcm_n], out)
        dur = _audio_duration(pcm_n)
        chapter_arrays.append((ch_idx, ch.get("title") or "", pcm_n, dur))
        emo_dist: Dict[str, int] = {}
        for run in runs:
            for s in run:
                e = s.get("emotion") or DEFAULT_EMOTION
                emo_dist[e] = emo_dist.get(e, 0) + 1
        chapters_report.append({
            "idx": ch_idx, "title": ch.get("title") or "",
            "mp3": "audio/" + out.name, "duration_sec": round(dur, 2),
            "runs": len(runs), "emotions": emo_dist,
            "bytes": out.stat().st_size if out.exists() else 0,
        })

    merged_path = audio_dir / "merged.mp3"
    merged_dur = 0.0
    if len(chapter_arrays) == 1:
        only_ch = audio_dir / ("ch%03d.mp3" % chapter_arrays[0][0])
        if only_ch.is_file():
            shutil.copyfile(only_ch, merged_path)
        else:
            _encode_mp3_stream([chapter_arrays[0][2]], merged_path)
        merged_dur = chapter_arrays[0][3]
    elif chapter_arrays:
        gap = np.zeros(int(SAMPLE_RATE * CHAPTER_GAP_MS / 1000.0), dtype=np.float32)
        def _gen():
            first = True
            for _idx, _t, arr, _dur in chapter_arrays:
                if not first:
                    yield gap
                first = False
                yield arr
        _encode_mp3_stream(_gen(), merged_path)
        merged_dur = sum(x[3] for x in chapter_arrays) + \
            (len(chapter_arrays) - 1) * CHAPTER_GAP_MS / 1000.0

    speakers: Dict[str, int] = {}
    emotions: Dict[str, int] = {}
    for ch in script.get("chapters", []):
        for s in ch.get("sentences", []):
            sp = s.get("speaker") or "narrator"
            speakers[sp] = speakers.get(sp, 0) + 1
            em = s.get("emotion") or DEFAULT_EMOTION
            emotions[em] = emotions.get(em, 0) + 1

    total_dur = round(sum(c.get("duration_sec") or 0 for c in chapters_report), 2)
    target = dict(script.get("target") or {})
    if target.get("minutes"):
        tsec = float(target["minutes"]) * 60.0
        target["audio_duration_sec"] = round(total_dur, 1)
        target["audio_deviation_pct"] = round((total_dur - tsec) * 100.0 / tsec, 1)
    return {
        "job_id": job_id,
        "generated": time.time(),
        "synth_sec": round(time.time() - synth_started, 1),
        "chapters": chapters_report,
        "merged": {"mp3": "audio/merged.mp3" if merged_dur > 0 else "",
                   "duration_sec": round(merged_dur, 2),
                   "bytes": merged_path.stat().st_size if merged_path.exists() else 0},
        "total_duration_sec": total_dur,
        "speakers": speakers,
        "emotions": emotions,
        "voices": script.get("voices") or {},
        "target": target,
        "degraded": bool(script.get("degraded")),
        "degrade_reason": script.get("degrade_reason") or "",
        "failed_runs": failed,
        "license_note": _LICENSE_NOTE,
    }


def _report_summary(report: dict) -> dict:
    out = {
        "total_duration_sec": report.get("total_duration_sec"),
        "chapters": len(report.get("chapters") or []),
        "emotions": report.get("emotions") or {},
        "speakers": report.get("speakers") or {},
        "failed_runs": len(report.get("failed_runs") or []),
        "degraded": bool(report.get("degraded")),
    }
    if report.get("target"):
        out["target"] = report["target"]
    return out


def _list_files(job_id: str) -> List[dict]:
    d = _job_dir(job_id)
    out: List[dict] = []
    audio_dir = d / "audio"
    if audio_dir.is_dir():
        report = _read_json(d / "report.json") or {}
        dur_by_name = {}
        for ch in report.get("chapters") or []:
            name = (ch.get("mp3") or "").split("/")[-1]
            dur_by_name[name] = ch.get("duration_sec") or 0
        mg = (report.get("merged") or {}).get("mp3") or ""
        if mg:
            dur_by_name[mg.split("/")[-1]] = (report.get("merged") or {}).get("duration_sec") or 0
        for p in sorted(audio_dir.glob("*.mp3")):
            out.append({
                "name": p.name,
                "url": "/api/audiobook/jobs/%s/audio/%s" % (job_id, p.name),
                "bytes": p.stat().st_size,
                "duration_sec": dur_by_name.get(p.name, 0),
                "kind": "merged" if p.name == "merged.mp3" else "chapter",
            })
    return out


def get_report(job_id: str) -> dict:
    _load_job(job_id)
    return _read_json(_job_dir(job_id) / "report.json") or {}


def save_upload(filename: str, data: bytes) -> dict:
    ext = Path(filename or "").suffix.lower()
    if ext not in (".txt", ".md", ".markdown"):
        raise ValueError("只支持 .txt / .md 文件")
    if len(data) > 5 * 1024 * 1024:
        raise ValueError("文件过大（上限 5 MB）")
    text = None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("无法识别文件编码")
    uid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    (_uploads_root() / (uid + ".txt")).write_text(normalize_text(text), encoding="utf-8")
    return {"upload_id": uid, "chars": len(normalize_text(text)), "filename": filename}


def estimate(chars: int, *, scenario: str = "audiobook",
             granularity: str = "run", run_max_chars: int = RUN_MAX_CHARS_DEFAULT,
             multi_voice: bool = True) -> dict:
    chars = max(0, int(chars or 0))
    audio_sec = chars / MEASURED_CHARS_PER_SEC
    if scenario == "podcast":
        # 播客 A/B 逐句交替，build_runs 遇 speaker 变化即切段 ⇒ 按平均句长估 run 数。
        runs = max(1, int(-(-chars // PODCAST_CHARS_PER_RUN)))
    elif granularity == "sentence" or multi_voice:
        runs = max(1, int(chars / 20)) if granularity == "sentence" else max(1, int(chars / 120))
    else:
        runs = max(1, int(-(-chars // max(80, int(run_max_chars)))))
    gen_sec = audio_sec * MEASURED_GEN_RTF
    synth_sec = runs * MEASURED_LOAD_SEC + gen_sec
    return {
        "chars": chars,
        "audio_seconds": round(audio_sec, 1),
        "runs_estimate": runs,
        "synth_seconds_estimate": round(synth_sec, 1),
        "mp3_bytes": int(audio_sec * (MP3_BITRATE / 8)),
        "pcm_bytes": int(audio_sec * SAMPLE_RATE * 4),
        "note": "基于本板实测常量（RTF≈%.2f、每请求加载≈%.0f s）的估算，实际以运行结果为准"
                % (MEASURED_GEN_RTF, MEASURED_LOAD_SEC),
    }


def shutdown() -> None:
    for ev in list(_STOP.values()):
        try:
            ev.set()
        except Exception:  # noqa: BLE001
            pass
