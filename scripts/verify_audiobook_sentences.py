#!/usr/bin/env python3
"""有声书：分句情绪修正（增量失效）+ 播放时间轴 验证。

用法::

    # 纯函数/临时夹具（不触碰板端任务）
    .venv/bin/python -B scripts/verify_audiobook_sentences.py

    # 加 HTTP 只读校验（对已有成品任务比对时间轴与 report；只做校验前失败的 400/404 试探）
    .venv/bin/python -B scripts/verify_audiobook_sentences.py --http

    # 再加 HTTP 写入校验（新建小任务 -> 分析脚本 -> 改一句情绪 -> 删除任务；不合成、不出声）
    .venv/bin/python -B scripts/verify_audiobook_sentences.py --http --http-write
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

_SCRIPTS_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SCRIPTS_DIR.parent
_HOST_ROOT_DEFAULT = "/home/rockchip/.wardner/wdnwebui"

_FAILED: list[str] = []


def _bootstrap(host_root: str) -> None:
    for p in (str(_PLUGIN_ROOT / "src"), host_root):
        if p not in sys.path:
            sys.path.insert(0, p)


def _svc(host_root: str):
    _bootstrap(host_root)
    from wdnapps_audio_chat.cards.audiobook import service as svc
    return svc


def check(ok: bool, label: str, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        if detail:
            print(f"       {detail}")
        _FAILED.append(label)
    return ok


def _sent(i, text, emotion="contemplation", voice="v1"):
    return {"i": i, "text": text, "speaker": "narrator", "voice": voice,
            "emotion": emotion, "prosody": []}


def _timeline_checks(svc) -> None:
    print("=== 1. _timeline_from_runs ===")
    run0 = [_sent(0, "aaaa"), _sent(1, "aa")]
    run1 = [_sent(2, "aaaa")]
    run2 = [_sent(3, "aa")]
    tl = svc._timeline_from_runs([(1, [run0, run1]), (2, [run2])],
                                 {"1:0": 24000, "1:1": 48000, "2:0": 24000})
    ch1, ch2 = tl["chapters"]
    check(abs(ch1["duration_sec"] - 3.45) < 0.01, "ch1 时长含 run 间 0.45s gap", str(ch1["duration_sec"]))
    check(ch1["runs"][1]["start_sec"] == 1.45 and ch1["runs"][1]["end_sec"] == 3.45,
          "run1 起点 = run0 1.0s + 0.45s gap", str(ch1["runs"][1]))
    s0, s1, s2 = ch1["sentences"]
    check(s0["start_sec"] == 0.0 and abs(s0["end_sec"] - 0.667) < 0.002,
          "run 内按字数比例 4/6", str(s0))
    check(abs(s1["start_sec"] - 0.667) < 0.002 and s1["end_sec"] == 1.0,
          "相邻句首尾衔接", str(s1))
    check(ch2["merged_start_sec"] == 4.45 and tl["merged"]["duration_sec"] == 5.45,
          "章间 1.0s gap 与 merged 起点",
          f"{ch2['merged_start_sec']} / {tl['merged']['duration_sec']}")
    check(s2["merged_start_sec"] == 1.45 and s2["merged_end_sec"] == 3.45,
          "句 merged 时间 = 章起点 + 章内时间", str(s2))
    check(tl.get("approximate") is True, "标记 approximate=True")

    tl2 = svc._timeline_from_runs([(1, [run0, run1]), (2, [run2])],
                                  {"1:0": 24000, "1:1": None, "2:0": 24000})
    c1, c2 = tl2["chapters"]
    check(c1["duration_sec"] == 1.0, "缺失 run 不占时长", str(c1["duration_sec"]))
    check(c1["runs"][1]["missing"] is True and c1["sentences"][2]["missing"] is True,
          "缺失 run / 句标记 missing")
    check(c1["sentences"][2]["start_sec"] == 1.0 and c1["sentences"][2]["end_sec"] == 1.0,
          "缺失句 start == end == 当前游标", str(c1["sentences"][2]))
    check(c2["merged_start_sec"] == 2.0 and tl2["merged"]["duration_sec"] == 3.0,
          "缺失 run 后 merged 仍按有效章拼接",
          f"{c2['merged_start_sec']} / {tl2['merged']['duration_sec']}")

    tl3 = svc._timeline_from_runs([(1, [run0]), (2, [run2])], {"1:0": 24000, "2:0": None})
    _, c2b = tl3["chapters"]
    check(c2b["duration_sec"] == 0.0 and c2b["merged_start_sec"] is None
          and tl3["merged"]["duration_sec"] == 1.0,
          "空章不进 merged、不加章间 gap", f"{c2b['merged_start_sec']} / {tl3['merged']}")
    check(c2b["sentences"][0]["merged_start_sec"] is None, "空章句 merged 时间为 None")


def _split_checks(svc) -> None:
    print("=== 1b. split_sentences 保留换行边界 / 不丢标点 ===")
    parts = svc.split_sentences("墨渊剑魄\n\n青岚界，霜寒峰。")
    check(parts == ["墨渊剑魄", "青岚界，霜寒峰。"],
          "标题行不并入下一句", repr(parts))
    parts = svc.split_sentences("嗡——\n断剑轻微震颤。")
    check(parts == ["嗡——", "断剑轻微震颤。"],
          "短行（无句末标点）不跨行合并", repr(parts))
    parts = svc.split_sentences("“走吧。”\n他离开了。")
    check(parts == ["“走吧。”", "他离开了。"],
          "引号行独立成句", repr(parts))
    sample = "第一行标题\n第二行，有逗号。第三句！\n\n第四句？"
    parts = svc.split_sentences(sample)
    strip = lambda t: "".join(ch for ch in t if not ch.isspace())
    check("".join(parts) == strip(sample),
          "分句后所有非空白字符按序保留（无标点丢失）",
          f"{parts} -> {''.join(parts)!r}")
    check(all(svc.split_sentences(sample)), "分句非空")


def _quote_checks(svc) -> None:
    print("=== 1d. 引号感知分句与旁白/对白拆分 ===")
    segs = svc.split_quote_segments("楚渊缓步向前，断剑斜指天际：“我灵根已碎，可剑道，从未终结。”")
    check(segs == [("楚渊缓步向前，断剑斜指天际：", False),
                   ("“我灵根已碎，可剑道，从未终结。”", True)],
          "旁白 + 双引号对白拆成两段", repr(segs))
    segs = svc.split_quote_segments("“好！”他说。")
    check(segs == [("“好！”", True), ("他说。", False)],
          "对白 + 尾随旁白拆分", repr(segs))
    segs = svc.split_quote_segments("他说“你好”然后走了。")
    check(segs == [("他说", False), ("“你好”", True), ("然后走了。", False)],
          "旁白 + 对白 + 旁白拆分", repr(segs))
    segs = svc.split_quote_segments("“不可能……")
    check(segs == [("“不可能……", True)], "未闭合引号按对白处理", repr(segs))
    segs = svc.split_quote_segments("“他说‘好’。”")
    check(segs == [("“他说‘好’。”", True)], "嵌套引号仍整体为对白", repr(segs))
    strip = lambda t: "".join(ch for ch in t if not ch.isspace())
    sample_seg = "楚渊冷笑：“灵根已碎，可剑道未绝。”众人哗然。"
    segs = svc.split_quote_segments(sample_seg)
    check("".join(strip(t) for t, _ in segs) == strip(sample_seg),
          "引号拆分不丢字符", repr(segs))

    sentence = "楚渊缓步向前，断剑斜指天际：“我灵根已碎，可剑道，从未终结。”"
    check(svc.split_sentences(sentence) == [sentence],
          "引号内句末标点不拆句", repr(svc.split_sentences(sentence)))
    wrapped = "为首弟子高声呵斥，眼中满是讥讽，“你如今废人一个，还妄图继续修行？\n趁早认清现实。”"
    mixed = svc.split_sentences(wrapped)
    check(mixed == ["为首弟子高声呵斥，眼中满是讥讽，“你如今废人一个，还妄图继续修行？趁早认清现实。”"],
          "跨行引号合并为一句（去掉折行）", repr(mixed))
    multi = svc.split_sentences("“不可能……\n你明明灵根尽毁！”\n弟子难以置信惊呼。")
    check(multi == ["“不可能……你明明灵根尽毁！”", "弟子难以置信惊呼。"],
          "跨行对白合并、后续旁白独立", repr(multi))
    quote_line = svc.split_sentences("“难道我真的到此为止？”\n他低声自语，眼底藏着不甘。")
    check(quote_line == ["“难道我真的到此为止？”", "他低声自语，眼底藏着不甘。"],
          "独立引号行仍独立成句", repr(quote_line))
    tail_split = svc.split_sentences("“走。”他冷笑。")
    check(tail_split == ["“走。”", "他冷笑。"],
          "闭合引号后切句，尾随旁白独立", repr(tail_split))
    no_end = svc.split_sentences("他说“你好”然后走了。")
    check(no_end == ["他说“你好”然后走了。"],
          "引号内容不以句末标点结尾时不切句", repr(no_end))
    unclosed = svc.split_sentences("他说：“走。\n下一段内容正常切句。\n又一句。")
    check(len(unclosed) == 3 and "下一段内容正常切句。" in unclosed,
          "未闭合引号不吞并后续行", repr(unclosed))
    sample2 = "“什么？！”\n为首弟子冷笑：“你如今废人一个，还妄图继续修行？\n趁早认清现实。”\n他转身离开。"
    parts = svc.split_sentences(sample2)
    check("".join(parts) == strip(sample2),
          "引号/跨行/多段混排字符守恒", f"{parts} -> {''.join(parts)!r}")


def _quote_script_checks(svc) -> None:
    print("=== 1e. 多角色脚本：旁白强制 narrator、对白保留角色音色 ===")
    orig_root = svc._jobs_root
    orig_call = svc._call_llm
    orig_valid = svc._valid_voice_ids
    orig_pool = svc._extra_voice_pool
    prompts: list[str] = []
    fake = ('{"items":['
            '{"i":1,"speaker":"弟子1","emotion":"anger","strength":"strong","prosody":[]},'
            '{"i":2,"speaker":"弟子1","emotion":"anger","strength":"strong","prosody":[]}]}')
    with tempfile.TemporaryDirectory(prefix="ab_quote_") as tmp:
        root = Path(tmp)
        jid = "quote-job-0001"
        d = root / jid
        d.mkdir(parents=True)
        src = {"chapters": [{"idx": 1, "title": "第1章", "text":
               "为首弟子高声呵斥，眼中满是讥讽，“你如今废人一个，还妄图继续修行？\n趁早认清现实。”"}]}
        (d / "source.json").write_text(json.dumps(src, ensure_ascii=False), encoding="utf-8")
        svc._jobs_root = lambda: root
        svc._valid_voice_ids = lambda: {"v_narr", "v_a", "v_b"}
        svc._extra_voice_pool = lambda valid: ["v_a", "v_b"]

        def fake_call(prompt, stop_event=None):
            prompts.append(prompt)
            return fake

        svc._call_llm = fake_call
        try:
            job = {"id": jid, "scenario": "audiobook",
                   "params": {"multi_voice": True, "emotion_mode": "auto",
                              "unified_emotion": "contemplation",
                              "expressiveness": "auto",
                              "narrator_voice": "v_narr", "run_max_chars": 500}}
            script, degraded, reasons = svc._build_script(job, None)
            sents = script["chapters"][0]["sentences"]
            check(len(sents) == 2 and not degraded,
                  "混合句拆成旁白/对白两句", f"{len(sents)} / {degraded} / {reasons}")
            if len(sents) == 2:
                check(sents[0]["speaker"] == "narrator"
                      and sents[0]["voice"] == "v_narr"
                      and sents[0]["text"] == "为首弟子高声呵斥，眼中满是讥讽，",
                      "旁白片段强制 narrator 音色（忽略 LLM 角色分配）", str(sents[0]))
                check(sents[1]["speaker"] == "弟子1"
                      and sents[1]["voice"] in ("v_a", "v_b")
                      and sents[1]["voice"] != "v_narr"
                      and sents[1]["text"] == "“你如今废人一个，还妄图继续修行？趁早认清现实。”",
                      "对白片段保留角色 speaker 与不同音色", str(sents[1]))
            check(bool(prompts) and "[旁白]" in prompts[0] and "[对白]" in prompts[0]
                  and "同句旁白" in prompts[0] and "为首弟子高声呵斥" in prompts[0],
                  "LLM 提示词含 [旁白]/[对白] 与同句旁白上下文", prompts[0][-320:] if prompts else "")
            check("引号" in svc._LLM_ASSIGN_PROMPT and "narrator" in svc._LLM_ASSIGN_PROMPT,
                  "ASSIGN 提示词说明引号对白/旁白规则")
        finally:
            svc._jobs_root = orig_root
            svc._call_llm = orig_call
            svc._valid_voice_ids = orig_valid
            svc._extra_voice_pool = orig_pool


def _align_checks(svc) -> None:
    print("=== 1c. 静音停顿对齐（spans） ===")
    sr = svc.SAMPLE_RATE

    def tone(sec):
        t = np.arange(int(sec * sr), dtype=np.float32) / float(sr)
        return (0.2 * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)

    def sil(sec):
        return np.zeros(int(sec * sr), dtype=np.float32)

    # 实际三段语音 1.0s / 0.65s / 1.3s，停顿时长 0.35s 与 0.7s
    pcm = np.concatenate([tone(1.0), sil(0.35), tone(0.65), sil(0.7), tone(1.3)])
    gaps = svc._silence_gaps(pcm, sr)
    check(len(gaps) == 2, "检测到 2 个静音停顿", str(gaps))
    if len(gaps) == 2:
        c1 = (gaps[0][0] + gaps[0][1]) / 2.0
        c2 = (gaps[1][0] + gaps[1][1]) / 2.0
        check(abs(c1 - 1.175) < 0.06 and abs(c2 - 2.35) < 0.06,
              "停顿中心位置正确", f"{c1:.3f}, {c2:.3f}")
    run = [{"i": 0, "text": "甲" * 10, "prosody": []},
           {"i": 1, "text": "乙" * 10, "prosody": []},
           {"i": 2, "text": "丙" * 10, "prosody": []}]
    spans = svc._align_sentence_spans(pcm, run, sr)
    check(svc._spans_valid(spans, len(pcm), 3), "spans 合法（首 0 尾 n 连续）", str(spans))
    b1 = spans[1][0] / sr
    b2 = spans[2][0] / sr
    check(abs(b1 - 1.175) < 0.06 and abs(b2 - 2.35) < 0.06,
          "边界吸附到停顿中心而非字数比例(1.333/2.667)",
          f"{b1:.3f}, {b2:.3f} / est 1.333, 2.667")
    # 无停顿：退回字数比例估算
    flat = tone(3.0)
    spans2 = svc._align_sentence_spans(flat, run, sr)
    est1 = len(flat) / 3.0 / sr
    est2 = len(flat) * 2.0 / 3.0 / sr
    check(abs(spans2[1][0] / sr - est1) < 0.02
          and abs(spans2[2][0] / sr - est2) < 0.02,
          "无静音时退回字数比例估算", f"{spans2}")
    check(svc._align_sentence_spans(pcm, [run[0]], sr) == [[0, len(pcm)]],
          "单句 run 直接返回整段")
    w_norm = svc._sentence_weights([{"text": "测试句子。", "prosody": []}])[0]
    w_slow = svc._sentence_weights([{"text": "测试句子。", "prosody": ["speed_slow"]}])[0]
    w_fast = svc._sentence_weights([{"text": "测试句子。", "prosody": ["speed_fast"]}])[0]
    w_nopunct = svc._sentence_weights([{"text": "测试句子", "prosody": []}])[0]
    check(w_slow > w_norm > w_fast and w_norm > w_nopunct,
          "语速标签/句末标点影响权重", f"{w_norm}/{w_slow}/{w_fast}/{w_nopunct}")
    # _timeline_from_runs 使用 spans
    run0 = [{"i": 0, "text": "a", "speaker": "narrator"},
            {"i": 1, "text": "b", "speaker": "narrator"}]
    run1 = [{"i": 2, "text": "c", "speaker": "narrator"}]
    tl = svc._timeline_from_runs(
        [(1, [run0, run1])], {"1:0": 24000, "1:1": 12000},
        {"1:0": [[0, 10000], [10000, 24000]], "1:1": [[0, 12000]]})
    c0 = tl["chapters"][0]
    s0, s1, s2 = c0["sentences"]
    check(c0["runs"][0].get("aligned") is True and c0["runs"][1].get("aligned") is True,
          "timeline 标记 run aligned", str(c0["runs"]))
    check(abs(s0["end_sec"] - 0.417) < 0.002 and abs(s1["start_sec"] - 0.417) < 0.002,
          "句边界取自 spans", f"{s0['start_sec']}-{s0['end_sec']} / {s1['start_sec']}-{s1['end_sec']}")
    check(abs(s2["start_sec"] - 1.45) < 0.002 and abs(s2["end_sec"] - 1.95) < 0.002,
          "run 间 gap 与 spans 叠加", f"{s2['start_sec']}-{s2['end_sec']}")
    tl_old = svc._timeline_from_runs(
        [(1, [run0])], {"1:0": 24000})
    check(tl_old["chapters"][0]["runs"][0].get("aligned") is False
          and abs(tl_old["chapters"][0]["sentences"][1]["start_sec"] - 0.5) < 0.002,
          "无 spans 时退回字数比例", str(tl_old["chapters"][0]["sentences"]))


def _expressive_checks(svc) -> None:
    print("=== 2b. 逐句强弱（expressive）tag 计划 ===")
    base = [{"speaker": "narrator", "emotion": "anger", "prosody": [], "text": "a"}]
    out = svc.run_text_for_sentences(base, "auto")
    check(out == "<|emotion:anger|><|prosody:expressive_low|>a",
          "默认：auto + anger -> expressive_low", out)
    s_none = [dict(base[0], expressive="none")]
    out = svc.run_text_for_sentences(s_none, "auto")
    check(out == "<|emotion:anger|>a", "逐句 none：不加强弱（覆盖 auto）", out)
    s_high = [dict(base[0], expressive="expressive_high")]
    out = svc.run_text_for_sentences(s_high, "restrained")
    check(out == "<|emotion:anger|><|prosody:expressive_high|>a",
          "逐句 high 覆盖任务级 restrained", out)
    s_low = [{"speaker": "narrator", "emotion": "contemplation", "prosody": [],
              "text": "a", "expressive": "expressive_low"}]
    out = svc.run_text_for_sentences(s_low, "natural")
    check(out == "<|emotion:contemplation|><|prosody:expressive_low|>a",
          "逐句 low 覆盖任务级 natural", out)
    s_follow = [dict(base[0], expressive="auto")]
    check(svc.run_text_for_sentences(s_follow, "auto")
          == "<|emotion:anger|><|prosody:expressive_low|>a",
          "expressive='auto' 视作跟随")
    plan = svc._sentence_tag_plan(
        [dict(base[0]), dict(base[0], i=1, expressive="none")], "auto")
    check(plan[0]["expressive"] == "expressive_low" and plan[1]["expressive"] == "",
          "_sentence_tag_plan 生效强弱", str(plan))
    check(svc._plan_tags(plan[0]) == "<|emotion:anger|><|prosody:expressive_low|>",
          "_plan_tags 拼装", svc._plan_tags(plan[0]))

    print("=== 2c. 分句 strength 判定 -> auto 强弱 ===")
    s_strong = [{"speaker": "narrator", "emotion": "contemplation", "prosody": [],
                 "text": "a", "strength": "strong"}]
    check(svc.run_text_for_sentences(s_strong, "auto")
          == "<|emotion:contemplation|><|prosody:expressive_high|>a",
          "auto + strength=strong -> expressive_high")
    s_normal = [{"speaker": "narrator", "emotion": "anger", "prosody": [],
                 "text": "a", "strength": "normal"}]
    check(svc.run_text_for_sentences(s_normal, "auto")
          == "<|emotion:anger|>a",
          "auto + strength=normal -> 不加强弱（覆盖高唤醒兜底）")
    s_weak = [{"speaker": "narrator", "emotion": "contemplation", "prosody": [],
               "text": "a", "strength": "weak"}]
    check(svc.run_text_for_sentences(s_weak, "auto")
          == "<|emotion:contemplation|><|prosody:expressive_low|>a",
          "auto + strength=weak -> expressive_low")
    s_bad = [{"speaker": "narrator", "emotion": "anger", "prosody": [],
              "text": "a", "strength": "huge"}]
    check(svc.run_text_for_sentences(s_bad, "auto")
          == "<|emotion:anger|><|prosody:expressive_low|>a",
          "未知 strength 退回高唤醒兜底")
    s_over = [{"speaker": "narrator", "emotion": "contemplation", "prosody": [],
               "text": "a", "strength": "strong", "expressive": "none"}]
    plan_over = svc._sentence_tag_plan(s_over, "auto")[0]
    check(plan_over["expressive"] == ""
          and plan_over["auto_expressive"] == "expressive_high",
          "逐句 none 仍覆盖 strength；auto_expressive 保留自动结论", str(plan_over))
    plan_fixed = svc._sentence_tag_plan(s_strong, "restrained")[0]
    check(plan_fixed["expressive"] == "expressive_low"
          and plan_fixed["auto_expressive"] == "expressive_low",
          "任务级固定档位覆盖 strength", str(plan_fixed))
    plan_nat = svc._sentence_tag_plan(s_strong, "natural")[0]
    check(plan_nat["expressive"] == "" and plan_nat["auto_expressive"] == "",
          "natural 档不加 strength 强弱", str(plan_nat))
    check(svc._plan_tags(plan_fixed)
          == "<|emotion:contemplation|><|prosody:expressive_low|>",
          "_plan_tags 忽略 auto_expressive", svc._plan_tags(plan_fixed))

    print("=== 2d. LLM strength 解析与提示词 ===")
    _, _, _, st = svc._valid_item({"speaker": "narrator", "emotion": "anger",
                                   "prosody": [], "strength": " Strong "})
    check(st == "strong", "_valid_item 归一 strength", st)
    _, _, _, st = svc._valid_item({"speaker": "narrator", "emotion": "anger",
                                   "prosody": [], "strength": "loud"})
    check(st == "", "非法 strength -> 空（触发兜底）", st)
    check("expressive_high" not in svc.PROSODY_CHOICES
          and "speed_fast" in svc.PROSODY_CHOICES,
          "PROSODY_CHOICES 不含 expressive_*", str(svc.PROSODY_CHOICES))
    for pname, prompt in (("ASSIGN", svc._LLM_ASSIGN_PROMPT),
                          ("EMOTION", svc._LLM_EMOTION_PROMPT)):
        check("strength" in prompt and "strong / normal / weak" in prompt
              and '"strength"' in prompt,
              f"{pname} 提示词要求输出 strength")
    orig_call = svc._call_llm
    fake = ('{"items":[' 
            '{"i":1,"speaker":"narrator","emotion":"awe","strength":"weak","prosody":["speed_slow"]},'
            '{"i":2,"speaker":"narrator","emotion":"contemplation","strength":"strong","prosody":[]}]}')
    svc._call_llm = lambda *a, **k: fake
    try:
        got = svc._assign_audiobook_window([{"text": "a"}, {"text": "b"}],
                                           multi_voice=True)
        check(got[0]["strength"] == "weak" and got[1]["strength"] == "strong",
              "_assign_audiobook_window 输出 strength", str(got))
    finally:
        svc._call_llm = orig_call


def _export_import_checks(svc) -> None:
    print("=== 4d. 分析结果导出/导入（分句 + 角色映射 + 情绪/强弱） ===")
    orig_root = svc._jobs_root
    orig_valid = svc._valid_voice_ids
    with tempfile.TemporaryDirectory(prefix="ab_exp_") as tmp:
        root = Path(tmp)
        jid = _make_fixture(root, "exp-job-0001")
        d = root / jid
        svc._jobs_root = lambda: root
        svc._valid_voice_ids = lambda: {"v1", "v2", "v3"}
        try:
            res = svc.export_script(jid)
            exp = res.get("export") or {}
            check(exp.get("kind") == "audiobook-script" and exp.get("version") == 1
                  and str(res.get("filename") or "").endswith(".json"),
                  "导出带 kind/version/filename",
                  f"{exp.get('kind')}/{exp.get('version')} {res.get('filename')}")
            ch0 = (exp.get("chapters") or [{}])[0]
            sents = ch0.get("sentences") or []
            check(len(sents) == 3 and sents[1].get("strength") == "weak"
                  and sents[1].get("text") == "bbbbb" and "effective" not in sents[0],
                  "导出分句含 speaker/text/emotion/strength（不含 effective）", str(sents[:2]))
            check((exp.get("voices") or {}).get("narrator", {}).get("voice") == "v1"
                  and (exp.get("scenario") == "audiobook"),
                  "导出角色映射与场景", str(exp.get("voices"))[:160])

            # 改情绪 / 强弱 / expressive / 韵律 / 角色音色后导入
            exp["chapters"][0]["sentences"][0]["emotion"] = "anger"
            exp["chapters"][0]["sentences"][0]["strength"] = "strong"
            exp["chapters"][0]["sentences"][1]["emotion"] = "fear"
            exp["chapters"][0]["sentences"][1]["expressive"] = "expressive_high"
            exp["chapters"][0]["sentences"][1].pop("strength", None)
            exp["chapters"][0]["sentences"][2]["prosody"] = ["speed_slow"]
            exp["voices"]["narrator"]["voice"] = "v2"
            rin = svc.import_script(jid, {"export": exp})
            check(rin.get("ok") is True and (rin.get("applied") or {}).get("sentences") == 3,
                  "导入成功并返回 applied 统计", str(rin.get("applied")))
            sc = json.loads((d / "script.json").read_text(encoding="utf-8"))
            s0, s1, s2 = sc["chapters"][0]["sentences"]
            check(s0.get("emotion") == "anger" and s0.get("strength") == "strong",
                  "导入写入情绪与 strength", str(s0))
            check(s1.get("emotion") == "fear" and s1.get("expressive") == "expressive_high"
                  and "strength" not in s1,
                  "导入写入 expressive 并移除空 strength", str(s1))
            check(s2.get("prosody") == ["speed_slow"], "导入写入 prosody", str(s2))
            nv = sc["voices"]["narrator"]
            check(nv.get("voice") == "v2" and nv.get("source") == "manual"
                  and nv.get("emotion") == "contemplation",
                  "导入更新角色音色并标记 manual、保留默认情绪", str(nv))
            check(all(x.get("voice") == "v2" for x in sc["chapters"][0]["sentences"]),
                  "逐句 voice 随导入映射更新")
            job = json.loads((d / "job.json").read_text(encoding="utf-8"))
            check(job["status"] == "script_ready" and job["files"] == []
                  and job["report_summary"] == {} and job["progress"].get("done_runs") == 0,
                  "导入后回到 script_ready 并清空已合成进度",
                  str({k: job.get(k) for k in ("status", "files", "report_summary")}))
            check(not (d / "audio" / "ch001.mp3").exists() and not (d / "report.json").exists(),
                  "导入后清理已编码音频/report")

            # 多说话人：导出/导入保留说话人划分、各自音色与附加信息
            jid3 = "exp-job-0003"
            d3 = root / jid3
            d3.mkdir(parents=True)
            sc3 = {
                "version": 1, "scenario": "audiobook", "mode": "llm",
                "chapters": [{"idx": 1, "title": "第1章", "sentences": [
                    {"speaker": "narrator", "emotion": "contemplation", "prosody": [],
                     "text": "旁白一。", "i": 0, "voice": "v1"},
                    {"speaker": "林动", "emotion": "anger", "prosody": ["pitch_low"],
                     "text": "“你来了。”", "i": 1, "voice": "v2", "strength": "strong"},
                    {"speaker": "柳妍", "emotion": "contentment", "prosody": ["pitch_high"],
                     "text": "“嗯。”", "i": 2, "voice": "v3"},
                ]}],
                "voices": {
                    "narrator": {"voice": "v1", "emotion": "contemplation", "source": "explicit"},
                    "林动": {"voice": "v2", "emotion": "contemplation", "source": "auto",
                           "alts": ["v3"], "profile": {"gender": "男"}},
                    "柳妍": {"voice": "v3", "emotion": "contemplation", "source": "auto"},
                },
                "speakers": ["narrator", "林动", "柳妍"],
            }
            (d3 / "job.json").write_text(json.dumps(
                {"id": jid3, "status": "script_ready", "scenario": "audiobook", "params": {}},
                ensure_ascii=False), encoding="utf-8")
            (d3 / "script.json").write_text(json.dumps(sc3, ensure_ascii=False), encoding="utf-8")
            ex3 = svc.export_script(jid3)["export"]
            e3_sents = ex3["chapters"][0]["sentences"]
            check(len(ex3["voices"]) == 3
                  and ex3["voices"]["林动"].get("alts") == ["v3"]
                  and ex3["voices"]["林动"].get("profile") == {"gender": "男"}
                  and [s["speaker"] for s in e3_sents] == ["narrator", "林动", "柳妍"]
                  and e3_sents[1].get("prosody") == ["pitch_low"],
                  "多说话人导出保留 speaker 顺序与角色附加信息", str(ex3["voices"])[:200])
            ex3["voices"]["林动"]["voice"] = "v3"
            ex3["voices"]["柳妍"]["voice"] = "v2"
            ex3["chapters"][0]["sentences"][2]["emotion"] = "fear"
            svc.import_script(jid3, {"export": ex3})
            sc3b = json.loads((d3 / "script.json").read_text(encoding="utf-8"))
            q3 = sc3b["chapters"][0]["sentences"]
            check([s["speaker"] for s in q3] == ["narrator", "林动", "柳妍"]
                  and [s["voice"] for s in q3] == ["v1", "v3", "v2"],
                  "多说话人导入后逐句 speaker/voice 与映射一致",
                  str([(s["speaker"], s["voice"]) for s in q3]))
            check(sc3b["voices"]["林动"].get("alts") == ["v3"]
                  and sc3b["voices"]["林动"].get("profile") == {"gender": "男"}
                  and sc3b["voices"]["林动"].get("source") == "manual"
                  and sc3b["voices"]["narrator"].get("source") == "explicit",
                  "导入保留当前 alts/profile，改过的音色标 manual", str(sc3b["voices"]))
            check(q3[2].get("emotion") == "fear" and q3[1].get("strength") == "strong"
                  and q3[1].get("prosody") == ["pitch_low"],
                  "多说话人逐句情绪/强弱/韵律导入", str(q3[1]))

            before = (d / "script.json").read_text(encoding="utf-8")
            cases = []

            def _case(label, mutate):
                data = json.loads(json.dumps(exp, ensure_ascii=False))
                mutate(data)
                cases.append((label, data))

            _case("文本对不上 -> ValueError",
                  lambda x: x["chapters"][0]["sentences"][1].update({"text": "xxx"}))
            _case("句子数不一致 -> ValueError",
                  lambda x: x["chapters"][0]["sentences"].pop())
            _case("章节数不一致 -> ValueError",
                  lambda x: x["chapters"].append({"idx": 2, "sentences": []}))
            _case("非法情绪 -> ValueError",
                  lambda x: x["chapters"][0]["sentences"][0].update({"emotion": "nope"}))
            _case("非法 strength -> ValueError",
                  lambda x: x["chapters"][0]["sentences"][0].update({"strength": "loud"}))
            _case("非法 expressive -> ValueError",
                  lambda x: x["chapters"][0]["sentences"][0].update({"expressive": "x"}))
            _case("非法 prosody -> ValueError",
                  lambda x: x["chapters"][0]["sentences"][0].update({"prosody": ["bogus"]}))
            _case("音色不在音色库 -> ValueError",
                  lambda x: x["voices"]["narrator"].update({"voice": "v99"}))
            _case("说话人不在映射里 -> ValueError",
                  lambda x: x["chapters"][0]["sentences"][0].update({"speaker": "路人"}))
            _case("场景不一致 -> ValueError", lambda x: x.update({"scenario": "podcast"}))
            _case("版本不支持 -> ValueError", lambda x: x.update({"version": 99}))
            _case("不是分析结果文件 -> ValueError", lambda x: x.update({"kind": "other"}))
            rejected, details = True, []
            for label, data in cases:
                try:
                    svc.import_script(jid, {"export": data})
                    rejected = False
                    details.append("未拒绝: " + label)
                except ValueError:
                    pass
                except Exception as exc:  # noqa: BLE001
                    rejected = False
                    details.append(f"{label} -> {type(exc).__name__}: {exc}")
            check(rejected, f"{len(cases)} 种不合法导入全部被拒绝", "; ".join(details))
            check((d / "script.json").read_text(encoding="utf-8") == before,
                  "被拒绝的导入不改动现有脚本")

            jid2 = "exp-job-0002"
            (root / jid2).mkdir(parents=True)
            (root / jid2 / "job.json").write_text(json.dumps(
                {"id": jid2, "status": "created", "scenario": "audiobook"}, ensure_ascii=False),
                encoding="utf-8")
            try:
                svc.import_script(jid2, {"export": exp})
                check(False, "未分析任务 -> KeyError")
            except KeyError:
                check(True, "未分析任务（无脚本）-> KeyError")
            job["status"] = "synthesizing"
            (d / "job.json").write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
            try:
                svc.import_script(jid, {"export": exp})
                check(False, "合成中 -> RuntimeError")
            except RuntimeError:
                check(True, "合成中 -> RuntimeError")
        finally:
            svc._jobs_root = orig_root
            svc._valid_voice_ids = orig_valid


def _find_checks(svc) -> None:
    print("=== 2. _find_sentence ===")
    script = {"chapters": [
        {"idx": 1, "sentences": [{"i": 0, "text": "a"}, {"i": 5, "text": "b"}]},
        {"idx": 2, "sentences": [{"text": "no-i"}]},
    ]}
    ch, s = svc._find_sentence(script, 1, 5)
    check(ch["idx"] == 1 and s["text"] == "b", "按 (章, i) 定位")
    _, s = svc._find_sentence(script, 2, 0)
    check(s["text"] == "no-i", "缺 i 时按位置兜底")
    try:
        svc._find_sentence(script, 9, 0)
        check(False, "章节不存在 -> KeyError")
    except KeyError:
        check(True, "章节不存在 -> KeyError")
    try:
        svc._find_sentence(script, 1, 4)
        check(False, "句子不存在 -> KeyError")
    except KeyError:
        check(True, "句子不存在 -> KeyError")


def _make_fixture(root: Path, job_id: str = "test-job-0001") -> str:
    d = root / job_id
    (d / "pcm" / "ch001").mkdir(parents=True)
    (d / "audio").mkdir(parents=True)
    script = {
        "version": 1, "scenario": "audiobook", "mode": "unified",
        "chapters": [{"idx": 1, "title": "第1部分", "sentences": [
            {"speaker": "narrator", "emotion": "contemplation", "prosody": [],
             "text": "aaaaa", "i": 0, "voice": "v1"},
            {"speaker": "narrator", "emotion": "contemplation", "prosody": [],
             "text": "bbbbb", "i": 1, "voice": "v1", "strength": "weak"},
            {"speaker": "narrator", "emotion": "contemplation", "prosody": [],
             "text": "ccccc", "i": 2, "voice": "v1"},
        ]}],
        "voices": {"narrator": {"voice": "v1", "emotion": "contemplation"}},
        "speakers": ["narrator"],
    }
    job = {
        "id": job_id, "created": time.time(), "updated": time.time(), "owner": "t",
        "scenario": "audiobook", "params": {"granularity": "run", "run_max_chars": 8},
        "status": "done", "error": "", "degraded": False, "degrade_reason": "",
        "chars": 15, "chapters": [{"idx": 1, "title": "第1部分", "chars": 15}],
        "progress": {"total_runs": 3, "done_runs": 3, "failed_runs": 0, "current": ""},
        "files": [{"name": "ch001.mp3", "url": "/x", "bytes": 1,
                   "duration_sec": 3.0, "kind": "chapter"}],
        "report_summary": {"total_duration_sec": 3.0},
    }
    (d / "job.json").write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    (d / "script.json").write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
    runs_meta = {}
    for ri in range(3):
        pcm = np.zeros(24000, dtype=np.float32)
        np.savez_compressed(d / "pcm" / "ch001" / ("r%04d.npz" % ri),
                            pcm=pcm, sample_rate=np.int32(24000))
        runs_meta["1:%d" % ri] = {"status": "done", "n": 24000, "voice": "v1"}
    (d / "runs.json").write_text(json.dumps(runs_meta), encoding="utf-8")
    (d / "audio" / "ch001.mp3").write_bytes(b"old")
    (d / "audio" / "merged.mp3").write_bytes(b"old")
    (d / "report.json").write_text(
        json.dumps({"chapters": [{"idx": 1}], "merged": {}}), encoding="utf-8")
    return job_id


def _temp_checks(svc) -> None:
    print("=== 3. update_sentence_emotion（临时夹具） ===")
    orig_root = svc._jobs_root
    with tempfile.TemporaryDirectory(prefix="ab_sent_") as tmp:
        root = Path(tmp)
        svc._jobs_root = lambda: root
        try:
            jid = _make_fixture(root)
            d = root / jid
            res = svc.update_sentence_emotion(jid, 1, 1, "anger")
            script = json.loads((d / "script.json").read_text(encoding="utf-8"))
            check(res.get("changed") is True and res.get("invalidated_runs") == ["1:1"],
                  "返回 changed/invalidated_runs", str(res))
            check(script["chapters"][0]["sentences"][1]["emotion"] == "anger",
                  "script.json 该句情绪已更新")
            check(not (d / "pcm" / "ch001" / "r0001.npz").exists(),
                  "受影响 run 的 npz 已删除")
            check((d / "pcm" / "ch001" / "r0000.npz").exists()
                  and (d / "pcm" / "ch001" / "r0002.npz").exists(),
                  "未受影响 run 的 npz 保留")
            rm = json.loads((d / "runs.json").read_text(encoding="utf-8"))
            check(set(rm) == {"1:0", "1:2"}, "runs.json 只删受影响条目", str(sorted(rm)))
            check(not (d / "audio" / "ch001.mp3").exists()
                  and not (d / "audio" / "merged.mp3").exists(),
                  "已编码 mp3 已清空")
            check(not (d / "report.json").exists(), "report.json 已清掉")
            job = json.loads((d / "job.json").read_text(encoding="utf-8"))
            check(job["status"] == "script_ready" and job["files"] == []
                  and job["report_summary"] == {},
                  "job 回到 script_ready 且清空 files/report_summary",
                  str({k: job.get(k) for k in ("status", "files", "report_summary")}))
            check(job["progress"].get("done_runs") == 0, "progress 归零",
                  str(job.get("progress")))
            check(job["script_summary"]["sentences"] == 3
                  and job["script_summary"]["emotions"].get("anger") == 1,
                  "script_summary 已重算", str(job.get("script_summary")))

            res0 = svc.update_sentence_emotion(jid, 1, 0, "contemplation")
            check(res0.get("changed") is False
                  and (d / "pcm" / "ch001" / "r0000.npz").exists()
                  and res0.get("invalidated_runs") == [],
                  "情绪未变：不失效缓存", str(res0))

            for label, fn, exc in (
                ("非法情绪 -> ValueError",
                 lambda: svc.update_sentence_emotion(jid, 1, 1, "nope"), ValueError),
                ("章节不存在 -> KeyError",
                 lambda: svc.update_sentence_emotion(jid, 9, 0, "anger"), KeyError),
                ("句子不存在 -> KeyError",
                 lambda: svc.update_sentence_emotion(jid, 1, 99, "anger"), KeyError),
            ):
                try:
                    fn()
                    check(False, label)
                except exc:
                    check(True, label)

            j = json.loads((d / "job.json").read_text(encoding="utf-8"))
            j["status"] = "synthesizing"
            (d / "job.json").write_text(json.dumps(j, ensure_ascii=False), encoding="utf-8")
            try:
                svc.update_sentence_emotion(jid, 1, 2, "fear")
                check(False, "合成中 -> RuntimeError")
            except RuntimeError:
                check(True, "合成中 -> RuntimeError")
            j["status"] = "done"
            (d / "job.json").write_text(json.dumps(j, ensure_ascii=False), encoding="utf-8")

            print("=== 4. get_timeline（临时夹具） ===")
            tl = svc.get_timeline(jid)
            ch1 = tl["chapters"][0]
            check(abs(ch1["duration_sec"] - 2.45) < 0.01,
                  "时间轴按剩余 run + gap 计算", str(ch1["duration_sec"]))
            check(ch1["runs"][0]["missing"] is False
                  and ch1["runs"][1]["missing"] is True
                  and ch1["runs"][2]["missing"] is False,
                  "run missing 标记正确", str(ch1["runs"]))
            check(ch1["runs"][2]["start_sec"] == 1.45,
                  "run2 起点 = 1.0 + 0.45", str(ch1["runs"][2]))
            check(abs(tl["merged"]["duration_sec"] - 2.45) < 0.01,
                  "merged 时长", str(tl["merged"]))

            rm = json.loads((d / "runs.json").read_text(encoding="utf-8"))
            rm["1:0"].pop("n", None)
            (d / "runs.json").write_text(json.dumps(rm), encoding="utf-8")
            tl2 = svc.get_timeline(jid)
            check(abs(tl2["chapters"][0]["duration_sec"] - 2.45) < 0.01,
                  "缺 runs.json.n 时回退 np.load 长度",
                  str(tl2["chapters"][0]["duration_sec"]))

            print("=== 4b. update_sentence_expressive / get_script effective（临时夹具） ===")
            jid2 = _make_fixture(root, "test-job-0002")
            d2 = root / jid2
            res_e = svc.update_sentence_expressive(jid2, 1, 1, "expressive_high")
            sc2 = json.loads((d2 / "script.json").read_text(encoding="utf-8"))
            check(res_e.get("changed") is True
                  and res_e.get("invalidated_runs") == ["1:1"],
                  "改强弱返回 changed/invalidated", str(res_e))
            check(sc2["chapters"][0]["sentences"][1].get("expressive") == "expressive_high",
                  "script 记录 expressive")
            check(not (d2 / "pcm" / "ch001" / "r0001.npz").exists()
                  and (d2 / "pcm" / "ch001" / "r0000.npz").exists(),
                  "改强弱只失效目标 run")
            check(svc.update_sentence_expressive(jid2, 1, 1, "expressive_high").get("changed") is False,
                  "同强弱再次提交为 no-op")
            res_auto = svc.update_sentence_expressive(jid2, 1, 1, "auto")
            sc2b = json.loads((d2 / "script.json").read_text(encoding="utf-8"))
            check(res_auto.get("changed") is True
                  and "expressive" not in sc2b["chapters"][0]["sentences"][1],
                  "改回 auto 移除 expressive 字段")
            res_none = svc.update_sentence_expressive(jid2, 1, 0, "none")
            check(res_none.get("changed") is True, "设为 none")
            try:
                svc.update_sentence_expressive(jid2, 1, 0, "loud")
                check(False, "非法强弱 -> ValueError")
            except ValueError:
                check(True, "非法强弱 -> ValueError")
            gs = svc.get_script(jid2)
            eff0 = (gs["chapters"][0]["sentences"][0].get("effective") or {})
            eff1 = (gs["chapters"][0]["sentences"][1].get("effective") or {})
            check(gs.get("expressiveness") == "auto"
                  and eff0.get("tags") == "<|emotion:contemplation|>"
                  and eff0.get("auto_expressive") == "",
                  "get_script effective：none 不加强弱", str(eff0))
            check(eff1.get("expressive") == "expressive_low"
                  and eff1.get("auto_expressive") == "expressive_low"
                  and "<|prosody:expressive_low|>" in (eff1.get("tags") or ""),
                  "get_script effective：自动取 strength=weak", str(eff1))
            svc.update_sentence_expressive(jid2, 1, 2, "expressive_high")
            gs2 = svc.get_script(jid2)
            eff2 = (gs2["chapters"][0]["sentences"][2].get("effective") or {})
            check(eff2.get("expressive") == "expressive_high"
                  and "<|prosody:expressive_high|>" in (eff2.get("tags") or ""),
                  "get_script effective 含逐句 expressive_high", str(eff2))
            raw2 = json.loads((d2 / "script.json").read_text(encoding="utf-8"))
            check("effective" not in raw2["chapters"][0]["sentences"][0],
                  "effective 不落盘")
        finally:
            svc._jobs_root = orig_root


def _analyze_progress_checks(svc) -> None:
    print("=== 4c. 分析脚本进度回调 ===")
    orig_root = svc._jobs_root
    orig_call = svc._call_llm
    orig_valid = svc._valid_voice_ids
    orig_pool = svc._extra_voice_pool
    calls = {"n": 0}

    def fake_call(prompt, stop_event=None):
        calls["n"] += 1
        body = prompt.split("句子：\n", 1)[1].split("\n\n# 输出格式", 1)[0]
        lines = [ln for ln in body.split("\n") if ln.strip()]
        items = [{"i": k + 1, "speaker": "narrator",
                  "emotion": "contemplation", "strength": "normal", "prosody": []}
                 for k in range(len(lines))]
        return json.dumps({"items": items})

    with tempfile.TemporaryDirectory(prefix="ab_prog_") as tmp:
        root = Path(tmp)
        jid = "progress-job-0001"
        d = root / jid
        d.mkdir(parents=True)
        src = {"chapters": [
            {"idx": 1, "title": "第1章", "text": "甲" * 610 + "。"},
            {"idx": 2, "title": "第2章", "text": "乙" * 610 + "。"},
        ]}
        (d / "source.json").write_text(json.dumps(src, ensure_ascii=False), encoding="utf-8")
        svc._jobs_root = lambda: root
        svc._valid_voice_ids = lambda: {"v_narr"}
        svc._extra_voice_pool = lambda valid: ["v_narr"]
        svc._call_llm = fake_call
        events = []
        try:
            job = {"id": jid, "scenario": "audiobook",
                   "params": {"multi_voice": True, "emotion_mode": "auto",
                              "unified_emotion": "contemplation",
                              "expressiveness": "auto",
                              "narrator_voice": "v_narr", "run_max_chars": 500}}
            script, degraded, reasons = svc._build_script(
                job, None, on_progress=events.append)
        finally:
            svc._jobs_root = orig_root
            svc._call_llm = orig_call
            svc._valid_voice_ids = orig_valid
            svc._extra_voice_pool = orig_pool
        pcts = [int(e.get("analyze_pct") or 0) for e in events]
        cur = [str(e.get("current") or "") for e in events]
        check(len(events) >= 8, "分析进度事件数 >= 8", str(events))
        check(all(a <= b for a, b in zip(pcts, pcts[1:])),
              "analyze_pct 单调不减", str(pcts))
        check(any("正在标注第 1/" in x for x in cur) and any("已标注 1/" in x for x in cur),
              "包含正在标注/已标注批次文案", str(cur))
        check(any("第 1/2 章" in x for x in cur) and any("第 2/2 章" in x for x in cur),
              "多章进度文案含章序号", str(cur))
        check(bool(pcts) and pcts[-1] == 99 and "整理" in cur[-1],
              "结束时停在 99% 整理阶段",
              f"{pcts[-1] if pcts else None} / {cur[-1] if cur else ''}")
        check(calls["n"] == 4 and not degraded,
              "两章各两批共 4 次 LLM 且未降级",
              f"calls={calls['n']} degraded={degraded} {reasons[:1]}")


def _http_json(method: str, url: str, body=None, timeout: float = 60.0,
               expect_status=None):
    ctx = ssl._create_unverified_context()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        if expect_status is not None and exc.code == expect_status:
            return exc.code, raw
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {raw[:200]}") from exc


def _http_checks(svc, write: bool = False) -> None:
    print("=== 5. HTTP 只读校验 ===")
    base = "https://127.0.0.1:8000"
    _, jl = _http_json("GET", base + "/api/audiobook/jobs")
    jobs = jl.get("jobs") or []
    # list_jobs 只返回摘要（不含 files），逐条取详情判断是否已有成品
    done = []
    for j in jobs:
        if j.get("status") != "done":
            continue
        try:
            _, jr0 = _http_json("GET", base + f"/api/audiobook/jobs/{j.get('id')}")
        except Exception:  # noqa: BLE001
            continue
        jj0 = jr0.get("job") or {}
        if any(f.get("kind") == "merged" for f in (jj0.get("files") or [])):
            done.append(jj0)
            break
    check(bool(done), "找到已完成成品任务（fixture）", f"jobs={len(jobs)}")
    if done:
        jid = done[0]["id"]
        _, fr = _http_json("GET", base + f"/api/audiobook/jobs/{jid}/files")
        _, tlw = _http_json("GET", base + f"/api/audiobook/jobs/{jid}/timeline")
        tl = tlw.get("timeline") or {}
        rep = fr.get("report") or {}
        rep_ch = {c.get("idx"): c for c in (rep.get("chapters") or [])}
        ok_all, detail = True, []
        for ch in tl.get("chapters") or []:
            rc = rep_ch.get(ch.get("idx"))
            if rc and rc.get("mp3"):
                d1 = float(ch.get("duration_sec") or 0)
                d2 = float(rc.get("duration_sec") or 0)
                if abs(d1 - d2) > 0.05:
                    ok_all = False
                    detail.append(f"ch{ch.get('idx')}: {d1} vs {d2}")
        check(bool(tl.get("chapters")) and ok_all, "各章时长与 report 一致（<0.05s）",
              "; ".join(detail))
        d1 = float((tl.get("merged") or {}).get("duration_sec") or 0)
        d2 = float((rep.get("merged") or {}).get("duration_sec") or 0)
        check(abs(d1 - d2) <= 0.05, "merged 时长与 report 一致（<0.05s）", f"{d1} vs {d2}")
        mono = True
        for ch in tl.get("chapters") or []:
            prev = -1.0
            for s in ch.get("sentences") or []:
                if s.get("missing"):
                    continue
                st0 = float(s.get("start_sec") or 0)
                en0 = float(s.get("end_sec") or 0)
                if st0 + 1e-6 < prev or en0 < st0:
                    mono = False
                prev = en0
        check(mono, "句时间非递减且 end>=start")
        # 校验发生在写入之前：非法请求不会改动任务
        code, _ = _http_json("POST", base + f"/api/audiobook/jobs/{jid}/sentences/emotion",
                             {"chapter": 1, "index": 0, "emotion": "__bad__"},
                             expect_status=400)
        check(code == 400, "非法情绪 -> HTTP 400")
        code, _ = _http_json("POST", base + f"/api/audiobook/jobs/{jid}/sentences/emotion",
                             {"chapter": 999, "index": 0, "emotion": "anger"},
                             expect_status=404)
        check(code == 404, "章节不存在 -> HTTP 404")
        code, _ = _http_json("GET", base + "/api/audiobook/jobs/nonexistent-id/timeline",
                             expect_status=404)
        check(code == 404, "任务不存在 timeline -> HTTP 404")

    if write:
        print("=== 6. HTTP 写入校验（新建小任务，不合成、不出声） ===")
        _, cr = _http_json("POST", base + "/api/audiobook/jobs",
                           {"scenario": "audiobook", "owner": "ab-verify",
                            "text": "夜色沉沉，小镇的灯火一盏盏熄灭。她坐在窗前，望着远处的山影。明天，她要去看日出。",
                            "emotion_mode": "unified", "unified_emotion": "contemplation",
                            "expressiveness": "auto", "granularity": "run"})
        tid = (cr.get("job") or {}).get("id")
        check(bool(tid), "创建验证任务", str(cr)[:200])
        if tid:
            try:
                _http_json("POST", base + f"/api/audiobook/jobs/{tid}/script", {})
                deadline = time.time() + 180
                script_obj = None
                while time.time() < deadline:
                    _, jr = _http_json("GET", base + f"/api/audiobook/jobs/{tid}")
                    stx = (jr.get("job") or {}).get("status")
                    if stx == "script_ready":
                        _, sr = _http_json("GET", base + f"/api/audiobook/jobs/{tid}/script")
                        script_obj = sr.get("script")
                        break
                    if stx in ("failed", "stopped"):
                        break
                    time.sleep(1.0)
                check(bool(script_obj), "脚本分析完成（script_ready）")
                if script_obj:
                    ch0 = script_obj["chapters"][0]
                    sent0 = ch0["sentences"][0]
                    before = sent0.get("emotion") or "contemplation"
                    target = "anger" if before != "anger" else "fear"
                    _, wr = _http_json("POST", base + f"/api/audiobook/jobs/{tid}/sentences/emotion",
                                       {"chapter": ch0["idx"], "index": sent0.get("i", 0),
                                        "emotion": target, "owner": "ab-verify"})
                    check(wr.get("changed") is True, "改情绪返回 changed=True", str(wr)[:200])
                    _, sr2 = _http_json("GET", base + f"/api/audiobook/jobs/{tid}/script")
                    got = sr2["script"]["chapters"][0]["sentences"][0].get("emotion")
                    check(got == target, "script 中该句情绪已落库", f"{got} != {target}")
                    _, jr2 = _http_json("GET", base + f"/api/audiobook/jobs/{tid}")
                    jj = jr2.get("job") or {}
                    check(jj.get("status") == "script_ready" and jj.get("files") == [],
                          "任务状态 script_ready 且无成品文件", str(jj)[:200])
                    _, wr2 = _http_json("POST", base + f"/api/audiobook/jobs/{tid}/sentences/emotion",
                                        {"chapter": ch0["idx"], "index": sent0.get("i", 0),
                                         "emotion": target})
                    check(wr2.get("changed") is False and wr2.get("invalidated_runs") == [],
                          "同情绪再次提交为 no-op", str(wr2)[:200])
                    _, er = _http_json("POST", base + f"/api/audiobook/jobs/{tid}/sentences/expressive",
                                       {"chapter": ch0["idx"], "index": sent0.get("i", 0),
                                        "expressive": "expressive_high", "owner": "ab-verify"})
                    check(er.get("changed") is True, "改强弱返回 changed=True", str(er)[:200])
                    _, sr3 = _http_json("GET", base + f"/api/audiobook/jobs/{tid}/script")
                    s0b = sr3["script"]["chapters"][0]["sentences"][0]
                    eff = s0b.get("effective") or {}
                    check(s0b.get("expressive") == "expressive_high"
                          and "<|prosody:expressive_high|>" in (eff.get("tags") or ""),
                          "script 记录 expressive 且 effective 含 expressive_high", str(s0b)[:240])
                    check("auto_expressive" in eff and eff.get("auto_expressive") == "expressive_low",
                          "effective 含自动结论 auto_expressive（无 strength 退回高唤醒兜底）",
                          str(eff))
                    _, er2 = _http_json("POST", base + f"/api/audiobook/jobs/{tid}/sentences/expressive",
                                        {"chapter": ch0["idx"], "index": sent0.get("i", 0),
                                         "expressive": "expressive_high"})
                    check(er2.get("changed") is False, "同强弱再次提交为 no-op", str(er2)[:200])
                    code_bad, _ = _http_json("POST", base + f"/api/audiobook/jobs/{tid}/sentences/expressive",
                                             {"chapter": ch0["idx"], "index": sent0.get("i", 0),
                                              "expressive": "__bad__"}, expect_status=400)
                    check(code_bad == 400, "非法强弱 -> HTTP 400")
                    # 导出 -> 修改 -> 导入 -> 校验；对不上时整份拒绝且不改动脚本
                    _, ex = _http_json("GET", base + f"/api/audiobook/jobs/{tid}/script/export")
                    exp = ex.get("export") or {}
                    check(exp.get("kind") == "audiobook-script" and exp.get("version") == 1
                          and bool((exp.get("chapters") or [{}])[0].get("sentences")),
                          "HTTP 导出分析结果", str(ex.get("filename")))
                    if exp.get("chapters"):
                        exp = json.loads(json.dumps(exp, ensure_ascii=False))
                        e0 = exp["chapters"][0]["sentences"][0]
                        new_emo = "fear" if e0.get("emotion") != "fear" else "anger"
                        e0["emotion"] = new_emo
                        e0["strength"] = "weak"
                        e0.pop("expressive", None)
                        cur_v = (exp.get("voices") or {}).get("narrator", {}).get("voice")
                        new_v = "ab_v02" if cur_v != "ab_v02" else "ab_v03"
                        exp["voices"].setdefault("narrator", {})["voice"] = new_v
                        _, ri = _http_json("POST", base + f"/api/audiobook/jobs/{tid}/script/import",
                                           {"export": exp, "owner": "ab-verify"})
                        check(ri.get("ok") is True
                              and (ri.get("applied") or {}).get("sentences", 0) >= 1,
                              "HTTP 导入分析结果", str(ri)[:200])
                        _, sr4 = _http_json("GET", base + f"/api/audiobook/jobs/{tid}/script")
                        s0c = sr4["script"]["chapters"][0]["sentences"][0]
                        check(s0c.get("emotion") == new_emo and s0c.get("strength") == "weak"
                              and "expressive" not in s0c,
                              "导入后情绪/强弱/expressive 已落库", str(s0c)[:240])
                        check((sr4["script"]["voices"].get("narrator") or {}).get("voice") == new_v
                              and s0c.get("voice") == new_v,
                              "导入后角色音色与逐句 voice 已更新",
                              str((sr4["script"]["voices"].get("narrator") or {}).get("voice")))
                        bad = json.loads(json.dumps(exp, ensure_ascii=False))
                        bad["chapters"][0]["sentences"][0]["text"] = "完全不同的句子"
                        code300, raw300 = _http_json(
                            "POST", base + f"/api/audiobook/jobs/{tid}/script/import",
                            {"export": bad, "owner": "ab-verify"}, expect_status=400)
                        check(code300 == 400, "正文对不上 -> HTTP 400", str(raw300)[:160])
                        _, sr5 = _http_json("GET", base + f"/api/audiobook/jobs/{tid}/script")
                        s0d = sr5["script"]["chapters"][0]["sentences"][0]
                        check(s0d.get("emotion") == new_emo and s0d.get("text") == s0c.get("text"),
                              "被拒绝的导入不改动现有脚本", str(s0d)[:200])
            finally:
                try:
                    _http_json("DELETE", base + f"/api/audiobook/jobs/{tid}")
                except Exception as exc:  # noqa: BLE001
                    print(f"       清理验证任务失败: {exc}")


def _p2_quality_and_pacing_checks(svc) -> None:
    print("=== 5. P2 质量门禁 / 分级 run 停顿 / 对白后处理 ===")
    check(svc._run_gap_ms([{"text": "客卿冷笑一声：", "break_after": "none"}]) == 180,
          "同句冒号引语 gap=180ms")
    check(svc._run_gap_ms([{"text": "墨渊剑魄", "break_after": "para"}]) == 800,
          "独立短标题段尾 gap=800ms")
    check(svc._run_gap_ms([{"text": "普通换段句。", "break_after": "para"}]) == 680,
          "普通换段 gap=680ms")
    check(svc._run_gap_ms([{"text": "“什么？！”", "break_after": "para"}]) == 680,
          "带后引号短对白换段按普通换段 680ms")
    check(svc._extract_beat_speaker("他们冷笑一声：", True) == "",
          "复数代词不被误提为角色名")
    check(svc._run_gap_ms([{"text": "普通句。", "break_after": "sent"}]) == svc.GAP_MS,
          "普通换句保持默认 GAP_MS")
    plans = [(1, [
        [{"i": 0, "speaker": "narrator", "text": "客卿冷笑一声：", "break_after": "none"}],
        [{"i": 1, "speaker": "客卿", "text": "找死。", "break_after": "para"}],
        [{"i": 2, "speaker": "narrator", "text": "风雪大作。"}],
    ])]
    tl = svc._timeline_from_runs(plans, {"1:0": 24000, "1:1": 24000, "1:2": 24000})
    rs = tl["chapters"][0]["runs"]
    check(rs[1]["start_sec"] == 1.18 and rs[2]["start_sec"] == 2.86,
          "时间轴与分级 run 间停顿对齐(180ms/680ms)", str([(r["start_sec"], r["end_sec"]) for r in rs]))

    sents = [
        {"speaker": "弟子", "emotion": "contemplation", "strength": "strong", "text": "“你如今废人一个，趁早认清现实。”"},
        {"speaker": "narrator", "emotion": "disgust", "text": "客卿冷笑一声："},
        {"speaker": "客卿", "emotion": "contemplation", "strength": "strong", "text": "“今日不妨把你彻底打废，三长老早就想斩草除根。”"},
        {"speaker": "楚渊", "emotion": "surprise", "strength": "strong", "text": "“什么？！”"},
        {"speaker": "narrator", "emotion": "awe", "text": "三名来人脸色骤变，难以置信看向楚渊。"},
    ]
    items = [
        {"text": sents[0]["text"], "dialogue": True, "lead": "为首弟子高声呵斥，眼中满是讥讽"},
        {"text": sents[1]["text"], "dialogue": False},
        {"text": sents[2]["text"], "dialogue": True},
        {"text": sents[3]["text"], "dialogue": True},
        {"text": sents[4]["text"], "dialogue": False},
    ]
    svc._postprocess_audiobook_dialogues(sents, items)
    check(sents[0]["emotion"] == "disgust" and sents[2]["emotion"] == "disgust",
          "strong+contemplation 纠偏为 disgust", str((sents[0]["emotion"], sents[2]["emotion"])))
    check(sents[3]["speaker"] != "楚渊", "指向楚渊的惊呼不再错归楚渊", sents[3]["speaker"])

    # 2b) 4B 全部错归单人/旁白时，仍可从旁白提示语恢复弟子/客卿并联动修复惊呼
    c_sents = [
        {"speaker": "楚渊", "emotion": "anger", "strength": "strong", "text": "“楚渊，三长老有令，限期三日搬离！”", "break_after": "sent"},
        {"speaker": "narrator", "emotion": "disgust", "text": "为首弟子高声呵斥，眼中满是讥讽，", "break_after": "none"},
        {"speaker": "楚渊", "emotion": "bitterness", "text": "“你如今废人一个，趁早认清现实。”", "break_after": "para"},
        {"speaker": "narrator", "emotion": "contemplation", "text": "客卿冷笑一声：", "break_after": "none"},
        {"speaker": "narrator", "emotion": "disgust", "text": "“今日不妨把你彻底打废。”", "break_after": "para"},
        {"speaker": "楚渊", "emotion": "surprise", "strength": "strong", "text": "“什么？！”", "break_after": "para"},
        {"speaker": "narrator", "emotion": "awe", "text": "三名来人脸色骤变，难以置信看向楚渊。", "break_after": "sent"},
        {"speaker": "楚渊", "emotion": "anger", "text": "“不可能！”", "break_after": "sent"},
        {"speaker": "narrator", "emotion": "surprise", "text": "弟子难以置信惊呼。", "break_after": "para"},
    ]
    c_items = [{"text": x["text"], "dialogue": x["text"].startswith("“")} for x in c_sents]
    svc._postprocess_audiobook_dialogues(c_sents, c_items)
    svc._fix_vocative_self_attribution(c_sents, c_items)
    check((c_sents[0]["speaker"], c_sents[2]["speaker"], c_sents[4]["speaker"],
           c_sents[7]["speaker"]) == ("弟子", "弟子", "客卿", "弟子")
          and c_sents[5]["speaker"] in ("客卿", "弟子"),
          "4B 单人/旁白塌缩场景按提示语 100% 恢复多角色",
          str([c_sents[k]["speaker"] for k in (0, 2, 4, 5, 7)]))

    rt = svc._higgs_run_text([
        {"speaker": "narrator", "emotion": "awe", "prosody": ["pitch_high"],
         "text": "【墨渊剑诀，上古剑魔残卷】", "break_after": "para"}
    ], "auto")
    check("pitch_high" not in rt and "【" not in rt and "】" not in rt,
          "_higgs_run_text 过滤 pitch_high 与【】", rt)

    t = np.arange(24000 * 3, dtype=np.float32) / 24000.0
    ok_sig = 0.16 * np.sin(2 * np.pi * 600.0 * t)
    check(svc._audio_quality_issue(ok_sig, 24000, 12)[0] == 0.0, "正常语音通过质量门禁")
    check(svc._audio_quality_issue(0.55 * np.sin(2 * np.pi * 90.0 * t), 24000, 12)[0] >= 5.0,
          "低频轰鸣命中质量门禁")
    check(svc._audio_quality_issue(0.01 * np.sin(2 * np.pi * 600.0 * t), 24000, 12)[0] >= 4.0,
          "能量塌陷命中质量门禁")
    check(svc._audio_quality_issue(ok_sig[:24000], 24000, 30)[0] >= 3.0,
          "语速过快疑似漏字命中质量门禁")
    rng = np.random.default_rng(7)
    hiss_sig = np.concatenate([ok_sig, (0.04 * rng.standard_normal(24000 * 2)).astype(np.float32)])
    check(svc._audio_quality_issue(hiss_sig, 24000, 18)[0] >= 3.5,
          "持续高频白噪命中质量门禁")
    blip_sig = np.concatenate([
        ok_sig[:24000 * 2],
        np.zeros(int(24000 * 0.65), dtype=np.float32),
        (0.45 * np.sin(2 * np.pi * 500.0 * np.arange(int(24000 * 0.12)) / 24000.0)).astype(np.float32),
    ])
    trimmed = svc._trim_tail_blip(blip_sig, 24000, 8)
    check(trimmed.size < int(24000 * 2.15), "句末静音后孤立尾幻觉被裁除", f"{trimmed.size/24000:.2f}s")
    kept = svc._trim_tail_blip(blip_sig, 24000, 1)
    check(kept.size == blip_sig.size, "末分句仅1字时保留尾音不误裁")
    # 确认合成循环已接入 _synth_run_guarded，且失败时换 seed 重试
    seen_seeds = []
    orig_st = svc._synth_text
    def _fake_st(session, text, voice, **kw):
        seen_seeds.append(kw.get("seed"))
        return (hiss_sig, 24000) if len(seen_seeds) == 1 else (ok_sig, 24000)
    svc._synth_text = _fake_st
    try:
        got_pcm, _ = svc._synth_run_guarded(None, "测试文本。", "ab_v50", [{"text": "测试文本。", "break_after": "para"}])
    finally:
        svc._synth_text = orig_st
    check(len(seen_seeds) == 2 and seen_seeds[0] is None and seen_seeds[1] == svc._QA_BASE_SEED + svc._QA_SEED_STEP
          and got_pcm.size == ok_sig.size,
          "_synth_run_guarded 命中质检后换 seed 自动重试并采用更优结果", str(seen_seeds))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host-root", default=_HOST_ROOT_DEFAULT)
    ap.add_argument("--http", action="store_true", help="加 HTTP 只读校验")
    ap.add_argument("--http-write", action="store_true", help="加 HTTP 写入校验（新建并删除临时任务）")
    args = ap.parse_args()
    svc = _svc(args.host_root)
    _timeline_checks(svc)
    _split_checks(svc)
    _quote_checks(svc)
    _quote_script_checks(svc)
    _align_checks(svc)
    _expressive_checks(svc)
    _analyze_progress_checks(svc)
    _export_import_checks(svc)
    _find_checks(svc)
    _temp_checks(svc)
    _p2_quality_and_pacing_checks(svc)
    if args.http or args.http_write:
        _http_checks(svc, write=args.http_write)
    print("\n结果：", "全部通过" if not _FAILED else f"{len(_FAILED)} 项失败")
    return 1 if _FAILED else 0


if __name__ == "__main__":
    _rc = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_rc)
