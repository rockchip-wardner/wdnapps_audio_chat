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
from typing import Any, Dict, Iterable, List, Optional, Tuple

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
MP3_BITRATE = 64000
PEAK_TARGET = 0.95
GAP_MS = 450
CHAPTER_GAP_MS = 1000
RUN_MAX_CHARS_DEFAULT = 450      # 摊薄每请求 ~22 s 的加载开销
# 播客：说话人由「标识 + 确定性脚本」分配，LLM 只识别标识与逐句情绪。
PODCAST_MARKER_HEAD_CHARS = 600
PODCAST_EMOTION_WINDOW_CHARS = 450

MEASURED_CHARS_PER_SEC = 5.0
MEASURED_GEN_RTF = 1.35
MEASURED_LOAD_SEC = 22.0
# 播客几乎每句一个 run；/estimate 只拿得到字数 ⇒ 按实测 ~40 输入字符/句估算。
PODCAST_CHARS_PER_RUN = 40

# 音色来自 Higgs 注册表（<tts_voices>/higgs），由 preinstall_pack() 幂等安装。
DEFAULT_VOICE = "ab_mature_m"
DEFAULT_VOICE_FEMALE = "ab_sweet_f"
HOST_A_DEFAULT = DEFAULT_VOICE
HOST_B_DEFAULT = DEFAULT_VOICE_FEMALE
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
PROSODIES: Tuple[str, ...] = (
    "expressive_high", "expressive_low", "long_pause", "pause", "pitch_high",
    "pitch_low", "speed_fast", "speed_slow", "speed_very_fast", "speed_very_slow",
)
DEFAULT_EMOTION = "contemplation"
DEFAULT_PODCAST_EMOTION = "enthusiasm"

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
    "restrained": "expressive_low",
    "natural": "",
    "exaggerated": "expressive_high",
}

DEFAULT_PARAMS: Dict[str, Any] = {
    "narrator_voice": DEFAULT_VOICE,
    "multi_voice": False,
    "emotion_mode": "auto",
    "unified_emotion": DEFAULT_EMOTION,
    "expressiveness": "natural",
    "granularity": "run",
    "run_max_chars": RUN_MAX_CHARS_DEFAULT,
    "host_a_voice": HOST_A_DEFAULT,
    "host_b_voice": HOST_B_DEFAULT,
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
            wav_ok = (wav_dst.is_file()
                      and wav_dst.stat().st_size == src.stat().st_size)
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


def list_voices() -> List[Dict[str, Any]]:
    """在本卡可选的音色：注册表里的音色包音色 + 用户克隆（无内置音色）。"""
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
        out.append({
            "id": vid,
            "label": label or ("克隆:" + vid),
            "kind": "clone",
            "group": CLONE_VOICE_GROUP,
            "gender": str(meta.get("gender") or ""),
            "age": str(meta.get("age") or ""),
            "accent": "",
            "tags": [],
            "preview": (VOICE_PREVIEW_API % vid) if safe else "",
        })
    return out


def _valid_voice_ids() -> set:
    try:
        return {v["id"] for v in list_voices() if _SAFE_ID_RE.match(v["id"])}
    except Exception:  # noqa: BLE001
        return set()


def _fallback_default_voice(valid: Iterable[str],
                            prefer: Iterable[str] = ()) -> str:
    """默认音色回落链：prefer → DEFAULT_VOICE → DEFAULT_VOICE_FEMALE → 注册表第一个。"""
    vs = set(valid)
    for vid in tuple(prefer) + (DEFAULT_VOICE, DEFAULT_VOICE_FEMALE):
        if vid in vs:
            return vid
    return sorted(vs)[0] if vs else DEFAULT_VOICE


def _extra_voice_pool(valid: Iterable[str]) -> List[str]:
    """多角色自动分配的轮转池：从注册表动态生成（男/女交替；顺序跟 manifest）。"""
    vs = set(valid)
    try:
        entries = [v for v in list_voices() if v["id"] in vs]
    except Exception:  # noqa: BLE001
        entries = []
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


def split_sentences(text: str) -> List[str]:
    """按 ``。！？!?；;…`` 与换行切句（与 Higgs 后端 ``_SENT_END`` 一致）。"""
    out: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        buf.append(ch)
        if ch in _END_CHARS or ch == "\n":
            while i + 1 < n and (text[i + 1] in _END_CHARS or text[i + 1] in _CLOSERS):
                i += 1
                buf.append(text[i])
            s = "".join(buf).strip()
            if s:
                out.append(s)
            buf = []
        i += 1
    s = "".join(buf).strip()
    if s:
        out.append(s)

    # 单句太长会触发后端对半重切，情绪标签可能错位
    fixed: List[str] = []
    for s in out:
        fixed.extend(_split_long_sentence(s, max_len=150))

    # <12 字碎片并入相邻句；引号边界不合并
    def _has_quote(s: str) -> bool:
        return any(c in "「」『』“”\"'" for c in s)

    merged: List[str] = []
    for s in fixed:
        if (merged and len(merged[-1]) < 12
                and not _has_quote(merged[-1]) and not _has_quote(s)):
            merged[-1] = merged[-1] + s
        else:
            merged.append(s)
    if (len(merged) >= 2 and len(merged[-1]) < 12
            and not _has_quote(merged[-1]) and not _has_quote(merged[-2])):
        merged[-2] = merged[-2] + merged[-1]
        merged.pop()
    return [s for s in merged if s]


def _split_long_sentence(s: str, max_len: int = 150) -> List[str]:
    if len(s) <= max_len:
        return [s]
    parts: List[str] = []
    cur = ""
    for ch in s:
        cur += ch
        if ch in _COMMA_CHARS and len(cur) >= max_len // 2:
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
        sents = split_sentences(text)
        chapters = []
        cur: List[str] = []
        total = 0
        for s in sents:
            if cur and total + len(s) > 4000:
                chapters.append({"title": "第%d部分" % (len(chapters) + 1),
                                 "text": "\n".join(cur)})
                cur = []
                total = 0
            cur.append(s)
            total += len(s)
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
        if isinstance(p, str) and p in PROSODIES and p not in out:
            out.append(p)
        if len(out) >= 2:
            break
    return "".join("<|prosody:%s|>" % p for p in out)


def run_text_for_sentences(sents: List[dict], expressiveness: str) -> str:
    """把若干句拼成一个请求文本：每句句首内联情绪 token（不设 instruct）。"""
    exp = EXPRESSIVENESS_PROSODY.get(expressiveness, "")
    parts: List[str] = []
    for s in sents:
        emo = s.get("emotion") if s.get("emotion") in EMOTIONS else DEFAULT_EMOTION
        pros = [p for p in (s.get("prosody") or []) if p in PROSODIES][:2]
        if exp and exp not in pros and len(pros) < 2:
            pros.append(exp)
        parts.append(emotion_tag(emo) + prosody_tags(pros) + str(s.get("text") or ""))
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


def _call_llm(prompt: str, *, max_new_tokens: int = 0,
              stop_event: Optional[threading.Event] = None) -> str:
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
    for mid in _chat_model_ids():
        try:
            sess = reg.get_session_for_model(
                CHAT_CAPABILITY, mid, include_remote=False)
            break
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
    "'prosody': {'type': 'array', 'items': {'type': 'string'}}}, "
    "'required': ['i', 'speaker', 'emotion', 'prosody']}}}, 'required': ['items']}"
)
_EMOTION_SCHEMA = (
    "{'type': 'object', 'properties': {'items': {'type': 'array', 'items': "
    "{'type': 'object', 'properties': {'i': {'type': 'integer'}, "
    "'emotion': {'type': 'string'}, "
    "'prosody': {'type': 'array', 'items': {'type': 'string'}}}, "
    "'required': ['i', 'emotion', 'prosody']}}}, 'required': ['items']}"
)

_LLM_ASSIGN_PROMPT = """你是配音导演。为下列每个句子分配 speaker、emotion、prosody。
speaker：叙述用 narrator，对白用人物名（同一人物用同一名字，无法确定用 speaker1/speaker2）。
emotion 从以下选 1 个：{emotions}
prosody 从以下选 0-2 个：{prosodies}

句子：
{lines}

# 输出格式
只输出 JSON 本身，第一个字符必须是 {{，不要输出任何文字、Thinking Process、思考过程、解释或代码块。
格式：
{{"items":[{{"i":1,"speaker":"narrator","emotion":"contemplation","prosody":[]}}]}}
必须覆盖 1..{n}。

Please strictly follow the JSON Schema below to return the result. **Output JSON only, no other text**:
```json
{schema}
```"""

_LLM_EMOTION_PROMPT = """你是播客配音导演。下面每一句的说话人已经定好（A=主持人，B=嘉宾），请只为每一句选择 emotion 和 prosody。
严禁改写、合并、拆分或增删句子，也不要重新分配说话人。
emotion 从以下选 1 个：{emotions}
prosody 从以下选 0-2 个：{prosodies}

台词：
{lines}

# 输出格式
只输出 JSON 本身，第一个字符必须是 {{，不要输出任何文字、Thinking Process、思考过程、解释或代码块。
格式：
{{"items":[{{"i":1,"emotion":"enthusiasm","prosody":[]}}]}}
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


def _valid_item(a: dict, *, allow_no_speaker: bool = False) -> Tuple[str, str, List[str]]:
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
    pros = [p for p in pros if isinstance(p, str) and p in PROSODIES][:2]
    return spk, emo, pros


def _assign_audiobook_window(items: List[dict], *, multi_voice: bool,
                             stop_event=None) -> List[dict]:
    n = len(items)
    lines = "\n".join("%d. %s" % (i + 1, it["text"]) for i, it in enumerate(items))
    prompt = _LLM_ASSIGN_PROMPT.format(
        emotions=", ".join(EMOTIONS),
        prosodies=", ".join(PROSODIES),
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
                spk, emo, pros = _valid_item(a)
            else:
                _, emo, pros = _valid_item(a, allow_no_speaker=True)
                spk = "narrator"
            if spk.lower() in ("narrator", "旁白", "叙述", "旁白者"):
                spk = "narrator"
            out.append({"speaker": spk, "emotion": emo, "prosody": pros})
        return out
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("audiobook LLM assign raw output (%d chars): %r", len(raw), raw[:600])
        raise ValueError("%s | raw=%s" % (exc, raw[:220].replace("\n", " "))) from exc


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
        prosodies=", ".join(PROSODIES),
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
            pros = [p for p in pros if isinstance(p, str) and p in PROSODIES][:2]
            out.append({"emotion": emo, "prosody": pros})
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
    narrator = params.get("narrator_voice") or DEFAULT_VOICE
    if narrator not in valid:
        narrator = DEFAULT_VOICE
    extras = [v for v in _extra_voice_pool(valid) if v != narrator]
    if not extras:
        extras = [narrator]
    mapping: Dict[str, dict] = {}
    k = 0
    for spk in speakers:
        if spk == "narrator":
            mapping[spk] = {"voice": narrator,
                            "emotion": params.get("unified_emotion") or DEFAULT_EMOTION}
        elif spk == "A":
            hv = params.get("host_a_voice") or HOST_A_DEFAULT
            if hv not in valid:
                hv = _fallback_default_voice(valid, prefer=(HOST_A_DEFAULT,))
            mapping[spk] = {"voice": hv,
                            "emotion": DEFAULT_PODCAST_EMOTION}
        elif spk == "B":
            hv = params.get("host_b_voice") or HOST_B_DEFAULT
            if hv not in valid:
                hv = _fallback_default_voice(valid, prefer=(HOST_B_DEFAULT,))
            mapping[spk] = {"voice": hv,
                            "emotion": DEFAULT_PODCAST_EMOTION}
        else:
            mapping[spk] = {"voice": extras[k % len(extras)] if extras else narrator,
                            "emotion": DEFAULT_EMOTION if scenario != "podcast" else DEFAULT_PODCAST_EMOTION}
            k += 1
    return mapping


def _build_script(job: dict, stop_event: Optional[threading.Event]) -> Tuple[dict, bool, List[str]]:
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
    for ch in chapters_src:
        ch_text = ch.get("text") or ""
        sents_raw = split_sentences(ch_text)
        sents: List[dict] = []
        if scenario == "podcast":
            mk = {"valid": False, "host": "", "guest": "", "reason": "对话模型不可用"}
            if llm_ok:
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
                for win in _windows(base, PODCAST_EMOTION_WINDOW_CHARS):
                    if stop_event is not None and stop_event.is_set():
                        raise RuntimeError("已停止")
                    try:
                        tags = _emotion_window_retry(win, stop_event)
                        for it, tg in zip(win, tags):
                            sents.append({"speaker": it["speaker"], "text": it["text"],
                                          "emotion": tg["emotion"], "prosody": tg["prosody"]})
                    except Exception as exc:  # noqa: BLE001
                        msg = str(exc)
                        degraded = True
                        reasons.append("第%d章情绪标注降级: %s" % (ch["idx"], msg[:120]))
                        if "未启用" in msg or "未返回" in msg:
                            llm_ok = False
                        for it in win:
                            sents.append({"speaker": it["speaker"], "text": it["text"],
                                          "emotion": unified, "prosody": []})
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
                for win in _windows([{"text": s} for s in sents_raw], 500):
                    if stop_event is not None and stop_event.is_set():
                        raise RuntimeError("已停止")
                    try:
                        assigned = _assign_audiobook_window(
                            win, multi_voice=multi, stop_event=stop_event)
                        for it, a in zip(win, assigned):
                            sents.append(dict(a, text=it["text"]))
                    except Exception as exc:  # noqa: BLE001
                        msg = str(exc)
                        degraded = True
                        reasons.append("第%d章配音脚本降级: %s" % (ch["idx"], msg[:120]))
                        if "未启用" in msg or "未返回" in msg:
                            llm_ok = False
                        for it in win:
                            sents.append({"speaker": "narrator", "emotion": unified,
                                          "prosody": [], "text": it["text"]})
            else:
                for s in sents_raw:
                    sents.append({"speaker": "narrator", "emotion": unified,
                                  "prosody": [], "text": s})

        if not sents:
            continue
        for s in sents:
            if s.get("emotion") not in EMOTIONS:
                s["emotion"] = unified
            pros = [p for p in (s.get("prosody") or []) if p in PROSODIES][:2]
            s["prosody"] = pros
            if not s.get("speaker"):
                s["speaker"] = "narrator" if scenario != "podcast" else "A"
            s["speaker"] = "A" if (scenario == "podcast" and s["speaker"] not in ("A", "B")) else s["speaker"]

        script_chapters.append({"idx": ch["idx"], "title": ch.get("title") or "",
                                "sentences": sents})

    if not script_chapters:
        raise ValueError("没有可合成的文本")

    speakers: List[str] = []
    for ch in script_chapters:
        for s in ch["sentences"]:
            if s["speaker"] not in speakers:
                speakers.append(s["speaker"])
    voice_map = _default_voice_map(speakers, params, scenario)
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
        p["host_a_voice"] = _fallback_default_voice(valid, prefer=(HOST_A_DEFAULT,))
    if p["host_b_voice"] not in valid:
        p["host_b_voice"] = _fallback_default_voice(valid, prefer=(HOST_B_DEFAULT,))
    if p["emotion_mode"] not in ("auto", "unified", "manual"):
        p["emotion_mode"] = "auto"
    if p["unified_emotion"] not in EMOTIONS:
        p["unified_emotion"] = DEFAULT_EMOTION
    if p["expressiveness"] not in EXPRESSIVENESS_PROSODY:
        p["expressiveness"] = "natural"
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
    return p


def _new_job_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def create_job(payload: dict, owner: str = "") -> dict:
    owner = owner or payload.get("owner") or "default"
    scenario = payload.get("scenario") or "audiobook"
    if scenario not in ("audiobook", "podcast"):
        raise ValueError("scenario 必须是 audiobook 或 podcast")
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
    job_id = _new_job_id()
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    params = _normalize_params(payload.get("params") if isinstance(payload.get("params"), dict) else payload)
    job = {
        "id": job_id,
        "created": time.time(),
        "updated": time.time(),
        "owner": owner,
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
        "license_note": "版权提示：Higgs Audio v3 模型采用 boson-higgs-audio-v3-research-and-non-commercial-license（研究与非商业用途许可），仅限研究与非商业用途，禁止商业使用。如需商业授权，请联系 contact@boson.ai；详见 https://huggingface.co/bosonai/higgs-audio-v3-tts-4b/blob/main/LICENSE",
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
        out.append({
            "id": job.get("id"),
            "created": job.get("created"),
            "updated": job.get("updated"),
            "scenario": job.get("scenario"),
            "status": job.get("status"),
            "chars": job.get("chars"),
            "degraded": bool(job.get("degraded")),
            "progress": job.get("progress") or {},
            "error": job.get("error") or "",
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
    if job.get("status") == "synthesizing":
        prog = job.get("progress") or {}
        done = int(prog.get("done_runs") or 0)
        total = int(prog.get("total_runs") or 0)
        t0 = float(job.get("synth_started") or 0)
        if done > 0 and total > done and t0 > 0:
            per = (time.time() - t0) / done
            return max(0.0, per * (total - done))
    return 0.0


def _elapsed_sec(job: dict) -> float:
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
    if _thread_alive(job_id):
        raise RuntimeError("任务正在运行中")
    if job.get("status") in ("synthesizing", "merging"):
        raise RuntimeError("任务正在合成中，不能重新分析")
    if not _start_thread(job_id, _analyze_worker, "ab-analyze-" + job_id):
        raise RuntimeError("任务正在运行中")
    _update_job(job_id, status="analyzing", error="")
    return {"ok": True, "job_id": job_id}


def _analyze_worker(job_id: str, stop_event: threading.Event) -> None:
    try:
        job = _load_job(job_id)
        script, degraded, reasons = _build_script(job, stop_event)
        if _is_deleted(job_id):
            return
        _save_json(_job_dir(job_id) / "script.json", script)
        _update_job(
            job_id,
            status="script_ready",
            degraded=bool(degraded),
            degrade_reason="; ".join(reasons)[:500],
            script_summary=_script_summary(script),
            error="",
        )
    except Exception as exc:  # noqa: BLE001
        if stop_event.is_set():
            _update_job(job_id, status="stopped", error="")
        else:
            _LOG.exception("audiobook analyze failed: %s", job_id)
            _update_job(job_id, status="failed",
                        error="%s: %s" % (type(exc).__name__, exc))


def get_script(job_id: str) -> dict:
    _load_job(job_id)
    script = _read_json(_job_dir(job_id) / "script.json")
    if not script:
        raise KeyError("脚本尚未生成")
    script["voices"] = script.get("voices") or {}
    return script


def update_voices(job_id: str, payload: dict) -> dict:
    if _thread_alive(job_id):
        raise RuntimeError("任务正在运行中，不能修改音色映射")
    job = _load_job(job_id)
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
            cur["voice"] = v
        e = cfg.get("emotion")
        if isinstance(e, str) and e in EMOTIONS:
            if e != prev_emotion.get(spk):
                changed_emotion.add(spk)
            cur["emotion"] = e
        if cur:
            voices[spk] = cur
    narrator_cfg = voices.get("narrator") or {}
    fallback_voice = narrator_cfg.get("voice") or DEFAULT_VOICE
    fallback_emo = narrator_cfg.get("emotion") or DEFAULT_EMOTION
    for ch in script.get("chapters", []):
        for s in ch.get("sentences", []):
            spk = s.get("speaker") or "narrator"
            cfg = voices.get(spk)
            if cfg is None:
                cfg = {"voice": fallback_voice if spk != "A" and spk != "B" else (
                    voices.get(spk, {}).get("voice") or fallback_voice),
                    "emotion": fallback_emo}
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


def _tts_models() -> List[dict]:
    from app.core.audio import tts_bridge
    try:
        return tts_bridge.tts_models() or []
    except Exception:  # noqa: BLE001
        return []


def _higgs_running() -> bool:
    for m in _tts_models():
        if m.get("id") == TTS_MODEL_ID:
            return bool(m.get("running"))
    return False


def _ensure_higgs_session(wait_sec: float = 60.0,
                          stop_event: Optional[threading.Event] = None):
    from app.core.audio import tts_bridge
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
    if len(sessions) == 1 and _higgs_running():
        return sessions[0]
    raise RuntimeError(
        "找不到 higgs-tts 的 TTS 会话（请确认算力页中 higgs-tts 已启动，且没有其他 TTS 实例占用）")


class _SynthJob:
    """run_queued 的 job 载体（按属性读取）。"""

    def __init__(self, text: str, voice: str):
        self.text = text
        self.language = "auto"
        self.ref_speaker = voice
        self.volume = 0.5
        self.tempo = 1.0
        self.first_window_frames = 0
        self.model_id = TTS_MODEL_ID
        # 情绪 token 已内联进 text ⇒ instruct 必须留空
        self.instruct = ""


def _synth_text(session, text: str, voice: str, *,
                wait_sec: float = 900.0,
                stop_event: Optional[threading.Event] = None) -> Tuple[np.ndarray, int]:
    chunks: List[np.ndarray] = []
    rates: List[int] = []

    def _sink(audio, sr):
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size:
            chunks.append(arr)
            rates.append(int(sr))

    job = _SynthJob(text, voice)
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


def start_synthesis(job_id: str, owner: str = "") -> dict:
    job = _load_job(job_id)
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
    if not _start_thread(job_id, _synthesize_worker, "ab-synth-" + job_id):
        raise RuntimeError("任务正在运行中")
    _update_job(job_id, status="synthesizing", error="", synth_started=time.time())
    return {"ok": True, "job_id": job_id}


def merge_job(job_id: str) -> dict:
    job = _load_job(job_id)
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
        expressiveness = params.get("expressiveness") or "natural"
        granularity = params.get("granularity") or "run"
        run_max = int(params.get("run_max_chars") or RUN_MAX_CHARS_DEFAULT)

        session = _ensure_higgs_session(stop_event=stop_event)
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
            voice = run[0].get("voice") or DEFAULT_VOICE
            if voice not in valid_voices:
                fb = _fallback_default_voice(valid_voices)
                _LOG.warning("audiobook: 音色 %r 不在注册表，回落默认音色 %r", voice, fb)
                voice = fb
            text = run_text_for_sentences(run, expressiveness)
            _update_job(job_id, progress={
                "total_runs": total, "done_runs": done,
                "failed_runs": len(failed),
                "current": "第%d章 · %d/%d" % (ch_idx, ri + 1, total),
            })
            pcm: Optional[np.ndarray] = None
            err = ""
            try:
                pcm, sr = _synth_text(session, text, voice, wait_sec=900.0,
                                      stop_event=stop_event)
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
                    ok = True
                    gap = np.zeros(int(SAMPLE_RATE * GAP_MS / 1000.0), dtype=np.float32)
                    for s in run:
                        if stop_event.is_set() or _is_deleted(job_id):
                            if not _is_deleted(job_id):
                                _update_job(job_id, status="stopped", error="")
                            return
                        try:
                            p, sr2 = _synth_text(
                                session, run_text_for_sentences([s], expressiveness),
                                s.get("voice") or voice, wait_sec=900.0,
                                stop_event=stop_event)
                            if stop_event.is_set() or _is_deleted(job_id):
                                if not _is_deleted(job_id):
                                    _update_job(job_id, status="stopped", error="")
                                return
                            parts.append(p)
                            parts.append(gap)
                        except Exception as exc2:  # noqa: BLE001
                            if stop_event.is_set():
                                _update_job(job_id, status="stopped", error="")
                                return
                            err = "逐句重试失败: %s" % exc2
                            ok = False
                            break
                    if ok and parts:
                        pcm = np.concatenate(parts[:-1]) if len(parts) > 1 else parts[0]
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
            runs_meta[key] = {"status": "done", "n": int(len(pcm)), "voice": voice}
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
        _update_job(job_id, status="done", error="",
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
        _update_job(job_id, status="done", error="",
                    files=_list_files(job_id),
                    report_summary=_report_summary(report))
    except Exception as exc:  # noqa: BLE001
        _LOG.exception("audiobook merge failed: %s", job_id)
        _update_job(job_id, status="failed",
                    error="%s: %s" % (type(exc).__name__, exc))


def _load_chapter_pcm(job_id: str, ch_idx: int, runs: List[List[dict]]) -> np.ndarray:
    gap = np.zeros(int(SAMPLE_RATE * GAP_MS / 1000.0), dtype=np.float32)
    parts: List[np.ndarray] = []
    for ri, _run in enumerate(runs):
        npz = _run_npz_path(job_id, ch_idx, ri)
        if not npz.is_file():
            continue
        try:
            with np.load(npz) as z:
                arr = np.asarray(z["pcm"], dtype=np.float32).reshape(-1)
        except Exception:  # noqa: BLE001
            continue
        if parts:
            parts.append(gap)
        parts.append(arr)
    if not parts:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(parts)


def _encode_mp3_stream(chunks: Iterable[np.ndarray], out_path: Path) -> None:
    """把若干 float32 PCM 片段编码成 24 kHz mono 64 kbps MP3（PyAV，失败退回 sox）。"""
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
        factor = (PEAK_TARGET / peak) if peak > 0 else 1.0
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
    if chapter_arrays:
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
        "license_note": "版权提示：Higgs Audio v3 模型采用 boson-higgs-audio-v3-research-and-non-commercial-license（研究与非商业用途许可），仅限研究与非商业用途，禁止商业使用。如需商业授权，请联系 contact@boson.ai；详见 https://huggingface.co/bosonai/higgs-audio-v3-tts-4b/blob/main/LICENSE",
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
             multi_voice: bool = False) -> dict:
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
