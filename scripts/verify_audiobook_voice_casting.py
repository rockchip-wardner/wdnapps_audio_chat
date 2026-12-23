#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色音色映射（画像 → 打分 → 指派）本地校验。

不依赖板端宿主：直接加载本地 service.py，并把 _pack_dirs / _install_pack_voice /
_user_voice_ids 换成指向本地音色包目录，只跑纯函数与落盘逻辑。

跑法::

    /home/wade/miniconda3/envs/kokoro/bin/python -B \\
        work/review/voice58/verify_audiobook_voice_casting.py

不启动模型、不合成、不出声、不写板端。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path("/home/wade/work/tmp/wardner_audiobook")
DEFAULT_SERVICE = ROOT / "work" / "review" / "emotion_opt" / "service.py"
DEFAULT_PACK = ROOT / "work" / "voice_pack_58"
DEFAULT_FIXTURE = ROOT / "audio_前5章" / "角色方案" / "第一章_时间线.json"
POOL_OFF_IDS = ("ab_v20", "ab_v36", "ab_v49")

_FAILED: list = []


def check(ok, label: str, detail: str = "") -> bool:
    print("[%s] %s" % ("PASS" if ok else "FAIL", label))
    if not ok:
        if detail:
            print("       %s" % str(detail)[:400])
        _FAILED.append(label)
    return bool(ok)


def load_service(path: Path):
    spec = importlib.util.spec_from_file_location("audiobook_service_local", str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def use_pack(svc, pack_dir: Path) -> None:
    pack_dir = Path(pack_dir)
    svc._pack_dirs = lambda: [pack_dir]
    svc._install_pack_voice = lambda e: True
    svc._user_voice_ids = lambda: []


def chapters_from_fixture(path: Path) -> list:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    sents = [{"speaker": ("narrator" if s.get("speaker") == "旁白" else s.get("speaker")),
              "text": s.get("text") or ""} for s in d.get("segments") or []]
    ch2 = [
        {"speaker": "narrator", "text": "青檀是林动家收养的义妹，十三四岁的小女孩，宛如蝴蝶般的身影。"},
        {"speaker": "青檀", "text": "林动哥，嘻嘻……"},
        {"speaker": "narrator", "text": "少女灵动活泼的笑声在院子里回荡。"},
        {"speaker": "青檀", "text": "我也要去后山！"},
    ]
    return [{"idx": 1, "sentences": sents}, {"idx": 2, "sentences": ch2}]


def line_counts(chapters: list) -> dict:
    c: dict = {}
    for ch in chapters:
        for s in ch.get("sentences") or []:
            spk = s.get("speaker") or "narrator"
            c[spk] = c.get(spk, 0) + 1
    return c


DOC_PROFILES = {
    "林动": {"gender": "男", "age_group": "少年", "identity": "主角",
             "traits": ["倔强", "热血"], "evidence": ["方才十四岁的孩子"],
             "role_category": "主要角色"},
    "林啸": {"gender": "男", "age_group": "中年", "identity": "父亲",
             "traits": ["严厉", "颓废"], "evidence": ["素来严厉的父亲"],
             "role_category": "主要角色"},
    "柳妍": {"gender": "女", "age_group": "中年", "identity": "母亲",
             "traits": ["温婉", "柔和"], "evidence": ["温婉柔和的感觉"],
             "role_category": "次要角色"},
    "青檀": {"gender": "女", "age_group": "少年", "identity": "义妹",
             "traits": ["灵动", "活泼"], "evidence": ["十三四岁的小女孩"],
             "role_category": "次要角色"},
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--service", default=str(DEFAULT_SERVICE))
    ap.add_argument("--pack", default=str(DEFAULT_PACK))
    ap.add_argument("--fixture", default=str(DEFAULT_FIXTURE))
    args = ap.parse_args()
    svc = load_service(Path(args.service))
    use_pack(svc, Path(args.pack))
    valid = svc._valid_voice_ids()
    vprofs = svc._voice_profiles()

    print("=== 1. 音色属性表 ===")
    check(len(vprofs) == 50, "50 个音色都有属性", str(len(vprofs)))
    bad = [k for k, p in vprofs.items()
           if p.get("age_group") not in svc.AGE_GROUPS + ("",)
           or p.get("usage") not in ("旁白", "角色", "特殊")
           or not isinstance(p.get("narrator_ok"), bool)
           or not isinstance(p.get("style_tokens"), list)]
    check(not bad, "属性字段类型与取值合法", str(bad[:5]))
    check(all(not p.get("derived") for p in vprofs.values()), "全部来自 manifest 的离线 profile")
    kids = [k for k, p in vprofs.items() if p.get("age_group") == "儿童"]
    check(len(kids) == 3 and all(not vprofs[k]["narrator_ok"] for k in kids),
          "童声不可作旁白", str(kids))
    special = [k for k, p in vprofs.items() if p.get("usage") == "特殊"]
    check(all(not vprofs[k]["narrator_ok"] for k in special),
          "卡通 / 特殊音色不可作旁白", str(special))
    check(all(vprofs[i]["stability"] == 0.0 for i in POOL_OFF_IDS),
          "pool=false 音色稳定性为 0", str({i: vprofs[i]["stability"] for i in POOL_OFF_IDS}))
    teens = [k for k, p in vprofs.items() if p.get("age_group") == "少年"]
    check(len(teens) >= 5 and vprofs.get("ab_v57", {}).get("age_group") == "少年",
          "音色名细化出「少年」档", str(teens[:8]))
    narr_ok = [k for k, p in vprofs.items() if p.get("narrator_ok")]
    check(len(narr_ok) >= 20, "可作旁白的候选足够", str(len(narr_ok)))

    print("=== 2. 打分分量与硬约束 ===")
    check(svc._gender_score({"gender": "男"}, {"gender": "male"}) == 1.0
          and svc._gender_score({"gender": "男"}, {"gender": "female"}) == 0.0
          and svc._gender_score({"gender": "中性"}, {"gender": "female"}) == 0.5,
          "性别分：一致 1 / 不一致 0 / 未知 0.5")
    check(svc._age_score({"age_group": "少年"}, {"age_group": "少年"}) == 1.0
          and svc._age_score({"age_group": "少年"}, {"age_group": "青年"}) == 0.5
          and svc._age_score({"age_group": "少年"}, {"age_group": "中年"}) == 0.0,
          "年龄分：一致 1 / 相邻 0.5 / 跨级 0")
    check(svc._trait_score({"traits": ["少年"]}, {"style_tokens": ["清澈", "邻家", "少年"]}) == 1.0
          and svc._trait_score({"traits": ["倔强", "热血"]}, {"style_tokens": ["清澈", "邻家", "少年"]}) == 0.0
          and svc._trait_score({"traits": []}, {"style_tokens": ["沉稳"]}) == 0.5,
          "气质分：命中比例；无 traits 给 0.5")
    male_young = {"gender": "male", "age_group": "青年"}
    check(svc._distinct_score(male_young, None, []) == 1.0
          and svc._distinct_score(male_young, None, [("x", male_young, None)]) == 0.2
          and svc._distinct_score(male_young, None, [("x", {"gender": "female", "age_group": "青年"}, None)]) == 1.0,
          "区分度：空 1 / 同性别同年龄 0.2 / 不同性别 1")
    cand_child = {"profile": vprofs["ab_v17"]}
    cand_robot = {"profile": vprofs["ab_v36"], "accent": ""}
    check(not svc._hard_ok({"gender": "男"}, {"profile": vprofs["ab_v05"]}), "硬约束：性别不匹配淘汰")
    check(not svc._hard_ok(svc._NARRATOR_PROFILE, cand_child), "硬约束：旁白不能用童声")
    check(not svc._hard_ok({"gender": "中性", "traits": []}, cand_robot), "硬约束：稳定性 0 的特殊音色默认不参与")
    check(svc._hard_ok({"gender": "中性", "traits": ["机械"]}, cand_robot), "特殊音色在气质命中时放行")

    print("=== 3. 前 5 章画像指派 ===")
    chapters = chapters_from_fixture(Path(args.fixture))
    counts = line_counts(chapters)
    speakers = ["narrator", "林动", "林啸", "柳妍", "青檀"]
    profiles = dict(DOC_PROFILES)
    profiles["narrator"] = dict(svc._NARRATOR_PROFILE)
    params = {"narrator_voice": "ab_v01", "narrator_auto": True,
              "unified_emotion": "contemplation"}
    mapping, notes = svc.cast_roles(speakers, profiles, params, "audiobook", line_counts=counts)
    check(set(mapping) == set(speakers), "每个 speaker 都有映射", str(sorted(mapping)))
    voices = [mapping[s]["voice"] for s in speakers]
    check(len(set(voices)) == len(voices), "角色音色两两不同", str(voices))
    check(all(v in valid for v in voices), "音色都在 50 个有效音色内")
    for role, g in (("林动", "male"), ("林啸", "male"), ("柳妍", "female"), ("青檀", "female")):
        check(vprofs[mapping[role]["voice"]]["gender"] == g,
              "%s 拿到 %s 音色" % (role, "男" if g == "male" else "女"),
              "%s -> %s" % (role, mapping[role]["voice"]))
    a_lin = vprofs[mapping["林动"]["voice"]]["age_group"]
    a_hu = vprofs[mapping["林啸"]["voice"]]["age_group"]
    check(a_lin != a_hu, "林动与林啸拉开年龄档", "%s vs %s" % (a_lin, a_hu))
    nv = mapping["narrator"]
    check(vprofs[nv["voice"]]["narrator_ok"] and vprofs[nv["voice"]]["usage"] == "旁白",
          "旁白选了可旁白且用途为旁白的音色", "%s %s" % (nv["voice"], vprofs[nv["voice"]]["usage"]))
    check(nv["voice"] == "ab_v50", "自动旁白按顺位选到电台男主播 ab_v50", nv["voice"])
    for s in speakers:
        rec = mapping[s]
        alts = rec.get("alts") or []
        check(rec["voice"] not in alts and all(a in valid for a in alts) and len(alts) <= 3,
              "%s 备选合法（不含主选、≤3）" % s, str(alts))
        check(0.0 <= float(rec.get("score") or 0.0) <= 1.0, "%s 得分在 [0,1]" % s, str(rec.get("score")))
        check(not rec.get("reused"), "%s 没有触发复用" % s)
    check(mapping["林动"]["evidence"] == DOC_PROFILES["林动"]["evidence"], "画像证据原样保留")
    mapping2, _ = svc.cast_roles(speakers, profiles, params, "audiobook", line_counts=counts)
    check(json.dumps(mapping, ensure_ascii=False, sort_keys=True)
          == json.dumps(mapping2, ensure_ascii=False, sort_keys=True), "同输入两次指派结果一致（确定性）")
    print("       指派结果:", json.dumps({s: mapping[s]["voice"] for s in speakers}, ensure_ascii=False))
    print("       备选:", json.dumps({s: mapping[s]["alts"] for s in speakers}, ensure_ascii=False))

    print("=== 4. 旁白：显式选择 vs 自动 ===")
    m_exp, _ = svc.cast_roles(speakers, profiles,
                              {"narrator_voice": "ab_v07", "narrator_auto": False}, "audiobook",
                              line_counts=counts)
    check(m_exp["narrator"]["voice"] == "ab_v07" and m_exp["narrator"]["source"] == "explicit",
          "用户显式选的旁白被尊重", str(m_exp["narrator"]))
    m_bad, _ = svc.cast_roles(speakers, profiles,
                              {"narrator_voice": "ab_mature_m", "narrator_auto": False}, "audiobook",
                              line_counts=counts)
    check(m_bad["narrator"]["source"] == "auto" and vprofs[m_bad["narrator"]["voice"]]["narrator_ok"],
          "无效旁白 ID 自动改选可旁白音色", str(m_bad["narrator"]))

    print("=== 5. 未知性别 / 无画像角色 ===")
    m_unk, _ = svc.cast_roles(["narrator", "路人甲"], {"narrator": dict(svc._NARRATOR_PROFILE)},
                              params, "audiobook", line_counts={"路人甲": 1})
    check(m_unk["路人甲"]["voice"] in valid
          and m_unk["路人甲"]["profile"]["profile_source"] == "unknown",
          "无画像角色不淘汰任何性别并正常分配", str(m_unk["路人甲"]))

    print("=== 6. 池耗尽（60 个角色）===")
    many = ["narrator"] + ["角色%02d" % i for i in range(60)]
    profs_many = {"narrator": dict(svc._NARRATOR_PROFILE)}
    for i, r in enumerate(many[1:]):
        profs_many[r] = {"gender": "男" if i % 2 == 0 else "女", "age_group": "青年",
                         "traits": [], "role_category": "次要角色"}
    m_many, notes_many = svc.cast_roles(many, profs_many, params, "audiobook",
                                        line_counts={r: 1 for r in many[1:]})
    used = [m_many[r]["voice"] for r in many]
    reused = [r for r in many if m_many[r].get("reused")]
    usable = [k for k, p in vprofs.items() if float(p.get("stability") or 0.0) > 0.0]
    check(len(set(used)) == len(usable) == 47,
          "池耗尽时 47 个可用音色全部用上（3 个 pool=false 不参与）", str(len(set(used))))
    check(len(reused) == len(many) - len(usable) and len(notes_many) == len(reused),
          "超出部分逐个标记复用并写 notes",
          "reused=%d notes=%d" % (len(reused), len(notes_many)))
    dup: dict = {}
    for r in many:
        dup.setdefault(m_many[r]["voice"], []).append(r)
    bad_reuse = [(vid, roles) for vid, roles in dup.items()
                 if len(roles) > 1 and not all(m_many[r].get("reused") for r in roles[1:])]
    check(not bad_reuse, "只有显式标记复用的角色才会共用音色", str(bad_reuse[:3]))
    worst = max(len(v) for v in dup.values())
    check(worst <= 2, "复用被摊开（单个音色最多 2 个角色）", "max=%d" % worst)
    self_c = {"id": "ab_v01", "profile": vprofs["ab_v01"]}
    check(svc._reuse_ok(self_c, [("ab_v01", vprofs["ab_v01"], None),
                                 ("ab_v02", vprofs["ab_v02"], None)]) is False
          and svc._reuse_ok(self_c, [("ab_v01", vprofs["ab_v01"], None),
                                     ("ab_v05", vprofs["ab_v05"], None)]) is True,
          "_reuse_ok 跳过自身，只与其它已选音色比较")
    conflicts = [r for r in reused if m_many[r].get("reuse_conflict")]
    print("       复用角色 %d 个，其中同性别同年龄档冲突 %d 个" % (len(reused), len(conflicts)))

    print("=== 7. 严格模式 ===")
    m_strict, _ = svc.cast_roles(speakers, profiles, params, "audiobook", strict=True,
                                 line_counts=counts)
    sv = [m_strict[s]["voice"] for s in speakers]
    meta = {v["id"]: v for v in svc.list_voices()}
    bad_strict = [v for v in sv if meta[v].get("accent") in ("hk", "south")
                  or vprofs[v]["usage"] == "特殊"]
    check(not bad_strict, "严格模式不选港普 / 南方 / 特殊音色", str(bad_strict))

    print("=== 8. 画像降级链 ===")
    roles = [s for s in speakers if s != "narrator"]
    full_text = svc._full_text(chapters)
    fake = json.dumps({"profiles": {
        "林动": {"gender": "男", "age_group": "少年", "identity": "主角",
                 "traits": ["倔强", "热血"],
                 "evidence": ["谁让那些家伙在我面前骂爹是废物……", "这句话原文里没有"],
                 "role_category": "主要角色"},
        "林啸": {"gender": "男", "age_group": "中年", "identity": "父亲",
                 "traits": ["严厉"], "evidence": ["素来严厉的父亲"], "role_category": "主要角色"},
    }}, ensure_ascii=False)
    svc._call_llm = lambda prompt, **kw: fake
    got = svc._profile_speakers(roles, chapters)
    check(got["林动"]["profile_source"] == "llm" and got["林动"]["gender"] == "男",
          "LLM 画像解析成功")
    check(got["林动"]["evidence"] == ["谁让那些家伙在我面前骂爹是废物……"],
          "非原文子串的证据被丢弃", str(got["林动"]["evidence"]))
    check(got["柳妍"]["profile_source"] == "rule" and got["青檀"]["profile_source"] == "rule",
          "LLM 漏掉的角色用规则画像补齐")
    m_llm, cast_llm = svc._resolve_voice_map(speakers, chapters, params, "audiobook")
    check(cast_llm["mode"] == "profile_llm" and set(m_llm) == set(speakers),
          "_resolve_voice_map：LLM 画像路径", json.dumps(cast_llm, ensure_ascii=False))

    def _boom(prompt, **kw):
        raise RuntimeError("功能未启用: swcap_text_chat")
    svc._call_llm = _boom
    m_rule, cast_rule = svc._resolve_voice_map(speakers, chapters, params, "audiobook")
    check(cast_rule["mode"] == "profile_rule" and set(m_rule) == set(speakers),
          "LLM 不可用 → 规则画像", json.dumps(cast_rule, ensure_ascii=False))
    check(len({m_rule[s]["voice"] for s in speakers}) == len(speakers),
          "规则画像下角色音色仍不撞声")
    orig_rule = svc._rule_profiles

    def _rule_boom(roles_, chapters_):
        raise RuntimeError("规则画像也失败")
    svc._rule_profiles = _rule_boom
    m_rot, cast_rot = svc._resolve_voice_map(speakers, chapters, params, "audiobook")
    check(cast_rot["mode"] == "rotation" and set(m_rot) == set(speakers),
          "规则画像也失败 → 退回顺序轮转", json.dumps(cast_rot, ensure_ascii=False))
    svc._rule_profiles = orig_rule
    m_pod, cast_pod = svc._resolve_voice_map(["A", "B"], chapters, params, "podcast")
    check(cast_pod["mode"] == "podcast_fixed" and m_pod["A"]["voice"] != m_pod["B"]["voice"],
          "播客仍走 A/B 逻辑且 A≠B", str({k: v["voice"] for k, v in m_pod.items()}))
    svc._call_llm = _boom  # 保持不可用，避免误调用

    print("=== 9. 规则画像（无 LLM）===")
    rp = orig_rule(roles, chapters)
    check(set(rp) == set(roles), "每个角色都有规则画像")
    bad_enum = [r for r, p in rp.items() if p["gender"] not in svc.PROFILE_GENDERS
                or p["age_group"] not in svc.AGE_GROUPS]
    check(not bad_enum, "规则画像枚举合法", str(bad_enum))
    bad_ev = [(r, e) for r, p in rp.items() for e in p["evidence"] if e not in full_text]
    check(not bad_ev, "规则画像证据都是原文子串", str(bad_ev[:3]))

    print("=== 10. 人工改音色（update_voices）===")
    tmp = Path(tempfile.mkdtemp(prefix="ab-cast-"))
    try:
        script = {"chapters": [{"idx": 1, "sentences": [
            {"speaker": "narrator", "text": "旁白一句。", "voice": mapping["narrator"]["voice"]},
            {"speaker": "林动", "text": "台词一句。", "voice": mapping["林动"]["voice"]},
            {"speaker": "新角色", "text": "新角色一句。", "voice": ""},
        ]}], "voices": json.loads(json.dumps(mapping, ensure_ascii=False))}
        (tmp / "script.json").write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
        svc._job_dir = lambda jid: tmp
        svc._load_job = lambda jid: {"id": jid, "status": "script_ready", "params": {}}
        svc._clear_checkpoints = lambda jid: None
        svc._update_job = lambda *a, **k: None
        res = svc.update_voices("local-test", {"voices": {"林动": {"voice": "ab_v02"},
                                                          "林啸": {"voice": "ab_mature_m"}}})
        vs = res["voices"]
        check(vs["林动"]["voice"] == "ab_v02" and vs["林动"]["source"] == "manual",
              "手工改音色标记 manual", str(vs["林动"])[:160])
        check(vs["林动"].get("alts") and vs["林动"].get("profile"),
              "alts / profile 等自动结果被保留")
        check(vs["林啸"]["voice"] == mapping["林啸"]["voice"] and vs["林啸"]["source"] != "manual",
              "无效音色被忽略", str(vs["林啸"])[:120])
        saved = json.loads((tmp / "script.json").read_text(encoding="utf-8"))
        sents = saved["chapters"][0]["sentences"]
        check(sents[1]["voice"] == "ab_v02", "逐句音色随映射表更新", str(sents[1]))
        check(vs.get("新角色", {}).get("source") == "fallback", "未登记角色走兜底并标记")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("=== 11. 旧包兼容（manifest 无 profile）===")
    tmp2 = Path(tempfile.mkdtemp(prefix="ab-cast-noprof-"))
    try:
        man = json.loads((Path(args.pack) / "voices.json").read_text(encoding="utf-8"))
        for e in man["voices"]:
            e.pop("profile", None)
            (tmp2 / e["file"]).write_bytes(b"")
        (tmp2 / "voices.json").write_text(json.dumps(man, ensure_ascii=False), encoding="utf-8")
        use_pack(svc, tmp2)
        vp2 = svc._voice_profiles()
        check(len(vp2) == 50 and all(p.get("derived") for p in vp2.values()),
              "无 profile 时按现有字段派生", str(len(vp2)))
        m_old, _ = svc.cast_roles(speakers, profiles, params, "audiobook", line_counts=counts)
        check(set(m_old) == set(speakers) and len({m_old[s]["voice"] for s in speakers}) == len(speakers),
              "派生属性下指派仍可用且不撞声")
    finally:
        use_pack(svc, Path(args.pack))
        shutil.rmtree(tmp2, ignore_errors=True)

    print("=== 12. 指派异常 / 无可用音色 → 顺序轮转兜底 ===")
    orig_cast = svc.cast_roles

    def _cast_boom(*a, **kw):
        raise RuntimeError("指派炸了")
    svc.cast_roles = _cast_boom
    try:
        m_exc, cast_exc = svc._resolve_voice_map(speakers, chapters, params, "audiobook")
        check(cast_exc["mode"] == "rotation" and set(m_exc) == set(speakers),
              "cast_roles 抛异常 → 退回顺序轮转", json.dumps(cast_exc, ensure_ascii=False))
    finally:
        svc.cast_roles = orig_cast
    orig_valid = svc._valid_voice_ids
    orig_pool = svc._extra_voice_pool
    svc._valid_voice_ids = lambda: {"v_narr", "v_a", "v_b"}
    svc._extra_voice_pool = lambda valid: ["v_a", "v_b"]
    try:
        m_empty, notes_empty = svc.cast_roles(speakers, profiles, {"narrator_voice": "v_narr"},
                                              "audiobook", line_counts=counts)
        check(set(m_empty) == set(speakers)
              and m_empty["narrator"]["voice"] == "v_narr"
              and all(m_empty[r]["voice"] in ("v_a", "v_b") for r in roles),
              "cast_roles 无候选时退回顺序轮转（不抛异常）",
              json.dumps(m_empty, ensure_ascii=False)[:240])
        check(any("顺序轮转" in n for n in notes_empty), "退回时带说明 note", str(notes_empty))
        m_res, cast_res = svc._resolve_voice_map(speakers, chapters,
                                                 {"narrator_voice": "v_narr"}, "audiobook")
        check(cast_res["mode"] == "rotation_fallback" and set(m_res) == set(speakers),
              "_resolve_voice_map 无候选 → rotation_fallback（不算情绪降级）",
              json.dumps(cast_res, ensure_ascii=False))
    finally:
        svc._valid_voice_ids = orig_valid
        svc._extra_voice_pool = orig_pool

    print("\n结果：", "全部通过" if not _FAILED else "%d 项失败" % len(_FAILED))
    return 1 if _FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
