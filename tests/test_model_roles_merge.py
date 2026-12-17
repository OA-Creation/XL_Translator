"""v44：「图像翻译审核」并进「统一与复核」。

升级老设置文件、导入老配置文件都走同一套合并规则，每个用途用到的模型必须跟升级前
一样；审核单独配过的连接挪进统一与复核的连接列表（不删、不设为主用）；导出文件里
仍写一份旧版能读的审核配置。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from core.model_auto_upgrade import select_candidate
from core.model_config import (
    apply_model_config_import,
    build_model_config_export_payload,
    parse_model_config_import,
)
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    SOURCE_INDEPENDENT,
    list_role_connections,
    resolve_effective_model_config,
    update_role_connection,
)
from tests.image_probe_reader import read_probe_png
from core.formats.pdf.pdf_review import (
    REVIEW_SKIPPED_NOTE,
    REVIEW_VISION_NO_NOTE,
    REVIEW_VISION_OK_NOTE,
    check_cleaner_image_input,
)
import settings as settings_module
from settings import AppSettings, load_settings, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

DEEPSEEK = {
    "cloud_provider": "deepseek",
    "cloud_model": "deepseek-v4-flash",
    "cloud_base_url": "https://api.deepseek.com",
}
RELAY = {
    "source_role": "independent",
    "cloud_provider": "openai_compatible",
    "cloud_base_url": "https://relay.example/v1",
    "cloud_model": "gpt-5-vision",
}


def _v43(**roles) -> dict:
    payload = {"settings_version": 43, "engine": {"source_role": "independent", **DEEPSEEK}}
    for key, value in roles.items():
        payload[key] = value
    return payload


def _effective(settings: AppSettings, role: str, connection_id: str = ""):
    config = resolve_effective_model_config(
        settings, role, connection_id=connection_id, check_capability=False
    )
    return (config.mode, config.provider, config.base_url.rstrip("/"), config.model)


class UpgradeTests(IsolatedAppDataTestCase):
    def _load(self, payload: dict, keys: dict | None = None) -> AppSettings:
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        settings_module.SETTINGS_PATH.write_text(json.dumps(payload), encoding="utf-8")
        if keys is not None:
            settings_module.KEYS_PATH.write_text(json.dumps(keys), encoding="utf-8")
        return load_settings()

    def _backups(self) -> list:
        backups = settings_module.BACKUPS_DIR
        return [path for path in backups.rglob("*") if path.is_file()] if backups.exists() else []

    def test_same_model_moves_nothing_and_takes_no_backup(self) -> None:
        settings = self._load(_v43(
            cleaner_model_role={"source_role": "translation", "cloud_model": "deepseek-v4-flash"},
            pdf_review_model_role={"source_role": "translation", "cloud_model": "deepseek-v4-flash"},
        ))
        self.assertEqual(len(list_role_connections(settings, ROLE_CLEANER)), 1)
        self.assertEqual(
            _effective(settings, ROLE_CLEANER),
            ("cloud", "deepseek", "https://api.deepseek.com", "deepseek-v4-flash"),
        )
        self.assertEqual(_effective(settings, ROLE_PDF_REVIEW), _effective(settings, ROLE_CLEANER))
        self.assertTrue(settings.model_roles_merge_notice.pending)
        self.assertEqual(settings.model_roles_merge_notice.moved_models, [])

        save_settings(settings)
        stored = json.loads(settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(stored["settings_version"], settings_module.SETTINGS_SCHEMA_VERSION)
        self.assertEqual(self._backups(), [])

    def test_different_review_model_is_kept_as_a_second_connection(self) -> None:
        settings = self._load(_v43(
            cleaner_model_role={"source_role": "translation", "cloud_model": "deepseek-v4-flash"},
            pdf_review_model_role=dict(RELAY),
        ))
        connections = list_role_connections(settings, ROLE_CLEANER)
        self.assertEqual(len(connections), 2)
        # 主用仍是原来的清洗模型。
        self.assertEqual(
            _effective(settings, ROLE_CLEANER),
            ("cloud", "deepseek", "https://api.deepseek.com", "deepseek-v4-flash"),
        )
        self.assertEqual(
            _effective(settings, ROLE_CLEANER, connections[1].id),
            ("cloud", "openai_compatible", "https://relay.example/v1", "gpt-5-vision"),
        )
        # 逐页审核现在跟统一与复核走。
        self.assertEqual(_effective(settings, ROLE_PDF_REVIEW), _effective(settings, ROLE_CLEANER))
        self.assertEqual(settings.model_roles_merge_notice.moved_models, ["gpt-5-vision"])
        self.assertTrue(settings.model_roles_merge_notice.pending)

        save_settings(settings)
        self.assertNotEqual(self._backups(), [], "合并改了连接，第一次写入前要先备份")
        reloaded = load_settings()
        self.assertEqual(len(list_role_connections(reloaded, ROLE_CLEANER)), 2)
        self.assertEqual(
            [c.id for c in reloaded.pdf_review_model_role.connections],
            [c.id for c in reloaded.cleaner_model_role.connections],
        )

    def test_translation_following_review_becomes_independent_on_the_same_endpoint(self) -> None:
        payload = _v43(
            cleaner_model_role={"source_role": "translation", "cloud_model": "deepseek-v4-flash"},
            pdf_review_model_role=dict(RELAY),
        )
        payload["engine"] = {"source_role": "pdf_review", "cloud_model": "gpt-5-mini"}
        settings = self._load(payload, keys={"openai_compatible::https://relay.example/v1": "sk-relay"})
        self.assertEqual(
            _effective(settings, ROLE_TRANSLATION),
            ("cloud", "openai_compatible", "https://relay.example/v1", "gpt-5-mini"),
        )
        primary = list_role_connections(settings, ROLE_TRANSLATION)[0]
        self.assertEqual(primary.connection_mode, "cloud")
        self.assertEqual(settings.engine.source_role, SOURCE_INDEPENDENT)
        self.assertFalse(str(primary.label or "").startswith("跟随"))

    def test_cleaner_following_review_keeps_its_model(self) -> None:
        settings = self._load(_v43(
            cleaner_model_role={"source_role": "pdf_review", "cloud_model": "gpt-5-mini"},
            pdf_review_model_role=dict(RELAY),
        ))
        self.assertEqual(
            _effective(settings, ROLE_CLEANER),
            ("cloud", "openai_compatible", "https://relay.example/v1", "gpt-5-mini"),
        )
        # 审核原来的模型不同，作为第二条连接留着。
        models = [
            _effective(settings, ROLE_CLEANER, c.id)[3]
            for c in list_role_connections(settings, ROLE_CLEANER)
        ]
        self.assertEqual(models, ["gpt-5-mini", "gpt-5-vision"])

    def test_key_of_a_converted_follower_is_carried_to_its_own_connection(self) -> None:
        payload = _v43(
            cleaner_model_role={"source_role": "pdf_review", "cloud_model": "gpt-5-mini"},
            pdf_review_model_role=dict(RELAY),
        )
        settings = AppSettings.model_validate({**payload, "settings_version": 43})
        review_id = settings.pdf_review_model_role.connections[0].id
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        settings_module.save_connection_key(review_id, "sk-review-only")
        settings_module.SETTINGS_PATH.write_text(
            json.dumps(settings.model_dump(mode="json")), encoding="utf-8"
        )
        loaded = load_settings()
        cleaner_primary = list_role_connections(loaded, ROLE_CLEANER)[0]
        config = resolve_effective_model_config(
            loaded, ROLE_CLEANER, connection_id=cleaner_primary.id, check_capability=False
        )
        self.assertEqual(config.api_key, "sk-review-only")

    def test_dismissing_the_notice_persists(self) -> None:
        settings = self._load(_v43(
            cleaner_model_role={"source_role": "translation", "cloud_model": "deepseek-v4-flash"},
            pdf_review_model_role=dict(RELAY),
        ))
        save_settings(settings)
        current = load_settings()
        self.assertTrue(current.model_roles_merge_notice.pending)
        current.model_roles_merge_notice.pending = False
        save_settings(current)
        self.assertFalse(load_settings().model_roles_merge_notice.pending)

    def test_review_follows_cleaner_before_the_first_save(self) -> None:
        # 统一与复核本来就配了能看图的模型、审核是默认值：什么也不搬，但审核在写回前
        # 就得已经用统一与复核的模型，否则开始任务会说审核模型没填。
        settings = self._load(_v43(
            cleaner_model_role=dict(RELAY),
            pdf_review_model_role={"source_role": "translation", "cloud_model": ""},
        ))
        self.assertEqual(_effective(settings, ROLE_PDF_REVIEW), _effective(settings, ROLE_CLEANER))
        self.assertEqual(
            [c.id for c in settings.pdf_review_model_role.connections],
            [c.id for c in settings.cleaner_model_role.connections],
        )

    def test_moved_connection_id_is_the_same_on_every_read(self) -> None:
        payload = _v43(
            cleaner_model_role={"source_role": "translation", "cloud_model": "deepseek-v4-flash"},
            pdf_review_model_role=dict(RELAY),
        )
        clash = AppSettings.model_validate({**payload}).cleaner_model_role.connections[0].id
        payload["cleaner_model_role"]["connections"] = [
            {"id": clash, "connection_mode": "follow", "source_role": "translation",
             "model": "deepseek-v4-flash", "follow_model": "deepseek-v4-flash"},
        ]
        payload["pdf_review_model_role"]["connections"] = [
            {"id": clash, "connection_mode": "cloud", "source_role": "independent",
             "provider": "openai_compatible", "base_url": "https://relay.example/v1",
             "model": "gpt-5-vision", "cloud_provider": "openai_compatible",
             "cloud_base_url": "https://relay.example/v1", "cloud_model": "gpt-5-vision"},
        ]
        first = [c.id for c in self._load(payload).cleaner_model_role.connections]
        second = [c.id for c in load_settings().cleaner_model_role.connections]
        self.assertEqual(len(first), 2)
        self.assertEqual(first, second)
        self.assertNotEqual(first[0], first[1])

    def test_local_review_that_cannot_move_is_backed_up(self) -> None:
        settings = self._load(_v43(
            cleaner_model_role={"source_role": "translation", "cloud_model": "deepseek-v4-flash"},
            pdf_review_model_role={"source_role": "independent", "mode": "local",
                                   "local_provider": "ollama", "local_model": "llava"},
        ))
        save_settings(settings)
        self.assertNotEqual(self._backups(), [], "本地审核模型写回后就没了，要先备份")

    def test_thinking_setting_follows_a_converted_follower(self) -> None:
        review = {**RELAY, "connections": [{
            "connection_mode": "cloud", "source_role": "independent",
            "provider": "openai_compatible", "base_url": "https://relay.example/v1",
            "model": "gpt-5-vision", "cloud_provider": "openai_compatible",
            "cloud_base_url": "https://relay.example/v1", "cloud_model": "gpt-5-vision",
            "thinking": "off",
        }]}
        settings = self._load(_v43(
            cleaner_model_role={"source_role": "pdf_review", "cloud_model": "gpt-5-mini"},
            pdf_review_model_role=review,
        ))
        config = resolve_effective_model_config(settings, ROLE_CLEANER, check_capability=False)
        self.assertEqual(config.thinking, "off")

    def test_new_install_shows_no_notice(self) -> None:
        self.assertFalse(load_settings().model_roles_merge_notice.pending)


# 合并前（a167fd36）的软件导出的四份配置文件，由那一版的代码生成，原样保存。
LEGACY_EXPORTS = json.loads(
    (Path(__file__).parent / "fixtures" / "model_config" / "v3_before_review_merge.json")
    .read_text(encoding="utf-8")
)


def _import(payload: dict) -> AppSettings:
    return apply_model_config_import(
        AppSettings(),
        parse_model_config_import(payload),
        save_api_key=lambda *_args, **_kwargs: None,
    )


def _models(settings: AppSettings, role: str) -> list[str]:
    return [_effective(settings, role, c.id)[3] for c in list_role_connections(settings, role)]


class ImportTests(unittest.TestCase):
    def test_old_file_with_the_same_model(self) -> None:
        settings = _import(LEGACY_EXPORTS["same_model"])
        self.assertEqual(_models(settings, ROLE_CLEANER), ["deepseek-flash"])
        self.assertEqual(_effective(settings, ROLE_PDF_REVIEW), _effective(settings, ROLE_CLEANER))

    def test_old_file_with_a_separate_review_model(self) -> None:
        settings = _import(LEGACY_EXPORTS["different_models"])
        self.assertEqual(_models(settings, ROLE_CLEANER), ["deepseek-flash", "gpt-5-vision"])
        self.assertEqual(_effective(settings, ROLE_CLEANER)[3], "deepseek-flash")
        self.assertEqual(_effective(settings, ROLE_PDF_REVIEW), _effective(settings, ROLE_CLEANER))

    def test_old_file_where_translation_follows_review(self) -> None:
        settings = _import(LEGACY_EXPORTS["translation_follows_review"])
        self.assertEqual(
            _effective(settings, ROLE_TRANSLATION),
            ("cloud", "custom_openai", "https://relay.example/v1", "gpt-5-mini"),
        )
        self.assertNotEqual(settings.engine.source_role, ROLE_PDF_REVIEW)
        self.assertEqual(_models(settings, ROLE_CLEANER), ["deepseek-flash", "gpt-5-vision"])

    def test_old_file_where_cleaner_follows_review(self) -> None:
        settings = _import(LEGACY_EXPORTS["cleaner_follows_review"])
        self.assertEqual(
            _effective(settings, ROLE_CLEANER),
            ("cloud", "custom_openai", "https://relay.example/v1", "gpt-5-mini"),
        )
        self.assertNotEqual(settings.cleaner_model_role.source_role, ROLE_PDF_REVIEW)
        self.assertEqual(_models(settings, ROLE_CLEANER), ["gpt-5-mini", "gpt-5-vision"])

    def test_new_file_ignores_the_review_copy(self) -> None:
        source = AppSettings()
        update_role_connection(
            source, ROLE_CLEANER, source.cleaner_model_role.connections[0].id,
            connection_mode="cloud", source_role=SOURCE_INDEPENDENT,
            provider="deepseek", base_url="https://api.deepseek.com", model="deepseek-v4-flash",
        )
        source.sync_review_with_cleaner()
        payload = build_model_config_export_payload(source, get_api_key=lambda *_: "")
        self.assertIs(payload["review_uses_cleaner"], True)
        # 有人手改了副本也不影响：新版只认统一与复核那一节。
        payload["model_profiles"]["pdf_review"] = json.loads(
            json.dumps(LEGACY_EXPORTS["different_models"]["model_profiles"]["pdf_review"])
        )
        settings = _import(payload)
        self.assertEqual(len(list_role_connections(settings, ROLE_CLEANER)), 1)
        self.assertEqual(_effective(settings, ROLE_PDF_REVIEW), _effective(settings, ROLE_CLEANER))


class ExportForOldAppsTests(unittest.TestCase):
    def test_review_copy_equals_cleaner_when_it_can_see_images(self) -> None:
        source = AppSettings()
        update_role_connection(
            source, ROLE_CLEANER, source.cleaner_model_role.connections[0].id,
            connection_mode="cloud", source_role=SOURCE_INDEPENDENT,
            provider="deepseek", base_url="https://api.deepseek.com", model="deepseek-v4-flash",
        )
        source.sync_review_with_cleaner()
        payload = build_model_config_export_payload(source, get_api_key=lambda *_: "")
        review = payload["model_profiles"]["pdf_review"]
        cleaner = payload["model_profiles"]["cleaner"]
        self.assertEqual(review["cloud"]["model"], cleaner["cloud"]["model"])
        self.assertEqual(review["cloud"]["provider"], "deepseek")

        # 去掉标记就是旧版软件看到的样子：照旧版规则读，审核用的还是这个模型。
        payload.pop("review_uses_cleaner")
        settings = _import(payload)
        self.assertEqual(_effective(settings, ROLE_PDF_REVIEW)[3], "deepseek-v4-flash")

    def test_local_cleaner_connection_is_left_out_of_the_review_copy(self) -> None:
        source = AppSettings()
        primary = source.cleaner_model_role.connections[0].id
        update_role_connection(
            source, ROLE_CLEANER, primary,
            connection_mode="local", source_role=SOURCE_INDEPENDENT,
        )
        source.sync_review_with_cleaner()
        payload = build_model_config_export_payload(source, get_api_key=lambda *_: "")
        review = payload["model_profiles"]["pdf_review"]
        # 旧版导入会拒收本地的审核连接，所以副本退回旧版默认（跟随文本翻译、模型留空）。
        self.assertEqual(review["source_role"], "translation")
        self.assertEqual(review["mode"], "cloud")
        self.assertEqual([c["connection_mode"] for c in review["connections"]], ["follow"])
        # 统一与复核那一节照样是本地连接。
        self.assertEqual(payload["model_profiles"]["cleaner"]["mode"], "local")


class StaleReviewVerdictTests(unittest.TestCase):
    def test_changing_the_cleaner_model_drops_the_old_review_verdict(self) -> None:
        from core.model_roles import record_model_role_availability

        settings = _cleaner_settings()
        record_model_role_availability(settings, ROLE_PDF_REVIEW, ok=False, message="看不了图")
        settings.sync_review_with_cleaner()
        self.assertEqual(settings.pdf_review_model_role.availability_status, "unavailable")

        update_role_connection(
            settings, ROLE_CLEANER, settings.cleaner_model_role.connections[0].id,
            model="another-model",
        )
        settings.sync_review_with_cleaner()
        self.assertEqual(settings.pdf_review_model_role.availability_status, "unknown")
        self.assertEqual(settings.pdf_review_model_role.connections[0].availability_status, "unknown")


class ExportCopyProviderTests(unittest.TestCase):
    def test_provider_older_apps_reject_is_left_out_of_the_review_copy(self) -> None:
        source = AppSettings()
        update_role_connection(
            source, ROLE_CLEANER, source.cleaner_model_role.connections[0].id,
            connection_mode="cloud", source_role=SOURCE_INDEPENDENT,
            provider="dashscope", base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            model="qwen3-vl-plus",
        )
        source.sync_review_with_cleaner()
        payload = build_model_config_export_payload(source, get_api_key=lambda *_: "")
        review = payload["model_profiles"]["pdf_review"]
        self.assertEqual(review["source_role"], "translation")
        self.assertEqual(payload["model_profiles"]["cleaner"]["cloud"]["provider"], "dashscope")


class _Reader:
    """假装能看图的审核客户端：读出探测图上的码。"""

    def read_images(self, *, model_config, instructions, user_text, images):
        from pathlib import Path

        return f"The code is {read_probe_png(Path(images[0]).read_bytes())}"


class _Refuser:
    def read_images(self, *, model_config, instructions, user_text, images):
        import httpx

        request = httpx.Request("POST", "https://api.example/v1/chat/completions")
        response = httpx.Response(
            400,
            json={"error": {"message": "image input is not supported by this model"}},
            request=request,
        )
        raise httpx.HTTPStatusError("bad", request=request, response=response)


class _TextResult:
    def __init__(self, ok: bool = True, message: str = "连接测试通过。") -> None:
        self.ok = ok
        self.message = message


def _cleaner_settings(provider: str = "custom_openai") -> AppSettings:
    settings = AppSettings()
    role = settings.cleaner_model_role
    role.source_role = SOURCE_INDEPENDENT
    role.cloud_provider = provider
    role.cloud_model = "some-model"
    role.cloud_base_url = "https://api.example/v1"
    settings.sync_review_with_cleaner()
    return settings


class VisionCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        from dataclasses import dataclass

        @dataclass
        class Result:
            ok: bool
            message: str

        self.Result = Result

    def test_reading_the_image_adds_a_pass_note(self) -> None:
        settings = _cleaner_settings()
        result = check_cleaner_image_input(
            settings, self.Result(True, "连接测试通过。"), client=_Reader()
        )
        self.assertTrue(result.ok)
        self.assertIn(REVIEW_VISION_OK_NOTE, result.message)

    def test_refusal_stays_ok_but_says_review_is_skipped(self) -> None:
        settings = _cleaner_settings()
        result = check_cleaner_image_input(
            settings, self.Result(True, "连接测试通过。"), client=_Refuser()
        )
        self.assertTrue(result.ok, "看不了图不算统一与复核测试失败")
        self.assertIn(REVIEW_VISION_NO_NOTE, result.message)
        self.assertIn(REVIEW_SKIPPED_NOTE, result.message)
        # 审核那份结论记成不可用，开始 PDF 任务前会提示跳过。
        self.assertEqual(settings.pdf_review_model_role.availability_status, "unavailable")
        self.assertNotEqual(settings.cleaner_model_role.availability_status, "unavailable")

    def test_failed_text_test_skips_the_image_test(self) -> None:
        settings = _cleaner_settings()
        failed = self.Result(False, "连不上")
        with patch("core.formats.pdf.pdf_review.check_pdf_review_connectivity") as probe:
            result = check_cleaner_image_input(settings, failed, client=_Reader())
        probe.assert_not_called()
        self.assertIs(result, failed)

    def test_local_model_is_told_review_will_be_skipped(self) -> None:
        settings = AppSettings()
        update_role_connection(
            settings, ROLE_CLEANER, settings.cleaner_model_role.connections[0].id,
            connection_mode="local", source_role=SOURCE_INDEPENDENT,
        )
        settings.sync_review_with_cleaner()
        result = check_cleaner_image_input(settings, self.Result(True, "ok"), client=_Reader())
        self.assertTrue(result.ok)
        self.assertIn(REVIEW_SKIPPED_NOTE, result.message)


def _catalog_entry(model: str, date: str, inputs: list[str]) -> dict:
    return {
        "id": model,
        "family": "gpt-luna",
        "release_date": date,
        "modalities": {"input": inputs, "output": ["text"]},
        "cost": {"input": 1, "output": 1},
    }


class AutoUpgradeKeepsVisionTests(unittest.TestCase):
    CATALOG = {"openai": {"models": {
        "gpt-5.6-luna": _catalog_entry("gpt-5.6-luna", "2026-07-09", ["text", "image"]),
        "gpt-6-luna": _catalog_entry("gpt-6-luna", "2026-09-22", ["text"]),
    }}}

    def test_vision_model_is_not_swapped_for_a_text_only_one(self) -> None:
        # 统一与复核也做逐页审核：原来能看图的模型不换成只认文字的新版。
        self.assertEqual(select_candidate(self.CATALOG, "gpt-5.6-luna", keep_image=True), "")
        self.assertEqual(select_candidate(self.CATALOG, "gpt-5.6-luna"), "gpt-6-luna")


if __name__ == "__main__":
    unittest.main()
