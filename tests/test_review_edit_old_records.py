"""「更新译文」要用的记录里存着翻译时的设置对象：更新软件以后，旧记录没有后来新加的字段，也要能写回。"""

from __future__ import annotations

import pickle
import re
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

import pytest
from docx import Document
from openpyxl import Workbook
from pydantic import BaseModel

from api.task_contracts import TaskOptions
from core.model_roles import resolve_effective_model_config
from core.review_edit import store
from settings import AppSettings
from tests.test_review_edit import CALLS, ReviewEditHarness, _parts, fake

DECK = Path(__file__).parent / "fixtures" / "pptx" / "training.pptx"


def _english_deck(path: Path) -> None:
    """The same slides with made-up English text."""
    count = iter(range(1, 1000))
    with zipfile.ZipFile(DECK) as source, zipfile.ZipFile(path, "w") as target:
        for item in source.infolist():
            data = source.read(item)
            if item.filename.startswith("ppt/slides/slide"):
                text = re.sub(r"<a:t>[^<]+", lambda _m: f"<a:t>Safety note {next(count)} for the site", data.decode("utf-8"))
                data = text.encode("utf-8")
            target.writestr(item, data)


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
    settings = AppSettings()
    # 任务开始时直接写上这次的目标语言：译成中文时，和全局的源语言相同也不能被换掉。
    settings.source_lang = settings.target_lang = "zh"
    settings.engine.connections[0].cloud_model = settings.engine.cloud_model = "made-up-model"
    settings._runtime_model_role = "cleaner"
    before = settings.model_dump()
    assert record(settings)["settings"].model_dump() == before
    _age(settings)
    loaded = record(settings)["settings"]
    assert loaded.model_dump() == before
    assert loaded._runtime_model_role == "cleaner"
    assert loaded._runtime_key_withheld is False


def test_any_field_missing_from_the_stored_options_is_filled(record) -> None:
    for name in TaskOptions.__dataclass_fields__:
        options = TaskOptions()
        del options.__dict__[name]
        assert record(AppSettings(), options)["options"].__dict__ == TaskOptions().__dict__


def _chinese(text: str) -> str:
    CALLS.append(text)
    return f"译文{zlib.crc32(text.encode()) % 1000}号"


class OldTaskRewriteTests(ReviewEditHarness):
    def _translate(self, surface: str, path: Path, source_lang: str, target_lang: str) -> str:
        post = self.client.post
        # 目标语言在请求的最外层；公共步骤写在 options 里的那个不起作用。
        with patch.object(
            self.client, "post", lambda url, json: post(url, json={**json, "source_lang": source_lang, "target_lang": target_lang})
        ):
            return self._run(surface, path)["task_id"]

    def _check(self, surface: str, name: str, target_lang: str, *, old: bool) -> None:
        folder = self.root / f"{surface.replace(':', '-')}-{target_lang}-{old}"
        folder.mkdir()
        (folder / name).write_bytes((self.root / name).read_bytes())
        task_id = self._translate(surface, folder / name, "zh" if target_lang == "en" else "en", target_lang)
        if old:
            path = store.task_dir(task_id) / store.REPLAY_NAME
            replay = pickle.loads(path.read_bytes())
            self.assertEqual(replay["request"]["settings"].target_lang, target_lang)
            _age(replay["request"]["settings"])
            path.write_bytes(pickle.dumps(replay))
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        output = Path(ledger["files"][0]["output_path"])
        before = _parts(output)
        file = self._page(task_id)["files"][0]
        row = next(item for item in file["rows"] if item.get("writable") is not False)
        changed = "手工改过的译文" if target_lang == "zh" else "Changed by hand"
        self._edit(task_id, file["key"], row["key"], value=changed)
        CALLS.clear()
        state = self._rewrite(task_id)
        self.assertTrue(state.get("ok"), state)
        self.assertEqual(CALLS, [])
        after = _parts(output)
        assert isinstance(before, dict) and isinstance(after, dict)
        self.assertEqual(before.keys(), after.keys())
        # 只有放着这一句的那个部件变了。
        different = [part for part in after if after[part] != before[part]]
        self.assertEqual(len(different), 1, different)
        self.assertIn(changed, after[different[0]].decode("utf-8"))
        self._clear_memory()  # 改的短句存进了记忆库，下一轮不能用上

    def test_tasks_translated_before_an_update_can_still_be_updated(self) -> None:
        (self.root / "zh.pptx").write_bytes(DECK.read_bytes())
        _english_deck(self.root / "en.pptx")
        for suffix, title, body in (("zh", "栏杆", "外墙清洗保养方案"), ("en", "Railing", "Wall cleaning plan")):
            document = Document()
            workbook = Workbook()
            for text in (title, body):
                document.add_paragraph(text)
                workbook.active.append([text])
            document.save(str(self.root / f"{suffix}.docx"))
            workbook.save(self.root / f"{suffix}.xlsx")
        # 公共步骤把「选哪条连接」换成了假的，这里要用真的：出错的正是它。
        with (
            patch("core.task_runner.resolve_effective_model_config", resolve_effective_model_config),
            patch("core.word_task_runner.resolve_effective_model_config", resolve_effective_model_config),
        ):
            for old in (True, False):
                for target_lang, written in (("en", "zh"), ("zh", "en")):
                    for surface, name in (("word", f"{written}.docx"), ("excel", f"{written}.xlsx"), ("ext:pptx", f"{written}.pptx")):
                        answer = _chinese if target_lang == "zh" else fake
                        with (
                            self.subTest(surface=surface, target_lang=target_lang, old=old),
                            patch("tests.test_review_edit.fake", answer),
                        ):
                            self._check(surface, name, target_lang, old=old)
