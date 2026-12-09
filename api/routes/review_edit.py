"""任务详情「复核译文」的接口（Word、Excel、扩展格式、CAD、PDF 原位替换共用一套）。"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from fastapi import FastAPI, Response

from api.cad_review_service import CadReviewService
from api.review_edit_service import ReviewEditService
from api.schemas import (
    ReviewAskAdoptRequest,
    ReviewAskRequest,
    ReviewAskSettleRequest,
    ReviewAskTarget,
    ReviewEditImportRequest,
    ReviewEditSaveRequest,
)
from api.task_contracts import TaskInputError
from core.review_edit.store import CONFIRMED, KEEP_SOURCE


def register(app: FastAPI) -> None:
    """Register the review-edit routes on ``app``."""

    def _service() -> ReviewEditService:
        service = getattr(app.state, "review_edit", None)
        if service is None:
            cad = getattr(app.state, "cad_review", None)
            if cad is None:
                cad = app.state.cad_review = CadReviewService(app.state.task_manager)
            service = app.state.review_edit = ReviewEditService(app.state.task_manager, cad)
        return service

    @app.get("/api/tasks/{task_id}/review-edit")
    def review_edit_page(task_id: str) -> dict[str, Any]:
        return _service().page(task_id)

    @app.get("/api/tasks/{task_id}/review-edit/summary")
    def review_edit_summary(task_id: str) -> dict[str, Any]:
        return _service().summary(task_id)

    @app.put("/api/tasks/{task_id}/review-edit/edits")
    def review_edit_save(task_id: str, payload: ReviewEditSaveRequest) -> dict[str, Any]:
        value = None if payload.undo else payload.value
        if payload.keep_source:
            value = KEEP_SOURCE
        if payload.confirm:
            value = CONFIRMED
        return _service().save(task_id, payload.file, payload.key, value)

    @app.delete("/api/tasks/{task_id}/review-edit/edits")
    def review_edit_undo_all(task_id: str) -> dict[str, Any]:
        return _service().undo_all(task_id)

    @app.post("/api/tasks/{task_id}/review-edit/rewrite")
    def review_edit_rewrite(task_id: str) -> dict[str, Any]:
        return _service().rewrite(task_id)

    @app.get("/api/tasks/{task_id}/review-edit/export")
    def review_edit_export(task_id: str) -> Response:
        return Response(
            _service().export(task_id),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.post("/api/tasks/{task_id}/review-edit/import")
    def review_edit_import(task_id: str, payload: ReviewEditImportRequest) -> dict[str, Any]:
        try:
            data = base64.b64decode(payload.data, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise TaskInputError("读不出这个文件，请选择从这里导出、改好后保存的 Excel 文件（.xlsx）。") from exc
        return _service().import_workbook(task_id, data)

    # ── 按要求重译（api/review_ask_service.py）──

    @app.post("/api/tasks/{task_id}/review-edit/ask")
    def review_ask_start(task_id: str, payload: ReviewAskRequest) -> dict[str, Any]:
        return _service().asks.start(task_id, payload.file, payload.key, payload.request, payload.ui_lang)

    @app.post("/api/tasks/{task_id}/review-edit/ask/cancel")
    def review_ask_cancel(task_id: str, payload: ReviewAskTarget) -> dict[str, Any]:
        return _service().asks.cancel(task_id, payload.file, payload.key)

    @app.post("/api/tasks/{task_id}/review-edit/ask/settle")
    def review_ask_settle(task_id: str, payload: ReviewAskSettleRequest) -> dict[str, Any]:
        picks = [pick.model_dump() for pick in payload.picks]
        return _service().asks.settle(task_id, payload.file, payload.key, accept=payload.accept, picks=picks)

    @app.post("/api/tasks/{task_id}/review-edit/ask/undo-saved")
    def review_ask_undo_saved(task_id: str) -> dict[str, Any]:
        return _service().asks.undo_saved(task_id)

    @app.post("/api/tasks/{task_id}/review-edit/ask/batch")
    def review_ask_batch(task_id: str, payload: ReviewAskRequest) -> dict[str, Any]:
        return _service().asks.start_batch(task_id, payload.file, payload.key, payload.ui_lang)

    @app.post("/api/tasks/{task_id}/review-edit/ask/batch/adopt")
    def review_ask_batch_adopt(task_id: str, payload: ReviewAskAdoptRequest) -> dict[str, Any]:
        items = [item.model_dump() for item in payload.items]
        return _service().asks.adopt_batch(task_id, payload.file, payload.key, items)

    @app.post("/api/tasks/{task_id}/review-edit/ask/batch/drop")
    def review_ask_batch_drop(task_id: str, payload: ReviewAskTarget) -> dict[str, Any]:
        return _service().asks.drop_batch(task_id, payload.file, payload.key)
