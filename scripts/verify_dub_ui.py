#!/usr/bin/env python3
"""回归测试: 「流式语音识别」卡（qwen3-asr）**配音导出块**的前端能不能用。

为什么要有这个脚本
------------------
2026-11-26 用户实测：「选好『音频文件』，**生成配音版**不能点击」。

根因有两处（都已修）：

1. ``_dubSyncButtons()`` **只在 init 和轮询里调** ⇒ 选完文件 / 填完路径
   之后按钮状态**从来不刷新** ⇒ 从初始化起就一直是 ``disabled``；
2. ``_dubSyncButtons()`` 用「有没有**设备端路径**」判「有没有源」
   ⇒ **本机上传的文件**（``_file`` 有值、``_path`` 为空）永远判成「没源」。

⇒ 这个脚本用 playwright 走**真实浏览器路径**：

1. 打开卡片页（跳过向导）；
2. 断言文件类来源下：同传块隐藏、配音导出块可见；
3. 填**设备端路径** ⇒ 断言「生成配音版」**可点**（原来不可点）；
4. 走**本机上传** ⇒ 断言「生成配音版」**也可点**；
5. 点「生成配音版」⇒ 断言真的发出了 ``POST /api/qwen3-asr/dub/start``；
6. 等作业跑完 ⇒ 断言「生成的文件」下拉里有产物、播放器拿到了 URL。

跑法::

    <wdnwebui>/.venv/bin/python scripts/verify_dub_ui.py
    <wdnwebui>/.venv/bin/python scripts/verify_dub_ui.py --keep-open
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parent.parent
_HOST = REPO.parent.parent.parent

BASE = "https://127.0.0.1:8000"
CARD = "qwen3-asr"
#: 设备端的测试音频（真机素材在 resource_root 下）
DEFAULT_SRC = "/userdata/assets/uploads/asr_en.wav"

_OK = 0
_FAIL: list = []


def _reset_asr(base: str) -> None:
    """清掉服务端「上次识别」的残留（见 ``main`` 里的说明）。"""
    import urllib.request  # noqa: PLC0415

    try:
        req = urllib.request.Request(base + "/api/qwen3-asr/reset", method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] reset 失败（不致命）：{exc}")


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


def _hidden(page, sel: str) -> bool:
    return bool(page.evaluate(
        "(s) => { const e = document.querySelector(s);"
        " return !e || e.classList.contains('hidden')"
        " || getComputedStyle(e).display === 'none'; }", sel))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--source", default=DEFAULT_SRC,
                    help="设备端音频路径（用来验「填路径 ⇒ 按钮可点」）")
    ap.add_argument("--upload", default=None,
                    help="本机文件（用来验「本机上传 ⇒ 按钮也可点」）")
    ap.add_argument("--keep-open", action="store_true")
    ap.add_argument("--no-export", action="store_true",
                    help="只验按钮状态，不真的发起导出")
    args = ap.parse_args()

    posts: list[dict] = []
    resets: list[int] = []
    errors: list[str] = []

    # ⚠️⚠️ **先把上一轮的结果清掉**（2026-11-28 修）—— 服务端会**记住**
    # 「上次识别」并把那个**源路径**回填到页面 ⇒ 页面会拿它去请求
    # ``/api/qwen3-asr/media`` ⇒ 如果那个路径在允许的根目录之外
    # （``/userdata``）⇒ 媒体端点**回 400** ⇒ 浏览器控制台记一条 error
    # ⇒ 本脚本的「页面没有 JS 报错」那条断言**假失败**。
    #
    # 实测踩到：上一个脚本（``verify_asr_wizard.py`` 的 V3）刚识别过
    # ``/tmp/asr_ref/asr_16k_mono_s16.wav``（在 ``/userdata`` 之外）⇒
    # 本脚本一开页就 400。
    #
    # ⇒ 这里显式 ``POST /api/qwen3-asr/reset`` ⇒ 前置条件不靠运气。
    _reset_asr(BASE)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True,
                                    args=["--no-sandbox", "--disable-gpu"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 1100},
                                  ignore_https_errors=True)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))
        page.on("console",
                lambda m: errors.append(f"[console.error] {m.text}")
                if m.type == "error" else None)

        def on_request(req):
            if req.method == "POST" and "/api/qwen3-asr/dub/start" in req.url:
                try:
                    posts.append(json.loads(req.post_data or "{}"))
                except Exception as exc:  # noqa: BLE001
                    posts.append({"_parse_error": str(exc)})
            elif req.method == "POST" and "/api/qwen3-asr/dub/reset" in req.url:
                resets.append(1)

        page.on("request", on_request)

        bad_responses: list[str] = []

        def on_response(resp):
            if resp.status >= 400:
                body = ""
                try:
                    body = (resp.text() or "")[:200]
                except Exception:  # noqa: BLE001
                    body = "<读不出响应体>"
                bad_responses.append(f"{resp.status} {resp.request.method} "
                                     f"{resp.url} :: {body}")

        page.on("response", on_response)

        section("A. 打开卡片页")
        page.goto(f"{args.base}/#{CARD}", wait_until="networkidle")
        page.wait_for_timeout(2500)
        check("页面里�� #page-qwen3-asr（卡位占位符没漏）",
              page.locator(f"#page-{CARD}").count() > 0)

        skip = page.locator("text=跳过向导").first
        if skip.count():
            skip.click()
            page.wait_for_timeout(1500)

        section("B. 分流：文件类来源 ⇒ 显示配音块、隐藏同传块")
        check("同传块是隐藏的", _hidden(page, "#asr-interp-block"))
        check("配音导出块是显示的", not _hidden(page, "#asr-dub-block"))

        section("B2. 麦克风来源 ⇒ **同传照旧**、配音块隐藏")
        # ⚠️ **「板载麦克风」这个来源已去掉**（2026-11-28 用户要求）⇒
        #    页签**不该存在**，面板也不该存在 ⇒ 断言钉住，防回退。
        check("**没有**「板载麦克风」页签",
              page.locator(".asr-source-tab[data-source='board']").count() == 0,
              "板载页签还在")
        check("**没有**板载面板（#asr-panel-board）",
              page.locator("#asr-panel-board").count() == 0,
              "板载面板还在")
        check("来源页签只剩三个（文件 / 视频 / 浏览器麦）",
              page.locator("#asr-source-tabs .asr-source-tab").count() == 3,
              "个数 = %d" % page.locator(
                  "#asr-source-tabs .asr-source-tab").count())
        page.click(".asr-source-tab[data-source='browser']")
        page.wait_for_timeout(1200)
        check("浏览器麦：同传块是显示的", not _hidden(page, "#asr-interp-block"))
        check("浏览器麦：配音导出块是隐藏的", _hidden(page, "#asr-dub-block"))
        # 切回「音频文件」
        page.click(".asr-source-tab[data-source='file']")
        page.wait_for_timeout(1200)
        check("切回音频文件：同传块又隐藏了", _hidden(page, "#asr-interp-block"))
        check("切回音频文件：配音导出块又显示了",
              not _hidden(page, "#asr-dub-block"))

        section("B3. 三个语言下拉的标签必须**区分开**（防「同名 ⇒ 以为联动」）")
        # ⚠️ **为什么要有这条**（2026-11-27）—— 用户实测报过「配音导出选择英文，
        #    生成的文件播放是中文」⇒ 根因之一就是两个下拉**都叫「目标语言」**
        #    ⇒ 用户以为它们联动、以为改一个另一个跟着变（实际不跟）。
        # ⇒ 现在三个下拉各有各的**不重名**标签，作用域也写在提示里。
        labels = page.evaluate(
            """() => {
                const pick = (id) => {
                    const el = document.querySelector('label[for="' + id + '"]');
                    return el ? (el.textContent || "").trim() : "";
                };
                const root = document.getElementById("page-qwen3-asr");
                const olds = root
                  ? Array.from(root.querySelectorAll("label"))
                      .map((l) => (l.textContent || "").trim())
                      .filter((t) => t === "目标语言")
                  : [];
                return {
                    tr: pick("asr-tr-target"),
                    interp: pick("asr-interp-target"),
                    dub: pick("asr-dub-target"),
                    olds: olds,
                };
            }""")
        check("实时翻译的下拉叫「显示语言」", labels["tr"] == "显示语言",
              f"实际 {labels['tr']!r}")
        check("同传的下拉叫「朗读语言」", labels["interp"] == "朗读语言",
              f"实际 {labels['interp']!r}")
        check("配音导出的下拉叫「导出语言」", labels["dub"] == "导出语言",
              f"实际 {labels['dub']!r}")
        check("这张卡里**再没有**叫「目标语言」的标签", not labels["olds"],
              f"实际 {labels['olds']!r}")

        # ⚠️ **说明必须紧贴自己解释的那一行**（2026-11-27 用户要求）——
        #    放在块底部离得太远 ⇒ 用户得自己猜是哪一项的说明。
        hints = page.evaluate(
            """() => {
                const hintAfter = (selId) => {
                    const el = document.getElementById(selId);
                    const row = el && el.closest
                        ? el.closest('.asr-tr-head') : null;
                    const nxt = row ? row.nextElementSibling : null;
                    if (!nxt || !nxt.classList.contains('asr-tr-hint')) {
                        return null;
                    }
                    return (nxt.textContent || '').trim();
                };
                return {
                    tr: hintAfter('asr-tr-target'),
                    interp: hintAfter('asr-interp-target'),
                    dub: hintAfter('asr-dub-target'),
                };
            }""")
        check("「显示语言」的说明**紧贴**它那一行下面",
              bool(hints["tr"]) and "显示语言" in hints["tr"],
              f"实际 = {hints['tr']!r}")
        check("「朗读语言」的说明**紧贴**它那一行下面",
              bool(hints["interp"]) and "朗读语言" in hints["interp"],
              f"实际 = {hints['interp']!r}")
        check("「导出语言」的说明**紧贴**它那一行下面",
              bool(hints["dub"]) and "导出语言" in hints["dub"],
              f"实际 = {hints['dub']!r}")
        # ⚠️ **动态状态行不能被静态说明占掉** —— ``#asr-interp-hint``
        #    是 JS 每次都重写的状态行 ⇒ 静态说明必须另起元素。
        check("「朗读语言」的说明**没有**占用动态状态行 #asr-interp-hint",
              page.evaluate("""() => {
                  const el = document.getElementById('asr-interp-hint');
                  if (!el) return true;
                  return !el.classList.contains('asr-tr-hint');
              }"""))

        section("B4. 三个语言下拉的**选项排法**必须一致（中文名 + 本族名）")
        # ⚠️ **为什么要有这条**（2026-11-27）—— 「导出语言」的下拉原先直接用
        #    `it.name` ⇒ 选项是**纯英文名**（"English" / "Chinese"）⇒ 跟
        #    「显示语言」那个下拉的「英语 English」**排法完全不一样** ⇒ 看着
        #    像两套东西 ⇒ 用户以为不是一回事。
        # ⇒ 现在三个下拉统一走 `_trLangLabel()`（同一份标签表 + 字体兜底）。
        opts = page.evaluate(
            """() => {
                const dump = (id) => {
                    const el = document.getElementById(id);
                    if (!el) return [];
                    return Array.from(el.options || [])
                        .map((o) => (o.textContent || "").trim());
                };
                return {
                    tr: dump("asr-tr-target"),
                    interp: dump("asr-interp-target"),
                    dub: dump("asr-dub-target"),
                };
            }""")
        check("「导出语言」下拉有选项", len(opts["dub"]) > 0,
              f"实际 {len(opts['dub'])} 项")
        check("「导出语言」的选项是「中文名 + 本族名」（如「英语 English」）",
              "英语 English" in opts["dub"], f"实际 = {opts['dub']!r}")
        # ⚠️ **防回退**：纯英文名（老排法）不许再出现。
        check("「导出语言」里**没有**纯英文名的选项（老排法）",
              not any(t in ("English", "Chinese", "Japanese")
                      for t in opts["dub"]), f"实际 = {opts['dub']!r}")
        check("「朗读语言」也是同一套排法",
              "英语 English" in opts["interp"], f"实际 = {opts['interp']!r}")
        check("「显示语言」也是同一套排法",
              "英语 English" in opts["tr"], f"实际 = {opts['tr']!r}")
        # ⚠️ **两个下拉的选项集合不一样，这是对的** ——
        #   * 「显示语言」= **翻译模型**能翻的（36 种）；
        #   * 「朗读语言」/「导出语言」= **TTS 能出声**的（10 种）⇒
        #     有些语言能翻但**不能出声**（例：泰语能翻，但本板念不了）。
        # ⇒ 契约是「**导出/朗读 ⊆ 显示**」，不是相等。
        check("「朗读语言」与「导出语言」的选项**集合相同**（都是能出声的那些）",
              set(opts["dub"]) == set(opts["interp"]),
              f"dub={opts['dub']!r} interp={opts['interp']!r}")
        check("「导出语言」的每个语言**在「显示语言」里也找得到**（子集）",
              set(opts["dub"]) <= set(opts["tr"]),
              f"导出={opts['dub']!r} 显示={opts['tr']!r}")

        section("B5. 识别的按钮必须在**独立的「实时识别」区**里")
        # ⚠️ **为什么要有这条**（2026-11-28 用户要求）——
        #   「开始识别 / 停止」原来夹在**「实时翻译」那一行**里 ⇒ 按钮管的是
        #   **识别**，却挂在**翻译**名下 ⇒ 用户想「怎么开始」先撞上翻译。
        #   同理「浏览器麦克风」的采集控件原来在**「输入来源」**里面 ⇒ 它
        #   也是识别的一部分，却跟「选哪个源」混在一起。
        # ⇒ 现在**「实时识别」是一个独立的区**（``#asr-rec-block``），
        #   里面装**所有「把识别跑起来」的东西**：
        #     * ``#asr-rec-run`` —— 文件 / 视频：开始识别 / 停止；
        #     * ``#asr-rec-mic`` —— 浏览器麦：采集控件。
        # ⇒ 断言钉住，防回退。
        #
        # ⚠️ **2026-11-27 用户要求：「清空」全部去除** ⇒ 这里只剩**两个**
        #    按钮（「清空」挪到「实时结果」旁边了 ⇒ 见 G 段）。
        btns = page.evaluate(
            """() => {
                const ids = ['asr-stop-btn', 'asr-start-btn'];
                const tr = document.getElementById('asr-tr-block');
                const rec = document.getElementById('asr-rec-block');
                const run = document.getElementById('asr-rec-run');
                const mic = document.getElementById('asr-rec-mic');
                const ctrl = document.querySelector('.asr-controls');
                const src = document.getElementById('asr-source-tabs');
                const sel = document.getElementById('asr-tr-target');
                const y = (el) => el ? Math.round(el.getBoundingClientRect().y) : -1;
                const inBox = (box) => ids.filter((id) => !!box
                    && !!box.querySelector('#' + id));
                return {
                    inRec: inBox(rec),
                    inRun: inBox(run),
                    // ⚠️ **必须不在「实时翻译」块里** —— 这正是本次重排要
                    //    消灭的那件事 ⇒ 单独一条断言钉死。
                    inTr: tr ? inBox(tr) : [],
                    inCtrl: ids.filter((id) => !!ctrl && !!ctrl.querySelector('#' + id)),
                    // 麦克风采集控件归「实时识别」区管，**不在「输入来源」里**。
                    micInRec: !!mic && !!rec && rec.contains(mic),
                    micInSource: !!mic && !!src && src.contains(mic),
                    oneGroup: ids.every((id) => {
                        const e = document.getElementById(id);
                        const g = run ? run.querySelector('.asr-btn-group') : null;
                        return !!(g && e && g.contains(e));
                    }),
                    // 「实时识别」区在「实时翻译」区**上面**（DOM 顺序 = 视觉
                    // 顺序）⇒ 用户先看到「怎么开始」，再看到「怎么翻译」。
                    recY: y(rec),
                    trY: y(tr),
                    selY: y(sel),
                    ctrlHasMode: !!(ctrl && ctrl.querySelector('#asr-mode')),
                    dubInRow: (() => {
                        const d = document.getElementById('asr-dub-block');
                        const r = d ? d.querySelector('.asr-tr-head') : null;
                        const b = document.getElementById('asr-dub-start');
                        return !!(r && b && r.contains(b));
                    })(),
                };
            }""")
        check("两个按钮都在**「实时识别」区**里", len(btns["inRec"]) == 2,
              f"实际 = {btns['inRec']!r}")
        check("两个按钮在「实时识别」区的**「开始识别 / 停止」那一行**里",
              len(btns["inRun"]) == 2, f"实际 = {btns['inRun']!r}")
        check("两个按钮**不在**「实时翻译」块里", not btns["inTr"],
              f"实际 = {btns['inTr']!r}")
        check("这两个按钮**不在**页面底部的控制行里", not btns["inCtrl"],
              f"实际 = {btns['inCtrl']!r}")
        check("「浏览器麦克风」的采集控件在**「实时识别」区**里",
              btns["micInRec"], "防回退")
        check("采集控件**不在**「输入来源」区里", not btns["micInSource"],
              "防回退")
        check("这两个按钮**成组**（窄屏时整组换行，不拆散）", btns["oneGroup"])
        check("「实时识别」区在「实时翻译」区**上面**",
              btns["recY"] >= 0 and btns["trY"] >= 0
              and btns["recY"] < btns["trY"],
              f"rec y={btns['recY']} tr y={btns['trY']}")
        check("「配音导出」的「生成配音版」也在它自己的控件行里",
              btns["dubInRow"], "防回退")
        check("底部的「显示模式」下拉还在结果区那边", btns["ctrlHasMode"])

        section("B6. 「实时结果」框顶上要有一行**语言提示**")
        # ⚠️ **为什么要有这条**（2026-11-27 用户要求）——
        #   「实时翻译」的结果框原来**只有句子、没有标题** ⇒ 用户得自己猜
        #   哪行是原文、哪行是译文、译文是哪种语言 ⇒ 跟「配音导出结果」那个
        #   带标题的面板并排时更乱 ⇒ 现在两处**同一个口径**（都标语言）。
        cap_exist = page.evaluate(
            """() => {
                const c = document.getElementById('asr-live-cap');
                const live = document.getElementById('asr-live');
                return {
                    exists: !!c,
                    inLive: !!(c && live && live.contains(c)),
                };
            }""")
        check("「实时结果」框顶上有一行语言提示的元素", cap_exist["exists"])
        check("语言提示在「实时结果」框**里面**", cap_exist["inLive"])

        section("B7. 两块控件行的按钮顺序必须一致（2026-11-27 用户要求）")
        # ⚠️ **为什么要有这一段**（2026-11-27 用户要求）——
        #   「实时翻译」那一行原来是「清空 / 停止 / 开始识别」⇒ 主操作
        #   「开始识别」在**最后**，跟「配音导出」那一行（生成配音版 / 停止）
        #   的读法也不一致 ⇒ 用户要求改成「开始识别 → 停止 → 清空」，
        #   「配音导出」也补一个「清空」⇒ 两行**同一种读法**。
        #
        # ⚠️ **2026-11-28 重排后**：这两个按钮已经搬去**独立的「实时识别」
        #    区**了 ⇒ 下面的 ``trIds`` 只是**历史命名**（id 没变）⇒ 断言
        #    文案跟着改成「实时识别」。
        order = page.evaluate(
            """() => {
                const x = (id) => {
                    const e = document.getElementById(id);
                    if (!e) return -1;
                    return Math.round(e.getBoundingClientRect().x);
                };
                const txt = (id) => {
                    const e = document.getElementById(id);
                    return e ? (e.textContent || '').trim() : '';
                };
                const trIds = ['asr-start-btn', 'asr-stop-btn'];
                const dubIds = ['asr-dub-start', 'asr-dub-stop'];
                const grp = document.querySelector('#asr-dub-block .asr-btn-group');
                return {
                    trText: trIds.map(txt),
                    trX: trIds.map(x),
                    dubText: dubIds.map(txt),
                    dubX: dubIds.map(x),
                    dubGrouped: (() => {
                        if (!grp) return false;
                        return dubIds.every((id) => !!grp.querySelector('#' + id));
                    })(),
                    dubVisible: (() => {
                        const d = document.getElementById('asr-dub-block');
                        return !!d && !d.classList.contains('hidden');
                    })(),
                };
            }""")
        # ⚠️ **顺序里没有「清空」了**（2026-11-27 用户要求）—— 两个「清空」
        #    按钮**都去掉**，统一挪到「实时结果」旁边（见 G2 段）⇒ 这里只
        #    剩「开始识别 → 停止」/「生成配音版 → 停止」。
        check("「实时识别」两个按钮的顺序 = 开始识别 → 停止",
              order["trText"] == ["开始识别", "停止"]
              and order["trX"] == sorted(order["trX"]),
              f"实际 = {order['trText']!r} x={order['trX']!r}")
        check("「配音导出」两个按钮的顺序 = 生成配音版 → 停止",
              order["dubText"] == ["生成配音版", "停止"]
              and order["dubX"] == sorted(order["dubX"]),
              f"实际 = {order['dubText']!r} x={order['dubX']!r}")
        check("「配音导出」的两个按钮成组（窄屏整组换行，不拆散）",
              order["dubGrouped"])
        check("配音导出块是显示的（否则 x 坐标没意义）", order["dubVisible"])

        section("C. 填**设备端路径** ⇒ 「生成配音版」必须可点")
        page.fill("#asr-source", args.source)
        page.wait_for_timeout(800)
        disabled = page.evaluate(
            "() => document.getElementById('asr-dub-start')?.disabled")
        check("「生成配音版」不是 disabled", disabled is False,
              f"disabled={disabled}")

        section("D. 选**本机文件** ⇒ 「生成配音版」也要可点")
        upload = args.upload or args.source
        if Path(upload).is_file():
            page.set_input_files("#asr-file", upload)
            page.wait_for_timeout(1200)
            disabled = page.evaluate(
                "() => document.getElementById('asr-dub-start')?.disabled")
            check("本机上传后「生成配音版」不是 disabled", disabled is False,
                  f"disabled={disabled}")
        else:
            check("本机上传后「生成配音版」不是 disabled", False,
                  f"文件不存在: {upload}")

        if args.no_export:
            browser.close()
            print("\n\033[1m结果\033[0m: 通过 %d，失败 %d" % (_OK, len(_FAIL)))
            return 1 if _FAIL else 0

        section("E. 点「生成配音版」⇒ 真的发出 POST /dub/start")
        page.click("#asr-dub-start")
        page.wait_for_timeout(2500)
        check("发出了 POST /api/qwen3-asr/dub/start", len(posts) > 0)
        if posts:
            body = posts[0]
            check("请求体带 kind", bool(body.get("kind")), str(body))
            check("请求体带 path", bool(body.get("path")), str(body))
            check("请求体带 target_lang", bool(body.get("target_lang")),
                  str(body))

        section("F. 等作业跑完 ⇒ 「生成的文件」下拉里有产物")
        # ⚠️ **等作业「跑完」**，别等「下拉里有文件」——
        #    「生成的文件」下拉**进页面时就有上一个作业的产物**
        #    （``_dubRefreshStatus`` 会补上）⇒ 只等下拉会**立刻返回**
        #    ⇒ 后面 F2 段会在作业**还没跑完**时就断言 ⇒ 假失败。
        deadline = time.time() + 300
        state = ""
        while time.time() < deadline:
            state = page.evaluate(
                "() => document.getElementById('asr-dub-status')"
                "?.textContent || ''")
            if "完成" in state or "失败" in state:
                break
            page.wait_for_timeout(3000)
        opts = page.evaluate(
            "() => Array.from(document.getElementById('asr-dub-files')"
            "?.options || []).map(o => o.value).filter(Boolean)")
        check("作业跑完了（状态 = 完成）", "完成" in state, f"status={state!r}")
        check("产物下拉里有文件", len(opts) > 0, f"status={state!r}")
        if opts:
            print("    产物:", opts[:3])
            # ⚠️ **音频产物 ⇒ 音频播放器；视频产物 ⇒ 视频播放器**
            # （``_dubSyncPlayer`` 会把另一个元素的 src 清掉）⇒ 两个都看。
            #
            # ⚠️ **2026-11-28**：产物的播放地址是**自己的 raw 端点**
            #    （``/api/qwen3-asr/dub/files/{id}/raw``）—— **不再**走
            #    ``/media``（那个端点的路径闸是「必须在 ``base.resource_dir``
            #    内」⇒ 产物目录换了位置就播不了）。
            srcs = page.evaluate(
                "() => [document.getElementById('asr-dub-player')?.src || '',"
                " document.getElementById('asr-dub-video')?.src || '']")
            check("播放器拿到了产物 URL",
                  any("/api/qwen3-asr/dub/files/" in s and s.endswith("/raw")
                      for s in srcs), str(srcs))
            # ⚠️ **下拉的 value 是产物 id**（不是 URL）⇒ 播放地址是从清单里
            #    查出来的（``item.url``）⇒ 断言下拉值不是 URL。
            vals = page.evaluate(
                "() => Array.from(document.getElementById('asr-dub-files')"
                "?.options || []).map(o => o.value).filter(Boolean)")
            check("下拉的 value 是**产物 id**（不是 URL）",
                  all(not v.startswith("http") and not v.startswith("/") for v in vals),
                  f"实际 = {vals!r}")

        section("F2. 配音导出结果面板：逐句原文/译文 + **两种语言**")
        # ⚠️ **为什么要有这一段**（2026-11-27 用户要求）——
        #   配音导出**做了完整的翻译**（ASR → 翻译 → TTS）⇒ 逐句的原文和
        #   译文都在作业里 ⇒ 但页面以前只给一句「完成」和一个文件下拉 ⇒
        #   用户**看不到导出的到底是什么、翻成了什么语言**。
        # ⇒ 现在有一个独立的结果面板：逐句「原文 / 译文」+ **两种语言都标**。
        panel = page.evaluate(
            """() => {
                const wrap = document.getElementById('asr-dub-out');
                const cap = document.getElementById('asr-dub-out-cap');
                const rows = Array.from(
                    document.querySelectorAll('#asr-dub-list .asr-sent'));
                const txt = (el) => (el ? (el.textContent || '').trim() : '');
                return {
                    exists: !!wrap,
                    visible: !!wrap && !wrap.classList.contains('hidden'),
                    cap: txt(cap),
                    n: rows.length,
                    rows: rows.slice(0, 3).map((r) => ({
                        srcTag: txt(r.querySelector('.asr-sent-src .asr-lang-tag')),
                        src: txt(r.querySelector('.asr-sent-src .asr-lang-body')),
                        dstTag: txt(r.querySelector('.asr-sent-dst .asr-lang-tag')),
                        dst: txt(r.querySelector('.asr-sent-dst .asr-lang-body')),
                    })),
                };
            }""")
        check("结果面板存在且**可见**", panel["exists"] and panel["visible"],
              f"exists={panel['exists']} visible={panel['visible']}")
        check("面板里有逐句结果", panel["n"] > 0, f"行数 = {panel['n']}")
        check("标题标了「源语言」和「导出语言」",
              "源语言" in panel["cap"] and "导出语言" in panel["cap"],
              f"实际 = {panel['cap']!r}")
        if panel["rows"]:
            r0 = panel["rows"][0]
            check("每一句都有**原文**和**译文**",
                  bool(r0["src"]) and bool(r0["dst"]),
                  f"实际 = {r0!r}")
            check("原文那行标了**源语言**", bool(r0["srcTag"]),
                  f"实际 = {r0['srcTag']!r}")
            check("译文那行标了**导出语言**", bool(r0["dstTag"]),
                  f"实际 = {r0['dstTag']!r}")
            # ⚠️ **不能拿「导出语言」下拉的当前选中项来比** —— 下拉是**下次**
            #    作业的默认值（默认跟随「显示语言」⇒ 全局目标语言一变它就变），
            #    而面板说的是**刚跑完那个作业**的语言 ⇒ 两者可以合法地不同。
            # ⇒ 改成断言面板**内部自洽**：标题里的「导出语言」 == 每行译文
            #    那个标签。
            cap_tgt = ""
            if "→ 导出语言：" in panel["cap"]:
                cap_tgt = panel["cap"].split("→ 导出语言：", 1)[1]
                cap_tgt = cap_tgt.rstrip("）").strip()
            check("标题里的「导出语言」 = 译文那行的语言标签（面板内部自洽）",
                  bool(cap_tgt) and cap_tgt == r0["dstTag"],
                  f"标题={cap_tgt!r} 标签={r0['dstTag']!r}")

        section("F3. 配音导出有内容 ⇒ 「实时结果」**不重复显示两遍**")
        # ⚠️ **合并规则**（2026-11-27 用户要求）—— 有了「配音导出结果」面板，
        #   它是**更完整**的版本（原文 + 译文 + **两种语言都标出来**）⇒
        #   两个都显示 ⇒ 同一批句子在屏幕上**出现两遍** ⇒ 藏掉「实时结果」。
        # ⇒ 跟「同传有内容 ⇒ 藏掉实时结果」是**同一条规则**。
        merge = page.evaluate(
            """() => {
                const c = document.getElementById('asr-live-cap');
                const s = document.getElementById('asr-sentences');
                const d = document.getElementById('asr-dub-out');
                const live = document.getElementById('asr-live');
                const hid = (el) => !!el && el.classList.contains('hidden');
                return {
                    sentsHidden: hid(s),
                    capHidden: hid(c),
                    liveHidden: hid(live),
                    capText: c ? (c.textContent || '').trim() : '',
                    dubVisible: !hid(d),
                };
            }""")
        check("配音导出结果面板是显示的", merge["dubVisible"])
        check("「实时结果」句子流被藏了（同一批句子不显示两遍）",
              merge["sentsHidden"], f"隐藏={merge['sentsHidden']}")
        # ⚠️ **框里没内容 ⇒ 框本身也要藏** —— 否则屏幕上留一个**空白大框**
        #    （看着像页面坏了）。
        check("「实时结果」框本身也藏了（不留空白大框）",
              merge["liveHidden"], f"隐藏={merge['liveHidden']}")
        # ⚠️ **提示行不能留「有标题、没内容」** ⇒ 它的显隐必须跟句子流一致。
        check("语言提示的显隐跟句子流一致（不留有标题没内容的框）",
              merge["capHidden"] == merge["sentsHidden"],
              f"提示隐藏={merge['capHidden']} 句子流隐藏={merge['sentsHidden']}")
        # ⚠️ 提示**内容**里要有语言 ⇒ 但实时翻译关着时只有「源语言」
        #    （那一行就是原文，没有译文）⇒ 只钉「源语言」。
        check("语言提示里标了「源语言」",
              "源语言" in merge["capText"], f"实际 = {merge['capText']!r}")

        section("F4. 配音导出的**完成信息**（2026-11-27 用户要求）")
        # ⚠️ **为什么要有这一段**（用户要求）—— 参照「实时翻译」那行
        #   「识别完成（2.65 s · 音频 15.1 s）· 语种 English」⇒ 配音导出
        #   跑完也该有一条**同样口径**的完成信息（耗时 · 音频时长 · 句数 ·
        #   源语言 → 导出语言）⇒ 否则用户只看到一个「完成」。
        #
        # ⚠️⚠️ **位置 = 「显示模式」的上一行**（2026-11-27 用户要求：两个块
        #   里**都不显示**这些信息，**统一**显示在那一行 ⇒ **哪个后做就覆盖
        #   前面的**）⇒ 那就是**全局提示行**（``#asr-hint``）⇒ 断言：
        #   * 提示行里是「配音完成（…）」
        #   * **配音导出块里没有**完成信息了
        info = page.evaluate(
            """() => {
                const hint = document.getElementById('asr-hint');
                const blk = document.getElementById('asr-dub-block');
                const mode = document.getElementById('asr-mode');
                const ctrl = document.getElementById('asr-controls');
                const el = document.getElementById('asr-dub-info');
                const r = (e) => (e ? e.getBoundingClientRect() : null);
                const hbox = r(hint), mbox = r(mode);
                const cs = hint ? getComputedStyle(hint) : null;
                return {
                    text: hint ? (hint.textContent || '').trim() : '',
                    visible: !!hint && !!cs && cs.display !== 'none'
                             && !!hbox && hbox.height > 0,
                    // ⚠️ **提示行在「显示模式」的上一行**（几何位置）
                    aboveMode: !!(hbox && mbox && hbox.bottom <= mbox.top + 1),
                    inBlock: !!(blk && hint && blk.contains(hint)),
                    // ⚠️ **配音导出块里不再有完成信息那一行**
                    blockHasInfo: !!el,
                    blkText: blk ? (blk.textContent || '').trim() : '',
                };
            }""")
        check("跑完后提示行**有内容**", bool(info["text"]),
              f"实际 = {info['text']!r}")
        check("内容是「配音完成（…）」", info["text"].startswith("配音完成（"),
              f"实际 = {info['text']!r}")
        check("内容里带**耗时**", " s" in info["text"], f"实际 = {info['text']!r}")
        check("内容里带**音频时长**", "音频" in info["text"],
              f"实际 = {info['text']!r}")
        check("内容里带**句数**", "句" in info["text"], f"实际 = {info['text']!r}")
        check("内容里标了**源语言 → 导出语言**",
              "源语言" in info["text"] and "导出语言" in info["text"],
              f"实际 = {info['text']!r}")
        check("那一行**在「显示模式」的上一行**", info["aboveMode"])
        check("那一行**可见**", info["visible"])
        # ⚠️ **两个块里都不显示**这些信息（用户要求）⇒ 配音导出块里既没有
        #    专门的完成信息行，也**不含**「配音完成」这几个字。
        check("「配音导出」块里**没有**完成信息那一行了",
              not info["blockHasInfo"])
        check("「配音导出」块里**不含**「配音完成」这几个字",
              "配音完成" not in info["blkText"],
              f"实际 = {info['blkText'][:120]!r}")
        print("    完成信息:", info["text"])

        # ⚠️ **刷新页面后完成信息也要在** —— 作业还在服务端 ⇒ 状态拉得到
        #    ⇒ 这一行拉得到 ⇒ 用户刷新一下还能看到上次导出了什么。
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(2500)
        skip = page.locator("text=跳过向导").first
        if skip.count():
            skip.click()
            page.wait_for_timeout(1500)
        re_info = page.evaluate(
            """() => ({
                text: (document.getElementById('asr-hint')
                       ?.textContent || '').trim(),
            })""")
        check("刷新页面后完成信息**还在**（服务端作业还在）",
              re_info["text"].startswith("配音完成（"),
              f"实际 = {re_info['text']!r}")

        section("G. 「配音导出」的「清空」按钮")
        # ⚠️ **为什么要有这一段**（2026-11-27 用户要求）——
        #   「配音导出」原来只有「生成配音版 / 停止」⇒ 跑完之后那面板一直
        #   挂着 ⇒ 下一轮作业的句子会跟它混在一起 ⇒ 用户要一个「清空」。
        # ⇒ 语义：**清掉逐句结果**，**不删生成的文件**（产物还在源目录里，
        #   用户还要拿去播）。
        #
        # ⚠️⚠️ **2026-11-27 用户要求**：两个「清空」（「实时翻译」行的 +
        #   「配音导出」行的）**全部去除**，**统一挪到「实时结果」旁边**
        #   （``#asr-reset-btn``）⇒ **一个按钮清所有结果**（含这里的逐句
        #   导出结果）⇒ 这里点的是**那个统一按钮**。
        rst = page.evaluate(
            """() => {
                const b = document.getElementById('asr-reset-btn');
                const blk = document.getElementById('asr-dub-block');
                const tr = document.getElementById('asr-tr-block');
                const all = Array.from(document.querySelectorAll(
                    '#page-qwen3-asr button')).filter((x) =>
                        (x.textContent || '').trim() === '清空');
                return {
                    exists: !!b,
                    disabled: b ? b.disabled : null,
                    // ⚠️ **两个块里都不该再有「清空」按钮**
                    dubHasClear: !!(blk && blk.querySelector(
                        'button[id="asr-dub-reset"]')),
                    trHasClear: !!(tr && tr.querySelector(
                        'button[id="asr-reset-btn"]')),
                    clearCount: all.length,
                };
            }""")
        check("有统一的「清空」按钮（#asr-reset-btn）", rst["exists"])
        check("有结果时「清空」是可点的", rst["disabled"] is False,
              f"disabled={rst['disabled']}")
        check("「配音导出」块里**没有**「清空」按钮了", not rst["dubHasClear"])
        check("「实时翻译」块里**没有**「清空」按钮了", not rst["trHasClear"])
        check("整张卡上**只有一个**「清空」按钮", rst["clearCount"] == 1,
              f"个数 = {rst['clearCount']}")

        try:
            page.click("#asr-reset-btn")
        except Exception as exc:  # noqa: BLE001
            check("点得到「清空」按钮", False, str(exc)[:120])
        page.wait_for_timeout(2500)
        check("发出了 POST /api/qwen3-asr/dub/reset", len(resets) > 0)

        cleared = page.evaluate(
            """() => {
                const wrap = document.getElementById('asr-dub-out');
                const rows = document.querySelectorAll('#asr-dub-list .asr-sent');
                const live = document.getElementById('asr-live');
                const sents = document.getElementById('asr-sentences');
                const b = document.getElementById('asr-reset-btn');
                const hid = (el) => !!el && el.classList.contains('hidden');
                // ⚠️ **顺带把判据也读出来** —— 「实时结果框没回来」时能一眼
                //    看出是哪一条判据把它藏住的（source / interp / dub）。
                const A = window.Qwen3Asr || {};
                return {
                    panelHidden: hid(wrap),
                    n: rows.length,
                    liveHidden: hid(live),
                    sentsHidden: hid(sents),
                    resetDisabled: b ? b.disabled : null,
                    hintText: (document.getElementById('asr-hint')
                               ?.textContent || '').trim(),
                    // ⚠️ **配音导出自己的状态行**（2026-11-28 用户要求：
                    //    去掉那里的「已清空」）—— 它只该说**导出**的状态。
                    dubStatus: (document.getElementById('asr-dub-status')
                                ?.textContent || '').trim(),
                    why: {
                        source: A._source,
                        mode: document.getElementById('asr-mode')?.value,
                        interpSegs: A._interp ? A._interp.segs.size : -1,
                        dubRows: A._dub ? A._dub.hasRows : null,
                        dubJob: A._dub ? A._dub.hasJob : null,
                    },
                };
            }""")
        check("结果面板被藏了（清空了）", cleared["panelHidden"])
        check("面板里没有残留的行", cleared["n"] == 0, f"行数 = {cleared['n']}")
        check("「实时结果」框回来了（导出没内容 ⇒ 合并规则解除）",
              not cleared["liveHidden"],
              f"实际 = {cleared['liveHidden']!r} 判据 = {cleared['why']!r}")
        check("「清空」按钮又变灰了（没东西可清）",
              cleared["resetDisabled"] is True,
              f"disabled={cleared['resetDisabled']}")
        # ⚠️ **提示行写「已清空」** —— 完成信息现在**统一**写在那一行 ⇒
        #    清空后它该被「已清空」接管（不该还留着「配音完成（…）」）。
        check("清空后提示行 = 「已清空」",
              cleared["hintText"] == "已清空",
              f"实际 = {cleared['hintText']!r}")
        # ⚠️⚠️ **「配音导出」自己的状态行里**不许**再出现「已清空」**
        #    （2026-11-28 用户要求）—— 「已清空」是**全卡**的反馈，已经写在
        #    上面那条共用提示行里了 ⇒ 配音导出这一行重复写一遍是噪音，
        #    而且会让人以为「配音导出」自己出过一次结果。
        check("「配音导出」状态行里**没有**「已清空」",
              "已清空" not in cleared["dubStatus"],
              f"实际 = {cleared['dubStatus']!r}")
        check("「配音导出」状态行回到「未开始」",
              cleared["dubStatus"] == "未开始",
              f"实际 = {cleared['dubStatus']!r}")

        # ⚠️ **服务端也要清** —— 页面进时会拉一次**最新那个作业**
        #    ⇒ 只清前端 DOM 的话，用户**一刷新页面**，上次的逐句结果又回来了。
        srv = page.evaluate(
            """async () => {
                const r = await fetch('/api/qwen3-asr/dub/status',
                                     {cache: 'no-store'});
                const d = await r.json();
                return {id: d.id || '', n: (d.sentences || []).length};
            }""")
        check("服务端也没有作业了（刷新页面不会复活）",
              not srv["id"] and srv["n"] == 0, f"实际 = {srv!r}")

        page.reload(wait_until="networkidle")
        page.wait_for_timeout(2500)
        skip = page.locator("text=跳过向导").first
        if skip.count():
            skip.click()
            page.wait_for_timeout(1500)
        again = page.evaluate(
            """() => {
                const wrap = document.getElementById('asr-dub-out');
                const rows = document.querySelectorAll('#asr-dub-list .asr-sent');
                const hid = (el) => !!el && el.classList.contains('hidden');
                return {
                    panelHidden: hid(wrap),
                    n: rows.length,
                    hintText: (document.getElementById('asr-hint')
                               ?.textContent || '').trim(),
                };
            }""")
        check("刷新页面后导出结果没有复活（服务端清生效）",
              again["panelHidden"] and again["n"] == 0, f"实际 = {again!r}")
        check("刷新页面后完成信息也没有复活",
              "配音完成" not in again["hintText"],
              f"实际 = {again['hintText']!r}")

        section("H. 「实时翻译」与「配音导出」**互斥**（2026-11-27 用户要求）")
        # ⚠️ **为什么要有这一段** —— 两个**都可能用到 ASR + 翻译** ⇒ 同时跑会把
        #   **同一个 ASR 单例**搅坏（后端会 409「上一条识别还在进行中」）
        #   ⇒ 用户要求：识别在跑时「生成配音版」灰；导出在跑时「开始识别」灰。
        #
        # ⇒ ① 先跑一次**识别** ⇒ 期间「生成配音版」必须是灰的。
        page.click(".asr-source-tab[data-source='file']")
        page.wait_for_timeout(1000)
        page.fill("#asr-source", args.source)
        page.wait_for_timeout(800)
        start_dis = page.evaluate(
            "() => document.getElementById('asr-start-btn')?.disabled")
        check("填了路径 ⇒「开始识别」可点", start_dis is False,
              f"disabled={start_dis}")
        if start_dis is False:
            page.click("#asr-start-btn")
        # ⚠️ **徽标与按钮状态必须**一次**读出来** —— 分两次读的话，中间
        #    识别可能就结束了（asr_en.wav 只要 2~3 s）⇒ 读到「徽标=识别中」
        #    但按钮已经恢复 ⇒ **假失败**（踩到过一次）。
        ATOMIC = """() => ({
            badge: (document.getElementById('asr-state-badge')
                    ?.textContent || '').trim(),
            dub: document.getElementById('asr-dub-start')?.disabled,
        })"""
        # ⇒ ① 点下「开始识别」的**瞬间**就灰了（不等服务端确认）
        page.wait_for_timeout(50)
        early = page.evaluate(ATOMIC)
        check("点「开始识别」⇒「生成配音版」**立刻**就灰了",
              early["dub"] is True, f"disabled={early['dub']}")
        # ⇒ ② 「识别中」那一刻也必须是灰的
        saw_busy = False
        deadline = time.time() + 60
        while time.time() < deadline:
            snap = page.evaluate(ATOMIC)
            if "识别中" in snap["badge"]:
                saw_busy = True
                check("识别在跑 ⇒「生成配音版」是灰的", snap["dub"] is True,
                      f"disabled={snap['dub']}")
                break
            if snap["badge"] in ("完成", "出错", "已停止"):
                break          # 识别太快，没抓到那一刻 —— 不算失败（上面已钉住）
            page.wait_for_timeout(50)
        if not saw_busy:
            print("    （识别太快，没抓到「识别中」那一刻；上面那条已钉住互斥）")
        # ⇒ 等它跑完 ⇒ 「生成配音版」要亮回来
        deadline = time.time() + 240
        back = None
        while time.time() < deadline:
            back = page.evaluate(
                "() => document.getElementById('asr-dub-start')?.disabled")
            if back is False:
                break
            page.wait_for_timeout(500)
        check("识别跑完 ⇒「生成配音版」又亮了", back is False, f"disabled={back}")

        # ⇒ ② 再跑一次**导出** ⇒ 期间「开始识别」必须是灰的。
        dub_dis = page.evaluate(
            "() => document.getElementById('asr-dub-start')?.disabled")
        check("识别跑完了 ⇒「生成配音版」可点", dub_dis is False,
              f"disabled={dub_dis}")
        if dub_dis is False:
            page.click("#asr-dub-start")
        page.wait_for_timeout(2500)
        start_grey = page.evaluate(
            "() => document.getElementById('asr-start-btn')?.disabled")
        check("导出在跑 ⇒「开始识别」是灰的", start_grey is True,
              f"disabled={start_grey}")
        deadline = time.time() + 300
        state = ""
        while time.time() < deadline:
            state = page.evaluate(
                "() => document.getElementById('asr-dub-status')?.textContent || ''")
            if "完成" in state or "失败" in state:
                break
            page.wait_for_timeout(2000)
        page.wait_for_timeout(2000)
        back2 = page.evaluate(
            "() => document.getElementById('asr-start-btn')?.disabled")
        check("导出跑完 ⇒「开始识别」又亮了", back2 is False, f"disabled={back2}")

        check("页面没有 JS 报错", not errors, "; ".join(errors[:3]))
        if bad_responses:
            print("\n  \033[33m非 2xx 响应:\033[0m")
            for b in bad_responses[:10]:
                print("   ", b)
        if args.keep_open:
            input("按回车关闭浏览器…")
        browser.close()

    print("\n\033[1m结果\033[0m: 通过 %d，失败 %d" % (_OK, len(_FAIL)))
    for f in _FAIL:
        print("  FAIL:", f)
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
