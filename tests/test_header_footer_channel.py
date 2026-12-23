"""页眉页脚专用通道：整行只增不改，已有译名一个字都不许动。"""

from core.header_footer_channel import (
    RESOLUTION_MODEL_APPEND,
    RESOLUTION_MODEL_REPLACE,
    RESOLUTION_TM_FRAGMENT,
    RESOLUTION_TM_LINE,
    RESOLUTION_UNRESOLVED,
    build_header_footer_payload,
    build_header_footer_prompt,
    compose_replacement,
    line_has_foreign_content,
    parse_header_footer_response,
    resolve_header_footer_lines,
    source_fragments,
    verify_insert_only,
)
from core.translation_protocol import REPLACE_TRANSLATION_PREFIX

# 页眉样例（自编）：中文项目名 + 它的法文法定译名（挤在一起没有空格）+ 一长串
# 排版空格 + 还没翻的中文文档名。这一整套逻辑就是为这种行写的。
MIXED_HEADER = (
    "晨星园示范区储能项目总包一标段PROJETABCPILESDÉMONSTRATION(Lot1)"
    "                  外墙清洗保养施工方案"
)
ADDED_TITLE = "Plan de nettoyage des façades du site"


def test_only_mixed_lines_enter_the_channel():
    assert line_has_foreign_content(MIXED_HEADER, source_lang="zh") is True
    assert line_has_foreign_content("某某工程抢工方案", source_lang="zh") is False
    assert line_has_foreign_content("", source_lang="zh") is False
    # 源语言不是中文时不接管：拉丁字母两边都在用，分不出哪截是「已有译文」。
    assert line_has_foreign_content(MIXED_HEADER, source_lang="fr") is False


def test_source_fragments_do_not_swallow_the_existing_translation():
    assert source_fragments(MIXED_HEADER, source_lang="zh") == [
        "晨星园示范区储能项目总包一标段",
        "外墙清洗保养施工方案",
    ]


def test_accepts_translation_appended_at_the_end():
    ok, reason = verify_insert_only(MIXED_HEADER, f"{MIXED_HEADER} {ADDED_TITLE}")
    assert ok is True
    assert reason == ""


def test_rejects_any_rewrite_of_the_existing_legal_name():
    rewritten = (
        "晨星园示范区储能项目总包一标段 PROJET ABC PILES DÉMONSTRATION (Lot 1) "
        "外墙清洗保养施工方案 " + ADDED_TITLE
    )
    ok, reason = verify_insert_only(MIXED_HEADER, rewritten)
    assert ok is False
    assert "PROJETABCPILESDÉMONSTRATION(Lot1)" in reason


def test_rejects_dropped_content_and_newlines_and_runaway_growth():
    assert verify_insert_only(MIXED_HEADER, "外墙清洗保养施工方案 " + ADDED_TITLE)[0] is False
    assert verify_insert_only(MIXED_HEADER, f"{MIXED_HEADER}\n{ADDED_TITLE}")[0] is False
    assert verify_insert_only(MIXED_HEADER, "")[0] is False
    runaway = MIXED_HEADER + " " + ADDED_TITLE * 20
    assert verify_insert_only(MIXED_HEADER, runaway)[0] is False


def test_composition_restores_the_original_layout_spacing():
    # 模型把那串排版空格压成了一个——成品必须按原行的空格重建，否则页眉会跑位。
    collapsed = (
        "晨星园示范区储能项目总包一标段PROJETABCPILESDÉMONSTRATION(Lot1) "
        f"外墙清洗保养施工方案 {ADDED_TITLE}"
    )
    composed, reason = compose_replacement(MIXED_HEADER, collapsed)
    assert reason == ""
    assert composed == f"{MIXED_HEADER} {ADDED_TITLE}"
    assert MIXED_HEADER in composed


def test_composition_inserts_without_gluing_words_together():
    glued = MIXED_HEADER + ADDED_TITLE
    composed, reason = compose_replacement(MIXED_HEADER, glued)
    assert reason == ""
    assert composed == f"{MIXED_HEADER} {ADDED_TITLE}"


def test_composition_keeps_a_middle_insertion_in_place():
    original = "某某工程 PROJET XX 施工方案"
    produced = "某某工程 Ouvrage XX PROJET XX 施工方案 Plan"
    composed, reason = compose_replacement(original, produced)
    assert reason == ""
    assert composed == "某某工程 Ouvrage XX PROJET XX 施工方案 Plan"


def test_parse_response_never_guesses_by_position():
    raw = '[{"id":1,"line":"B","added":"b"},{"id":0,"line":"A","added":"a"}]'
    assert parse_header_footer_response(raw, 2) == [("A", "a"), ("B", "b")]
    # 缺项、越界、脏数据一律留空，交给上层退回原样，绝不错位。
    assert parse_header_footer_response('[{"id":5,"line":"X"}]', 2) == [("", ""), ("", "")]
    assert parse_header_footer_response("not json", 2) == [("", ""), ("", "")]
    assert parse_header_footer_response('{"id":0}', 1) == [("", "")]


def test_tm_hit_on_the_whole_line_skips_the_model():
    calls: list[list[str]] = []

    outcome = resolve_header_footer_lines(
        [MIXED_HEADER],
        source_lang="zh",
        target_lang="fr",
        tm_lookup=lambda probes: {MIXED_HEADER: ADDED_TITLE},
        ask_model=lambda batch: calls.append(batch) or [],
    )
    assert calls == []
    assert outcome.model_line_count == 0
    assert outcome.resolutions[0].resolution == RESOLUTION_TM_LINE
    # 整行命中走追加，不带整体替换标记——追加不会动原行一个字。
    assert outcome.translations == {MIXED_HEADER: ADDED_TITLE}


def test_tm_hit_on_the_single_residual_fragment_skips_the_model():
    outcome = resolve_header_footer_lines(
        ["PROJET ABC PILES DÉMONSTRATION 外墙清洗保养施工方案"],
        source_lang="zh",
        target_lang="fr",
        tm_lookup=lambda probes: {"外墙清洗保养施工方案": ADDED_TITLE},
        ask_model=None,
    )
    assert outcome.resolutions[0].resolution == RESOLUTION_TM_FRAGMENT
    assert outcome.resolutions[0].translation == ADDED_TITLE


def test_two_residual_fragments_go_to_the_model_instead_of_guessing():
    # 两处中文残片时程序无从判断译名该接在哪一处，硬拼会接错位置。
    outcome = resolve_header_footer_lines(
        [MIXED_HEADER],
        source_lang="zh",
        target_lang="fr",
        tm_lookup=lambda probes: {"外墙清洗保养施工方案": ADDED_TITLE},
        ask_model=lambda batch: [(f"{batch[0]} {ADDED_TITLE}", ADDED_TITLE)],
    )
    assert outcome.model_line_count == 1
    assert outcome.resolutions[0].resolution == RESOLUTION_MODEL_REPLACE


def test_model_answer_becomes_a_replace_marked_translation():
    outcome = resolve_header_footer_lines(
        [MIXED_HEADER],
        source_lang="zh",
        target_lang="fr",
        tm_lookup=None,
        ask_model=lambda batch: [(f"{batch[0]} {ADDED_TITLE}", ADDED_TITLE)],
    )
    value = outcome.translations[MIXED_HEADER]
    assert value.startswith(REPLACE_TRANSLATION_PREFIX)
    assert value.endswith(f"{MIXED_HEADER} {ADDED_TITLE}")


def test_failed_verification_falls_back_to_appending_the_new_text():
    rewritten = (
        "晨星园示范区储能项目总包一标段 PROJET ABC PILES DÉMONSTRATION (Lot 1) "
        f"外墙清洗保养施工方案 {ADDED_TITLE}"
    )
    outcome = resolve_header_footer_lines(
        [MIXED_HEADER],
        source_lang="zh",
        target_lang="fr",
        tm_lookup=None,
        ask_model=lambda batch: [(rewritten, ADDED_TITLE)],
    )
    resolution = outcome.resolutions[0]
    assert resolution.resolution == RESOLUTION_MODEL_APPEND
    assert resolution.replace_line is False
    assert resolution.translation == ADDED_TITLE
    assert resolution.reject_reason
    assert outcome.rejected == [resolution]


def test_unusable_answer_leaves_the_line_untouched():
    outcome = resolve_header_footer_lines(
        [MIXED_HEADER],
        source_lang="zh",
        target_lang="fr",
        tm_lookup=None,
        ask_model=lambda batch: [("完全另一行内容", "")],
    )
    resolution = outcome.resolutions[0]
    assert resolution.resolution == RESOLUTION_UNRESOLVED
    assert resolution.translation == ""
    assert outcome.translations == {}


def test_model_failure_does_not_lose_lines():
    def boom(batch):
        raise RuntimeError("接口抖了")

    outcome = resolve_header_footer_lines(
        [MIXED_HEADER],
        source_lang="zh",
        target_lang="fr",
        tm_lookup=None,
        ask_model=boom,
    )
    assert len(outcome.resolutions) == 1
    assert outcome.translations == {}


def test_broken_tm_lookup_does_not_block_the_channel():
    def boom(probes):
        raise RuntimeError("记忆库坏了")

    outcome = resolve_header_footer_lines(
        [MIXED_HEADER],
        source_lang="zh",
        target_lang="fr",
        tm_lookup=boom,
        ask_model=lambda batch: [(f"{batch[0]} {ADDED_TITLE}", ADDED_TITLE)],
    )
    assert outcome.resolutions[0].resolution == RESOLUTION_MODEL_REPLACE


def test_line_already_fully_translated_writes_nothing():
    outcome = resolve_header_footer_lines(
        [MIXED_HEADER],
        source_lang="zh",
        target_lang="fr",
        tm_lookup=None,
        ask_model=lambda batch: [(batch[0], "")],
    )
    assert outcome.translations == {}
    assert outcome.resolutions[0].resolution == RESOLUTION_UNRESOLVED


def test_batching_splits_long_input():
    seen: list[int] = []

    def ask(batch):
        seen.append(len(batch))
        return [(f"{line} {ADDED_TITLE}", ADDED_TITLE) for line in batch]

    lines = [f"第{index}节页眉 PROJET {index}" for index in range(5)]
    resolve_header_footer_lines(
        lines,
        source_lang="zh",
        target_lang="fr",
        tm_lookup=None,
        ask_model=ask,
        batch_size=2,
    )
    assert seen == [2, 2, 1]


def test_prompt_and_payload_carry_the_hard_rules():
    prompt = build_header_footer_prompt(
        source_lang="zh",
        target_lang="fr",
        extra_instructions="建筑工程领域用词。",
    )
    assert "一个字符都不许改" in prompt
    assert "不属于源语言" in prompt
    assert "建筑工程领域用词。" in prompt
    payload = build_header_footer_payload([MIXED_HEADER])
    assert '"id": 0' in payload
    assert MIXED_HEADER in payload
