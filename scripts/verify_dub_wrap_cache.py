#!/usr/bin/env python3
# coding=utf-8
"""回归：烧字幕的**折行结果按 cue 缓存**（2026-12-01，O5）。

背景
----
``video_burn.py::_SubtitlePainter.paint()`` 是**每帧**调一次的，而
``_wrap()`` 里**每个字符**都要做一次字体测量（``MaliText.measure``）：

.. code-block:: text

    3 分钟片子 × 25 fps = 4500 帧 × 2 条字幕 × ~18 字 ≈ **16 万次**测量
    ⇒ 实测烧字幕段多花 **~3.4 s**（该段共 ~26 s）

⇒ 而**同一句字幕在它显示的那几十帧里是同一个字符串** ⇒ 折行结果
**只算一次**就够了。

本脚本断言
----------

1. 源码级：``_wrap`` 有缓存、``_wrap_uncached`` 才是真算法；
2. 行为级：同一个文本折行 **N 次** ⇒ ``measure`` 的调用次数**不随 N 增长**
   （缓存命中 ⇒ 只量一次）；
3. 行为级：**不同的文本**各量一次（缓存不能把不同文本混为一谈）；
4. 行为级：缓存**不改变折行结果**（与不缓存时逐字相同）。

跑法
====

.. code-block:: text

    <wdnwebui>/.venv/bin/python -u scripts/verify_dub_wrap_cache.py

⚠️ 需要 ``wdnav.mali.MaliText``（板端 SDK）⇒ **在板子上跑**。
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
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
        print(f"  \033[32mPASS\033[0m {name}")
    else:
        _FAIL.append(name)
        print(f"  \033[31mFAIL\033[0m {name} {extra}")


def section(title: str) -> None:
    print(f"\n\033[1m{title}\033[0m")


# --------------------------------------------------------------------------- #
# A. 源码级                                                                   #
# --------------------------------------------------------------------------- #
def part_a() -> None:
    section("A. 源码级：折行有缓存")
    src = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "qwen3_asr"
           / "video_burn.py").read_text(encoding="utf-8")
    check("有 _wrap_cache（缓存字典）", "_wrap_cache" in src)
    check("_wrap 先查缓存再算", "self._wrap_cache.get(key)" in src)
    check("真算法搬到了 _wrap_uncached", "def _wrap_uncached" in src)
    check("缓存的键带 max_w（宽度变了折行就变）",
          "key = (s, int(max_w))" in src)


# --------------------------------------------------------------------------- #
# B. 行为级：测量次数不随帧数增长                                            #
# --------------------------------------------------------------------------- #
def part_b() -> None:
    section("B. 行为级：同一句字幕折 N 次，只量一次")
    from wdnapps_audio_chat.cards.qwen3_asr.video_burn import _SubtitlePainter

    painter = _SubtitlePainter(640, 360)

    # ⇒ 在 ``measure`` 上包一层计数器（**不改** SDK）。
    calls = {"n": 0}
    real_measure = painter._text.measure

    def _counting_measure(s):
        calls["n"] += 1
        return real_measure(s)

    painter._text.measure = _counting_measure

    long_text = "这是一句用来把字幕带撑到需要折行的中文文本" * 3

    # ① 先算一次（冷）
    calls["n"] = 0
    first = painter._wrap(long_text, 200)
    cold = calls["n"]
    check("冷启动确实量了很多次（每个字符一次）", cold > 5,
          "冷启动测量 %d 次" % cold)

    # ② 再算 50 次（= 50 帧）
    calls["n"] = 0
    for _ in range(50):
        again = painter._wrap(long_text, 200)
    warm = calls["n"]
    check("**50 次折行一次都没再量**（缓存命中）", warm == 0,
          "又量了 %d 次" % warm)
    check("缓存命中时结果**逐字相同**", again == first,
          "%r vs %r" % (again, first))

    # ③ 不同的文本 ⇒ 各量一次（缓存不能串味）
    calls["n"] = 0
    painter._wrap("另一句完全不同的字幕文本内容", 200)
    other = calls["n"]
    check("**不同的文本要重新量**（缓存没有串味）", other > 0,
          "量了 %d 次" % other)

    # ④ 宽度变了 ⇒ 折行结果变了 ⇒ 缓存键必须带上宽度
    narrow = painter._wrap(long_text, 80)
    check("**宽度不同 ⇒ 折行结果不同**（缓存键带了 max_w）",
          narrow != first,
          "窄 %d 行 / 宽 %d 行" % (len(narrow), len(first)))

    # ⑤ 折行结果本身不能被缓存改坏（逐字对照裸算法）
    painter._wrap_cache.clear()
    with_cache = painter._wrap(long_text, 200)
    painter._wrap_cache.clear()
    painter._text.measure = real_measure
    bare = painter._wrap_uncached(long_text, 200)
    check("缓存版与裸算法**结果完全一致**", with_cache == bare,
          "%r vs %r" % (with_cache, bare))


def main() -> int:
    print("=" * 72)
    print("烧字幕：折行结果按 cue 缓存（O5）")
    print("=" * 72)
    part_a()
    part_b()
    print("\n" + "=" * 72)
    if _FAIL:
        print(f"\033[31m{len(_FAIL)} 条断言没过\033[0m")
        for f in _FAIL:
            print("  - %s" % f)
        return 1
    print(f"\033[32m全部通过（{_OK} 条）\033[0m")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
