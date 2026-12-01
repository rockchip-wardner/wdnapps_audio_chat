"""从 PCM 里找**停顿**（静音段）—— 纯 numpy，**不引入任何新依赖**。

⚠️ **为什么需要它**（2026-12-01，用户要求评估切句策略）——
配音导出的切句单位是「句」⇒ 一句太长（实测 120 字 / 325 英文词）时：

* 翻译模型要一次翻一个巨单元 ⇒ 容易「把原文微调一下吐回来」⇒ 触发质量闸；
* TTS 要一次念 325 个词 ⇒ 没有换气 ⇒ 听着像念稿。

⇒ 切句的第一刀是**标点**（语义完整）；这一模块提供**第二刀**：
在**说话人真的停顿过**的位置切 ⇒ 切出来的两段之间有真实的呼吸间隔。

⚠️ **为什么不用 Silero VAD / WebRTC VAD**（实测 + 板端约束）：

* **板端没有依赖** —— 没有 torch / silero-vad / webrtcvad / librosa
  ⇒ 要装依赖 + 下离线模型 ⇒ 与「纯 Python 插件」的部署形态不合；
* **实测它解决不了核心问题** —— 真机《圆桌派》中间 3 分钟：
  * 句内 86 个标点里只有 **30%** 落在真实停顿上（⇒ 标点本来就是合成的）；
  * 有一句**连续 8.5 秒零停顿** ⇒ VAD 对它**完全无能为力**；
  * 按 ≥0.2 s 停顿切 ⇒ 中位只剩 **8~11 字** ⇒ 太碎（MT 变猜、TTS 跳字）。

⇒ 所以本模块只做**能量法**（够用、零依赖、流式、可测），
而且它的用途**不是**「按停顿切成句」，而是**给标点切点做加权**：
「这个标点处说话人也停了」⇒ 优先在这里切。

⚠️ **阈值是自适应的** —— 用「响度分布」定，而不是写死 dB：
语音参考取 **p95**、噪声底取 **p10**、阈值 = ``max(p95 - drop_db, p10 + floor_margin)``
⇒ 录音电平高低不同的素材都能用。

⚠️ **内存是平的** —— :func:`detect_pauses_from_wav` **流式**读 WAV
（98 分钟的音轨 = 518 MB ⇒ 一次性读进来会把板子 OOM 掉，
见 ``dub.py::split_audio_track`` 里那次 OOM 的记录）。
"""

from __future__ import annotations

import wave
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import numpy as np

#: 分析帧长（秒）—— 20 ms 足够定位停顿，又不会太粗。
FRAME_SEC = 0.02

#: 最短静音（秒）—— 低于这个长度的算「换气」，不算「停顿」。
MIN_SILENCE_SEC = 0.15

#: 阈值比语音参考低多少 dB 算静音。
DROP_DB = 32.0

#: 阈值至少要比噪声底高多少 dB（否则整段都被判成静音）。
FLOOR_MARGIN_DB = 3.0

#: 判断「切点附近有没有停顿」的时间容差（秒）。
#:
#: ⚠️ ASR 的词级时间是**表内线性插值**出来的 ⇒ 有误差 ⇒ 容差给到 0.2 s。
PAUSE_TOLERANCE_SEC = 0.20


def _threshold(db, drop_db: float, floor_margin_db: float) -> float:
    """算出「静音阈值」（dB）。

    ⚠️ **噪声底只在「确实比语音低很多」时才采信**（2026-12-01 实测踩到）——
    素材里**静音很少**时（比如整段几乎没有停顿），``p10`` 会落在**语音帧**上
    ⇒ 阈值被抬到语音之上 ⇒ **整段被判成静音**（实测：造一段「1 s 语音 +
    0.1 s 静音 + 1 s 语音」，结果报出 2.1 s 的「静音」）。

    ⇒ 规则：**先按「语音低 32 dB」定阈值**；只有当 **p10 比语音低 10 dB
    以上**（说明它真的是噪声底）时，才用它兜底（防止噪声被当成语音）。
    """
    speech = float(np.percentile(db, 95))
    floor = float(np.percentile(db, 10))
    thr = speech - float(drop_db)
    if floor <= speech - 10.0:
        thr = max(thr, floor + float(floor_margin_db))
    return thr


def detect_pauses(samples: Sequence[float], rate: int, *,
                  frame_sec: float = FRAME_SEC,
                  min_silence_sec: float = MIN_SILENCE_SEC,
                  drop_db: float = DROP_DB,
                  floor_margin_db: float = FLOOR_MARGIN_DB
                  ) -> List[Tuple[float, float]]:
    """从浮点 PCM 里找出**静音段**。

    返回 ``[(start_sec, end_sec), …]``（升序、不重叠）。
    """
    a = np.asarray(samples, dtype="float32")
    if a.size < 2 or rate <= 0:
        return []
    hop = max(1, int(round(float(rate) * float(frame_sec))))
    n = a.size // hop
    if n < 2:
        return []
    frames = a[:n * hop].reshape(n, hop)
    rms = np.sqrt((frames.astype("float64") ** 2).mean(axis=1)) + 1e-12
    db = 20.0 * np.log10(rms)
    thr = _threshold(db, drop_db, floor_margin_db)
    quiet = db < thr

    out: List[Tuple[float, float]] = []
    i = 0
    while i < n:
        if not quiet[i]:
            i += 1
            continue
        j = i
        while j < n and quiet[j]:
            j += 1
        start = i * frame_sec
        end = j * frame_sec
        if (end - start) >= float(min_silence_sec):
            out.append((round(start, 3), round(end, 3)))
        i = j
    return out


def detect_pauses_from_wav(path: Path, *,
                            frame_sec: float = FRAME_SEC,
                            min_silence_sec: float = MIN_SILENCE_SEC,
                            drop_db: float = DROP_DB,
                            floor_margin_db: float = FLOOR_MARGIN_DB
                            ) -> List[Tuple[float, float]]:
    """从 **16 bit 单声道 WAV** 里找静音段（**流式**读，内存是平的）。

    ⚠️ **流式是必须的** —— 98 分钟的音轨是 518 MB ⇒ 一次性读进来
    在 8 GB 的板子上会 OOM（实测 2026-11-30，见 ``dub.py`` 的记录）。

    ⚠️ **不是 WAV 就返回空列表**（不抛异常）⇒ 调用方可以「有就用、没有就
    退回纯标点切」，不会因为素材格式奇怪而整个作业失败。
    """
    try:
        with wave.open(str(path), "rb") as wf:
            if wf.getsampwidth() != 2 or wf.getnchannels() != 1:
                return []
            rate = int(wf.getframerate() or 0)
            if rate <= 0:
                return []
            hop = max(1, int(round(float(rate) * float(frame_sec))))
            # ⚠️ **按帧累加 RMS**（不把整条音轨读进内存）
            acc: List[float] = []
            total = 0
            while True:
                raw = wf.readframes(hop)
                if not raw:
                    break
                buf = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
                if buf.size < hop:
                    # 尾巴不足一帧 ⇒ 补零凑一帧（最后一帧的时长误差 < 20 ms）
                    buf = np.concatenate(
                        [buf, np.zeros(hop - buf.size, dtype="float32")])
                acc.append(float(np.sqrt(
                    (buf.astype("float64") ** 2).mean())))
                total += int(buf.size)
    except Exception:  # noqa: BLE001 — 读不到就当没有停顿
        return []
    if not acc:
        return []
    rms = np.asarray(acc, dtype="float64")
    db = 20.0 * np.log10(rms + 1e-12)
    thr = _threshold(db, drop_db, floor_margin_db)
    quiet = db < thr

    out: List[Tuple[float, float]] = []
    i = 0
    n = len(quiet)
    while i < n:
        if not quiet[i]:
            i += 1
            continue
        j = i
        while j < n and quiet[j]:
            j += 1
        start = i * frame_sec
        end = j * frame_sec
        if (end - start) >= float(min_silence_sec):
            out.append((round(start, 3), round(end, 3)))
        i = j
    return out


def has_pause_at(t: float, pauses: Optional[Sequence[Tuple[float, float]]],
                 tol: float = PAUSE_TOLERANCE_SEC) -> bool:
    """``t`` 附近（±``tol`` 秒）有没有停顿。

    ⚠️ 容差默认 **0.2 s** —— ASR 的词级时间是**表内线性插值**出来的，
    有误差 ⇒ 容差太小会一个都匹配不上。
    """
    if not pauses:
        return False
    try:
        x = float(t)
    except (TypeError, ValueError):
        return False
    for span in pauses:
        try:
            s, e = float(span[0]), float(span[1])
        except (TypeError, ValueError, IndexError):
            continue
        if (s - tol) <= x <= (e + tol):
            return True
    return False
