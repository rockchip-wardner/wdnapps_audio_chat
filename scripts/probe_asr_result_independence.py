#!/usr/bin/env python3
"""回归：三个来源的「实时结果」**相互独立**（2026-12-02 用户要求）。

三个来源（页签）各有一个「实时结果」框：
  ① 音频文件        → ``#asr-sentences``（句子流，原文 + 译文成对）
  ② 含音轨的视频    → ``#asr-transcript``（字幕同款转写框）
  ③ 浏览器麦克风    → ``#asr-rt-sentences``（句子流）

**要验的契约**（用户原话：「切换不同页面中，『实时结果』的显示都相互独立显示」）：

  A. 切到哪个页签 ⇒ 那个页签的「实时结果」框**必须在**（不是整个框消失）；
  B. 那个页签的框里**只有它自己**的内容（不串台）；
  C. 切走再切回 ⇒ **自己的结果还在**（不丢）；
  D. **跑另一个来源的识别** ⇒ 这一个的结果**不被抹掉**
     （这是原来最大的坑：跑视频会把音频文件的句子流 + 译文清掉）。

跑法::

    <wdnwebui>/.venv/bin/python scripts/probe_asr_result_independence.py
    <wdnwebui>/.venv/bin/python scripts/probe_asr_result_independence.py --keep-open

⚠️ **不产生任何声音**（只跑 ASR，不跑 TTS / 同传）⇒ 不用压音量。
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

BASE = "https://127.0.0.1:8000"
CARD = "qwen3-asr"
DEFAULT_AUDIO = "/userdata/assets/uploads/asr_en.wav"
DEFAULT_VIDEO = "/userdata/assets/uploads/asr_dual_sub_test.mp4"

#: 三个结果子框 → 归属来源
BOXES = {
    "asr-sentences": "file",
    "asr-transcript": "video",
    "asr-rt-sentences": "browser",
}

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


def _ctx():
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


def _reset_asr(base: str) -> None:
    try:
        req = urllib.request.Request(base + "/api/qwen3-asr/reset", method="POST")
        with urllib.request.urlopen(req, timeout=30, context=_ctx()) as r:
            r.read()
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] reset 失败（不致命）：{exc}")


SNAPSHOT_JS = """
() => {
  const vis = (sel) => {
    const e = document.querySelector(sel);
    if (!e) return false;
    return !e.classList.contains('hidden')
      && getComputedStyle(e).display !== 'none';
  };
  const txt = (sel) => {
    const e = document.querySelector(sel);
    if (!e) return '';
    return (e.innerText || '').replace(/\\s+/g, ' ').trim();
  };
  const out = {boxes: {}, live_visible: vis('#asr-live'), count: txt('#asr-count')};
  for (const id of %s) {
    out.boxes[id] = {
      visible: vis('#' + id),
      len: txt('#' + id).length,
      head: txt('#' + id).slice(0, 60),
    };
  }
  out.source = (window.Qwen3Asr && window.Qwen3Asr._source) || '';
  out.bagRounds = {};
  if (window.Qwen3Asr) {
    for (const k of Object.keys(window.Qwen3Asr._srcStates || {})) {
      const b = window.Qwen3Asr._srcStates[k];
      out.bagRounds[k] = {
        rounds: (b.rounds || []).length,
        sentences: (b.sentences || []).length,
        trItems: (b.trItems || []).length,
      };
    }
  }
  return out;
}
"""


def snapshot(page, label: str) -> dict:
    snap = page.evaluate(SNAPSHOT_JS % json.dumps(list(BOXES.keys())))
    print(f"\n  --- {label} ---")
    print(f"    当前来源={snap['source']!r}  实时结果框(#asr-live)可见="
          f"{snap['live_visible']}  计数徽标={snap['count']!r}")
    for bid, src in BOXES.items():
        b = snap["boxes"][bid]
        mark = "可见" if b["visible"] else "隐藏"
        print(f"    {bid:<18}（{src:<7}）{mark}  内容长度={b['len']:<5} "
              f"开头={b['head'][:36]!r}")
    print(f"    各来源那份状态: {snap['bagRounds']}")
    return snap


def _state(page) -> str:
    return page.evaluate(
        "() => { const b = document.querySelector('#asr-state-badge');"
        " return b ? (b.dataset.state || b.textContent) : ''; }")


def _wait_done(page, timeout: int) -> str:
    deadline = time.time() + timeout
    st = ""
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        st = _state(page)
        if st in ("done", "完成", "出错", "error"):
            break
    page.wait_for_timeout(1500)
    return st


def _switch(page, kind: str) -> None:
    page.click(f'#asr-source-tabs .asr-source-tab[data-source="{kind}"]')
    page.wait_for_timeout(1200)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--audio", default=DEFAULT_AUDIO)
    ap.add_argument("--video", default=DEFAULT_VIDEO)
    ap.add_argument("--keep-open", action="store_true")
    ap.add_argument("--timeout", type=int, default=240)
    args = ap.parse_args()

    _reset_asr(args.base)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True,
                                    args=["--no-sandbox", "--disable-gpu"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 1100},
                                  ignore_https_errors=True)
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))

        section("A. 打开卡片页")
        page.goto(f"{args.base}/#{CARD}", wait_until="networkidle")
        page.wait_for_timeout(2500)
        skip = page.locator("text=跳过向导").first
        if skip.count():
            skip.click()
            page.wait_for_timeout(1500)

        # ---------------------------------------------------------------- #
        section("B. 音频文件：跑一次识别")
        page.fill("#asr-source", args.audio)
        page.wait_for_timeout(600)
        page.click("#asr-start-btn", timeout=90000)
        st = _wait_done(page, args.timeout)
        print(f"    识别状态 = {st!r}")
        s_file = snapshot(page, "① 音频文件（识别完成）")
        file_len = s_file["boxes"]["asr-sentences"]["len"]
        file_head = s_file["boxes"]["asr-sentences"]["head"]
        check("A1 音频文件页签：文件句子流**可见**",
              s_file["boxes"]["asr-sentences"]["visible"])
        check("A2 音频文件页签：麦克风句子流**不可见**",
              not s_file["boxes"]["asr-rt-sentences"]["visible"],
              str(s_file["boxes"]["asr-rt-sentences"]))
        check("A3 音频文件页签：视频转写框**不可见**",
              not s_file["boxes"]["asr-transcript"]["visible"],
              str(s_file["boxes"]["asr-transcript"]))
        check("A4 音频文件页签：确实识别出了内容",
              file_len > 0, f"len={file_len}")

        # ---------------------------------------------------------------- #
        section("C. 切到「含音轨的视频」")
        _switch(page, "video")
        s_video = snapshot(page, "② 含音轨的视频（还没识别）")
        check("B1 视频页签：**视频自己的**转写框可见",
              s_video["boxes"]["asr-transcript"]["visible"],
              str(s_video["boxes"]["asr-transcript"]))
        check("B2 视频页签：「实时结果」框**整体**可见（不再整框消失）",
              s_video["live_visible"])
        check("B3 视频页签：音频文件的句子**不可见**",
              not s_video["boxes"]["asr-sentences"]["visible"],
              str(s_video["boxes"]["asr-sentences"]))
        check("B4 视频页签：麦克风的句子**不可见**",
              not s_video["boxes"]["asr-rt-sentences"]["visible"],
              str(s_video["boxes"]["asr-rt-sentences"]))
        check("B5 视频页签：框里**没有**音频文件的内容（没串台）",
              file_head and file_head not in s_video["boxes"]["asr-transcript"]["head"],
              f"file_head={file_head!r} video="
              f"{s_video['boxes']['asr-transcript']['head']!r}")

        # ---------------------------------------------------------------- #
        section("D. 切到「浏览器麦克风」")
        _switch(page, "browser")
        s_mic = snapshot(page, "③ 浏览器麦克风")
        check("C1 麦克风页签：**麦克风自己的**句子流可见",
              s_mic["boxes"]["asr-rt-sentences"]["visible"],
              str(s_mic["boxes"]["asr-rt-sentences"]))
        check("C2 麦克风页签：「实时结果」框**整体**可见",
              s_mic["live_visible"])
        check("C3 麦克风页签：视频转写框**不可见**",
              not s_mic["boxes"]["asr-transcript"]["visible"],
              str(s_mic["boxes"]["asr-transcript"]))
        check("C4 麦克风页签：音频文件的句子**不可见**",
              not s_mic["boxes"]["asr-sentences"]["visible"],
              str(s_mic["boxes"]["asr-sentences"]))

        # ---------------------------------------------------------------- #
        section("E. 切回「音频文件」—— 自己的结果还在")
        _switch(page, "file")
        s_back = snapshot(page, "④ 切回音频文件")
        check("D1 切回后，音频文件的句子**还在**",
              s_back["boxes"]["asr-sentences"]["len"] > 0,
              str(s_back["boxes"]["asr-sentences"]))
        check("D2 切回后，内容长度与切走前**一致**（没被改写）",
              s_back["boxes"]["asr-sentences"]["len"] == file_len,
              f"before={file_len} after="
              f"{s_back['boxes']['asr-sentences']['len']}")

        # ---------------------------------------------------------------- #
        section("F. 跑一次「含音轨的视频」的识别")
        _switch(page, "video")
        page.fill("#asr-source", args.video)
        page.wait_for_timeout(800)
        page.click("#asr-start-btn", timeout=90000)
        st = _wait_done(page, args.timeout)
        print(f"    识别状态 = {st!r}")
        s_vid2 = snapshot(page, "② 含音轨的视频（识别完成）")
        check("E1 视频识别后，视频自己的转写框有内容",
              s_vid2["boxes"]["asr-transcript"]["len"] > 0
              or s_vid2["bagRounds"]["video"]["rounds"] > 0,
              str(s_vid2["boxes"]["asr-transcript"]))
        check("E2 视频识别**没有**动音频文件那份（轮次还在）",
              s_vid2["bagRounds"]["file"]["rounds"] > 0,
              str(s_vid2["bagRounds"]))
        check("E3 视频识别**没有**动音频文件那份（句子还在）",
              s_vid2["bagRounds"]["file"]["sentences"] > 0,
              str(s_vid2["bagRounds"]))

        # ---------------------------------------------------------------- #
        section("G. 视频跑完，切回「音频文件」—— 结果没被抹掉")
        _switch(page, "file")
        s_final = snapshot(page, "⑤ 视频跑完后切回音频文件")
        check("F1 音频文件的句子**还在**（跑视频没抹掉它）",
              s_final["boxes"]["asr-sentences"]["len"] > 0,
              str(s_final["boxes"]["asr-sentences"]))
        check("F2 音频文件的句子长度**与一开始一致**",
              s_final["boxes"]["asr-sentences"]["len"] == file_len,
              f"before={file_len} after="
              f"{s_final['boxes']['asr-sentences']['len']}")
        check("F3 音频文件页签看不到视频的转写框",
              not s_final["boxes"]["asr-transcript"]["visible"],
              str(s_final["boxes"]["asr-transcript"]))

        # ---------------------------------------------------------------- #
        section("H. 再切回视频 —— 视频自己的结果还在")
        _switch(page, "video")
        s_vid3 = snapshot(page, "⑥ 再切回视频")
        check("G1 视频自己的结果**还在**",
              s_vid3["bagRounds"]["video"]["rounds"] > 0,
              str(s_vid3["bagRounds"]))
        check("G2 视频页签看不到音频文件的句子",
              not s_vid3["boxes"]["asr-sentences"]["visible"],
              str(s_vid3["boxes"]["asr-sentences"]))

        section("I. 页面 JS 报错")
        if errors:
            for e in errors[:10]:
                print(f"    {e}")
            check("Z0 页面**没有** JS 报错", False, f"{len(errors)} 条")
        else:
            print("    无")
            check("Z0 页面**没有** JS 报错", True)

        # ---------------------------------------------------------------- #
        # 逐帧归位：翻译帧必须进「它属于的那一份」——
        # 这是最容易串台的地方（句序号在三个来源里会重复：都是 1、2、3…）。
        section("J. 逐帧归位（翻译帧不许串台）")
        route = page.evaluate("""
        () => {
          const A = window.Qwen3Asr;
          A._clearAllSrcStates();
          // ---- ① 音频文件那一批 ----
          A._source = "file";
          A._roundsSource = "file";
          A._onFrame({type: "round", round: 1, committed: "file-hello",
                      unfixed: "", language: "English",
                      sentences: [{i: 1, t: "file-hello", tr: true}]});
          A._onFrame({type: "translation", stream_id: "file-1#0", index: 1,
                      source: "file-hello", text: "文件译文", status: "done"});
          const afterFile = {
            rounds: A._srcStates.file.rounds.length,
            sentences: A._srcStates.file.sentences.length,
            tr: A._srcStates.file.trItems.length,
            videoTr: A._srcStates.video.trItems.length,
          };
          // ---- ② 含音轨的视频那一批（句序号同样是 1） ----
          A._switchSource("video");
          A._roundsSource = "video";
          A._onFrame({type: "round", round: 1, committed: "video-world",
                      unfixed: "", language: "English"});
          A._onFrame({type: "translation", stream_id: "file-9#0", index: 1,
                      source: "video-world", text: "视频译文", status: "done"});
          const afterVideo = {
            rounds: A._srcStates.video.rounds.length,
            tr: A._srcStates.video.trItems.length,
            fileRounds: A._srcStates.file.rounds.length,
            fileSent: A._srcStates.file.sentences.length,
            fileTr: A._srcStates.file.trItems.length,
            fileTrText: (A._srcStates.file.trItems[0] || {}).text || "",
          };
          // ---- ③ 麦克风那一批（实时会话的 stream_id） ----
          A._live.streamId = "live-deadbeef";
          A._onFrame({type: "translation", stream_id: "live-deadbeef", index: 1,
                      source: "mic-say", text: "麦克风译文", status: "done"});
          const afterMic = {
            browserTr: A._srcStates.browser.trItems.length,
            fileTr: A._srcStates.file.trItems.length,
            videoTr: A._srcStates.video.trItems.length,
          };
          A._live.streamId = "";
          return {afterFile, afterVideo, afterMic};
        }
        """)
        print(f"    ① 音频文件那批之后: {route['afterFile']}")
        print(f"    ② 视频那批之后:     {route['afterVideo']}")
        print(f"    ③ 麦克风那批之后:   {route['afterMic']}")
        check("H1 音频文件的轮次 / 句子 / 译文各进自己那份",
              route["afterFile"]["rounds"] == 1
              and route["afterFile"]["sentences"] == 1
              and route["afterFile"]["tr"] == 1,
              str(route["afterFile"]))
        check("H2 视频的译文**没有**跑进音频文件那份",
              route["afterVideo"]["fileTr"] == 1
              and route["afterVideo"]["fileTrText"] == "文件译文",
              str(route["afterVideo"]))
        check("H3 视频的轮次 / 译文进视频那份",
              route["afterVideo"]["rounds"] == 1
              and route["afterVideo"]["tr"] == 1,
              str(route["afterVideo"]))
        check("H4 跑视频**没有**动音频文件那份的轮次 / 句子",
              route["afterVideo"]["fileRounds"] == 1
              and route["afterVideo"]["fileSent"] == 1,
              str(route["afterVideo"]))
        check("H5 麦克风的译文进**麦克风**那份（不是文件 / 视频）",
              route["afterMic"]["browserTr"] == 1
              and route["afterMic"]["fileTr"] == 1
              and route["afterMic"]["videoTr"] == 1,
              str(route["afterMic"]))

        # ---------------------------------------------------------------- #
        # 行级译文（视频字幕逐行）必须回到**要它的那一份** ——
        # 句序号是**每份自己编**的（见 `_trLineSeq`）⇒ 别的来源的同名 seq
        # 不是同一行 ⇒ 译文**不能**按「当前批次归属」路由。
        section("K. 行级译文的归位（视频字幕逐行）")
        captured: list = []

        def _grab(route_obj):
            try:
                body = route_obj.request.post_data_json or {}
            except Exception:  # noqa: BLE001
                body = {}
            captured.append(body)
            route_obj.fulfill(status=200,
                              content_type="application/json",
                              body='{"ok": true, "queue_depth": 0}')

        page.route("**/api/qwen3-asr/translate/line", _grab)
        line_case = page.evaluate("""
        () => {
          const A = window.Qwen3Asr;
          A._clearAllSrcStates();
          // ⚠️ 这一段只验「归位」，与翻译模型在不在跑无关 ⇒ 直接置位
          //    （省得等模型加载，页面刚打开时它还没 ready）。
          A._tr.enabled = true;
          A._tr.modelReady = true;
          A._trReqGateAt = 0;          // 限速闸门（全局）—— 清掉好让这一轮能发出去
          // ① 音频文件那一批
          A._source = "file";
          A._roundsSource = "file";
          A._onFrame({type: "round", round: 1, committed: "file-1",
                      unfixed: "", language: "English"});
          // ② 含音轨的视频那一批（行级翻译 ⇒ 前端逐行来要）
          A._source = "video";
          A._roundsSource = "video";
          A._onFrame({type: "round", round: 1, committed: "video-1",
                      unfixed: "", language: "Chinese",
                      chunk_start_sec: 0, chunk_end_sec: 1});
          // ③ 用户切回文件页签又跑了个音频文件 ⇒ 批次归属变成 file
          A._source = "file";
          A._roundsSource = "file";
          // ④ 用户又切回视频页签 ⇒ 这一份是「行级」⇒ 前端会要行译文
          A._switchSource("video");
          const mode = A._trMode;
          const owner = A._owner();
          // ⑤ 前端去要这一行的译文（真发 HTTP；被 page.route 拦下）
          A._trRequestLines(false);
          return {mode: mode, owner: owner,
                  videoReq: A._srcStates.video.trLineReq.size,
                  fileReq: A._srcStates.file.trLineReq.size};
        }
        """)
        print(f"    前端状态: {line_case}")
        check("K1 视频页签的翻译单位是「行级」",
              line_case["mode"] == "line", str(line_case))
        check("K2 行级请求记在**视频**那份上",
              line_case["videoReq"] > 0 and line_case["fileReq"] == 0,
              str(line_case))
        seq = captured[0].get("seq") if captured else None
        print(f"    抓到前端发出的请求: {captured[0] if captured else None}")
        check("K3 前端确实发出了行级翻译请求", bool(captured), "没抓到")
        check("K4 请求带上了行序号 seq", seq is not None, f"seq={seq}")

        # ⑥ 服务端把译文推回来（同一个 seq）
        attach = page.evaluate("""
        (seq) => {
          const A = window.Qwen3Asr;
          A._onFrame({type: "translation", stream_id: "file-99#0", index: 999,
                      source: "video-1", text: "译好的字幕行", status: "done",
                      seq: seq});
          const b = A._srcStates.video;
          return {
            videoTr: b.trLineTr.size,
            videoItems: b.trItems.length,
            fileTr: A._srcStates.file.trLineTr.size,
            fileItems: A._srcStates.file.trItems.length,
          };
        }
        """, seq)
        print(f"    译文回来之后: {attach}")
        check("K5 行级译文回到**视频**那份（挂到那一行上）",
              attach["videoTr"] > 0, str(attach))
        check("K6 行级译文**没有**跑进音频文件那份",
              attach["fileItems"] == 0 and attach["fileTr"] == 0,
              str(attach))
        page.unroute("**/api/qwen3-asr/translate/line")

        if args.keep_open:
            print("\n（--keep-open：浏览器留着，按 Ctrl+C 结束）")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
        browser.close()

    print(f"\n\033[1m结果：{_OK} 通过 / {len(_FAIL)} 失败\033[0m")
    for f in _FAIL:
        print(f"  \033[31m- {f}\033[0m")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
