"""qwen3-asr card —— Qwen3-ASR 流式语音识别。

Manifest-driven backend entry point. The plugin loader
(:mod:`app.core.manifest`) imports this module and calls :func:`register_api`
to mount the router and :func:`register_shutdown` to register the cleanup
hook.

Backend layout (per card)::

    wdnapps_audio_chat/cards/qwen3_asr/
    ├── manifest.json      # plugin declaration
    ├── api.py             # FastAPI router (mounted at /api/qwen3-asr)
    ├── service.py         # business logic (singleton + WS broadcast)
    ├── translation.py     # 流式同传的译文（实时路径 + 文件 / 视频路径）
    ├── dub.py             # 配音导出（产物目录 + 清单 + 删除）
    ├── static/            # template.html + app.js + app.css + wizard.json
    │                      # + capture-worklet.js + preview.mp4
    └── __init__.py        # this file — register_api / register_shutdown

The card may only import from ``app.core.*`` (plus the SDK). No cross-card
imports.
"""
from __future__ import annotations

from fastapi import FastAPI

from wdnapps_audio_chat.cards.qwen3_asr.api import router

LOG = __import__("logging").getLogger("apps.qwen3_asr")


def register_api(app: FastAPI) -> None:
    """Mount the card's FastAPI router at ``/api/qwen3-asr``."""
    app.include_router(router, prefix="/api/qwen3-asr")
    LOG.info("qwen3_asr: API mounted at /api/qwen3-asr")


def register_shutdown() -> None:
    """Release the card's resources: service singleton + 翻译 / 配音导出。

    Best-effort: each cleanup call is wrapped in try/except so a single
    failure does not break the rest of the shutdown sequence.
    """
    import importlib
    import traceback

    cleanup_targets = []
    for subname in ("service", "translation", "dub"):
        try:
            cleanup_targets.append(importlib.import_module(
                "wdnapps_audio_chat.cards.qwen3_asr." + subname))
        except Exception:
            continue

    for mod in cleanup_targets:
        for attr in ("close", "stop", "shutdown", "close_all"):
            fn = getattr(mod, attr, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    LOG.warning("qwen3_asr: %s.%s failed", mod.__name__, attr)
                    LOG.debug("%s", traceback.format_exc())

