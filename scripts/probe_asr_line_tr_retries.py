#!/usr/bin/env python3
"""真机量一量：视频字幕的**行级翻译**到底被要了几次。

背景（2026-12-02）：发现 ``172.16.9.18`` 上那个浏览器页签在**持续**发
``POST /api/qwen3-asr/translate/line``（几十次/分钟）⇒ 本脚本把这件事量化：

* 前端对**每一行没有译文的字幕**都要一次译文（每 600 ms 最多 2 个，
  受服务端队列背压限速）⇒ **一次**是正常的；
* ⚠️ 但如果译文回来了**挂不上那一行**（归位错了）⇒ 前端认为「这行还没
  翻过」⇒ **再要一次**（最多 3 次，间隔 ≥5 s）⇒ 同一行被反复要。

⇒ 本脚本统计「总请求数 / 不同行数 / 单行最多被要几次」：

* 归位正确 ⇒ 总数 ≈ 不同行数（每行 1 次）；
* 归位错误 ⇒ 总数 ≈ 不同行数 × 3（每行 3 次）⇒ **纯浪费算力**。

跑法::

    <wdnwebui>/.venv/bin/python scripts/probe_asr_line_tr_retries.py
"""

from __future__ import annotations

import argparse
import collections
import json
import ssl
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

BASE = "https://127.0.0.1:8000"
CARD = "qwen3-asr"
DEFAULT_VIDEO = "/userdata/assets/uploads/asr_dual_sub_test.mp4"


def _ctx():
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


def _http(base: str, method: str, path: str, payload=None) -> None:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60, context=_ctx()) as r:
            r.read()
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] {method} {path} 失败：{exc}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--video", default=DEFAULT_VIDEO)
    ap.add_argument("--timeout", type=int, default=240)
    args = ap.parse_args()

    # 开实时翻译（目标语言英文 ⇒ 视频是中文 ⇒ 真翻译，不是 skipped）
    _http(args.base, "POST", "/api/qwen3-asr/translate/settings",
          {"enabled": True, "target_lang": "en"})
    _http(args.base, "POST", "/api/qwen3-asr/reset")

    reqs: list = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True,
                                    args=["--no-sandbox", "--disable-gpu"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 1100},
                                  ignore_https_errors=True)
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))

        def _grab(route_obj):
            try:
                body = route_obj.request.post_data_json or {}
            except Exception:  # noqa: BLE001
                body = {}
            reqs.append({"seq": body.get("seq"), "text": (body.get("text") or "")[:40]})
            route_obj.continue_()      # ⚠️ 放行 ⇒ 真翻译

        page.route("**/api/qwen3-asr/translate/line", _grab)

        page.goto(f"{args.base}/#{CARD}", wait_until="networkidle")
        page.wait_for_timeout(2500)
        skip = page.locator("text=跳过向导").first
        if skip.count():
            skip.click()
            page.wait_for_timeout(1500)

        # ⚠️⚠️ **先把「实时翻译」关掉** —— 这一步是为了让视频那些行**在归属
        #    已经是「文件」之后**才开始被要译文 ⇒ 正好是「行级译文被扔错
        #    地方」那个 bug 的触发条件。
        _http(args.base, "POST", "/api/qwen3-asr/translate/settings",
              {"enabled": False, "target_lang": "en"})
        page.wait_for_timeout(1000)

        # 切到「含音轨的视频」页签 ⇒ 行级翻译
        page.click('#asr-source-tabs .asr-source-tab[data-source="video"]')
        page.wait_for_timeout(1200)
        page.fill("#asr-source", args.video)
        page.wait_for_timeout(800)
        page.click("#asr-start-btn", timeout=90000)

        deadline = time.time() + args.timeout
        while time.time() < deadline:
            page.wait_for_timeout(1500)
            st = page.evaluate(
                "() => { const b = document.querySelector('#asr-state-badge');"
                " return b ? (b.dataset.state || b.textContent) : ''; }")
            if st in ("done", "完成", "出错"):
                break
        page.wait_for_timeout(3000)

        # ⚠️⚠️ **触发条件**：用户接着切到「音频文件」页签又跑了一次识别
        #    ⇒ 批次归属变成「文件」⇒ 再切回视频页签时，视频那些行**还没
        #    译文**（这时才开始要）⇒ 要到的译文**归位**对不对，就看这轮。
        page.click('#asr-source-tabs .asr-source-tab[data-source="file"]')
        page.wait_for_timeout(1200)
        page.fill("#asr-source", "/userdata/assets/uploads/asr_en.wav")
        page.wait_for_timeout(800)
        page.click("#asr-start-btn", timeout=90000)
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            page.wait_for_timeout(1500)
            st = page.evaluate(
                "() => { const b = document.querySelector('#asr-state-badge');"
                " return b ? (b.dataset.state || b.textContent) : ''; }")
            if st in ("done", "完成", "出错"):
                break

        # 再切回视频页签 ⇒ 这时**打开**实时翻译 ⇒ 视频那些行开始被要译文
        #
        # ⚠️ **用页面自己的开关**（不要刷新页面）—— 刷新会把视频那份轮次
        #    冲掉（刷新恢复只带服务端**最后那一批** = 音频文件）⇒ 视频的
        #    行就没了 ⇒ 量不到东西。
        page.click('#asr-source-tabs .asr-source-tab[data-source="video"]')
        page.wait_for_timeout(1500)
        page.evaluate("""
        () => {
          const el = document.getElementById('asr-tr-enabled');
          if (el && !el.checked) {
            el.checked = true;
            el.dispatchEvent(new Event('change'));
          }
        }
        """)
        page.wait_for_timeout(2000)
        # 识别完后再等一会儿 ⇒ 让「重试」有机会发生
        page.wait_for_timeout(25000)

        state = page.evaluate("""
        () => {
          const A = window.Qwen3Asr;
          const b = A._srcStates.video;
          return {
            lines: (A._srcStates.video.trLineReq || new Map()).size,
            translated: (b.trLineTr || new Map()).size,
            items: (b.trItems || []).length,
            source: A._source,
            mode: A._trMode,
          };
        }
        """)
        browser.close()

    total = len(reqs)
    per_seq = collections.Counter(r["seq"] for r in reqs)
    distinct = len(per_seq)
    max_per = max(per_seq.values()) if per_seq else 0
    print("\n" + "=" * 68)
    print("行级翻译请求统计")
    print("=" * 68)
    print(f"  总请求数        = {total}")
    print(f"  不同行数(seq)   = {distinct}")
    print(f"  单行最多被要    = {max_per} 次")
    print(f"  视频那份的行数  = {state['lines']}")
    print(f"  真正挂上译文的行= {state['translated']}")
    print(f"  译文条目数      = {state['items']}")
    if reqs:
        print("  前 6 条请求：")
        for r in reqs[:6]:
            print(f"    seq={r['seq']}  {r['text']!r}")
    if errors:
        print("  页面 JS 报错：")
        for e in errors[:5]:
            print(f"    {e}")

    ok = (distinct > 0 and max_per <= 2 and state["translated"] > 0
          and total <= distinct * 1.5)
    print("\n结论：" + ("✅ 每行基本只被要一次，译文也真的挂上了"
                         if ok else "❌ 同一行被反复要（归位有问题）"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
