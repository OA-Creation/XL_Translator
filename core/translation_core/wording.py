"""统一翻译核心用到的文字：复核原因、提示语。只放数据，不放判断（细则 10.7 末尾第三件小事）。

旧的扩展格式执行器（``core/adapter_runner.py``）从这里取同样的文字，新旧两条流程写进
需复核清单的原因一字不差。
"""

from __future__ import annotations

from core.key_info_check import REVIEW_PROBLEM as KEY_INFO_PROBLEM

#: 需复核清单的文件名（放在任务输出目录里）。
REVIEW_LIST_NAME = "需复核清单.txt"
#: How many review entries the task result carries; the list file has them all.
REVIEW_ITEMS_IN_RESULT = 200

#: 复核原因（写进需复核清单和台账证据链）。
REASON_UNTRANSLATED = "未获得译文"
#: 结果报告里「复查后采用」这一类的类型名（界面按它显示，见 ui/src/views/tasks.ts）。
REVIEW_ACCEPTED_TYPE = "model_review_accepted"
#: 规则没过、模型复查也没确认（core/translation_review）：保留原文。
REASON_CHECK_FAILED = "译文未通过自动检查，复查也未确认，已保留原文"
#: 重译几轮复查仍没通过，写入的是最后一版译文（后面接复查意见和修改建议）
REASON_REVIEW_DRAFT = "复查未通过，已写入最后一版译文"
REASON_RESIDUAL = "译文中仍有原文"
#: 图纸里的数和原文对不上，译文照样写进图纸。
REASON_NUMBER = "译文中的数字与原文不一致"
#: 译文明显不是目标语言、带着提示重译一次后还不是的（R6.10，core.cad_layout_units.wrong_target_language）。
REASON_WRONG_LANGUAGE = "译文不是目标语言（重译一次后仍是别的语言）"
#: 整句译成了别的语言（R6.11–R6.13）：重译成功的也标需复核，单独重译一句看不到前后文，偶尔会译错意思。
PROBLEM_LANGUAGE_RETRIED = "已自动重译，请核对意思"
REASON_LANGUAGE_RETRIED = "第一次译成了别的语言，已自动重译"
PROBLEM_LANGUAGE_FAILED = "译文不是目标语言"
REASON_LANGUAGE_FAILED = "译文不是目标语言，未获得通过检查的新译文"
REASON_PROTECTED = "译文未原样保留代码或链接等内容，已保留原文"
REASON_TERM = "未采用设定译法"
REASON_KEY_INFO = KEY_INFO_PROBLEM
REASON_QA = "数字、单位、括号或条款编号需核对"
# 仅译文模式下夹杂多种语言的内容（与 Excel、Word 同一套判据）。
REASON_MIXED_KEPT = "已含两种语言的内容未能翻成目标语言"
REASON_MIXED_LEFTOVER = "译文中仍夹带未翻译的外文"
REASON_MIXED_NOISE = "原文疑似夹杂错误外文"
REASON_MIXED_UNCERTAIN = "夹杂多种语言的内容未能确认"

#: 受保护片段的标记写法和给模型的说明（R4.4）。
PROTECT_HINT = "形如 ⟦1⟧ 的标记代表不需要翻译的内容，必须原样保留在译文中对应的位置。"

# 一个文件内各步的占比（读取 / 翻译 / 写回），整批进度按文件累加，不随文件回退。
EXTRACT_SHARE = 0.1
TRANSLATE_SHARE = 0.8
PROGRESS_SCALE = 10000

STAGE_READ = "读取文件"
STAGE_TRANSLATE = "翻译"
STAGE_WRITE = "生成文件"
