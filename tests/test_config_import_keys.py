"""导入配置：文件里写给哪条连接的密钥，导入后那条连接就用哪一把。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from api.app import create_app
from core.config_crypto import seal_model_config_document
from core.model_config import build_model_config_export_payload
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_LIGHT_REVIEW,
    ROLE_TRANSLATION,
    add_role_connection,
    list_role_connections,
    resolve_effective_model_config,
    update_role_connection,
)
from settings import (
    AppSettings,
    connection_key_scope,
    delete_all_keys,
    is_imported_connection_key,
    load_keys,
    load_settings,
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


class ConfigImportKeyTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app())

    def _import(self, document: dict) -> None:
        response = self.client.post("/api/model-config/import", json=document)
        self.assertEqual(response.status_code, 200, response.text)

    def _have_local(self, url: str = URL) -> None:
        settings = _settings(url)
        save_settings(settings)
        for role in ROLES:
            for index, conn in enumerate(list_role_connections(settings, role)):
                save_connection_key(conn.id, f"old-{role}-{index}")

    def _in_use(self, role: str) -> list[str]:
        settings = load_settings()
        return [
            resolve_effective_model_config(settings, role, connection_id=conn.id, check_capability=False).api_key
            for conn in list_role_connections(settings, role)
        ]

    def _assert_all(self, prefix: str) -> None:
        self.assertEqual(self._in_use(ROLE_TRANSLATION), [f"{prefix}-translation-0", f"{prefix}-translation-1"])
        self.assertEqual(self._in_use(ROLE_CLEANER), [f"{prefix}-{ROLE_CLEANER}-0"])
        self.assertEqual(self._in_use(ROLE_IMAGE), [f"{prefix}-{ROLE_IMAGE}-0"])

    def test_the_files_keys_replace_the_old_ones_on_the_same_endpoint(self) -> None:
        self._have_local()
        self._import(seal_model_config_document(_file(_settings(), "new")))
        self._assert_all("new")
        self.assertFalse([key for key in load_keys().values() if key.startswith("old-")])
        for conn in list_role_connections(load_settings(), ROLE_TRANSLATION):
            self.assertTrue(is_imported_connection_key(conn.id))

    def test_one_url_with_several_keys_on_a_new_computer(self) -> None:
        self._import(_file(_settings(), "new"))
        self._assert_all("new")

    def test_another_endpoint_leaves_no_old_key_behind(self) -> None:
        self._have_local("https://old.example/v1")
        self._import(_file(_settings(), "new"))
        self._assert_all("new")
        self.assertFalse([key for key in load_keys().values() if key.startswith("old-")])

    def test_a_file_without_keys_keeps_the_local_ones(self) -> None:
        self._have_local()
        self._import(_file(_settings(), ""))
        self._assert_all("old")

    def test_a_file_without_pools_still_gives_the_primary_its_key(self) -> None:
        self._have_local()
        document = _file(_settings(), "new")
        for profile in document["model_profiles"].values():
            del profile["connections"]
        self._import(document)
        self.assertEqual(self._in_use(ROLE_TRANSLATION), ["new-translation-0", "old-translation-1"])

    def test_a_key_saved_by_address_does_not_win_over_the_file(self) -> None:
        save_settings(_settings())
        save_key("custom_openai", "old-shared", URL)
        self._import(_file(_settings(), "new"))
        self._assert_all("new")

    def test_an_old_file_keeps_the_review_models_own_key(self) -> None:
        """v44 前的文件：审核那条搬进统一与复核，并设成轻度复核，都用审核自己的密钥。"""
        document = json.loads(json.dumps(LEGACY["different_models"]))
        for name, key in (("translation", "k-text"), ("cleaner", "k-clean"), ("pdf_review", "k-review")):
            profile = document["model_profiles"][name]
            for block in (profile["cloud"], profile["connections"][0]):
                block.update(provider="custom_openai", base_url=URL, api_key=key)
        self._import(document)
        self.assertEqual(self._in_use(ROLE_CLEANER), ["k-clean", "k-review"])
        self.assertEqual(self._in_use(ROLE_LIGHT_REVIEW), ["k-review"])

    def test_an_old_follower_of_review_takes_the_review_key(self) -> None:
        for review_key, expected in (("k-review", "k-review"), ("", "")):
            with self.subTest(review_key=review_key):
                document = json.loads(json.dumps(LEGACY["translation_follows_review"]))
                follower = document["model_profiles"]["translation"]
                follower["cloud"].update(provider="deepseek", base_url="https://own.example/v1", api_key="k-own")
                review = document["model_profiles"]["pdf_review"]
                for block in (review["cloud"], review["connections"][0]):
                    block["api_key"] = review_key
                self._import(document)
                self.assertEqual(self._in_use(ROLE_TRANSLATION), [expected])
                delete_all_keys()

    def test_a_subscription_connection_gets_no_key(self) -> None:
        document = _file(_settings(), "new")
        profile = document["model_profiles"]["translation"]
        profile["mode"] = "subscription"
        profile["connections"][0].update(connection_mode="subscription", sub_provider="chatgpt")
        self._import(document)
        primary = list_role_connections(load_settings(), ROLE_TRANSLATION)[0]
        self.assertNotIn(connection_key_scope(primary.id), load_keys())
