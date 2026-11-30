"""全局统一变速（**固定节奏**）：整条配音用**同一个**变速比压到与原片等长。

⚠️ **为什么是「全局一个比值」而不是「每句一个比值」**（2026-11-30 定）——
上一版做的是**逐句变速**（每句按自己的时间窗单独压）：

* 技术指标很漂亮 —— 每句都**分毫不差**地对齐到「原声说完那句的那一刻」
  （实测误差 0.0000 s），整条音轨与原片**等长**；
* ⚠️⚠️ **但用户实测后判定不可用**：「**音频变化的没法听**」——
  逐句变速的变速比在 **0.48× ~ 3.50×** 之间**忽快忽慢**（碎片句被压到
  3.5 倍、正常句接近 1.0 倍）⇒ 听感是「一个人一会儿正常说话、
  一会儿像快进」⇒ **技术对齐 ≠ 听得下去**。

⇒ **改成全局统一**：整条音轨用**同一个**变速比 ⇒ **语速全程一致**
（固定节奏）⇒ 同时保住「与原生等长」。

⚠️ **实测数据（真机《圆桌派》前 10 分钟，171 句，中文 → 英文）**：

| | 原始 | `sox tempo 1.2093`（全局） |
|---|---|---|
| 时长 | 725.608 s | **600.023 s**（目标 600 s，差 0.023 s） |
| 峰值 | 14535 | **14535**（**无削顶**） |
| RMS | 1708.6 | **1707.0**（**响度不变**） |
| 语速 | 3.28 音节/秒 | **3.960 音节/秒**（人类 3.5~4.5 ✔） |
| CPU | — | **1.06 s** / 12 分钟 |

⚠️ **为什么用 sox 而不是自己写 WSOLA**（实测过的理由）——

* sox 14.4.2 板上就有；同传队列的**播放变速**早就在用它
  （``cards/tts/api.py`` 的 ``AplayWriter(..., tempo=req.tempo)``）⇒ 有先例；
* sox 的 ``tempo`` 是**保音高**的时基压缩（WSOLA 类算法）⇒ 变速不会
  把声音变调（变调会毁掉音色）；
* **长度精度实测 ≤ 0.02 ms**（一个采样点以内）⇒ 「压完正好装得下」
  是**可保证的**；
* 单次调用约 **35 ms**（含进程启动）⇒ 171 句约 6 s，相对十几分钟的
  TTS 合成是零头。

⚠️ **代价**：全局变速比由「配音总语音时长 ÷ 原声语音总时长」决定 ⇒
**整个片子是同一个语速**。中文→英文约 **1.2×**（终点 ~4 音节/秒，
仍在人类区间）。比值更高就会明显发飘 ⇒ 所以有**上限**（见 ``TEMPO_MAX``）。

⚠️⚠️ **绝不变速失败就丢音频**：sox 挂了就**原样保留**（宁可不变速，
也不能让某一句变哑/丢失）⇒ 见 :meth:`GlobalTempo.apply`。
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

#: sox 可执行文件（找不到就退化成「不变速」）。
SOX_BIN = shutil.which("sox") or "/usr/bin/sox"

#: **全局变速比的区间**。
#:
#: ⚠️ **上限 1.35**：1.35× ≈ 4.4 音节/秒，还在人类区间上沿；再快就
#: 「不像人说话」了。**够用吗**：中文→英文实测需要 1.21× ⇒ 余量充足。
#:
#: ⚠️ **下限 0.85**：配音比原声**短**时不要硬拉慢（听着更怪）⇒
#: 宁可不变速、最后补一段静音（音轨照样与原片等长）。
TEMPO_MIN = 0.85
TEMPO_MAX = 1.35

#: 变速比在 ``1 ± 该值`` 内就**当作不需要变速** ⇒ 不调 sox。
#:
#: ⚠️ **为什么**（实测）：ratio = 1.0 时 sox 的输出长度误差是 0.00 ms，
#: 但它会**把音频重采样一遍**（多一次有损处理 + 多 10 ms 进程开销）
#: ⇒ 完全没必要。
TEMPO_EPS = 0.005


class GlobalTempo:
    """整条音轨用**同一个**变速比（保音高）。

    用法::

        tempo = GlobalTempo()
        ratio = tempo.set_ratio(1.21)      # 解出来的全局比值
        out = tempo.apply(arr, rate)       # 每句都用它变速
        tempo.close()

    ⚠️ **一个实例管一次导出** —— 它内部记着统计（压了多少秒、失败几次），
    最后用 :meth:`summary` / :meth:`human` 汇总成人话。
    """

    def __init__(self, workdir: Optional[Path] = None,
                 tempo_min: float = TEMPO_MIN,
                 tempo_max: float = TEMPO_MAX) -> None:
        self.tempo_min = float(tempo_min)
        self.tempo_max = float(tempo_max)
        self._own_dir = workdir is None
        self._dir = Path(workdir) if workdir is not None else Path(
            tempfile.mkdtemp(prefix="qwen3-tempo-"))
        self._dir.mkdir(parents=True, exist_ok=True)
        self._ratio = 1.0
        self._n_call = 0
        self._applied = 0
        self._failed = 0
        self._in_sec = 0.0
        self._out_sec = 0.0

    # ------------------------------------------------------------------ #
    def close(self) -> None:
        """删掉临时目录（只有自己建的时候才删）。"""
        if self._own_dir:
            shutil.rmtree(self._dir, ignore_errors=True)

    # ------------------------------------------------------------------ #
    @property
    def ratio(self) -> float:
        """当前采用的**全局**变速比（所有句子都一样）。"""
        return float(self._ratio)

    def set_ratio(self, ratio: float) -> float:
        """设定全局变速比（超界会被限幅）⇒ 返回**实际采用**的值。"""
        r = float(ratio)
        if not (r > 0):
            r = 1.0
        self._ratio = float(min(max(r, self.tempo_min), self.tempo_max))
        return self._ratio

    # ------------------------------------------------------------------ #
    def apply(self, arr: np.ndarray, rate: int) -> np.ndarray:
        """按**全局比值**把这一段变速（保音高）。

        ⚠️ **失败就原样返回**（不丢音频、不静默变哑）⇒ 调用方拿到的一定
        是能播的音频；失败次数记在 :meth:`summary` 里。
        """
        arr = np.asarray(arr, dtype="<f4")
        n0 = int(arr.size)
        if n0 <= 0:
            return arr
        if abs(self._ratio - 1.0) <= TEMPO_EPS:
            self._applied += 1
            self._in_sec += n0 / float(max(1, rate))
            self._out_sec += n0 / float(max(1, rate))
            return arr
        out = self._sox_tempo(arr, rate, self._ratio)
        if out is None or out.size == 0:
            self._failed += 1
            self._in_sec += n0 / float(max(1, rate))
            self._out_sec += n0 / float(max(1, rate))
            return arr
        self._applied += 1
        self._in_sec += n0 / float(max(1, rate))
        self._out_sec += out.size / float(max(1, rate))
        return out

    # ------------------------------------------------------------------ #
    def _sox_tempo(self, arr: np.ndarray, rate: int,
                   ratio: float) -> Optional[np.ndarray]:
        """用 sox 的 ``tempo`` 效果变速（保音高）。失败返回 ``None``。"""
        self._n_call += 1
        base = self._dir / ("seg-%d" % self._n_call)
        src = base.with_suffix(".in.raw")
        dst = base.with_suffix(".out.raw")
        try:
            arr.astype("<f4").tofile(str(src))
            proc = subprocess.run(
                [SOX_BIN,
                 "-t", "raw", "-r", str(int(rate)),
                 "-e", "floating-point", "-b", "32", "-c", "1", str(src),
                 "-t", "raw", "-e", "floating-point", "-b", "32", "-c", "1",
                 str(dst),
                 "tempo", "%.6f" % float(ratio)],
                capture_output=True, timeout=120)
            if proc.returncode != 0 or not dst.is_file():
                return None
            return np.fromfile(str(dst), dtype="<f4")
        except Exception:  # noqa: BLE001
            return None
        finally:
            for p in (src, dst):
                try:
                    p.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------------ #
    def summary(self) -> Dict[str, Any]:
        """统计（给页面上的一句话 / 回归断言用）。"""
        return {
            "ratio": round(float(self._ratio), 4),
            "scaled": int(self._applied),
            "failed": int(self._failed),
            "in_sec": round(float(self._in_sec), 3),
            "out_sec": round(float(self._out_sec), 3),
        }

    def human(self) -> str:
        """一句话人话（写进作业的 warnings）。"""
        s = self.summary()
        if not s["scaled"] or abs(s["ratio"] - 1.0) <= TEMPO_EPS:
            return ""
        return ("全局统一变速：整条配音按 {:.2f}× 变速（**语速全程一致**），"
                "语音 {:.1f} s → {:.1f} s".format(
                    s["ratio"], s["in_sec"], s["out_sec"]))


def union_length(spans: List[Tuple[float, float]]) -> float:
    """一组区间（可能有重叠）的**并集长度**。

    ⚠️ **为什么不用「求和」** —— ASR 的时间戳是 chunk 级锚点内线性插值
    ⇒ **相邻句的窗口会重叠**（实测：句 10 ``[66.00,66.60]``、句 11
    ``[66.00,74.00]`` 都从 66.00 起）⇒ 直接求和会把重叠部分**算两遍**
    ⇒ 算出来的「原声语音总时长」偏大 ⇒ 变速比偏大 ⇒ 压得过度。
    """
    if not spans:
        return 0.0
    merged: List[List[float]] = []
    for s, e in sorted((float(a), float(b)) for a, b in spans):
        if e <= s:
            continue
        if merged and s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1][1] = e
        else:
            merged.append([s, e])
    return float(sum(e - s for s, e in merged))
