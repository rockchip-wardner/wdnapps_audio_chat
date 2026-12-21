"""audiobook card: 小说→有声书 / 采访稿→播客（Higgs TTS + 情绪）。"""
from __future__ import annotations

import logging

from fastapi import FastAPI

from wdnapps_audio_chat.cards.audiobook.api import router

LOG = logging.getLogger("apps.audiobook")


def register_api(app: FastAPI) -> None:
    app.include_router(router, prefix="/api/audiobook")
    try:
        from wdnapps_audio_chat.cards.audiobook import service as _svc
        _svc.preinstall_pack()
    except Exception:  # noqa: BLE001
        LOG.warning("audiobook: preinstall voice pack failed", exc_info=True)
    LOG.info("audiobook: API mounted at /api/audiobook")


def register_shutdown() -> None:
    try:
        from wdnapps_audio_chat.cards.audiobook import service as _svc
        _svc.shutdown()
    except Exception:  # noqa: BLE001
        LOG.warning("audiobook: shutdown cleanup failed", exc_info=True)
