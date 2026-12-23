"""A translation page made from a format adapter's manifest (``ext:<id>``).

Every format adapter gets the same page: its descriptor comes from the
manifest (``core/format_adapter.py``), its files are found by extension and
counted by the adapter's ``scan``, and its tasks run on the shared executor
(``core/adapter_runner.py``).  Nothing here knows any particular format.

``register_bundled_adapters()`` registers the adapters shipped with the app
(``adapters/<id>/``) when the API starts; the ones the user installed are
registered right after (``api/extension_install_job.py``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from loguru import logger

from api.surfaces import all_surfaces, register_surface
from api.surfaces.base import (
    PHASE_READ,
    PHASE_TRANSLATE,
    PHASE_WRITE,
    ChoiceDef,
    OptionDef,
    RunnerRequest,
    Surface,
    require_target_lang,
    require_translation_model,
    suffixes,
)
from api.task_contracts import Runner, TaskInputError, TaskOptions
from core import bilingual_writer
from core.format_adapter import (
    BILINGUAL_OPTION_KEY,
    BUNDLED_ADAPTERS_DIR,
    TARGET_LANG_OPTION_KEY,
    AdapterError,
    AdapterHost,
    AdapterManifest,
    InProcessAdapterHost,
    ScanItem,
    discover_adapters,
)
from core.language_registry import get_target_lang_display
from core.output_metadata import is_translation_output
from core.output_dir_names import is_generated_output_dir_name
from core.source_stats import DEFAULT_TIME_BUDGET_SECONDS, ScanBudget
from core.surface_settings import EXTENSION_PAGE_KEY, extension_settings
from core.user_facing_errors import user_facing_reason
from core.text_translation_service import TextTranslationService
from settings import AppSettings, load_settings, refuse_unread_settings

#: Where an adapter came from, shown on the 扩展 page: shipped with the app, or
#: installed by the user (``api/extension_install_job.py``).
AdapterOrigin = Literal["bundled", "installed"]

#: Added by the app to every type that writes both outputs, so the switch reads
#: the same on every page; ``core/adapter_runner.py`` maps it to the write mode.
# 读取时单个文件最多数这么大（文件字节数）；更大的留给逐个统计。40 MB 的纯文本读取里
# 要数 9 秒、占 690 MB 内存；演示文稿压缩过，4 MB 的 .pptx 已经是几百页。
ADAPTER_SCAN_MAX_BYTES = 4 * 1024 * 1024

BILINGUAL_OPTION = OptionDef(
    BILINGUAL_OPTION_KEY,
    {"zh": "双语对照", "en": "Bilingual", "fr": "Bilingue"},
    default=False,
    help={
        "zh": "开启后在原文之后附上译文；关闭时只保留译文。",
        "en": "When on, each source passage is followed by its translation; when off, only the translation is kept.",
        "fr": "Activé, chaque passage source est suivi de sa traduction ; désactivé, seule la traduction est conservée.",
    },
)


@dataclass
class AdapterFileItem:
    path: Path
    name: str
    size_kb: float
    relative_path: str = ""
    format: str = ""
    #: Units the adapter's ``scan`` counted; ``None`` before counting (task start).
    unit_count: int | None = None
    warnings: list[str] = field(default_factory=list)
    #: 读取时没数（文件大、要先转换，或这次读取已经数了够久），界面显示「统计中」。
    counts_pending: bool = False


@dataclass
class AdapterSkippedItem:
    path: Path
    name: str
    relative_path: str
    reason: str
    format: str = ""


@dataclass
class AdapterScanResult:
    root: Path
    items: list[AdapterFileItem] = field(default_factory=list)
    skipped: list[AdapterSkippedItem] = field(default_factory=list)

    @property
    def summary(self) -> dict[str, int]:
        return {
            "scanned_count": len(self.items) + len(self.skipped),
            "selected_count": len(self.items),
            "skipped_count": len(self.skipped),
            "unit_count": sum(item.unit_count or 0 for item in self.items),
        }

    @property
    def risk(self) -> dict[str, object]:
        return {}


def _is_output_or_hidden(part: str) -> bool:
    return part.startswith(".") or part.endswith("_翻译输出") or is_generated_output_dir_name(part)


def _is_office_lock_file(filename: str) -> bool:
    # Office 打开文件时在旁边放一个 165 字节的「~$原名」，扩展名和原文件一样。
    # 当成 .ppt 去转换，PowerPoint 会对着它卡上两分钟。
    return filename.startswith("~$")


def list_files(root: Path, extensions: tuple[str, ...]) -> list[tuple[Path, str]]:
    """``(path, relative_path)`` of every file under ``root`` with one of ``extensions``.

    Earlier translation output folders and hidden folders are left out, so a
    second run never picks up the first run's results; so are the ``~$`` lock
    files Office keeps next to an open document.
    """
    root = Path(root)
    wanted = {f".{suffix}" for suffix in extensions}
    if root.is_file():
        keep = root.suffix.lower() in wanted and not _is_office_lock_file(root.name)
        return [(root, root.name)] if keep else []
    if not root.is_dir():
        return []
    found: list[tuple[Path, str]] = []
    for directory, subdirectories, filenames in os.walk(root):
        subdirectories[:] = sorted(name for name in subdirectories if not _is_output_or_hidden(name))
        for filename in sorted(filenames):
            path = Path(directory) / filename
            if (
                filename.startswith(".")
                or _is_office_lock_file(filename)
                or path.suffix.lower() not in wanted
                or is_translation_output(path)
            ):
                continue
            found.append((path, str(path.relative_to(root))))
    return found


def _size_kb(path: Path) -> float:
    try:
        return round(path.stat().st_size / 1024, 1)
    except OSError:
        return 0.0


class AdapterSurface(Surface):
    """The page of one format adapter; every field comes from its manifest."""

    builtin = False
    page_key = EXTENSION_PAGE_KEY
    target_lang_setting = "per_surface"
    uses_translation_memory = True
    domain_preset_in_snapshot = True
    phase_names = (PHASE_READ, PHASE_TRANSLATE, PHASE_WRITE)
    phase_weights = (10, 80, 10)
    # Pauses between files: the file in progress finishes first.
    can_pause = True
    pause_mode = "immediate"
    can_resume = True

    def __init__(self, manifest: AdapterManifest, host: AdapterHost, *, origin: AdapterOrigin = "bundled") -> None:
        self.manifest = manifest
        self.host = host
        self.origin = origin
        self.key = manifest.key
        self.label = f"{manifest.label['en']} translation"
        self.display_label = dict(manifest.label)
        self.file_noun = dict(manifest.file_noun)
        self.file_noun_one = dict(manifest.file_noun_one)
        self.icon = manifest.icon
        self.file_extensions = suffixes(manifest.extensions)
        self.output_bilingual = manifest.capabilities.bilingual
        self.output_translation_only = manifest.capabilities.translation_only
        self.default_prompt = manifest.prompt
        # 侧栏默认显示和默认位置只认随应用提供的类型；装进来的扩展写了也不算（装上时本来就打开了）。
        self.visible_by_default = origin == "bundled" and manifest.visible_by_default
        self.sidebar_after = manifest.sidebar_after if origin == "bundled" else ""
        both = self.output_bilingual and self.output_translation_only
        self.options = ((BILINGUAL_OPTION,) if both else ()) + tuple(
            OptionDef(
                option.key,
                dict(option.label),
                default=option.default,
                help=dict(option.help),
                kind=option.kind,
                choices=tuple(ChoiceDef(choice.value, dict(choice.label)) for choice in option.choices),
                minimum=option.min,
                maximum=option.max,
                units=tuple(ChoiceDef(unit.value, dict(unit.label)) for unit in option.units),
                unit=option.unit,
                show_when={key: tuple(values) for key, values in option.show_when.items()},
            )
            for option in manifest.options
        )

    # ── descriptor ───────────────────────────────────────────────────────

    def describe(self) -> dict[str, Any]:
        descriptor = super().describe()
        descriptor["description"] = dict(self.manifest.description)
        if self.manifest.prompt:
            # 「翻译参数」里这个类型的内置规则默认值；没有时界面显示通用的那份。
            descriptor["prompt"] = self.manifest.prompt
        # 侧栏：没在「扩展」页拨过时是否显示、默认顺序里紧跟哪个类型（界面 surface-descriptors.ts）。
        descriptor["visible_by_default"] = self.visible_by_default
        descriptor["sidebar_after"] = self.sidebar_after
        descriptor["adapter"] = {
            "id": self.manifest.id,
            "version": self.manifest.version,
            "origin": self.origin,
            "license": self.manifest.license,
            "repo": self.manifest.repo,
        }
        return descriptor

    def resolve_options(self, settings: AppSettings | None, options: TaskOptions | None) -> dict[str, bool | int | float | str]:
        """Option values for a task: descriptor default ← saved on the page ← the request."""
        saved = dict(extension_settings(settings, self.key).options) if settings is not None else {}
        requested = dict((options.options if options is not None else None) or {})
        resolved: dict[str, bool | int | float | str] = {}
        for option in self.options:
            value: Any = option.default
            if option.key in saved:
                value = saved[option.key]
            if option.key in requested:
                value = requested[option.key]
            resolved[option.key] = option.coerce(value)
        return resolved

    # ── scan ─────────────────────────────────────────────────────────────

    def _items(self, root: Path) -> list[AdapterFileItem]:
        return [
            AdapterFileItem(
                path=path,
                name=path.name,
                size_kb=_size_kb(path),
                relative_path=relative,
                format=path.suffix.lower().lstrip("."),
            )
            for path, relative in list_files(root, self.file_extensions)
        ]

    def scan(
        self,
        root: Path,
        options: TaskOptions,
        *,
        selected_paths: set[str] | None = None,
    ) -> list[Any]:
        # Starting a task only lists the files; the runner reads each one.
        return list(self._items(root))

    def scan_sources(self, root: Path, request: Any, budget: ScanBudget | None = None) -> AdapterScanResult:
        result = AdapterScanResult(root=Path(root))
        options = self._scan_options(request)
        if budget is not None:
            budget.options_key = self._options_key(options)
        for item in self._items(root):
            try:
                if budget is None:
                    scanned = self.host.scan(item.path, options)
                else:
                    scanned = budget.remembered(item.path)
                    if scanned is None:
                        if not budget.allows(item.path) or item.path.suffix.lower() in self._scan_later():
                            # 「统计中」：界面随后逐个统计（/api/sources/inspect）。
                            item.counts_pending = True
                            result.items.append(item)
                            continue
                        scanned = budget.count(item.path, lambda path=item.path: self.host.scan(path, options))
            except AdapterError as exc:
                logger.warning(f"[{self.key}] 无法读取 {item.name}：{exc}")
                result.skipped.append(
                    AdapterSkippedItem(
                        path=item.path,
                        name=item.name,
                        relative_path=item.relative_path,
                        reason=user_facing_reason(exc, fallback="无法读取此文件。"),
                        format=item.format,
                    )
                )
                continue
            item.unit_count = scanned.unit_count
            item.warnings = list(scanned.warnings)
            result.items.append(item)
        return result

    def _scan_options(self, request: Any) -> dict[str, Any]:
        # 扫描也带上页面存的开关和目标语言：开关会改变要翻的内容（关掉备注就不数备注）。
        settings = load_settings()
        refuse_unread_settings(settings)
        target_lang = str(getattr(request, "target_language", "") or "") or extension_settings(settings, self.key).target_lang
        return {**self.resolve_options(settings, None), TARGET_LANG_OPTION_KEY: target_lang}

    def _options_key(self, options: dict[str, Any]) -> tuple[Any, ...]:
        # 记住的条数随开关和目标语言变；适配器换了版本也要重数。
        return (self.manifest.version, tuple(sorted((key, str(value)) for key, value in options.items())))

    def inspect_source(self, path: Path, request: Any) -> AdapterScanResult:
        result = self.scan_sources(path, request, None)
        if result.items:
            item = result.items[0]
            budget = self.scan_budget()
            if budget is not None:
                budget.options_key = self._options_key(self._scan_options(request))
                budget.remember(path, ScanItem(unit_count=item.unit_count or 0, warnings=list(item.warnings)))
        return result

    def scan_budget(self, *, list_only: bool = False) -> ScanBudget | None:
        return ScanBudget(
            kind=self.key,
            max_cost=ADAPTER_SCAN_MAX_BYTES,
            time_budget=0.0 if list_only else DEFAULT_TIME_BUDGET_SECONDS,
        )

    def _scan_later(self) -> frozenset[str]:
        # 只有随应用发布的适配器（同一进程里）能声明；装上的第三方类型都按大小判断。
        if not isinstance(self.host, InProcessAdapterHost):
            return frozenset()
        try:
            return self.host.scan_later_extensions()
        except AdapterError:
            return frozenset()

    # ── task start ───────────────────────────────────────────────────────

    def validate_preflight(self, *, files: list[Any], settings: AppSettings, options: TaskOptions) -> None:
        if not files:
            raise TaskInputError(f"没有可翻译的{self.file_noun.get('zh', '文件')}。")
        require_target_lang(settings.target_lang, self.display_label.get("zh", self.key))
        require_translation_model(settings)

    def snapshot(self, *, settings: AppSettings, files: list[Any], options: TaskOptions) -> dict[str, object]:
        return {
            "selected_file_count": len(files),
            # The label stays readable in the task center after the type is uninstalled.
            "adapter": {
                "id": self.manifest.id,
                "version": self.manifest.version,
                "origin": self.origin,
                "label": dict(self.manifest.label),
            },
            "options": self.resolve_options(settings, options),
            "target_lang_display": get_target_lang_display(settings.target_lang),
        }

    def fingerprint_extras(self, *, files: list[Any], options: TaskOptions) -> dict[str, object]:
        identities = []
        for item in files:
            path = Path(getattr(item, "path", ""))
            try:
                stat = path.stat()
                identities.append([str(path.resolve()), stat.st_size, stat.st_mtime_ns])
            except OSError:
                identities.append([str(path), None, None])
        return {"files": identities, "options": dict(options.options or {})}

    def owner_label(self, snapshot: dict[str, object]) -> str:
        return f"{self.label} → {get_target_lang_display(str(snapshot.get('target_lang') or ''))}"

    def write_bilingual(self, options: dict[str, Any]) -> bool:
        """Write source + translation: the 双语对照 switch, or the only output the adapter has."""
        if self.output_bilingual and self.output_translation_only:
            return bool(options.get(BILINGUAL_OPTION_KEY, False))
        return self.output_bilingual

    def build_runner(self, request: RunnerRequest) -> Runner:
        settings = request.settings
        options = self.resolve_options(settings, request.options)
        # 引擎、提示词、分批请求和记忆库的接线与 CAD、PDF 原位替换共用；速率与重试按
        # 文本翻译模型的吞吐量取（core/surface_rate.py extension_rate）。
        service = TextTranslationService(
            settings,
            surface_key=self.key,
            rate_surface=self.key,
            target_lang=settings.target_lang,
            source_lang=request.source_lang,
            connection_ids=tuple(request.connection_chains.get("translation") or ()),
            api_scheduler=request.api_schedulers.get("translation"),
            marked_in="review_list",
            default_prompt=self.default_prompt,
        )
        saved = extension_settings(settings, self.key)
        custom_output_dir = saved.custom_output_dir.strip() if saved.use_custom_output_dir else ""
        output_resolution = bilingual_writer.resolve_output_directory(
            request.source_root,
            custom_output_dir=custom_output_dir or None,
            output_mode=saved.output_mode,
            batch_output_dir=request.options.batch_output_dir,
        )
        from core.adapter_runner import AdapterTaskRunner  # 用到时再加载（工作包 1.9）

        runner = AdapterTaskRunner(
            request.files,
            host=self.host,
            service=service,
            source_root=request.source_root,
            output_dir=output_resolution.output_dir,
            target_lang=settings.target_lang,
            source_lang=request.source_lang,
            bilingual=self.write_bilingual(options),
            options=options,
            key_overrides=request.key_overrides,
            label=self.display_label.get("zh", self.key),
            translation_parameters={
                "adapter": self.key,
                "options": options,
            },
            output_mode=saved.output_mode,
            fallback_used=output_resolution.fallback_used,
            surface_key=self.key,
        )
        # 「继续上次翻译」：上次的输出文件夹，执行器据此找那次的续译记录（内部开关 resume_ledger）。
        if request.options.resume_output_dir:
            runner.resume_output_dir = request.options.resume_output_dir
        return runner


def register_bundled_adapters(directory: str | Path | None = None) -> list[str]:
    """Register every adapter under ``directory`` (default: the shipped ``adapters/``).

    Safe to call more than once: types already registered are kept.  A broken
    adapter is logged and skipped, never stops the app from starting.
    Returns the keys registered by this call.
    """
    root = BUNDLED_ADAPTERS_DIR if directory is None else Path(directory)
    found, problems = discover_adapters(root)
    for problem in problems:
        logger.warning(f"[扩展] 跳过随应用提供的适配器：{problem}")
    registered = {surface.key for surface in all_surfaces()}
    added: list[str] = []
    for adapter_dir, manifest in found:
        if manifest.key in registered:
            continue
        try:
            register_surface(AdapterSurface(manifest, InProcessAdapterHost(adapter_dir, manifest)))
        except ValueError as exc:
            logger.warning(f"[扩展] 无法注册 {manifest.key}：{exc}")
            continue
        registered.add(manifest.key)
        added.append(manifest.key)
    if added:
        logger.info(f"[扩展] 已注册随应用提供的翻译类型：{', '.join(added)}")
    return added


__all__ = [
    "BILINGUAL_OPTION",
    "AdapterFileItem",
    "AdapterScanResult",
    "AdapterSkippedItem",
    "AdapterSurface",
    "list_files",
    "register_bundled_adapters",
]
