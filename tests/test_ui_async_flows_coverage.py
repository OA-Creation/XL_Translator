"""界面异步流程的行为测试入口（CODE_AUDIT_2026-08-31.md 第 1323-1326 行三项缺口）。

审计留下的三条「预算内没查完」都要求造出前端故障才能验：

1. ``runPdfBatchRerun`` 单页重跑抛错后跳过 ``waitForRerunSlot``，直接发下一页；
2. ``watchTask`` 在事件流持续失败时跨轮无限重连（``streamTask`` 内部 7 次封顶只管一轮）；
3. ``saveBinaryDownload`` 把服务端 ``Content-Disposition`` 的 filename 原样当保存框默认名。

真跑一遍要起 sidecar、造后端 409/503 故障，代价远大于这几条断言本身；所以实际断言写在
``tests/ui_async_flows.mjs`` 里：它用 node 自带的类型擦除直接加载 ``ui/src`` 的 TypeScript，
给 Tauri IPC、原生保存框、``fetch`` 和定时器全部打桩，然后驱动真实函数、检查真实请求序列。
这里只负责在 pytest 里把它按场景跑一遍，让缺口条目能用 ``::`` 名字指认具体是哪一条。

node 版本要求：``module.registerHooks`` / ``module.stripTypeScriptTypes`` 是 node 22.15+
的能力（PR 检查固定 node 24）。本机 node 更旧时跳过，并给出原因。
"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tests" / "ui_async_flows.mjs"
# module.registerHooks 从 22.15.0 起才存在（stripTypeScriptTypes 更早些）。
MIN_NODE = (22, 15)


def _node() -> str | None:
    return shutil.which("node")


def _node_version(node: str) -> tuple[int, int]:
    result = subprocess.run([node, "--version"], capture_output=True, text=True, check=False)
    parts = result.stdout.strip().lstrip("v").split(".")
    try:
        return int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return 0, 0


def _run_scenario(name: str) -> None:
    node = _node()
    if node is None:
        raise unittest.SkipTest("未找到 node，无法运行 ui/src 的 TypeScript 行为测试")
    version = _node_version(node)
    if version < MIN_NODE:
        raise unittest.SkipTest(
            f"node {version[0]}.{version[1]} 太旧：加载钩子要 {MIN_NODE[0]}.{MIN_NODE[1]}+"
        )
    result = subprocess.run(
        [node, str(SCRIPT), name],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"{name} 失败：\n{result.stdout[-4000:]}\n{result.stderr[-2000:]}")


class SaveBinaryDownloadFilenameTests(unittest.TestCase):
    """③ 保存框默认名：用服务端 Content-Disposition 的 filename，缺失才退回兜底名。"""

    def test_server_filename_is_used_and_fallback_only_fills_the_gap(self) -> None:
        _run_scenario("save_binary_download_prefers_server_filename")


class PdfBatchRerunFailureTests(unittest.TestCase):
    """① 批量重跑：单页失败只弹 toast，不等槽位就发下一页（当前已知的缺口行为）。"""

    def test_failed_page_does_not_wait_for_the_rerun_slot(self) -> None:
        _run_scenario("batch_rerun_skips_the_slot_wait_after_a_failure")

    def test_running_page_retry_is_sent_once(self) -> None:
        _run_scenario("running_page_retry_is_sent_once")


class PdfPageGridTests(unittest.TestCase):
    """PDF 任务进行中的页码格子：要处理的页排最前、所有页都在、选中的页不乱跳。"""

    def test_problem_pages_come_first(self) -> None:
        _run_scenario("pdf_page_grid_puts_problem_pages_first")

    def test_page_images_follow_a_redraw_and_a_failed_download(self) -> None:
        _run_scenario("pdf_page_grid_refreshes_page_images")

    def test_finished_pdf_panel_survives_a_missing_last_snapshot(self) -> None:
        _run_scenario("finished_pdf_panel_survives_a_missing_last_snapshot")

    def test_review_marks_a_page_and_moves_on(self) -> None:
        _run_scenario("pdf_review_marks_pages_and_moves_on")

    def test_text_editor_opened_from_the_review_window_closes_on_navigation(self) -> None:
        _run_scenario("pdf_review_text_editor_closes_on_navigation")

    def test_pdf_done_page_reviews_in_place(self) -> None:
        _run_scenario("pdf_done_page_reviews_in_place")

    def test_rescan_keeps_only_the_ticked_files(self) -> None:
        _run_scenario("rescan_keeps_only_the_ticked_files")

    def test_pdf_review_redraws_with_corrections(self) -> None:
        _run_scenario("pdf_review_redraws_with_corrections")


class WatchTaskReconnectTests(unittest.TestCase):
    """② 任务事件流：单轮 7 次封顶之后，catch 里还会再开一轮，整场会话不封顶。"""

    def test_aborted_stream_never_retries(self) -> None:
        _run_scenario("aborted_stream_never_retries")

    def test_task_streams_share_one_connection(self) -> None:
        """三类任务一起跑时，事件只占一条连接，「停止」才发得出去。"""
        _run_scenario("task_streams_share_one_connection")

    def test_reopening_workspace_aborts_previous_stream(self) -> None:
        _run_scenario("reopening_workspace_aborts_previous_stream")

    def test_stream_failure_reconnects_across_rounds(self) -> None:
        _run_scenario("watch_task_reconnects_across_rounds_without_a_cap")


class RunningModelsSummaryTests(unittest.TestCase):
    """④ 顶栏「正在用的模型」：按用途汇总、去重，换了备用连接的标出来。"""

    def test_running_tasks_are_summed_up_by_use(self) -> None:
        _run_scenario("running_models_summary")


class UnreadableSettingsTests(unittest.TestCase):
    """⑥ 设置文件被占用时，界面不拿默认值画表单，也不会把没人改过的内容存回去。"""

    def test_nothing_is_saved_back(self) -> None:
        _run_scenario("unreadable_settings_are_never_saved_back")

    def test_every_translation_page_waits_for_the_settings(self) -> None:
        _run_scenario("translation_pages_wait_for_the_settings")

    def test_the_rule_editor_waits_for_its_choices(self) -> None:
        _run_scenario("rule_editor_waits_for_its_choices")

    def test_files_being_counted_stay_in_the_list(self) -> None:
        _run_scenario("busy_settings_keep_files_in_the_list")


class RuleEditorRetryTests(unittest.TestCase):
    """改规则第一次没存上，再点一次「保存」要真的存下。"""

    def test_second_save_keeps_the_edit(self) -> None:
        _run_scenario("rule_edit_survives_a_failed_save")


class CleanupTicksTests(unittest.TestCase):
    """「清理记录」：只清确认过的几项，风险大的四项不默认勾，没清成的逐项说明。"""

    def test_only_confirmed_kinds_are_cleared(self) -> None:
        _run_scenario("cleanup_ticks_clear_only_what_was_confirmed")


class DomainPresetTests(unittest.TestCase):
    """补充要求在设置里改过后，Excel / Word / CAD 页写的就是引擎会用的那条。"""

    def test_page_follows_the_settings(self) -> None:
        _run_scenario("domain_preset_follows_settings")


class ArchivedTasksTests(unittest.TestCase):
    """⑤ 任务中心能看到最近 200 条以外的旧任务，点开时取整条记录。"""

    def test_older_tasks_are_listed_and_opened(self) -> None:
        _run_scenario("task_center_shows_archived_tasks")

    def test_unreadable_archive_is_reported_and_clearing_forgets_everything(self) -> None:
        _run_scenario("archived_tasks_retry_and_clear")


class ReviewSummaryRetryTests(unittest.TestCase):
    """⑦ 复核摘要一时没读到时过会儿再读，「复核译文」「改文字」不会就此消失。"""

    def test_buttons_come_back_without_a_restart(self) -> None:
        _run_scenario("review_buttons_come_back_after_a_failed_summary")


class ReviewFineButtonTests(unittest.TestCase):
    """⑧ 「复核译文」里打了字直接点「没问题」，字要存下，不能记成「没问题」。"""

    def test_typed_text_is_saved_instead_of_marking_fine(self) -> None:
        _run_scenario("review_fine_button_saves_typed_text")

    def test_typed_text_survives_redraws_failed_saves_and_quitting(self) -> None:
        _run_scenario("review_typed_text_is_never_dropped")

    def test_a_term_is_remembered_for_this_project_only(self) -> None:
        _run_scenario("review_term_is_kept_for_this_project_only")

    def test_one_changed_word_is_not_paired_with_the_whole_source(self) -> None:
        _run_scenario("review_short_source_asks_for_the_word")


if __name__ == "__main__":
    unittest.main(verbosity=2)
