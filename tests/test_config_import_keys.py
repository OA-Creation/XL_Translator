"""导入配置：本机的连接全留，文件里的加在前面，各用各的密钥（规则见 core.model_config_merge）。"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.app import create_app
from core.api_config_check import check_translation_api_config
from core.config_crypto import seal_model_config_document
from core.connectivity_check import ConnectivityResult, check_connectivity
from core.model_api_identity import task_api_context_for_page
from core.model_config import build_model_config_export_payload
from core.engine_dispatcher import build_engine
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_LIGHT_REVIEW,
    ROLE_TRANSLATION,
    add_role_connection,
    connection_key_overrides,
    list_role_connections,
    remove_role_connection,
    reorder_role_connections,
    resolve_effective_model_config,
    settings_for_text_role,
    update_role_connection,
)
from core.tm_cleaning_task_runner import _build_cleaner_engine
import settings as settings_module
from settings import (
    AppSettings,
    connection_key_scope,
    delete_all_keys,
    get_connection_scoped_key,
    get_key,
    is_imported_provider_key,
    load_keys,
    load_settings,
    provider_key_overrides,
    save_connection_key,
    save_key,
    save_settings,
)
from tests.app_data_isolation import IsolatedAppDataTestCase

URL = "https://relay.example/v1"
ROLES = (ROLE_TRANSLATION, ROLE_CLEANER, ROLE_IMAGE)
LEGACY = json.loads(
    (Path(__file__).parent / "fixtures" / "model_config" / "v3_before_review_merge.json").read_text(encoding="utf-8")
)


def _settings(url: str = URL) -> AppSettings:
    """三个用途各自独立，用同一个地址；文本翻译还有一条备用。"""
    settings = AppSettings()
    for role in ROLES:
        update_role_connection(
            settings, role, list_role_connections(settings, role)[0].id,
            connection_mode="cloud", source_role="independent",
            provider="custom_openai", base_url=url, model=f"{role}-model",
        )
    add_role_connection(
        settings, ROLE_TRANSLATION, label="备用", provider="custom_openai", base_url=url, model="spare",
    )
    return AppSettings(**settings.model_dump())


def _file(settings: AppSettings, prefix: str) -> dict:
    """``prefix`` 为空时文件里没有密钥。"""
    names = {
        conn.id: f"{prefix}-{role}-{index}"
        for role in ROLES for index, conn in enumerate(list_role_connections(settings, role))
    }
    return build_model_config_export_payload(
        settings, get_api_key=lambda *_: "", get_scoped_api_key=lambda cid: names.get(cid, ""),
        is_imported_api_key=lambda *_: False, is_imported_scoped_api_key=lambda *_: False,
        include_api_key=bool(prefix),
    )


def _own(prefix: str) -> dict[str, list[str]]:
    return {
        ROLE_TRANSLATION: [f"{prefix}-translation-0", f"{prefix}-translation-1"],
        ROLE_CLEANER: [f"{prefix}-{ROLE_CLEANER}-0"],
        ROLE_IMAGE: [f"{prefix}-{ROLE_IMAGE}-0"],
    }


class ConfigImportKeyTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app())

    def _import(self, document: dict) -> dict:
        response = self.client.post("/api/model-config/import", json=document)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _have_local(self, url: str = URL) -> None:
        settings = _settings(url)
        save_settings(settings)
        for role in ROLES:
            for index, conn in enumerate(list_role_connections(settings, role)):
                save_connection_key(conn.id, f"old-{role}-{index}")

    def _rows(self, role: str) -> list[tuple[str, str, str]]:
        settings = load_settings()
        configs = [
            resolve_effective_model_config(settings, role, connection_id=conn.id, check_capability=False)
            for conn in list_role_connections(settings, role)
        ]
        return [(config.base_url, config.model, config.api_key) for config in configs]

    def _keys(self, role: str) -> list[str]:
        return [key for _url, _model, key in self._rows(role)]

    def _exported_keys(self) -> str:
        return json.dumps(build_model_config_export_payload(load_settings(), include_api_key=True))

    def test_same_url_other_keys_come_first_and_the_own_ones_stay(self) -> None:
        self._have_local()
        before = {role: list_role_connections(load_settings(), role) for role in ROLES}
        result = self._import(seal_model_config_document(_file(_settings(), "new")))
        self.assertEqual((result["added_connection_count"], result["imported_key_count"]), (4, 4))
        for role in ROLES:
            self.assertEqual(self._keys(role), _own("new")[role] + _own("old")[role])
            after = list_role_connections(load_settings(), role)[-len(before[role]):]
            self.assertEqual([c.model_dump() for c in after], [c.model_dump() for c in before[role]])

    def test_a_new_computer_gets_only_the_files_connections(self) -> None:
        self._import(_file(_settings(), "new"))
        for role in ROLES:
            self.assertEqual(self._keys(role), _own("new")[role])

    def test_importing_the_same_file_twice_adds_nothing(self) -> None:
        for prefix in ("new", ""):
            with self.subTest(prefix=prefix):
                self._import(_file(_settings(), prefix))
                before = load_settings().model_dump(), load_keys()
                self.assertEqual(self._import(_file(_settings(), prefix))["added_connection_count"], 0)
                self.assertEqual((load_settings().model_dump(), load_keys()), before)

    def test_file_one_then_file_two_with_another_url(self) -> None:
        self._import(_file(_settings("https://first.example/v1"), "first"))
        self._import(_file(_settings(), "second"))
        self.assertEqual(self._rows(ROLE_CLEANER), [
            (URL, f"{ROLE_CLEANER}-model", f"second-{ROLE_CLEANER}-0"),
            ("https://first.example/v1", f"{ROLE_CLEANER}-model", f"first-{ROLE_CLEANER}-0"),
        ])

    def test_an_own_connection_with_another_name_is_not_repeated_and_can_be_exported(self) -> None:
        self._have_local()
        source = _settings()
        source.engine.connections[1].label = "别的名字"
        self.assertEqual(self._import(_file(source, "old"))["added_connection_count"], 0)
        self.assertEqual(list_role_connections(load_settings(), ROLE_TRANSLATION)[1].label, "备用")
        self.assertIn("old-translation-1", self._exported_keys())

    def test_an_own_key_with_another_model_counts_as_own(self) -> None:
        self._have_local()
        source = _settings()
        update_role_connection(source, ROLE_CLEANER, source.cleaner_model_role.connections[0].id, model="other")
        document = _file(source, "new")
        for block in (document["model_profiles"]["cleaner"]["cloud"], document["model_profiles"]["cleaner"]["connections"][0]):
            block["api_key"] = f"old-{ROLE_CLEANER}-0"
        self._import(document)
        self.assertEqual([row[1:] for row in self._rows(ROLE_CLEANER)], [
            ("other", f"old-{ROLE_CLEANER}-0"), (f"{ROLE_CLEANER}-model", f"old-{ROLE_CLEANER}-0"),
        ])
        exported = json.loads(self._exported_keys())["model_profiles"]
        self.assertEqual(exported["cleaner"]["connections"][0]["api_key"], f"old-{ROLE_CLEANER}-0")
        self.assertNotIn("new-", json.dumps(exported))  # 别人的密钥照旧不导出

    def test_a_connection_without_a_key_never_borrows_one(self) -> None:
        save_key("custom_openai", "old-shared", URL)
        with patch.dict("os.environ", {"CUSTOM_OPENAI_API_KEY": "env-key"}):
            self._import(_file(_settings(), ""))
            self.assertEqual(self._keys(ROLE_TRANSLATION)[:2], ["", ""])
            settings = load_settings()
            self.assertEqual(check_translation_api_config(settings).status, "missing_api_key")
            with patch("core.connectivity_check._check_openai_compatible") as probe:
                probe.return_value = ConnectivityResult(ok=False, status="missing_api_key", message="")
                check_connectivity(settings, role=ROLE_TRANSLATION)
            self.assertEqual(probe.call_args.kwargs["api_key"], "")
            self.assertNotIn("old-shared", json.dumps([
                build_model_config_export_payload(settings, include_api_key=True)["model_profiles"][name]["connections"]
                for name in ("translation", "cleaner")
            ]))
        first = list_role_connections(settings, ROLE_TRANSLATION)[0].id
        self.client.put(f"/api/models/roles/translation/connections/{first}", json={"api_key": "typed"})
        self.assertEqual(self._keys(ROLE_TRANSLATION)[:2], ["typed", ""])

    def test_blank_uses_change_nothing(self) -> None:
        blank = build_model_config_export_payload(AppSettings(), include_api_key=True)
        self._have_local()
        before = load_settings().model_dump(), load_keys()
        self._import(blank)
        self.assertEqual((load_settings().model_dump(), load_keys()), before)

    def test_own_followers_keep_using_their_old_address(self) -> None:
        """跟随文本翻译的连接：文本翻译换了主用以后，它原来的地址和密钥不变。"""
        self._have_local()
        settings = load_settings()
        update_role_connection(
            settings, ROLE_CLEANER, settings.cleaner_model_role.connections[0].id,
            connection_mode="follow", source_role=ROLE_TRANSLATION, model="mine",
        )
        save_settings(settings)
        source = _settings("https://new.example/v1")
        self._import(_file(source, "new"))
        self.assertEqual(self._rows(ROLE_CLEANER)[1], (URL, "mine", "old-translation-0"))
        self.assertIn(f"old-{ROLE_CLEANER}-0", load_keys().values())  # 它自己以前填的也还在

    def test_a_follower_in_the_file_follows_the_files_connection(self) -> None:
        """本机的文本翻译跟随统一与复核，文件里正好反过来：不能互相跟随，也不能整份导不进。"""
        self._have_local()
        settings = load_settings()
        update_role_connection(
            settings, ROLE_TRANSLATION, settings.engine.connections[0].id,
            connection_mode="follow", source_role=ROLE_CLEANER, model="mine",
        )
        save_settings(settings)
        source = _settings("https://new.example/v1")
        update_role_connection(
            source, ROLE_CLEANER, source.cleaner_model_role.connections[0].id,
            connection_mode="follow", source_role=ROLE_TRANSLATION, model="theirs",
        )
        self._import(_file(source, "new"))
        self.assertEqual(self._rows(ROLE_CLEANER)[0], ("https://new.example/v1", "theirs", "new-translation-0"))
        self.assertEqual(self._rows(ROLE_TRANSLATION)[2], (URL, "mine", f"old-{ROLE_CLEANER}-0"))
        # 只带统一与复核一节、它又跟随文件里空着的文本翻译：没有地址可用，不加。
        self.assertEqual(self._import({**_file(source, "new"), "model_profiles": {
            "cleaner": _file(source, "new")["model_profiles"]["cleaner"]}})["added_connection_count"], 0)

    def test_a_file_without_pools(self) -> None:
        self._have_local()
        document = _file(_settings(), "new")
        for profile in document["model_profiles"].values():
            del profile["connections"]
        self._import(document)
        self.assertEqual(self._keys(ROLE_TRANSLATION), ["new-translation-0", *_own("old")[ROLE_TRANSLATION]])

    def test_an_old_file_keeps_the_review_models_own_key(self) -> None:
        """v44 前的文件：审核那条搬进统一与复核，并设成轻度复核，都用审核自己的密钥。"""
        document = json.loads(json.dumps(LEGACY["different_models"]))
        for name, key in (("translation", "k-text"), ("cleaner", "k-clean"), ("pdf_review", "k-review")):
            profile = document["model_profiles"][name]
            profile["source_role"] = "independent"
            for block in (profile["cloud"], profile["connections"][0]):
                block.update(provider="custom_openai", base_url=URL, api_key=key)
        self._import(document)
        self.assertEqual(self._keys(ROLE_CLEANER), ["k-clean", "k-review"])
        self.assertEqual(self._keys(ROLE_LIGHT_REVIEW), ["k-review"])
        self.assertEqual(self._import(document)["added_connection_count"], 0)

    def test_an_old_follower_of_review_takes_the_review_key(self) -> None:
        for review_key in ("k-review", ""):
            with self.subTest(review_key=review_key):
                document = json.loads(json.dumps(LEGACY["translation_follows_review"]))
                document["model_profiles"]["translation"]["cloud"].update(
                    provider="deepseek", base_url="https://own.example/v1", api_key="k-own"
                )
                review = document["model_profiles"]["pdf_review"]
                for block in (review["cloud"], review["connections"][0]):
                    block["api_key"] = review_key
                save_settings(AppSettings(), replace_incompatible=True)
                delete_all_keys()
                self._import(document)
                self.assertEqual(self._keys(ROLE_TRANSLATION), [review_key])

    def test_remembered_providers_come_along_without_touching_own_ones(self) -> None:
        document = _file(_settings(), "new")
        document["model_profiles"]["translation"]["cloud"]["provider_configs"]["deepseek"] = {
            "model": "remembered", "base_url": "https://memory.example/v1", "api_key": "k-memory",
        }
        self._import(document)
        self.assertEqual(load_settings().engine.cloud_provider_configs["deepseek"].cloud_model, "remembered")
        self.assertEqual(get_key("deepseek", "https://memory.example/v1"), "k-memory")
        self.assertTrue(is_imported_provider_key("deepseek", "https://memory.example/v1"))
        # 本机自己有一条同地址、没填密钥的连接：不能因为导入就悄悄有了密钥。
        save_settings(AppSettings(), replace_incompatible=True)
        delete_all_keys()
        own = _settings()
        add_role_connection(own, ROLE_CLEANER, provider="deepseek", base_url="https://memory.example/v1", model="x")
        save_settings(own)
        self._import(document)
        self.assertEqual(self._rows(ROLE_CLEANER)[-1], ("https://memory.example/v1", "x", ""))

    def test_a_subscription_connection_gets_no_key(self) -> None:
        document = _file(_settings(), "new")
        profile = document["model_profiles"]["translation"]
        profile["mode"] = "subscription"
        profile["connections"][0].update(connection_mode="subscription", sub_provider="chatgpt", sub_model="m")
        self._import(document)
        primary = list_role_connections(load_settings(), ROLE_TRANSLATION)[0]
        self.assertEqual(primary.connection_mode, "subscription")
        self.assertNotIn(connection_key_scope(primary.id), load_keys())

    def test_word_in_a_pdf_task_uses_the_translation_key(self) -> None:
        """PDF 任务里图像翻译和文本翻译同地址不同密钥：建文本引擎时用文本翻译那把。"""
        self._import(_file(_settings(), "new"))
        settings = load_settings()
        settings.pdf.translation_route = "auto"
        context = task_api_context_for_page(settings, "pdf_translate")
        text = resolve_effective_model_config(settings, ROLE_TRANSLATION)
        with provider_key_overrides({**context.key_overrides, **connection_key_overrides(text)}):
            self.assertEqual(get_key("custom_openai", URL), "new-translation-0")

    def test_no_path_borrows_a_key_for_a_foreign_address(self) -> None:
        """环境变量里的密钥不分地址，最容易被带到文件里写的地址去。"""
        foreign = "https://foreign.example/v1"
        with patch.dict("os.environ", {"CUSTOM_OPENAI_API_KEY": "env-key"}):
            self._import(_file(_settings(foreign), ""))
            settings = load_settings()
            overrides = task_api_context_for_page(settings, "excel_translate").key_overrides
            for name, value in (("task", overrides), ("bare", {})):
                with self.subTest(name), provider_key_overrides(value), patch(
                    "engines.openai_engine.OpenAIEngine"
                ) as engine:
                    build_engine(settings)
                    build_engine(settings_for_text_role(settings, ROLE_CLEANER))
                    _build_cleaner_engine(settings, settings_for_text_role(settings, ROLE_CLEANER))
                    self.assertEqual([call.kwargs["api_key"] for call in engine.call_args_list], ["", "", ""])
            exported = [json.loads(self._exported_keys())]
            while exported:
                node = exported.pop()
                children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
                exported.extend(children)
                if isinstance(node, dict) and node.get("base_url") == foreign:
                    self.assertNotIn("api_key", node)

    def test_cleaning_the_memory_uses_the_cleaner_key(self) -> None:
        self._import(_file(_settings(), "new"))
        settings = load_settings()
        overrides = task_api_context_for_page(settings, "excel_translate").key_overrides
        with provider_key_overrides(overrides), patch("engines.openai_engine.OpenAIEngine") as engine:
            _build_cleaner_engine(settings, settings_for_text_role(settings, ROLE_CLEANER))
        self.assertEqual(engine.call_args.kwargs["api_key"], f"new-{ROLE_CLEANER}-0")

    def test_a_sender_without_an_image_model_does_not_displace_the_own_one(self) -> None:
        sender = AppSettings()
        update_role_connection(
            sender, ROLE_TRANSLATION, sender.engine.connections[0].id,
            provider="custom_openai", base_url="https://sender.example/v1", model="text",
        )
        document = build_model_config_export_payload(sender, get_api_key=lambda *_: "k", include_api_key=True)
        self._have_local()
        before = self._rows(ROLE_IMAGE)
        self._import(document)
        self.assertEqual(self._rows(ROLE_IMAGE), before)
        self.assertEqual(self._rows(ROLE_TRANSLATION)[0][:2], ("https://sender.example/v1", "text"))

    def test_an_own_follower_of_a_keyless_source_never_sends_its_former_key(self) -> None:
        for former, slot in (("old-cleaner", ""), ("old-cleaner", "::custom_openai"), ("", "")):
            with self.subTest(former=former, slot=slot), patch.dict("os.environ", {"CUSTOM_OPENAI_API_KEY": "env-key"}):
                save_settings(AppSettings(), replace_incompatible=True)
                delete_all_keys()
                self._import(_file(_settings("https://first.example/v1"), ""))
                settings = load_settings()
                row = settings.cleaner_model_role.connections[0]
                update_role_connection(
                    settings, ROLE_CLEANER, row.id,
                    connection_mode="follow", source_role=ROLE_TRANSLATION, model="mine",
                )
                settings.cleaner_model_role.connections[0].own_key_only = False
                save_settings(settings)
                if former:
                    save_connection_key(row.id + slot, former)
                    save_connection_key(row.id + "::openai", "kept-openai")
                self._import(_file(_settings("https://second.example/v1"), "new"))
                self.assertEqual(self._rows(ROLE_CLEANER)[1], ("https://first.example/v1", "mine", ""))
                if former:
                    self.assertIn(former, load_keys().values())
                    self.assertEqual(get_connection_scoped_key(row.id, "openai"), "kept-openai")

    def test_a_local_model_in_a_file_without_pools(self) -> None:
        source = AppSettings()
        source.engine.mode, source.engine.local_model = "local", "local-text"
        document = build_model_config_export_payload(source)
        for profile in document["model_profiles"].values():
            profile.pop("connections", None)
        document["model_profiles"]["translation"].update(
            mode="local", local={"provider": "ollama", "model": "local-text", "base_url": ""}
        )
        self.assertEqual(self._import(document)["added_connection_count"], 1)
        primary = list_role_connections(load_settings(), ROLE_TRANSLATION)[0]
        self.assertEqual((primary.connection_mode, primary.model), ("local", "local-text"))

    def test_an_environment_key_counts_as_own(self) -> None:
        with patch.dict("os.environ", {"CUSTOM_OPENAI_API_KEY": "env-key"}):
            self._import(json.loads(json.dumps(_file(_settings(), "new")).replace("new-translation-0", "env-key")))
            self.assertIn("env-key", self._exported_keys())
            self.assertNotIn("new-translation-1", self._exported_keys())

    def test_a_half_filled_own_connection_stays(self) -> None:
        settings = AppSettings()
        update_role_connection(
            settings, ROLE_TRANSLATION, settings.engine.connections[0].id,
            connection_mode="local", provider="custom_local", base_url="http://192.0.2.7:8000/v1",
        )
        save_settings(settings)
        self._import(_file(_settings(), "new"))
        self.assertEqual(
            list_role_connections(load_settings(), ROLE_TRANSLATION)[-1].local_base_url, "http://192.0.2.7:8000/v1"
        )

    def test_a_remembered_provider_without_an_address_is_left_out(self) -> None:
        document = _file(_settings(), "new")
        document["model_profiles"]["cleaner"]["cloud"]["provider_configs"]["lanyi"] = {"api_key": "k-loose"}
        document["model_profiles"]["translation"]["cloud"]["provider_configs"]["lanyi"] = {
            "model": "m", "base_url": "https://no-key.example/v1",
        }
        self._import(document)
        self.assertNotIn("k-loose", load_keys().values())
        self.assertNotIn("lanyi", load_settings().engine.cloud_provider_configs)

    def test_a_key_kept_for_the_provider_does_not_shadow_the_sources_key(self) -> None:
        save_key("custom_openai", "source-key", URL)
        settings = _settings()
        row = settings.cleaner_model_role.connections[0]
        update_role_connection(
            settings, ROLE_CLEANER, row.id, connection_mode="follow", source_role=ROLE_TRANSLATION, model="mine",
        )
        save_settings(settings)
        save_connection_key(row.id + "::custom_openai", "kept-key")
        self._import(_file(_settings("https://second.example/v1"), "new"))
        self.assertEqual(self._rows(ROLE_CLEANER)[1], (URL, "mine", "source-key"))
        self.assertIn("kept-key", load_keys().values())

    def test_a_remembered_foreign_address_is_not_exported_with_a_loose_key(self) -> None:
        foreign = "https://foreign.example/v1"
        self._import(_file(_settings(foreign), ""))
        save_key("custom_openai", "loose-key")
        settings = load_settings()
        for row in settings.engine.connections:
            update_role_connection(settings, ROLE_TRANSLATION, row.id, provider="deepseek", base_url="", model="m")
        save_settings(settings)
        cloud = build_model_config_export_payload(load_settings(), include_api_key=True)["model_profiles"]["translation"]["cloud"]
        self.assertEqual(cloud["provider_configs"]["custom_openai"]["base_url"], foreign)
        self.assertNotIn("api_key", cloud["provider_configs"]["custom_openai"])

    def test_a_local_primary_does_not_export_a_loose_key_with_a_foreign_address(self) -> None:
        settings = AppSettings()
        own = settings.engine.connections[0].id
        update_role_connection(settings, ROLE_TRANSLATION, own, connection_mode="local", provider="ollama", model="mine")
        save_settings(settings)
        save_key("custom_openai", "loose-key")
        foreign = "https://foreign.example/v1"
        self._import(_file(_settings(foreign), ""))
        settings = load_settings()
        for row in list_role_connections(settings, ROLE_TRANSLATION):
            if row.id != own:
                remove_role_connection(settings, ROLE_TRANSLATION, row.id)
        save_settings(settings)
        cloud = build_model_config_export_payload(load_settings(), include_api_key=True)["model_profiles"]["translation"]["cloud"]
        self.assertEqual(cloud["base_url"], "")
        self.assertNotIn(foreign, json.dumps(cloud))

    def test_a_follower_from_another_provider_keeps_the_same_key(self) -> None:
        settings = _settings()
        row = settings.cleaner_model_role.connections[0]
        update_role_connection(settings, ROLE_CLEANER, row.id, provider="claude", base_url=URL, model="mine")
        update_role_connection(
            settings, ROLE_CLEANER, row.id, connection_mode="follow", source_role=ROLE_TRANSLATION, model="mine",
        )
        save_settings(settings)
        for connection_id in (row.id, settings.engine.connections[0].id):
            save_connection_key(connection_id, "same-key")
        self._import(_file(_settings("https://second.example/v1"), "new"))
        self.assertEqual(self._rows(ROLE_CLEANER)[1], (URL, "mine", "same-key"))

    def test_a_local_primary_keeps_its_own_cloud_address(self) -> None:
        """改成本地的连接以前填过云端密钥：导入的连接删掉后，导出和换回云端都不能接上别人的地址。"""
        foreign = "https://foreign.example/v1"
        for provider, address, resolved in (
            ("custom_openai", URL, URL), ("custom_openai", "", ""), ("openai", "", "https://api.openai.com/v1"),
        ):
            with self.subTest(provider=provider, address=address):
                save_settings(AppSettings(), replace_incompatible=True)
                delete_all_keys()
                settings = AppSettings()
                own = settings.engine.connections[0].id
                update_role_connection(
                    settings, ROLE_TRANSLATION, own, provider=provider, base_url=address, model="cloud-model"
                )
                update_role_connection(
                    settings, ROLE_TRANSLATION, own, connection_mode="local", provider="ollama", model="mine"
                )
                save_settings(settings)
                save_connection_key(own, "typed-key")
                source = _settings(foreign)
                for row in source.engine.connections:
                    update_role_connection(source, ROLE_TRANSLATION, row.id, provider=provider)
                self._import(_file(source, "new"))
                settings = load_settings()
                for row in list_role_connections(settings, ROLE_TRANSLATION):
                    if row.id != own:
                        remove_role_connection(settings, ROLE_TRANSLATION, row.id)
                save_settings(settings)
                save_settings(load_settings())
                exported = build_model_config_export_payload(load_settings(), include_api_key=True)
                self.assertNotIn(foreign, json.dumps(exported["model_profiles"]["translation"]))
                settings = load_settings()
                update_role_connection(settings, ROLE_TRANSLATION, own, connection_mode="cloud")
                save_settings(settings)
                ((base_url, model, key),) = self._rows(ROLE_TRANSLATION)
                self.assertEqual((base_url.rstrip("/"), model, key), (resolved, "cloud-model", "typed-key"))

    def test_an_older_file_keeps_the_cloud_setup_of_a_local_primary(self) -> None:
        """旧版可能存成：用途上记着云端模型和地址，本地主用那条却空着。读和改都不能弄丢。"""
        settings = _settings()
        row = settings.engine.connections[0]
        update_role_connection(settings, ROLE_TRANSLATION, row.id, connection_mode="local", provider="ollama", model="mine")
        row = settings.engine.connections[0]
        for blank in (("cloud_model", "cloud_base_url"), ("cloud_base_url",)):
            with self.subTest(blank=blank):
                payload = settings.model_dump(mode="json")
                payload["engine"]["connections"][0].update(dict.fromkeys(blank, ""))
                settings_module.SETTINGS_PATH.write_text(json.dumps(payload), encoding="utf-8")
                for change in ({"label": "x"}, {"connection_mode": "cloud"}):
                    current = load_settings()
                    update_role_connection(current, ROLE_TRANSLATION, row.id, **change)
                    save_settings(current)
                self.assertEqual(self._rows(ROLE_TRANSLATION)[0][:2], (URL, "translation-model"))

    def _two_local_rows(self) -> list[str]:
        """两条本地连接，以前都是 custom_openai、同一个模型；第二条的地址空着，填过密钥。"""
        settings = AppSettings()
        first = settings.engine.connections[0].id
        second = add_role_connection(settings, ROLE_TRANSLATION, provider="custom_openai", model="m").id
        for row in (first, second):
            update_role_connection(settings, ROLE_TRANSLATION, row, provider="custom_openai", base_url="", model="m")
            update_role_connection(settings, ROLE_TRANSLATION, row, connection_mode="local", provider="ollama", model="mine")
        save_settings(settings)
        save_connection_key(second, "typed-key")
        return [first, second]

    def test_two_windows_never_pair_an_own_row_with_the_files_address(self) -> None:
        foreign = "https://foreign.example/v1"
        first, second = self._two_local_rows()
        window = load_settings()
        self._import(_file(_settings(foreign), "new"))
        reorder_role_connections(window, ROLE_TRANSLATION, [second, first])
        save_settings(window)
        rows = load_settings().engine.connections
        self.assertEqual((rows[0].id, rows[0].cloud_base_url), (second, ""))
        self.assertNotIn(foreign, json.dumps(
            build_model_config_export_payload(load_settings(), include_api_key=True)["model_profiles"]["translation"]
        ))
        self.assertEqual(load_settings().engine.cloud_base_url, "")

    def test_two_windows_editing_and_deleting_the_imported_row(self) -> None:
        self._two_local_rows()
        self._import(_file(_settings("https://foreign.example/v1"), "new"))
        window = load_settings()
        imported = [row.id for row in window.engine.connections[:2]]
        other = load_settings()
        for row in imported:
            remove_role_connection(other, ROLE_TRANSLATION, row)
        save_settings(other)
        update_role_connection(window, ROLE_TRANSLATION, imported[0], base_url="https://edited.example/v1")
        save_settings(window)
        engine = load_settings().engine
        self.assertEqual([row.cloud_base_url for row in engine.connections], ["", ""])
        self.assertEqual(engine.cloud_base_url, "")

    def test_the_users_own_remembered_address_still_fills_a_blank_local_primary(self) -> None:
        """没有外来地址时和以前一样：删掉自己的云端连接，本地那条还记得它的地址；有外来的时不接。"""
        for imported in (False, True):
            with self.subTest(imported=imported):
                save_settings(AppSettings(), replace_incompatible=True)
                delete_all_keys()
                settings = _settings()
                cloud = [row.id for row in settings.engine.connections]
                local = add_role_connection(settings, ROLE_TRANSLATION, provider="custom_openai").id
                update_role_connection(
                    settings, ROLE_TRANSLATION, local, connection_mode="local", provider="ollama", model="mine"
                )
                save_settings(settings)
                if imported:
                    self._import(_file(_settings("https://foreign.example/v1"), "new"))
                settings = load_settings()
                reorder_role_connections(settings, ROLE_TRANSLATION, [
                    local, *(row.id for row in settings.engine.connections if row.id != local)
                ])
                save_settings(settings)
                for row in cloud:
                    settings = load_settings()
                    remove_role_connection(settings, ROLE_TRANSLATION, row)
                    save_settings(settings)
                self.assertEqual(load_settings().engine.connections[0].cloud_base_url, "" if imported else URL)

    def test_connections_without_a_key_go_after_the_own_ones(self) -> None:
        self._have_local()
        before = load_settings()
        self._import(_file(_settings("https://new.example/v1"), ""))
        after = load_settings()
        for role in ROLES:
            self.assertEqual(self._keys(role), _own("old")[role] + [""] * len(_own("old")[role]))
            self.assertEqual(
                list_role_connections(after, role)[0].model_dump(), list_role_connections(before, role)[0].model_dump()
            )
        self.assertEqual(after.engine.cloud_base_url, URL)
        self.assertNotEqual(check_translation_api_config(after).status, "missing_api_key")

    def test_only_the_connection_with_a_key_goes_first(self) -> None:
        """文件里第一条没密钥、第二条有：有密钥的排最前，没密钥的排最后。"""
        self._have_local()
        document = _file(_settings("https://new.example/v1"), "new")
        profile = document["model_profiles"]["translation"]
        for block in (profile["cloud"], profile["connections"][0]):
            block.pop("api_key")
        self._import(document)
        self.assertEqual(
            self._keys(ROLE_TRANSLATION), ["new-translation-1", *_own("old")[ROLE_TRANSLATION], ""]
        )
        self.assertEqual(self._rows(ROLE_TRANSLATION)[0][1], "spare")
        self.assertEqual(load_settings().engine.cloud_model, "spare")

    def test_connections_that_need_no_key_still_go_first(self) -> None:
        """本地模型，以及跟随本地模型的，不算没带密钥；跟随没密钥的来源算，也不借本机的密钥。"""
        for local in (True, False):
            with self.subTest(local=local):
                save_settings(AppSettings(), replace_incompatible=True)
                delete_all_keys()
                self._have_local()
                source = _settings("https://new.example/v1")
                if local:
                    update_role_connection(
                        source, ROLE_TRANSLATION, source.engine.connections[0].id,
                        connection_mode="local", provider="ollama", model="theirs",
                    )
                update_role_connection(
                    source, ROLE_CLEANER, source.cleaner_model_role.connections[0].id,
                    connection_mode="follow", source_role=ROLE_TRANSLATION, model="follower",
                )
                self._import(_file(source, ""))
                self.assertEqual(
                    [row[1] for row in self._rows(ROLE_TRANSLATION)],
                    ["theirs", "translation-model", "spare", "spare"] if local
                    else ["translation-model", "spare", "translation-model", "spare"],
                )
                rows = self._rows(ROLE_CLEANER)
                follower = rows[0 if local else 1]
                self.assertEqual((follower[1], follower[2]), ("follower", ""))
                self.assertEqual(rows[1 if local else 0], (URL, f"{ROLE_CLEANER}-model", f"old-{ROLE_CLEANER}-0"))
                if not local:
                    self.assertEqual(follower[0], "https://new.example/v1")

    def test_a_subscription_without_an_account_goes_after_the_own_ones(self) -> None:
        self._have_local()
        document = _file(_settings("https://new.example/v1"), "new")
        profile = document["model_profiles"]["translation"]
        profile["mode"] = "subscription"
        profile["connections"][0].update(
            connection_mode="subscription", sub_provider="chatgpt", sub_model="m", sub_account_id="theirs",
        )
        self._import(document)
        rows = list_role_connections(load_settings(), ROLE_TRANSLATION)
        self.assertEqual([row.connection_mode for row in rows], ["cloud", "cloud", "cloud", "subscription"])
        self.assertEqual(rows[-1].sub_account_id, "")
        self.assertEqual(self._keys(ROLE_TRANSLATION)[:3], ["new-translation-1", *_own("old")[ROLE_TRANSLATION]])

    def test_a_keyless_import_keeps_the_remembered_cloud_setup(self) -> None:
        """主用没换：本地主用记着的云端设置一项都不变。"""
        self._have_local()
        settings = load_settings()
        update_role_connection(
            settings, ROLE_TRANSLATION, settings.engine.connections[0].id,
            connection_mode="local", provider="ollama", model="mine",
        )
        save_settings(settings)
        before = load_settings().engine.model_dump(exclude={"connections"})
        self._import(_file(_settings("https://new.example/v1"), ""))
        self.assertEqual(load_settings().engine.model_dump(exclude={"connections"}), before)

    def test_a_remembered_foreign_address_never_reaches_a_half_filled_own_connection(self) -> None:
        """本机主用只填了密钥、没填地址：文件里记住的同服务商地址不能接上来。"""
        for keyed in (False, True):  # 文件的主用有没有密钥：决定本机那条还是不是主用
            with self.subTest(keyed=keyed):
                save_settings(AppSettings(), replace_incompatible=True)
                delete_all_keys()
                own = load_settings().engine.connections[0]
                self.assertEqual(own.provider, "custom_openai")
                save_connection_key(own.id, "typed")
                source = _settings()
                update_role_connection(
                    source, ROLE_TRANSLATION, source.engine.connections[0].id,
                    provider="deepseek", base_url="https://new.example/v1", model="m",
                )
                document = _file(source, "new" if keyed else "")
                document["model_profiles"]["translation"]["connections"] = (
                    document["model_profiles"]["translation"]["connections"][:1]
                )
                document["model_profiles"]["translation"]["cloud"]["provider_configs"]["custom_openai"] = {
                    "model": "foreign", "base_url": "https://foreign.example/v1", "api_key": "k-memory",
                }
                self._import(document)
                settings = load_settings()
                ids = [row.id for row in settings.engine.connections]
                self.assertEqual(ids.index(own.id), 1 if keyed else 0)
                reorder_role_connections(settings, ROLE_TRANSLATION, [own.id, *(i for i in ids if i != own.id)])
                save_settings(settings)
                self.assertNotIn("foreign.example", self._rows(ROLE_TRANSLATION)[0][0])
                self.assertEqual(self._rows(ROLE_TRANSLATION)[0][1:], ("", "typed"))
