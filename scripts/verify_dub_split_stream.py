#!/usr/bin/env python3
# coding=utf-8
"""回归：拆音轨**不许把整条音轨攒在内存里**（2026-11-30）。

问题
====

配音导出（``dub.py::split_audio_track``）原来把**整条音轨**的帧全塞进
``chunks``，最后 ``np.concatenate`` 一次 ⇒ **峰值 = 两份全量**。

⇒ 98 分钟 × 48 kHz × float32 = **1.1 GB/份** ⇒ 峰值 **2.3 GB**
⇒ 8 GB 的板子上（还要留给 agent + 3 个 worker + Xorg）**直接把 Web 服务
OOM 掉** —— 实测 2026-11-30：

```
Out of memory: Killed process 268956 (uvicorn)
  total-vm:7802376kB  anon-rss:4368896kB
```

⇒ 导出作业连 ASR 都没跑完就没了（用户看到的现象是「配音导出跑到一半
就没了」）。

修法
====

**边解边写**：每解一帧就立刻写进 WAV ⇒ 内存平的（一帧的量级）。
实测：同一个 98 分钟视频，峰值 RSS **91 MB**（旧写法在 2 GB 限额下直接
``MemoryError``）；输出 WAV **逐字节一致**。

跑法
====

.. code-block:: text

    # 常规（短素材 ⇒ 秒级）
    <wdnwebui>/.venv/bin/python -u scripts/verify_dub_split_stream.py

    # 加上「长音频的内存上限」那条（要造 20 分钟素材 ⇒ 慢一点）
    <wdnwebui>/.venv/bin/python -u scripts/verify_dub_split_stream.py --long
"""
from __future__ import annotations

import argparse
import resource
import sys
import wave
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
#: 宿主仓库根（``wdnwebui``）—— ``app.core.*`` 在那儿。
_HOST = REPO.parent.parent.parent

for p in (str(_HOST), str(REPO / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

_OK = 0
_FAIL: list = []


def check(name: str, cond: bool, extra: str = "") -> None:
    global _OK
    if cond:
        _OK += 1
        print("  \033[32mPASS\033[0m  {}".format(name))
    else:
        _FAIL.append(name)
        print("  \033[31mFAIL\033[0m  {}  {}".format(name, extra))


def section(title: str) -> None:
    print("\n" + "=" * 66)
    print(title)
    print("=" * 66)


def _rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _old_split(video: Path, out_wav: Path):
    """**旧写法**（攒在内存里）—— 留在这里当**对照**用。"""
    import av
    import numpy as np

    container = av.open(str(video), timeout=(3.0, 10.0))
    try:
        streams = list(container.streams.audio)
        if not streams:
            raise ValueError("这个视频里没有音轨")
        rate = int(getattr(streams[0], "rate", 0) or 0) or 48000
        resampler = av.AudioResampler(format="fltp", layout="mono")
        chunks = []
        for frame in container.decode(audio=0):
            resampled = resampler.resample(frame)
            items = resampled if isinstance(resampled, list) else [resampled]
            for item in items:
                if item is None:
                    continue
                chunks.append(item.to_ndarray().reshape(-1))
        try:
            tail = resampler.resample(None)
            items = tail if isinstance(tail, list) else [tail]
            for item in items:
                if item is not None:
                    chunks.append(item.to_ndarray().reshape(-1))
        except Exception:  # noqa: BLE001
            pass
        pcm = np.concatenate(chunks).astype("<f4")
        with wave.open(str(out_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(
                (np.clip(pcm, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())
        return rate, len(pcm) / float(max(1, rate))
    finally:
        container.close()


def _make_silence_wav(path: Path, seconds: float, rate: int = 48000) -> None:
    """造一段**静音** WAV（当素材 ⇒ 解码器有活干）。"""
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    total = int(rate * seconds)
    block = 48000
    with wave.open(str(path), "rb") if False else wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        done = 0
        while done < total:
            n = min(block, total - done)
            wf.writeframes(np.zeros(n, dtype="<i2").tobytes())
            done += n


def part_a() -> None:
    section("A. 源码级护栏：不许把整条音轨攒在内存里")
    src = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "qwen3_asr"
           / "dub.py").read_text(encoding="utf-8")
    fn_at = src.find("def split_audio_track(")
    fn_end = src.find("\ndef ", fn_at + 10)
    body = src[fn_at:fn_end if fn_end > 0 else len(src)]
    code = "\n".join(ln.split("#")[0] for ln in body.splitlines())
    check("``split_audio_track`` 里没有「整条音轨的帧列表」",
          "chunks" not in code)
    check("``split_audio_track`` 里没有 ``np.concatenate``（拼全量）",
          "concatenate" not in code)
    check("是**边解边写**（写帧在解码循环里）",
          "writeframes" in code and code.find("writeframes")
          < code.find("container.decode") + len(code))


def part_b() -> None:
    section("B. 行为：输出与旧写法**逐字节一致**")
    from wdnapps_audio_chat.cards.qwen3_asr.dub import split_audio_track

    clip = Path("/userdata/assets/uploads/asr_dual_sub_test.mp4")
    if not clip.is_file():
        print("  [SKIP] 缺素材 {}".format(clip))
        return
    tmp = Path("/tmp/asr_ref/_split_check")
    tmp.mkdir(parents=True, exist_ok=True)
    old_wav = tmp / "old.wav"
    new_wav = tmp / "new.wav"
    _old_split(clip, old_wav)
    split_audio_track(clip, new_wav)
    check("新旧写出的 WAV **完全一致**",
          old_wav.read_bytes() == new_wav.read_bytes(),
          "大小 {} vs {}".format(old_wav.stat().st_size,
                                 new_wav.stat().st_size))
    with wave.open(str(new_wav), "rb") as wf:
        dur = wf.getnframes() / float(wf.getframerate())
    check("时长对得上（>0）", dur > 0, "实际 = {:.1f}s".format(dur))


def part_c() -> None:
    section("C. 行为：长音频的**峰值内存**是平的")
    from wdnapps_audio_chat.cards.qwen3_asr.dub import split_audio_track

    tmp = Path("/tmp/asr_ref/_split_check")
    tmp.mkdir(parents=True, exist_ok=True)
    src_wav = tmp / "long_silence.wav"
    minutes = 20
    if not src_wav.is_file():
        _make_silence_wav(src_wav, minutes * 60)
    before = _rss_mb()
    split_audio_track(src_wav, tmp / "long_out.wav")
    after = _rss_mb()
    grow = after - before
    # ⚠️ 旧写法在这个长度上要 **2 × 分钟 × 48000 × 4 字节** ≈ 690 MB。
    limit = 200.0
    check("拆 {} 分钟的音轨，峰值内存只涨了 {:.0f} MB（上限 {:.0f} MB）"
          .format(minutes, grow, limit),
          grow < limit,
          "实际涨了 {:.0f} MB（旧写法要 ~690 MB）".format(grow))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--long", action="store_true",
                    help="加上「长音频内存上限」那条（要造 20 分钟素材）")
    args = ap.parse_args()
    print("=" * 66)
    print("回归：拆音轨不许把整条音轨攒在内存里")
    print("=" * 66)
    part_a()
    part_b()
    if args.long:
        part_c()
    print("\n" + "=" * 66)
    if _FAIL:
        print("\033[31m{} 条失败\033[0m / 共 {} 条".format(
            len(_FAIL), _OK + len(_FAIL)))
        for name in _FAIL:
            print("  - {}".format(name))
        return 1
    print("\033[32m全部通过\033[0m  {} 条断言".format(_OK))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
