"""「更新译文」要用的记录里存着翻译时的设置对象：更新软件以后，旧记录没有后来新加的字段，也要能写回。"""

from __future__ import annotations

import pickle
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import BaseModel

from api.task_contracts import TaskOptions
from core.model_roles import resolve_effective_model_config
from core.review_edit import store
from settings import AppSettings
from tests.test_review_edit import CALLS, ReviewEditHarness, _make_docx, _make_xlsx, _parts

DECK = Path(__file__).parent / "fixtures" / "pptx" / "mixed.pptx"


def _models(value: object, path: str = "settings") -> list[tuple[str, BaseModel]]:
    if isinstance(value, BaseModel):
        found = [(path, value)]
        for name in type(value).model_fields:
            found += _models(getattr(value, name), f"{path}.{name}")
        return found
    if isinstance(value, list):
        return [item for index, child in enumerate(value) for item in _models(child, f"{path}[{index}]")]
    return []


def _age(settings: AppSettings) -> None:
    """Take away the newest field of every connection, and a private attribute: what an older version would store."""
    for _path, model in _models(settings):
        if type(model).__name__ == "ModelConnection":
            del model.__dict__["own_key_only"]
    private = settings.__pydantic_private__
    assert private is not None
    del private["_runtime_key_withheld"]


@pytest.fixture
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path)

    def load(settings: AppSettings, options: TaskOptions | None = None) -> dict:
        store.save_replay("old", {"request": {"settings": settings, "options": options}})
        replay = store.load_replay("old")
        assert replay is not None
        return replay["request"]

    return load


def test_any_field_missing_from_the_stored_settings_is_filled(record) -> None:
    places = [(path, name) for path, model in _models(AppSettings()) for name in type(model).model_fields]
    assert any(name == "own_key_only" for _path, name in places)
    for path, name in places:
        settings = AppSettings()
        del dict(_models(settings))[path].__dict__[name]
        for where, model in _models(record(settings)["settings"]):
            assert set(type(model).model_fields) <= set(model.__dict__), (path, name, where)


def test_stored_values_and_private_attributes_are_kept(record) -> None:
    settings = AppSettings(target_lang="fr")
    settings.engine.connections[0].cloud_model = settings.engine.cloud_model = "made-up-model"
    settings._runtime_model_role = "cleaner"
    assert record(settings)["settings"].model_dump() == AppSettings.model_validate(settings.model_dump()).model_dump()
    _age(settings)
    loaded = record(settings)["settings"]
    assert loaded.target_lang == "fr"
    assert loaded.engine.connections[0].cloud_model == "made-up-model"
    assert loaded.engine.connections[0].id == settings.engine.connections[0].id
    assert loaded._runtime_model_role == "cleaner"
    assert loaded._runtime_key_withheld is False


def test_any_field_missing_from_the_stored_options_is_filled(record) -> None:
    for name in TaskOptions.__dataclass_fields__:
        options = TaskOptions()
        del options.__dict__[name]
        assert record(AppSettings(), options)["options"].__dict__ == TaskOptions().__dict__


class OldTaskRewriteTests(ReviewEditHarness):
    def test_tasks_translated_before_an_update_can_still_be_updated(self) -> None:
        deck = self.root / "r.pptx"
        deck.write_bytes(DECK.read_bytes())
        _make_docx(self.root / "r.docx")
        _make_xlsx(self.root / "r.xlsx")
        # 公共步骤把「选哪条连接」换成了假的，这里要用真的：出错的正是它。
        with (
            patch("core.task_runner.resolve_effective_model_config", resolve_effective_model_config),
            patch("core.word_task_runner.resolve_effective_model_config", resolve_effective_model_config),
        ):
            for surface, name in (("word", "r.docx"), ("excel", "r.xlsx"), ("ext:pptx", "r.pptx")):
                with self.subTest(surface=surface):
                    task_id = self._run(surface, self.root / name)["task_id"]
                    path = store.task_dir(task_id) / store.REPLAY_NAME
                    replay = pickle.loads(path.read_bytes())
                    _age(replay["request"]["settings"])
                    path.write_bytes(pickle.dumps(replay))
                    file = self._page(task_id)["files"][0]
                    row = next(item for item in file["rows"] if item.get("writable") is not False)
                    self._edit(task_id, file["key"], row["key"], value="Changed by hand")
                    CALLS.clear()
                    state = self._rewrite(task_id)
                    self.assertTrue(state.get("ok"), state)
                    self.assertEqual(CALLS, [])
                    ledger = store.load_ledger(task_id)
                    assert ledger is not None
                    self.assertIn("Changed by hand", str(_parts(Path(ledger["files"][0]["output_path"]))))
