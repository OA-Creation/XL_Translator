"""修改记录写到一半断了（断电、进程被杀）：不影响以后更新译文，也不连累新记的。"""

from __future__ import annotations

from unittest.mock import patch

from core.review_edit import history
from tests.app_data_isolation import IsolatedAppDataTestCase


class BrokenHistoryTests(IsolatedAppDataTestCase):
    def _append(self, edited: str) -> int:
        return history.append([{"source": "原文", "model": "译文", "edited": edited}], surface="pdf", target_lang="fr")

    def test_half_a_character_at_the_end_only_costs_that_line(self) -> None:
        self._append("第一条")
        path = history.history_path()
        path.write_bytes(path.read_bytes() + '{"edited": "半'.encode()[:-1])

        self.assertEqual(self._append("第二条"), 1)
        self.assertEqual([row["edited"] for row in history.read_all()], ["第一条", "第二条"])

        with patch.object(history, "MAX_LINES", 2):  # 剪短时同样读得过去
            self.assertEqual(self._append("第三条"), 1)
        self.assertEqual([row["edited"] for row in history.read_all()], ["第二条", "第三条"])
