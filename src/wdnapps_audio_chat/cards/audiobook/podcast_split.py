#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按说话人标识把采访稿切成逐句 A/B 台词（不调用 LLM，纯 Python）。

先由 LLM 识别标识（MARKER_PROMPT + parse_markers），再按标识切话轮、切句：
A = 主持人，B = 嘉宾；输出句子不含标识。切句规则与有声书卡 split_sentences 相同
（--card-split 完全一致；默认对直引号做开合配对）。
"""
import argparse
import json
import re
import sys

# 与卡片 service.py 保持一致的切句字符集
_END_CHARS = set("。！？!?；;…")
_CLOSERS = set("”’」』）)]】\"'")
_COMMA_CHARS = set("，、：,:;")
_WS = " \t　"
_STRAIGHT_QUOTES = ('"', "'")
# 标识前允许的字符（不含直引号，防正文引用误命中）
_PREV_OK = _END_CHARS | {"\n"} | set("”’」』）)]】")


def _split_long_sentence(s, max_len=150):
    if len(s) <= max_len:
        return [s]
    parts = []
    cur = ""
    for ch in s:
        cur += ch
        if ch in _COMMA_CHARS and len(cur) >= max_len // 2:
            parts.append(cur)
            cur = ""
    if cur:
        if parts and len(cur) < 12:
            parts[-1] += cur
        else:
            parts.append(cur)
    out = []
    for p in parts:
        if len(p) <= max_len * 2:
            out.append(p)
        else:
            for k in range(0, len(p), max_len):
                out.append(p[k:k + max_len])
    return out


def split_sentences(text, card_rule=False):
    """按 。！？!?；;… 与换行切句；过长的按逗号切；<12 字碎片并入相邻句。

    card_rule=True 时与有声书卡 service.split_sentences 完全一致（直引号一律当闭合符）。
    默认对直引号做开合配对：只有当前处于「已开未合」状态的直引号才跟随上一句。
    """
    out = []
    buf = []
    i = 0
    n = len(text)
    open_q = {q: False for q in _STRAIGHT_QUOTES}
    while i < n:
        ch = text[i]
        buf.append(ch)
        if ch in open_q:
            open_q[ch] = not open_q[ch]
        if ch in _END_CHARS or ch == "\n":
            while i + 1 < n:
                nxt = text[i + 1]
                if nxt not in _END_CHARS and nxt not in _CLOSERS:
                    break
                if (not card_rule and nxt in open_q and not open_q[nxt]):
                    break  # 开引号留给下一句
                i += 1
                buf.append(nxt)
                if nxt in open_q:
                    open_q[nxt] = not open_q[nxt]
            s = "".join(buf).strip()
            if s:
                out.append(s)
            buf = []
        i += 1
    s = "".join(buf).strip()
    if s:
        out.append(s)

    fixed = []
    for s in out:
        fixed.extend(_split_long_sentence(s, max_len=150))

    def _has_quote(s):
        return any(c in "「」『』“”\"'" for c in s)

    merged = []
    for s in fixed:
        if (merged and len(merged[-1]) < 12
                and not _has_quote(merged[-1]) and not _has_quote(s)):
            merged[-1] = merged[-1] + s
        else:
            merged.append(s)
    if (len(merged) >= 2 and len(merged[-1]) < 12
            and not _has_quote(merged[-1]) and not _has_quote(merged[-2])):
        merged[-2] = merged[-2] + merged[-1]
        merged.pop()
    return [s for s in merged if s]


def _marker_regex(marker):
    """标识 → 正则；末尾冒号全角/半角都认，且必须带冒号（防“主持人好”误命中）。"""
    core = (marker or "").strip()
    if not core:
        return None
    core = core.rstrip("：:")
    if not core:
        return None
    return re.compile(re.escape(core) + r"[：:]")


def marker_forms(text, host_marker, guest_marker):
    """文中实际出现的标识写法（按命中位置去重），用于报告全角/半角差异。"""
    forms = {"host": [], "guest": []}
    for st, en, which in find_marker_hits(text, host_marker, guest_marker):
        lit = text[st:en]
        if lit not in forms[which]:
            forms[which].append(lit)
    return forms


def find_marker_hits(text, host_marker, guest_marker):
    """返回按位置排序的 [(start, end, which)]；只认行首、句末标点或右括号/右引号之后的标识。"""
    hits = []
    for which, marker in (("host", host_marker), ("guest", guest_marker)):
        rx = _marker_regex(marker)
        if rx is None:
            continue
        for m in rx.finditer(text):
            j = m.start() - 1
            while j >= 0 and text[j] in _WS:
                j -= 1
            if j < 0 or text[j] in _PREV_OK:
                hits.append((m.start(), m.end(), which))
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    out = []
    last_end = -1
    for st, en, which in hits:
        if st < last_end:
            continue
        out.append((st, en, which))
        last_end = en
    return out


def split_turns(text, host_marker, guest_marker, default_speaker="A"):
    """[(speaker, 话轮文本)]，标识已去掉；相邻同说话人的话轮合并。"""
    hits = find_marker_hits(text, host_marker, guest_marker)
    turns = []
    cur = default_speaker
    last = 0
    for st, en, which in hits:
        pre = text[last:st]
        if pre.strip():
            turns.append((cur, pre))
        cur = "A" if which == "host" else "B"
        last = en
    tail = text[last:]
    if tail.strip():
        turns.append((cur, tail))
    merged = []
    for spk, t in turns:
        if merged and merged[-1][0] == spk:
            merged[-1] = (spk, merged[-1][1].rstrip() + "\n" + t.lstrip())
        else:
            merged.append((spk, t))
    return merged, hits


def assign(text, host_marker, guest_marker, default_speaker="A", card_rule=False):
    """返回 (sentences, summary)。sentences: [{"i", "speaker": "A"/"B", "text"}]"""
    turns, hits = split_turns(text, host_marker, guest_marker, default_speaker)
    sentences = []
    for spk, turn_text in turns:
        for s in split_sentences(turn_text.strip(), card_rule=card_rule):
            sentences.append({"i": len(sentences), "speaker": spk, "text": s})
    summary = {
        "sentences": len(sentences),
        "A": sum(1 for s in sentences if s["speaker"] == "A"),
        "B": sum(1 for s in sentences if s["speaker"] == "B"),
        "turns": len(turns),
        "marker_hits": {"host": sum(1 for h in hits if h[2] == "host"),
                        "guest": sum(1 for h in hits if h[2] == "guest")},
        "marker_forms": marker_forms(text, host_marker, guest_marker),
        "default_speaker": default_speaker,
        "split_rule": "card" if card_rule else "card+quote-parity",
    }
    return sentences, summary


MARKER_PROMPT = """下面是一篇采访稿的开头。请找出其中「主持人」发言和「嘉宾」发言各自固定的前缀标识（说话人标签，例如“主持人：”“嘉宾：”）。

要求：
- 标识必须与文中实际出现的写法完全一致，包含冒号。
- 只输出 JSON，第一个字符必须是 {，不要输出任何解释、思考过程或代码块。
格式：
{"host":"主持人：","guest":"嘉宾："}

采访稿：
{text}"""
# 用 .replace 填充：提示词本身含 JSON 花括号，不能用 str.format。


def head_text(text, n=600):
    """取开头 n 个字符，尽量断在行尾（给 LLM 识别标识用，够看到两种标识各一次）。"""
    text = text or ""
    if len(text) <= n:
        return text
    cut = text.rfind("\n", 0, n)
    return text[:cut if cut > n // 2 else n]


def parse_markers(raw, text):
    """从 LLM 原始输出里解析并校验标识。返回 {"host","guest","valid","hits","forms"}。"""
    s = (raw or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```\s*$", "", s)
    dec = json.JSONDecoder()
    obj = None
    for i, ch in enumerate(s):
        if ch != "{":
            continue
        try:
            cand, _end = dec.raw_decode(s[i:])
        except ValueError:
            continue
        if isinstance(cand, dict) and ("host" in cand or "guest" in cand):
            obj = cand
            break
    host = str((obj or {}).get("host") or "").strip()
    guest = str((obj or {}).get("guest") or "").strip()
    hits = find_marker_hits(text, host, guest) if (host or guest) else []
    n_host = sum(1 for h in hits if h[2] == "host")
    n_guest = sum(1 for h in hits if h[2] == "guest")
    valid = bool(host and guest and host != guest and n_host > 0 and n_guest > 0)
    return {"host": host, "guest": guest, "valid": valid,
            "hits": {"host": n_host, "guest": n_guest},
            "forms": marker_forms(text, host, guest) if valid else {"host": [], "guest": []},
            "raw_head": s[:160]}


def cmd_assign(a):
    text = open(a.text, encoding="utf-8").read()
    host, guest = a.host, a.guest
    if a.markers:
        mk = json.load(open(a.markers, encoding="utf-8"))
        host = host or str(mk.get("host") or "")
        guest = guest or str(mk.get("guest") or "")
    if not host or not guest:
        print("需要 --host/--guest，或 --markers 文件里含 host/guest", file=sys.stderr)
        return 2
    if host == guest:
        print("主持人与嘉宾的标识相同，无法区分", file=sys.stderr)
        return 2
    if not find_marker_hits(text, host, guest):
        print("文中没有找到任何标识（host=%r guest=%r），不做分配" % (host, guest),
              file=sys.stderr)
        return 3
    sentences, summary = assign(text, host, guest, a.default, card_rule=a.card_split)
    if a.app_format:
        out_obj = [{"speaker": s["speaker"], "emotion": a.emotion,
                    "prosody": [], "text": s["text"]} for s in sentences]
    else:
        out_obj = {"markers": {"host": host, "guest": guest},
                   "summary": summary, "sentences": sentences}
    blob = json.dumps(out_obj, ensure_ascii=False, indent=2) + "\n"
    if a.out:
        open(a.out, "w", encoding="utf-8").write(blob)
    if a.print:
        for s in sentences:
            print("%s: %s" % (s["speaker"], s["text"]))
    print(json.dumps(summary, ensure_ascii=False), file=sys.stderr)
    return 0


def cmd_parse_markers(a):
    text = open(a.text, encoding="utf-8").read()
    raw = open(a.raw, encoding="utf-8").read()
    out = parse_markers(raw, text)
    blob = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
    if a.out:
        open(a.out, "w", encoding="utf-8").write(blob)
    print(blob, end="")
    return 0 if out["valid"] else 4


def main():
    ap = argparse.ArgumentParser(description="按说话人标识切分采访稿")
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("assign", help="按标识把每句分给 A/B")
    g.add_argument("--text", required=True)
    g.add_argument("--host", default="")
    g.add_argument("--guest", default="")
    g.add_argument("--markers", default="", help="含 host/guest 的 JSON（parse-markers 的输出）")
    g.add_argument("--default", default="A", choices=("A", "B"),
                   help="首个标识之前内容的说话人（默认 A=主持人）")
    g.add_argument("--out", default="")
    g.add_argument("--print", action="store_true", help="同时按 A:/B: 打印到终端")
    g.add_argument("--app-format", action="store_true",
                   help="输出成有声书卡脚本句式 {speaker, emotion, prosody, text}")
    g.add_argument("--emotion", default="enthusiasm",
                   help="--app-format 时统一填的情绪（默认 enthusiasm）")
    g.add_argument("--card-split", action="store_true",
                   help="切句完全按有声书卡规则（直引号一律当闭合符）")
    g.set_defaults(fn=cmd_assign)

    m = sub.add_parser("parse-markers", help="解析并校验 LLM 识别标识的原始输出")
    m.add_argument("--text", required=True)
    m.add_argument("--raw", required=True, help="LLM 原始输出文本")
    m.add_argument("--out", default="")
    m.set_defaults(fn=cmd_parse_markers)

    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
