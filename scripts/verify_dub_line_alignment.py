#!/usr/bin/env python3
# coding=utf-8
"""回归：**配音导出烧的字幕行**必须与**卡片画面字幕的行**逐行一致。

问题
====

用户报（真机《圆桌派》10 分钟导出）：

1. 导出里「未翻译」的句子有好几条；
2. **导出里的分行和画面字幕对不上** —— 画面是 3 行，导出合成成 1 句。

口径（2026-11-30 改）
====================

字幕的**显示单位是行**（42 列 / 7 秒 ⇒ 行**可以**是句子的一部分），
而**翻译 / 配音的单位必须是完整的句** ⇒ 三种身份、三个单元：

=========  ==============  ==========================
身份        单元             谁用
=========  ==============  ==========================
显示        **行**（句内折行）  画面字幕 / 烧字幕的排版
翻译        **句**            MT 模型
配音        **句**            TTS
=========  ==============  ==========================

⇒ 导出烧的字幕**一条 = 一句**（中英一一对应）⇒ 与画面对比的是**句**，
不是行 ⇒ 画面上的行要**按句合并**之后再比。

根因（见 ``docs/DUB_EXPORT_LINE_ALIGNMENT_REPORT.md``）：导出走的是
**句级**翻译（``tr_mode="sentence"``），而画面字幕是**行级**（前端
``_epochLines``）⇒ 两套切分口径 ⇒ 行数对不上（170 句 vs 296 行）。

修法
====

导出改走**「后端切行」**模式（``tr_mode="backend_line"``）：后端按
**前端口径**切行、逐行翻译 ⇒ 导出的行 == 画面的行。

本脚本量的是**同一件事**
========================

1. 开真浏览器停在卡片页 ⇒ **导出作业的识别轮次会通过 WS 推到页面**
   ⇒ 页面上的**画面字幕**就是这次导出的那一次识别；
2. 跑一次**真机**配音导出 ⇒ 拿到导出烧的字幕行；
3. **逐行比对**两边的文本。

⇒ 顺带量「有没有未翻译的行」（慢档兜底之后应该基本没有）。

跑法
====

.. code-block:: text

    <wdnwebui>/.venv/bin/python -u scripts/verify_dub_line_alignment.py

⚠️ **会真的跑一遍识别 + 翻译 + TTS + 烧字幕**（40 秒素材 ⇒ 几分钟）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_HOST = REPO.parent.parent.parent

for _p in (str(_HOST), str(_HOST / "scripts"), str(REPO / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault(
    "NODE_EXTRA_CA_CERTS",
    "/home/rockchip/.config/wdnwebui/tls/ca.pem")

from playwright.sync_api import sync_playwright  # noqa: E402

from active_app_guard import (  # noqa: E402
    install as install_active_app_guard,
    install_active_app_spoof,
)

BASE = "https://127.0.0.1:8000"
CARD = "qwen3-asr"

#: 40 秒**真实中文对谈**（``scripts/make_asr_line_align_clip.py`` 造的）。
CLIP = "/userdata/assets/uploads/asr_zh_line_align_test.mp4"

_OK = 0
_FAIL: list = []


def check(name: str, cond: bool, extra: str = "") -> None:
    global _OK
    if cond:
        _OK += 1
        print("  \033[32mPASS\033[0m {}".format(name))
    else:
        _FAIL.append(name)
        print("  \033[31mFAIL\033[0m {}  {}".format(name, extra))


def section(title: str) -> None:
    print("\n" + "=" * 68)
    print(title)
    print("=" * 68)


def api(method: str, path: str, payload=None, base: str = BASE,
        timeout: int = 120):
    url = base + path
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body or "{}")
        except Exception:  # noqa: BLE001
            return e.code, {"raw": body}
    except Exception as e:  # noqa: BLE001
        return -1, {"error": repr(e)}


#: 页面探针：取「画面字幕的行」+ WS 状态 + 轮次数。
PROBE = """
() => {
  const A = window.Qwen3Asr;
  const tl = (A && A._buildSubTimeline) ? A._buildSubTimeline().lines : [];
  return {
    ws: (A && A.ws) ? A.ws.readyState : -1,
    rounds: (A && A.rounds) ? A.rounds.length : 0,
    lines: tl.map((l) => (l.words || []).map((w) => w.text).join('')),
    times: tl.map((l) => [l.start, l.end]),
  };
}
"""


#: 句末标点（与后端 ``_SUB_HARD_END_RE`` 同口径）。
_TERM_END = ("。", "！", "？", "!", "?", "…", ".")


def _norm(text: str) -> str:
    """比的时候把空白**压掉**（行尾的空格不算内容）。"""
    return re.sub(r"\s+", "", text or "")


def _merge_to_sentences(lines: list) -> list:
    """把画面的**行**按句合并（句末标点收尾）。

    ⚠️ 画面的行是**句内折行** ⇒ 一句占 1~N 行 ⇒ 合并回去就是句 ⇒ 才能
    和导出的**句**逐句比对。
    """
    out = []
    cur = []
    for t in lines:
        cur.append(t)
        if str(t or "").rstrip().endswith(_TERM_END):
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return out


def _ensure_models() -> bool:
    """ASR / 翻译 / TTS 三个模型都得在跑。"""
    _, snap = api("GET", "/api/compute")
    insts = snap.get("instances") or []
    running = {i.get("model_id") for i in insts if i.get("status") == "running"}
    need = {"qwen3-asr", "hy-mt-1-5", "qwen3-tts"}
    missing = need - running
    if missing:
        print("  … 模型没在跑: {}（起一下）".format(", ".join(sorted(missing))))
    for model in sorted(missing):
        api("POST", "/api/compute/instances",
            {"model": model, "npu_index": 0}, timeout=300)
    deadline = time.time() + 300
    while time.time() < deadline:
        _, snap = api("GET", "/api/compute")
        running = {i.get("model_id") for i in (snap.get("instances") or [])
                   if i.get("status") == "running"}
        if not (need - running):
            return True
        time.sleep(5)
    return False


def _wait_job(base: str, job_id: str, limit: float = 2400.0) -> dict:
    """按**作业 id**等（``/dub/status`` 只返回最新那个作业）。"""
    deadline = time.time() + limit
    last_phase = ""
    while time.time() < deadline:
        st = api("GET", "/api/qwen3-asr/dub/status", base=base)[1]
        if isinstance(st, dict) and str(st.get("id") or "") == str(job_id):
            phase = "{} {}".format(st.get("state"), st.get("phase"))
            if phase != last_phase:
                print("  … {}".format(phase))
                last_phase = phase
            if st.get("state") in ("done", "error", "stopped"):
                return st
        time.sleep(2.0)
    return api("GET", "/api/qwen3-asr/dub/status", base=base)[1]


def main() -> int:
    global BASE, CLIP
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--clip", default=CLIP)
    ap.add_argument("--target", default="en")
    args = ap.parse_args()
    BASE = args.base
    CLIP = args.clip

    print("=" * 68)
    print("回归：配音导出的字幕行 == 卡片画面字幕的行")
    print("=" * 68)

    section("A. 前置")
    if not Path(CLIP).is_file():
        print("❌ 素材不存在：{}".format(CLIP))
        print("   先跑: .venv/bin/python scripts/make_asr_line_align_clip.py")
        return 1
    print("  素材: {}（{}）".format(CLIP, Path(CLIP).stat().st_size // 1024))
    if not _ensure_models():
        check("ASR / 翻译 / TTS 模型都在跑", False, "起不来")
        return 1
    check("ASR / 翻译 / TTS 模型都在跑", True)

    # ⚠️ **先把上一轮的识别结果清掉** —— 页面会把它恢复出来 ⇒ 量的就不是
    #    这次导出的那一次识别了。
    api("POST", "/api/qwen3-asr/reset")

    errors: list = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 1000},
                                  ignore_https_errors=True)
        install_active_app_guard(ctx)
        install_active_app_spoof(ctx)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append("[pageerror] {}".format(e)))
        page.goto("{}#{}".format(BASE, CARD), wait_until="networkidle")
        page.wait_for_timeout(2500)
        skip = page.locator("#wd-wizard-root-qwen3-asr .wd-wizard-skip-btn").first
        if skip.count() and skip.is_visible():
            skip.click()
            page.wait_for_timeout(1200)
        page.wait_for_selector("#page-{}:not(.hidden)".format(CARD), timeout=15000)

        section("B. 起配音导出（真机：识别 → 逐行翻译 → TTS → 烧字幕）")
        # ⚠️ **等 WS 连上** —— 导出的识别轮次要靠它推到页面 ⇒ 页面上的
        #    「画面字幕」才是**这一次**识别的字幕。
        ws_ok = False
        for _ in range(40):
            st = page.evaluate(PROBE)
            if st.get("ws") == 1:
                ws_ok = True
                break
            page.wait_for_timeout(500)
        check("页面的 WS 连上了（导出轮次能推到页面）", ws_ok)

        code, d = api("POST", "/api/qwen3-asr/dub/start", {
            "kind": "video", "path": CLIP, "target_lang": args.target,
            "ref_speaker": "news_female"})
        check("导出接口接受了作业", code == 200 and (d or {}).get("ok"),
              "得到 {} {}".format(code, d))
        if code != 200 or not (d or {}).get("ok"):
            browser.close()
            return 1
        job_id = str((d or {}).get("id") or "")

        st = _wait_job(BASE, job_id)
        print("  状态: {} | {} | {}".format(st.get("state"), st.get("phase"),
                                          st.get("error") or ""))
        check("导出作业成功", st.get("state") == "done",
              "得到 {} {}".format(st.get("state"), st.get("error")))

        # ⚠️ **等页面把最后一轮也收到** —— 作业 done 之后 WS 可能还有几帧
        #    在路上 ⇒ 立刻读会少最后一行。
        page.wait_for_timeout(3000)
        card = page.evaluate(PROBE)

        section("C. 逐句比对：卡片画面字幕 vs 导出烧的字幕")
        card_lines = [t for t in (card.get("lines") or [])]
        card_sents = _merge_to_sentences(card_lines)
        sent = st.get("sentences") or []
        dub_sents = [str(s.get("orig") or "") for s in sent]
        print("  画面字幕 {} 行 → {} 句 / 导出 {} 句（页面收到 {} 轮）".format(
            len(card_lines), len(card_sents), len(dub_sents), card.get("rounds")))

        check("卡片画面字幕有行", len(card_lines) > 0,
              "得到 {} 行".format(len(card_lines)))
        check("导出有句", len(dub_sents) > 0,
              "得到 {} 句".format(len(dub_sents)))

        same_n = len(card_sents) == len(dub_sents)
        check("句数一致", same_n,
              "画面 {} 句 / 导出 {} 句".format(len(card_sents), len(dub_sents)))

        if card_sents and dub_sents:
            n = min(len(card_sents), len(dub_sents))
            first_bad = -1
            for i in range(n):
                if _norm(card_sents[i]) != _norm(dub_sents[i]):
                    first_bad = i
                    break
            check("逐句文本一致", first_bad < 0,
                  "第 {} 句开始不一样".format(first_bad + 1))
            if first_bad >= 0:
                lo = max(0, first_bad - 2)
                for i in range(lo, min(n, first_bad + 3)):
                    mark = "  <<<" if i == first_bad else ""
                    print("    [{}] 画面: {!r}".format(i, card_sents[i]))
                    print("    [{}] 导出: {!r}{}".format(i, dub_sents[i], mark))
            else:
                for i in range(min(n, 3)):
                    print("    [{}] {!r}".format(i, card_sents[i]))

        section("D. 导出质量：没有「未翻译」的行")
        empty = [i for i, s in enumerate(sent) if not str(s.get("trans") or "").strip()]
        check("每一行都有译文（没有「（未翻译）」）", not empty,
              "{} 行没译文：{}".format(len(empty), empty[:8]))
        warns = " ".join(str(w) for w in (st.get("warnings") or []))
        check("作业没有「没翻出来」的告警", "没翻出来" not in warns,
              "得到 {}".format(warns[:200]))

        # ⚠️⚠️ **导出的每一句都必须是完整的句子** —— 这是「翻译 / 配音的
        #    单位 = 句」的核心断言：模型看到的是完整的话 ⇒ 不会猜。
        #    （用户报过「么新的见地？OK。」被猜成 "No new ideas?"。）
        frag = [t for t in dub_sents if not t.rstrip().endswith(_TERM_END)]
        check("导出的每一句都是**完整的句子**（没有半句）", not frag,
              "{} 句是半句：{}".format(len(frag), [t[:30] for t in frag[:5]]))
        lens = [len(_norm(t)) for t in dub_sents]
        check("导出的句都**不长**（不是三行合并出来的大句子）",
              bool(lens) and max(lens) <= 90,
              "最长 {} 字（共 {} 句）".format(max(lens) if lens else 0, len(lens)))

        check("页面没有 JS 报错", not errors, "; ".join(errors[:3]))
        browser.close()

    print("\n" + "=" * 68)
    if _FAIL:
        print("\033[31m{} 条失败\033[0m / 共 {} 条".format(len(_FAIL),
                                                          _OK + len(_FAIL)))
        for name in _FAIL:
            print("  - {}".format(name))
        return 1
    print("\033[32m全部通过\033[0m  {} 条断言".format(_OK))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
