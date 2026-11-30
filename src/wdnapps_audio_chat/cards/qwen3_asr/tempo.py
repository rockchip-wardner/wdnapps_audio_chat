"""逐句变速（time-stretch）：把一段 PCM 变成**指定长度**（音高不变）。

⚠️ **为什么要这个模块**（2026-11-30 用户要求「配音与原生等长」）——
配音导出要**逐句**把译文压/拉到「原声那句的时间窗」里：

* 原声第 i 句占 ``[start_i, end_i]``；
* TTS 念第 i 句的时长是 ``D_i``（**不知道**，只能合成出来才知道）；
* ⇒ 需要把这段 PCM **变速**成 ``end_i - start_i`` 秒 ⇒ 变速比
  ``r_i = D_i / (end_i - start_i)``；
* ⇒ 变速后**这一句正好在原声那句说完的时候说完** ⇒ 音画天然等长。

⚠️ **为什么用 sox 而不是自己写 WSOLA**（实测过的理由）——

* sox 14.4.2 板上就有；同传队列的**播放变速**早就在用它
  （``cards/tts/api.py`` 的 ``AplayWriter(..., tempo=req.tempo)``）⇒ 有先例；
* **长度精度实测 ≤ 0.02 ms**（一个采样点以内）：ratio 0.7~2.0、输入
  0.15~8.7 s 的**真实 TTS 语音**，期望长度与实得长度的误差全部 ≤ 0.02 ms
  ⇒ 「逐句精确填满原声窗口」是**可保证**的（这是本模块存在的根本理由 ——
  自己写 WSOLA 要同时保证「输出长度正好等于目标」和「不产生咔哒声」，
  两件都容易做错）；
* 单次调用约 **35 ms**（含进程启动）⇒ 171 句约 6 s，相对十几分钟的
  TTS 合成是零头；
* sox 的 ``tempo`` 是**保音高**的时基压缩（WSOLA 类算法）⇒ 变速不会
  把声音变调（变调会毁掉音色）。

⚠️ **代价（用户已知的取舍）**：逐句变速 ⇒ **语速忽快忽慢**。
比值小的句子被拉慢、比值大的句子被压快 ⇒ 整体听感不如全局统一变速自然。
这是用户明确选的路子（要「每句严格对齐原声」），不是缺陷。

⚠️⚠️ **限幅时绝不切词**（2026-11-30 定）：变速比被限幅 ⇒ 输出比目标长
⇒ **只补不裁** ⇒ 宁可让这句超时、后面几句跟着往后挪，**也不能把句子拦腰
切断**（"Hello wor—" 被砍掉是最糟的结果）。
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

#: **变速比的安全区间** —— 超出就不硬压。
#:
#: ⚠️ **为什么上限放到 3.5**（实测定的）：真机《圆桌派》中间 3 分钟里，
#: **碎片句**（原声只说了一个字，窗口 0.5~0.6 s）配上英文译文需要
#: **2.5~3.0×** 的变速才能塞进去 ⇒ 上限太低 ⇒ 这些句就**对不齐**
#: ⇒ 后面几句全跟着往后挪 ⇒ 整条音轨反而更长。
#:
#: ⚠️ **代价**：3.5× 的句子会**听不太清**。这是「每句严格对齐」与
#: 「听得清」之间的取舍 —— 用户选了前者，所以把范围放宽、并**如实报告**
#: 哪些句被压得最狠。
#:
#: ⚠️ 下限 0.5：再慢就是「拖长音」，听感很怪。
#:
#: ⇒ **超界的句子不保证正好填满原声窗口**：压不动的那句会**超时**，
#: 于是**后面几句跟着往后挪**（落位规则 ``start = max(原声起点, 上一句结束)``）
#: ⇒ 这种句子会被**单独记下来**（``over_long``），页面上说清楚。
TEMPO_MIN = 0.4
TEMPO_MAX = 3.5

#: 变速比在 ``1 ± 该值`` 内就**当作不需要变速** ⇒ 不调 sox。
#:
#: ⚠️ **为什么**（实测）：ratio = 1.0 时 sox 的输出长度误差是 0.00 ms，
#: 但它会**把音频重采样一遍**（多一次有损处理 + 多 10 ms 进程开销）
#: ⇒ 完全没必要。
TEMPO_EPS = 0.005


class TempoFitter:
    """把 PCM 段落变速成**指定长度**。

    用法::

        fitter = TempoFitter(workdir)
        arr2, ratio, note = fitter.fit(arr, rate, target_samples)

    ⚠️ **一个 fitter 管一次导出** —— 它内部记着统计（哪些句变速了、
    比值多少、哪些句超界），最后用 :meth:`summary` 汇总成人话。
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
        self._n = 0
        self._ratios: List[float] = []
        self._over_long: List[Dict[str, Any]] = []
        self._failed = 0

    # ------------------------------------------------------------------ #
    def close(self) -> None:
        """删掉临时目录（只有自己建的时候才删）。"""
        if self._own_dir:
            shutil.rmtree(self._dir, ignore_errors=True)

    # ------------------------------------------------------------------ #
    def fit(self, arr: np.ndarray, rate: int, target_samples: int
            ) -> Tuple[np.ndarray, float, float, str]:
        """把 ``arr`` 变成**恰好** ``target_samples`` 个样本（保音高）。

        返回 ``(新数组, 实际变速比, 需要的变速比, 说明)``：

        * ``说明`` 为空 ⇒ 一切正常；
        * ``"sox 不可用"`` ⇒ 没变速（保留原样）；
        * ``"超范围"`` ⇒ 变速比被限幅过（这一句**没有**正好填满窗口）。

        ⚠️ **「需要的变速比」与「实际变速比」分开报** —— 页面和回归要靠它
        区分两种句子：

        * 两者相等 ⇒ 这一句**压进去了** ⇒ 它会**正好**在原声说完时说完；
        * 需要 > 实际 ⇒ 这一句**压不进去**（限幅了）⇒ 它会**轻微超时**
          ⇒ **不能**拿它去断言「严格对齐」。
        """
        arr = np.asarray(arr, dtype="<f4")
        n0 = int(arr.size)
        if n0 <= 0 or int(target_samples) <= 0:
            return arr, 1.0, 1.0, "跳过"

        want_ratio = n0 / float(int(target_samples))
        eff = min(max(want_ratio, self.tempo_min), self.tempo_max)
        clamped = abs(eff - want_ratio) > 1e-6

        if abs(eff - 1.0) <= TEMPO_EPS:
            out = arr
            ratio = 1.0
        else:
            out = self._sox_tempo(arr, rate, eff)
            if out is None or out.size == 0:
                self._failed += 1
                return arr, want_ratio, want_ratio, "sox 不可用"
            ratio = eff

        # ⚠️⚠️ **限幅时只补不裁**（2026-11-30 改）——
        #
        # 变速比被限幅（译文太长、压不动）时，sox 的输出**比目标长**
        # ⇒ 如果照常裁到目标长度 ⇒ **句子被拦腰切断**（"Hello wor—" 被砍掉）
        # ⇒ 那是最糟的结果（我在分析报告里把「句子重叠」判为不可用，
        # 就是因为这个）。
        #
        # ⇒ 限幅时**保留完整音频**（宁可这句超时、后面几句跟着往后挪，
        # 也不能切词）⇒ 并把它记进 ``over_long``。
        if clamped:
            out = self._pad_only(out, int(target_samples))
        else:
            out = self._fit_exact(out, int(target_samples))
        self._n += 1
        self._ratios.append(float(ratio))
        if clamped:
            self._over_long.append({"ratio": float(want_ratio),
                                    "used": float(eff),
                                    "over_sec": round(
                                        (out.size - int(target_samples))
                                        / float(max(1, rate)), 3)})
            return out, float(ratio), float(want_ratio), "超范围"
        return out, float(ratio), float(want_ratio), ""

    # ------------------------------------------------------------------ #
    @staticmethod
    def _fit_exact(arr: np.ndarray, target: int) -> np.ndarray:
        """裁/补到**正好** ``target`` 个样本。

        ⚠️ sox 的输出长度误差 ≤ 0.02 ms ⇒ 这里只差**一两个采样点**
        ⇒ 裁掉/补零即可（补零的那点是一帧都不到，听不出来）。
        """
        n = int(arr.size)
        if n == target:
            return arr
        if n > target:
            return arr[:target]
        pad = np.zeros(target - n, dtype="<f4")
        return np.concatenate([arr, pad])

    @staticmethod
    def _pad_only(arr: np.ndarray, target: int) -> np.ndarray:
        """**只补不裁**到至少 ``target`` 个样本。

        ⚠️ 限幅时用这个 ⇒ **绝不切掉句子尾巴**（见 :meth:`fit` 的说明）。
        """
        n = int(arr.size)
        if n >= target:
            return arr
        return np.concatenate([arr, np.zeros(target - n, dtype="<f4")])

    # ------------------------------------------------------------------ #
    def _sox_tempo(self, arr: np.ndarray, rate: int,
                   ratio: float) -> Optional[np.ndarray]:
        """用 sox 的 ``tempo`` 效果变速（保音高）。失败返回 ``None``。"""
        self._n_call = getattr(self, "_n_call", 0) + 1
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
        rs = sorted(self._ratios)
        out: Dict[str, Any] = {
            "scaled": len(rs),
            "failed": self._failed,
            "over_long": len(self._over_long),
            "ratio_min": round(rs[0], 4) if rs else 1.0,
            "ratio_max": round(rs[-1], 4) if rs else 1.0,
            "ratio_median": round(rs[len(rs) // 2], 4) if rs else 1.0,
        }
        if self._over_long:
            out["over_long_items"] = self._over_long[:20]
        return out

    def human(self) -> str:
        """一句话人话（写进作业的 warnings）。"""
        s = self.summary()
        if not s["scaled"]:
            return ""
        return ("逐句变速：{} 句按原声窗口压缩/拉伸，变速比 {:.2f}~{:.2f}"
                "（中位 {:.2f}）".format(
                    s["scaled"], s["ratio_min"], s["ratio_max"],
                    s["ratio_median"]))
