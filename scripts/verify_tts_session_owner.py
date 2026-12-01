#!/usr/bin/env python3
"""回归：**TTS 会话的「归属（owner）」——停止不许越权**（2026-12-01）。

为什么要有这个
--------------
``TtsSession`` 是**模块级单例** ⇒ **三个消费者共用同一个 session**：

* 语音生成卡页面（``POST /api/tts/start`` / ``/api/tts/stop``）；
* 数字人流式作业（``tts.start(req)``）；
* 同传队列 / **配音导出**（``run_queued()`` ⇒ ``tts_bridge.synthesize_pcm``）。

而 ``stop()`` 最后一步是 ``sess.stop()`` ⇒ 它停的是 **worker 里正在飞的
那次推理**，**不管这轮是谁发起的** ⇒ **A 能停 B 的活**。

⚠️ **真机实测的故障**（2026-12-01 07:24~07:29）：

1. 配音导出在跑（``run_queued`` ⇒ owner=queue）；
2. 用户在**另一个标签页**打开语音生成卡 ⇒ 那张卡轮询 ``GET /api/tts/``
   ⇒ 看到的是**共享**的 ``busy=true`` ⇒ **以为「本卡在合成」**；
3. 用户离开那个标签页 ⇒ 前端 ``DemoGuard`` POST ``/api/tts/stop``；
4. ⇒ 配音导出报 ``RuntimeError: generation stopped`` ⇒ **整单作废**。

⇒ 修法：**「停止」按 owner 限定作用域** —— 卡片页的停止只停
``owner=card`` 的那一轮；数字人的停止只停 ``owner=digital-human`` 的；
队列/配音导出的活**谁都停不了**（它们有自己的停止入口）。

这个脚本**不占 NPU**（不真的起 session）⇒ 到处都能跑。

跑法::

    .venv/bin/python scripts/verify_tts_session_owner.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_HOST = REPO.parent.parent.parent
for p in (str(_HOST), str(REPO / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

_FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" —— {extra}" if extra else ""))
    if not cond:
        _FAILS.append(name)


def section(title: str) -> None:
    print(f"\n{title}")


# --------------------------------------------------------------------------- #
# A. 源码级：归属机制在位                                                     #
# --------------------------------------------------------------------------- #
def part_a() -> None:
    section("A. 源码级：owner 归属机制")
    svc = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "tts"
           / "service.py").read_text(encoding="utf-8")
    api = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "tts"
           / "api.py").read_text(encoding="utf-8")
    host = (_HOST / "app" / "apps" / "digital_human" / "service.py").read_text(
        encoding="utf-8")
    js = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "tts" / "static"
          / "app.js").read_text(encoding="utf-8")

    check("TtsSession 有 owner 常量（card / digital-human / queue）",
          all(x in svc for x in ('OWNER_CARD', 'OWNER_DIGITAL_HUMAN',
                                'OWNER_QUEUE')),
          "常量 = %d 个" % len(re.findall(r"OWNER_[A-Z_]+\s*=", svc)))
    check("start() 接 owner 参数（默认 card）",
          re.search(r"def start\(self,\s*req:\s*TTSRequest,\s*owner:", svc)
          is not None)
    check("start() 把 owner 记进 _owner",
          "self._owner = str(owner or self.OWNER_CARD)" in svc)
    check("run_queued() 用 owner=queue（同传 + 配音导出）",
          "self.start(req, owner=self.OWNER_QUEUE)" in svc)
    check("snapshot() 带 owner 字段",
          '"owner":          self._owner' in svc
          or '"owner":' in svc and "self._owner" in svc)
    check("stop() 接 owner 参数",
          re.search(r"def stop\(self,\s*owner:\s*Optional\[str\]\s*=\s*None\)",
                    svc) is not None)
    check("stop() 在归属不符时**不**停（越权保护）",
          "if owner is not None and self._owner and self._owner != owner:"
          in svc)
    check("卡片 API 的 stop 用 owner=card",
          "stop(owner=TtsSession.OWNER_CARD)" in api)
    check("数字人 start 用 owner=digital-human",
          'owner="digital-human"' in host)
    check("数字人 stop 用 owner=digital-human",
          'stop(owner="digital-human")' in host)
    check("前端按 owner 掩掉别人的 busy（不再误报「正在合成」）",
          "const mine = !owner || owner === \"card\";" in js
          or "const mine = !owner || owner === 'card';" in js)
    check("前端 DemoGuard 上报的是掩过的 view",
          "DemoGuard.report(\"tts\", { session: view })" in js
          or "DemoGuard.report('tts', { session: view })" in js)


# --------------------------------------------------------------------------- #
# B. 行为级：归属不许越权                                                     #
# --------------------------------------------------------------------------- #
class _FakeSelf:
    """``TtsSession.stop`` 的**轻量替身**（只提供 stop() 真正用到的东西）。

    ⚠️ **为什么不用真实例**：真 ``TtsSession()`` 会去探测 wdnai SDK
    （加载 rga/rknn 库）⇒ 回归不该干这个。
    ⇒ 直接把**真的** ``TtsSession.stop`` 当普通函数调，self 换成它。
    """

    def __init__(self, owner: str) -> None:
        import threading
        from wdnapps_audio_chat.cards.tts.service import TtsSession
        # ⇒ ``stop()`` 会读这几个**类常量**（``self.STATE_*``）⇒ 补上。
        self.STATE_LOADING = "loading"
        self.STATE_RUNNING = "running"
        self.STATE_STOPPED = "stopped"
        self._lock = threading.RLock()
        self._state = self.STATE_RUNNING
        self._error = ""
        self._owner = owner
        self._stop_event = threading.Event()
        # ⚠️⚠️ **必须有 ``_resolve_session()``**（2026-12-01，O1）——
        #    真的 ``stop()`` 现在把「拿底层会话」拆成了这一步 ⇒ 替身不给
        #    就会 AttributeError。
        # ⇒ **借用真的那个实现**（它会去查 registry ⇒ 「越权时压根没查
        #    registry」那条断言**仍然有牙齿**）。
        self._bound_session = None
        self._resolve_session = lambda: TtsSession._resolve_session(self)

    def snapshot(self) -> dict:
        return {
            "state": self._state,
            "owner": self._owner,
            "busy": self._state in ("loading", "running"),
            "running": self._state == "running",
        }


class _FakeRegistry:
    """假 registry：**只记录**有没有被问过。

    ⚠️ ``get_session`` 故意抛 ``RuntimeError`` ⇒ 真 ``stop()`` 里的
    ``except RuntimeError: sess = None`` ⇒ **不会**真的去停板子上
    正在跑的 TTS ⇒ 回归对现场**零副作用**。

    ⚠️ **接受 ``include_remote``**（2026-12-01）—— 真 ``get_session``
    现在有 ``include_remote`` 参数（**只许本机**那条原则）⇒ 替身也得
    收下这个 kwarg，否则会 TypeError。
    """

    def __init__(self) -> None:
        self.queried = 0

    def get_session(self, cap, *args, **kwargs):
        self.queried += 1
        raise RuntimeError("没有实例（回归故意这样）")

    def pending_models_for_capability(self, cap):
        return []


def part_b() -> None:
    section("B. 行为级：stop(owner) 只停自己那一轮")
    import app.core.compute.registry as reg_mod
    from wdnapps_audio_chat.cards.tts.service import TtsSession

    check("常量值正确（card / digital-human / queue）",
          TtsSession.OWNER_CARD == "card"
          and TtsSession.OWNER_DIGITAL_HUMAN == "digital-human"
          and TtsSession.OWNER_QUEUE == "queue")

    real_get_registry = reg_mod.get_registry
    fake_reg = _FakeRegistry()
    reg_mod.get_registry = lambda: fake_reg
    try:
        stop = TtsSession.stop

        # ① **配音导出在跑**（owner=queue）⇒ 卡片的「停止」不许停它。
        s = _FakeSelf(TtsSession.OWNER_QUEUE)
        snap = stop(s, owner=TtsSession.OWNER_CARD)
        check("配音导出在跑时，卡片的「停止」**没停它**",
              s._state == "running",
              "state=%s" % s._state)
        check("越权时**压根没去碰共享 session**（没查 registry）",
              fake_reg.queried == 0,
              "registry 查询次数 = %d" % fake_reg.queried)
        check("响应里说清楚了「没停、为什么」",
              snap.get("stopped") is False and bool(snap.get("note")),
              "note=%r" % (snap.get("note"),))

        # ② 数字人的「停止」也不许停 queue 的活。
        s2 = _FakeSelf(TtsSession.OWNER_QUEUE)
        stop(s2, owner=TtsSession.OWNER_DIGITAL_HUMAN)
        check("数字人的「停止」也没停配音导出的活",
              s2._state == "running",
              "state=%s" % s2._state)

        # ③ 归属相同 ⇒ 照旧停 ⇒ **卡片自己的活能停**。
        s3 = _FakeSelf(TtsSession.OWNER_CARD)
        stop(s3, owner=TtsSession.OWNER_CARD)
        check("归属相同 ⇒ 照旧停（卡片自己的活能停）",
              s3._state == "stopped" and fake_reg.queried == 1,
              "state=%s registry 查询次数=%d" % (s3._state, fake_reg.queried))

        # ④ **不指定 owner**（内部 ``close()`` 用）⇒ 停当前这一轮
        #    ⇒ 既有语义不变。
        s4 = _FakeSelf(TtsSession.OWNER_QUEUE)
        stop(s4)
        check("不指定 owner 时仍会停（内部 close() 语义不变）",
              s4._state == "stopped" and fake_reg.queried == 2,
              "state=%s registry 查询次数=%d" % (s4._state, fake_reg.queried))
    finally:
        reg_mod.get_registry = real_get_registry


# --------------------------------------------------------------------------- #
# C. 端到端语义：配音导出的活停不掉                                            #
# --------------------------------------------------------------------------- #
def part_c() -> None:
    section("C. 端到端语义：配音导出/同传的活谁都停不了")
    svc = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "tts"
           / "service.py").read_text(encoding="utf-8")
    host_bridge = (_HOST / "app" / "core" / "audio" / "tts_bridge.py").read_text(
        encoding="utf-8")

    # ⇒ 配音导出 / 同传都走 run_queued ⇒ owner=queue。
    check("配音导出与同传走同一条路（run_queued ⇒ owner=queue）",
          "self.start(req, owner=self.OWNER_QUEUE)" in svc)
    check("宿主桥的 synthesize_pcm 走 run_queued（不是 start）",
          "sess.run_queued(job, sink=_sink)" in host_bridge)
    # ⇒ 同传有**自己**的停止入口 ⇒ 不依赖 TtsSession.stop ⇒
    #    把 stop 限定到 owner 之后，同传的停止**不受影响**。
    interp = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "qwen3_asr"
              / "interp.py").read_text(encoding="utf-8")
    check("同传的停止走自己的 _stop 事件（不依赖 TtsSession.stop）",
          "self._stop.set()" in interp and "queue_clear" in interp)
    check("同传的停止**没有**调 get_session().stop()",
          "get_session().stop()" not in interp)


def main() -> int:
    print("=" * 72)
    print("TTS 会话「归属（owner）」回归 —— 停止不许越权（2026-12-01）")
    print("=" * 72)
    part_a()
    part_b()
    part_c()
    print("\n" + "=" * 72)
    if _FAILS:
        print("FAILED: %d 条断言没过" % len(_FAILS))
        for f in _FAILS:
            print("  - %s" % f)
        return 1
    print("OK：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
