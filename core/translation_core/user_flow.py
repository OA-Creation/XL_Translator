"""设置「翻译流程」表：给用户看的「一份文件翻译时经过哪些步骤、各格式有没有这一步」（整体审查 12-05 第 12 条）。

表按登记表（``registry.REGISTRY``）生成，跟着内部开关当前的值走：开关批测后改成默认开，表自动跟着变。

- 每一行写给用户看的一句话（中、英、法），``ids`` 列出这一行包含的登记工序。某一列有没有这一步：
  那种走法（按文件、整个任务、每页、每张图纸）里有这些编号的规则、条件满足（开关开着、格式对得上）就打勾；
  有限定的格子用 conditions 补充说明，仅译文模式另有默认说明。
- 骨架步骤（S 编号）和格式自己在执行器里做的工序（不在登记表里，例如 Word 的段内格式、Excel 的跳过目标语言）
  写在 ``static`` 里，只在登记表对那一列一条都没有时才用。
- 登记表里的每道工序都必须出现在某一行的 ``ids`` 里，或者写进 :data:`HIDDEN` 并说明为什么不给用户看
  （``tests/test_translation_flow_table.py`` 盯着）。以后登记新工序，同一个 PR 在这里加说明。

列：Excel、Word、PPT/文本/字幕（以及装的扩展，按文件走）、CAD、PDF 图纸页（原位替换，每页走）、
PDF 文字页（段落重排组件，段落走「按文件」的统一核心）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from core.internal_switches import FILE_ADAPTER_BLOCKS, is_enabled
from core.translation_core.hooks import DedupScope
from core.translation_core.registry import REGISTRY, Rule
from translator_adapter import MODE_TRANSLATION_ONLY
from translator_adapter.labels import HEADER_FOOTER, TABLE_CELL

ColumnKey = Literal["excel", "word", "file", "cad", "pdf_page", "pdf_text"]
COLUMN_KEYS: tuple[ColumnKey, ...] = ("excel", "word", "file", "cad", "pdf_page", "pdf_text")


@dataclass(frozen=True)
class Text3:
    zh: str
    en: str
    fr: str

    def as_dict(self) -> dict[str, str]:
        return {"zh": self.zh, "en": self.en, "fr": self.fr}


YES = True
NO = False
#: 一格：True 有、False 没有、Text3 有但做法不同（写在格子里）。
Cell = bool | Text3


@dataclass(frozen=True)
class Column:
    key: ColumnKey
    label: Text3
    #: 这一列走哪种走法；None 表示不走统一核心（只看 static）。
    scope: DedupScope | None
    #: 整个任务去重那一段里区分格式用（``When.formats``）。
    fmt: str = ""
    #: 这种格式的翻译单元会带哪些标签（按标签写条件的规则只对有这些标签的格式算数）。None 表示不限。
    labels: frozenset[str] | None = None


COLUMNS: tuple[Column, ...] = (
    Column("excel", Text3("Excel", "Excel", "Excel"), DedupScope.TASK, "excel", frozenset()),
    Column("word", Text3("Word", "Word", "Word"), DedupScope.TASK, "word", frozenset({HEADER_FOOTER, TABLE_CELL})),
    Column("file", Text3("PPT、文本、字幕", "PowerPoint, text, subtitles", "PowerPoint, texte, sous-titres"), DedupScope.FILE),
    Column("cad", Text3("CAD", "CAD", "CAO"), DedupScope.DRAWING),
    Column("pdf_page", Text3("PDF 图纸页", "PDF drawing pages", "PDF : pages de plans"), DedupScope.PAGE),
    # 段落重排的页：段落交给「按文件」的统一核心（core/pdf_reflow_core.py），页面检查、退到转 Word 在格式那边。
    Column("pdf_text", Text3("PDF 文字页", "PDF text pages", "PDF : pages de texte"), DedupScope.FILE),
)

_ONLY_TRANSLATION = Text3("仅译文时", "Translation only", "Traduction seule")


@dataclass(frozen=True)
class Step:
    name: Text3
    #: 这一行包含的登记工序编号。
    ids: tuple[str, ...] = ()
    #: 登记表对那一列一条都没有时用的格子（骨架步骤、格式在执行器里自己做的）。没写的列算「没有」。
    static: dict[str, Cell] = field(default_factory=dict)
    #: 只在登记规则生效时显示，不能盖过关闭的开关。
    conditions: dict[str, Text3] = field(default_factory=dict)


@dataclass(frozen=True)
class Stage:
    title: Text3
    desc: Text3
    steps: tuple[Step, ...]


def _all(value: Cell, **override: Cell) -> dict[str, Cell]:
    cells: dict[str, Cell] = {key: value for key in COLUMN_KEYS}
    cells.update(override)
    return cells


def _four(value: Cell = YES, **override: Cell) -> dict[str, Cell]:
    """Excel、Word、按文件、CAD 四列一样，两列 PDF 没有。"""
    return _all(value, pdf_page=NO, pdf_text=NO, **override)


T = Text3
_AUTO_SOURCE = T("自动识别原文时", "Auto-detect source", "Détection automatique de la langue source")
_CHAT_ONLY = T("仅译文且支持对话", "Translation only with chat", "Traduction seule avec dialogue")

STAGES: tuple[Stage, ...] = (
    Stage(
        T("读取文件", "Read the file", "Lecture du fichier"),
        T("读出要翻译的文字，先排除不需要翻译的内容。",
          "Read the text to translate and leave out what needs no translation.",
          "Lire le texte à traduire et écarter ce qui n'a pas besoin d'être traduit."),
        (
            Step(T("先转换旧版 Office 文件，DWG 经 DXF 中转",
                   "Convert legacy Office files first and process DWG via DXF",
                   "Convertir les anciens fichiers Office et traiter les DWG via DXF"),
                 static=_four(file=T("旧版 PPT", "Legacy PowerPoint", "Anciens PowerPoint"))),  # S3
            Step(T("自动识别原文语言", "Detect the source language automatically", "Détecter automatiquement la langue source"),
                 static=_all(YES)),  # S5
            Step(T("跳过数字、型号代码、标准号、网址等不需要翻译的内容",
                   "Skip numbers, model codes, standard numbers, web addresses and other text that needs no translation",
                   "Ignorer les nombres, références, numéros de norme, adresses web et autres textes à ne pas traduire"),
                 ids=("R1.1",), static=_all(YES, pdf_text=NO)),  # Excel、Word、CAD、PDF 图纸页在格式那边判断
            Step(T("跳过已经是目标语言的内容", "Skip text already in the target language", "Ignorer le texte déjà dans la langue cible"),
                 ids=("R1.2",), static={"excel": YES, "word": YES, "cad": YES, "pdf_page": YES}),
            Step(T("双语图纸旁边已有目标语言对照的不再重复翻译，拿不准的请模型核对",
                   "On bilingual drawings, skip text that already has a target-language translation beside it; ask the model when unsure",
                   "Sur les plans bilingues, ignorer le texte déjà accompagné de sa traduction dans la langue cible ; demander au modèle en cas de doute"),
                 ids=("R1.16",),
                 conditions={"cad": T("原文在上或译文在上", "Source on top or Translation on top",
                                      "Original au-dessus ou Traduction au-dessus")}),
            Step(T("复用相同句子的译文",
                   "Reuse translations of identical sentences",
                   "Réutiliser la traduction des phrases identiques"),
                 static=_all(T("整批文件", "Whole batch", "Tout le lot"),
                             file=T("整批通过检查的定稿", "Final translations that passed checks across the batch",
                                    "Traductions du lot ayant passé les contrôles"),
                             cad=T("单张图纸内", "Within a drawing", "Dans un plan"),
                             pdf_page=T("单页内", "Within a page", "Dans une page"),
                             pdf_text=T("同一批提取的段落", "Across paragraphs extracted together",
                                        "Entre paragraphes extraits ensemble"))),  # S4
            Step(T("记忆库中已有的整句直接采用", "Reuse whole sentences already in the translation memory",
                   "Reprendre les phrases déjà présentes dans la mémoire de traduction"),
                 static=_all(YES, cad=T("请模型确认语种前查库", "Look up before asking the model to confirm the language",
                                        "Recherche avant confirmation de la langue par le modèle"))),  # S7
            Step(T("中文夹杂西文且译成非中文时，符合条件的内容单独翻译，不查记忆库",
                   "For non-Chinese targets, translate eligible Chinese text mixed with Latin script separately, bypassing memory",
                   "Vers une langue autre que le chinois, traduire à part les passages chinois mêlés de texte latin qui remplissent les critères, sans consulter la mémoire"),
                 ids=("R1.4",), conditions={"file": _CHAT_ONLY, "pdf_text": _CHAT_ONLY}),
        ),
    ),
    Stage(
        T("准备上下文", "Prepare the context", "Préparation du contexte"),
        T("把有助于译准的信息随每批内容一起发给模型。",
          "Send information that helps accuracy along with each batch.",
          "Envoyer avec chaque lot les informations qui aident à bien traduire."),
        (
            Step(T("开启「自动识别场景」时，抽样生成文档说明",
                   "With “Auto-detect” on, describe the document from a sample",
                   "Avec « Détection automatique », décrire le document à partir d’un échantillon"),
                 static=_all(T("整批文件", "Whole batch", "Tout le lot"),
                             file=T("按文件", "Per file", "Par fichier"),
                             cad=T("按图纸", "Per drawing", "Par plan"),
                             pdf_text=T("按文件或同次提取的段落", "Per file or group of paragraphs extracted together",
                                        "Par fichier ou groupe de paragraphes extraits ensemble"),
                             pdf_page=T("按页", "Per page", "Par page"))),  # S6
            Step(T("「自动识别场景」时，反复出现的词先确定统一译法",
                   "With “Auto-detect” on, settle one translation for recurring terms first",
                   "Avec « Détection automatique » activé, fixer d'abord une traduction unique des termes récurrents"),
                 ids=("R7.1",), static={"cad": YES},
                 conditions={"pdf_page": T("按页，仅可信文字层", "Per page, trusted text layers only",
                                           "Par page, uniquement pour les calques de texte fiables")}),  # CAD 在图纸执行器里定
            Step(T("附上本批涉及的记忆库词条和您的补充要求", "Attach the memory entries used in the batch and your extra instructions",
                   "Joindre les entrées de mémoire concernées et vos consignes supplémentaires"),
                 static=_all(YES, pdf_page=T("仅词条", "Entries only", "Entrées seules"))),  # R4.1 R4.6
            Step(T("附上前后文和表头；其中记忆库已有的词附上既定译法",
                   "Attach nearby text and table headers, with the saved translation of words already in the memory",
                   "Joindre le texte voisin et les en-têtes, avec la traduction enregistrée des mots déjà en mémoire"),
                 ids=("R3.5",)),
            Step(T("有明确分块时，附上同块安全邻文及记忆库命中译法",
                   "With explicit blocks, attach safe nearby text and memory translations from the same block",
                   "Avec des blocs explicites, joindre le texte voisin sûr et ses traductions en mémoire du même bloc"),
                 ids=("R3.6",),
                 conditions={"file": T("仅明确分块", "Explicit blocks only", "Blocs explicites uniquement"),
                             "pdf_text": T("仅已定位页", "Located pages only", "Pages localisées uniquement")}),
            Step(T("短文字附上它在页面上和相邻文字连起来的样子，只供理解",
                   "For short text, attach how it reads with its neighbours on the page, for understanding only",
                   "Pour un texte court, joindre la façon dont il se lit avec ses voisins, pour compréhension seulement"),
                 ids=("P3.1",)),
            Step(T("复查时按图纸位置附上同一标注、同一列的邻文",
                   "Include nearby text from the same drawing annotation and column during review",
                   "Joindre, lors de la révision, le texte voisin de la même annotation et de la même colonne du plan"),
                 ids=("R3.2P",), conditions={"pdf_page": T("只在复查时附上", "Only during review", "Uniquement lors de la révision")}),
            Step(T("提示模型照抄日期、代码和示例数据中的人名、地名",
                   "Ask the model to copy dates, codes and names of people and places in sample data verbatim",
                   "Demander au modèle de conserver les dates, les codes et les noms de personnes et de lieux dans les exemples"),
                 ids=("P4.1",), static={"pdf_text": YES}),  # 段落重排组件的 LITERAL_RULES
            Step(T("有格式标记时，随文字发送并在译后还原",
                   "Send inline formatting marks with the text when present and restore them afterwards",
                   "Envoyer les balises de mise en forme avec le texte et les rétablir après traduction"),
                 ids=("R2.1", "R4.5", "R2.2"),
                 static={"word": YES, "cad": T("MTEXT 格式占位符", "MTEXT formatting placeholders",
                                               "Marqueurs de mise en forme MTEXT")},
                 conditions={"file": T("PPT 样式、字幕分条", "Slide styles, subtitle breaks", "Styles des diapositives, découpage des sous-titres")}),
            Step(T("核对受保护的代码、网址、字幕标签或公式，标出改动",
                   "Flag changes to protected code, URLs, subtitle tags or formulas",
                   "Signaler les modifications du code, des URL, des balises de sous-titres ou des formules protégés"),
                 ids=("R2.3", "R4.4", "R2.3/R5.10"),
                 static={"cad": T("控制码", "Control codes", "Codes de commande")},
                 conditions={"pdf_text": T("主要是公式", "Mainly formulas", "Surtout les formules")}),
        ),
    ),
    Stage(
        T("翻译", "Translate", "Traduction"),
        T("分批发给模型翻译。", "Send to the model in batches.", "Envoyer au modèle par lots."),
        (
            Step(T("按错误类型重试或拆批，单条超限时可按标点拆分",
                   "Retry or split batches depending on the error. Oversized items may be split at punctuation",
                   "Selon l’erreur, réessayer ou diviser le lot. Un passage trop long peut être coupé à la ponctuation"),
                 static=_all(YES)),  # S9 S10
            Step(T("发送前先把超长段落按句子拆开",
                   "Split very long paragraphs into sentences before sending",
                   "Découper les très longs paragraphes en phrases avant l’envoi"),
                 static={"word": YES}),  # R2.6
        ),
    ),
    Stage(
        T("逐条检查", "Check each translation", "Vérification de chaque traduction"),
        T("先用规则检查译文，必要时可请模型复查。",
          "Check translations against rules and ask the model for review when needed.",
          "Vérifier les traductions et demander si nécessaire une révision au modèle."),
        (
            Step(T("按格式检查空译、原文照抄、数字不符或乱码等问题",
                   "Check for issues such as missing translations, copied text, number mismatches or garbled text, depending on the format",
                   "Selon le format, repérer les traductions absentes, le texte recopié, les écarts de chiffres ou les caractères illisibles"),
                 ids=("R5.8", "R5.9"), static=_all(YES),
                 conditions={"pdf_page": T("未解决的原文残留列复核", "Flag unresolved source text",
                                           "Signaler les passages non traduits après vérification")}),  # R5.2
            Step(T("模型支持对话时可复查未通过规则检查的译文。若模型判定意思一致，仍可采用",
                   "A chat model can review a translation that failed a rule check. The translation may still be used if the model finds the meaning equivalent",
                   "Un modèle de dialogue peut revoir une traduction qui a échoué à un contrôle. Elle peut être retenue si le modèle juge le sens équivalent"),
                 static=_all(YES)),  # R5.3
            Step(T("复查时附上前后文", "Include nearby text when reviewing", "Joindre le texte voisin lors de la révision"),
                 ids=("R3.2",), static={"excel": YES, "word": YES}),  # Excel：上下文包（3a）；Word：恢复池
            Step(T("原文可能已是目标语言时，参考模型的判断",
                   "Use the model’s assessment when text may already be in the target language",
                   "Tenir compte de l’avis du modèle si le texte semble déjà dans la langue cible"),
                 ids=("R5.6",), static={"excel": _AUTO_SOURCE, "word": _AUTO_SOURCE}),
            Step(T("核对证件号、日期、人名等关键信息", "Check key details such as ID numbers, dates and names",
                   "Vérifier les informations clés : numéros d'identité, dates, noms"),
                 ids=("R5.12",),
                 conditions={"pdf_page": T("跳过低置信识别", "Skip uncertain readings",
                                           "Ignorer les lectures incertaines")}),
            Step(T("核对工程单位、成对括号和条款号",
                   "Check engineering units, matching brackets and clause numbers",
                   "Vérifier les unités de mesure, les paires de parenthèses et de crochets et les numéros de clause"),
                 ids=("R5.17",), static=_all(YES, cad=NO)),
            Step(T("原文里带「万」「亿」的数请模型核对大小，不对的重译一次再核对",
                   "Ask the model to check numbers written with 万 or 亿 and retranslate those that are wrong",
                   "Demander au modèle de vérifier les nombres écrits avec 万 ou 亿 et retraduire ceux qui sont faux"),
                 ids=("R6.14",), static=_all(YES)),
            Step(T("「始终采用」的词条未被采用时重新翻译", "Retranslate when an “Always use” entry was not applied",
                   "Retraduire quand une entrée « Toujours utiliser » n'a pas été appliquée"),
                 ids=("R5.11",), static={"word": YES}),  # Word 在送模型那一步落账
        ),
    ),
    Stage(
        T("修复", "Repair", "Correction"),
        T("把检查出的问题改好；改不好的标为需复核。", "Fix what the checks found; flag what cannot be fixed.",
          "Corriger ce que les contrôles ont trouvé ; signaler ce qui ne peut pas l'être."),
        (
            Step(T("根据复查意见重译。仍未通过时，标出可用草稿供复核，没有可用译文时可能保留原文",
                   "Retry with review comments. If checks still fail, flag usable drafts for review. The source may remain if no draft is usable",
                   "Retraduire selon les remarques. Si le problème persiste, signaler les brouillons utilisables pour révision. À défaut, le texte source peut être conservé"),
                 static=_all(YES)),  # R6.3 R6.4
            Step(T("对残留的原文另行补译",
                   "Run a separate translation pass on remaining source text",
                   "Retraduire séparément les passages restés dans la langue source"),
                 ids=("R6.2",)),
            Step(T("仅译文时，表格一格的译文行数和原文对不上的重新对齐",
                   "In translation-only output, realign table cells whose line count differs from the source",
                   "En traduction seule, réaligner les cellules dont le nombre de lignes diffère"),
                 ids=("R6.8",)),
            Step(T("图纸译文明显不是目标语言的（例如该译成法文却成了英文），提醒模型重译一次；还不是就标为需复核",
                   "When a drawing's translation is clearly not in the target language (e.g. English instead of French), "
                   "retranslate once; flag it if it still is not",
                   "Quand la traduction d'un plan n'est manifestement pas dans la langue cible (p. ex. de l'anglais au lieu "
                   "du français), retraduire une fois ; la signaler si elle ne l'est toujours pas"),
                 ids=("R6.10",)),
            Step(T("模型明显译错语种的句子重译一次，重译过的标为需复核；带数字的不重译，或新译文未通过检查时，保留原译文并标为需复核",
                   "Retry sentences clearly translated into the wrong language once and flag them for review. If the sentence contains numbers (no retry) or checks fail, keep the first translation and flag it for review",
                   "Retraduire une fois les phrases manifestement traduites dans la mauvaise langue et les signaler pour révision. Si la phrase contient des nombres (pas de nouvel essai) ou en cas d’échec des contrôles, conserver la première traduction et la signaler pour révision"),
                 ids=("R6.11", "R6.12", "R6.13"), conditions={"pdf_page": T(
                     "仅限未经复查的可信文字层译文", "Only unreviewed translations from reliable text layers",
                     "Traductions non vérifiées issues d’une couche de texte fiable uniquement")}),
            Step(T("目标为繁体中文时，把简体字改为繁体", "Convert Simplified characters when the target is Traditional Chinese",
                   "Convertir les caractères simplifiés quand la cible est le chinois traditionnel"),
                 static=_all(YES)),  # R6.5（引擎层共用）
            Step(T("目标语言有相应规则时，整理标点和空格",
                   "Adjust punctuation and spacing when rules exist for the target language",
                   "Adapter la ponctuation et les espaces si des règles existent pour la langue cible"),
                 ids=("Q7",)),
        ),
    ),
    Stage(
        T("全文统一", "Make the whole document consistent", "Cohérence du document"),
        T("整份文件译完后，再统一前后不一致的地方。", "After the whole file is translated, fix inconsistencies.",
          "Une fois tout le fichier traduit, corriger les incohérences."),
        (
            Step(T("全文审校时分段检查连贯的句子，可修正漏句和衔接问题",
                   "Full review checks groups of sentences and can correct omissions and breaks in continuity",
                   "La relecture complète vérifie les phrases par groupes et peut corriger les omissions et les ruptures de sens"),
                 ids=("R7.7",)),
            Step(T("章节标题的写法全篇统一", "Use one style for section headings throughout", "Uniformiser l'écriture des titres de section"),
                 ids=("R7.5",)),
            Step(T("同一个标题、表头在各处的译法统一", "Translate the same heading or table header the same way everywhere",
                   "Traduire partout de la même façon un même titre ou en-tête"),
                 ids=("R7.2", "R7.3")),
            Step(T("页眉页脚里只差页码的几行按同一写法统一", "Make header and footer lines that differ only by page number match",
                   "Harmoniser les en-têtes et pieds de page qui ne diffèrent que par le numéro de page"),
                 ids=("R7.4",)),
        ),
    ),
    Stage(
        T("写回与收尾", "Write back and finish", "Écriture et finition"),
        T("按原来的排版写回文件，并记下这次的结果。", "Write the file back in its original layout and record the result.",
          "Réécrire le fichier dans sa mise en page d'origine et enregistrer le résultat."),
        (
            Step(T("按原排版写回，可选双语对照或仅译文", "Write back in the original layout, bilingual or translation only",
                   "Réécrire dans la mise en page d'origine, bilingue ou traduction seule"),
                 static=_all(YES, pdf_page=T("仅译文", "Translation only", "Traduction seule"),
                             pdf_text=T("仅译文", "Translation only", "Traduction seule"))),  # S12 R8.1
            Step(T("需复核的位置在文件中标出底色", "Highlight places to review in the file", "Surligner dans le fichier les passages à revoir"),
                 static={"excel": YES, "word": YES}),  # R8.2
            Step(T("列出需复核的位置，包括写回时放不下的", "List places to review, including text that did not fit",
                   "Lister les passages à revoir, y compris le texte qui ne tenait pas"),
                 ids=("R5.16",), static=_all(YES)),  # S14
            Step(T("写回后检查漏译或漏写",
                   "Check for untranslated or missing text after writing",
                   "Après écriture, rechercher les passages non traduits ou manquants"),
                 ids=("R5.15",),
                 static={"excel": YES, "word": YES,
                         "pdf_page": T("版式页和部分换路页", "Layout pages and eligible fallback pages",
                                       "Pages à mise en page complexe et certaines pages traitées en repli"),
                         "cad": T("开启扫描且非双语、非分层", "Scan on, monolingual, no separate layers",
                                  "Analyse activée, sans bilingue ni calques séparés")},
                 conditions={"file": T("检查译文缺失", "Missing translations", "Traductions manquantes"),
                             "pdf_text": T("另查成品页", "Also check final pages", "Contrôle des pages finales aussi")}),
            Step(T("整句译文存入记忆库，供以后复用", "Save whole-sentence translations to the memory for reuse",
                   "Enregistrer les phrases traduites dans la mémoire pour les réutiliser"),
                 ids=("R9.1",)),
            Step(T("「自动识别场景」下短词的译法存成记忆库词条", "With “Auto-detect” on, save translations of short terms as memory entries",
                   "Avec « Détection automatique », enregistrer la traduction des termes courts dans la mémoire"),
                 ids=("R9.3", "R9.5")),
            Step(T("续译时复用有效记录，部分内容可能重新检查",
                   "Resume using valid records. Some content may be checked again",
                   "Reprendre à partir des données encore valides. Certains passages peuvent être revérifiés"),
                 static=_all(YES, pdf_page=T("复用已保存的译文", "Reuse saved text translations", "Réutiliser les traductions enregistrées"))),  # S16
        ),
    ),
)

#: 登记了但不在表里给用户看的工序 → 为什么。
HIDDEN: dict[str, str] = {
    "R1.14": "格式自己标为锁定的、没有字的原样写回：格式内部的约定，用户看不出差别",
    "R4.9": "提示词里说明批里的条目是连着的：措辞细节",
    "R4.10": "提示词里说明前后文只供参考：措辞细节，「附上前后文」那一行已经说了",
}

INTRO = Text3(
    "表中列出翻译的七个阶段。勾表示该格式支持这一步，是否执行还取决于内容、语言、设置和模型能力。",
    "The table shows seven stages of translation. A tick means the format supports a step. Whether it runs depends on "
    "the content, languages, settings and model capabilities.",
    "Le tableau présente les sept étapes de la traduction. Une coche indique que le format permet cette opération. "
    "Son exécution dépend du contenu, des langues, des réglages et des capacités du modèle.",
)
NOTE = Text3(
    "PDF 按页选择翻译方式。「PDF 图纸页」指原位替换，「PDF 文字页」指段落重排。部分文字页先尝试原位替换，"
    "检查未通过时可能换用其他方式。转为 Word 后请看 Word 列。重绘扫描页时，如有文字清单，按原位替换流程翻译清单。"
    "无法重绘时，自动模式可改用文字识别（OCR）后原位替换，或保留原页。PDF 使用「仅译文」模式，"
    "部分原文可能保留，可另生成双语对照文件。",
    "The PDF method is chosen per page. “PDF drawing pages” covers in-place replacement and “PDF text pages” covers "
    "paragraph reflow. Some text pages try in-place replacement first. A failed check may lead to another method. "
    "For pages converted to Word, see the Word column. When an image model redraws a scan, any text list is translated "
    "using the in-place process. If redrawing is unavailable, automatic mode may use OCR and in-place replacement "
    "or keep the original page. PDF output uses translation-only mode. Some source text may remain. "
    "A separate bilingual file is available.",
    "La méthode est choisie page par page. « PDF : pages de plans » décrit le remplacement sur place et « PDF : pages de texte » "
    "la remise en page des paragraphes. Certaines pages de texte passent d’abord par le remplacement sur place. "
    "En cas d’échec du contrôle, la méthode peut changer. Après conversion en Word, voir la colonne Word. "
    "Lorsqu’un modèle d’image redessine une page numérisée, la liste des textes, si elle existe, est traduite selon "
    "le processus de remplacement sur place. Si la page ne peut pas être redessinée, le mode automatique peut recourir à la "
    "reconnaissance de caractères (OCR) puis au remplacement sur place, ou conserver la page originale. "
    "Le PDF utilise le mode « Traduction seule ». Certains passages d’origine peuvent subsister. Un fichier bilingue séparé est disponible.",
)


def _switches_hold(rule: Rule) -> bool:
    return not (rule.when.switch and not is_enabled(rule.when.switch))


def _applies(rule: Rule, column: Column) -> bool:
    """这条规则会不会在这一列的格式上跑（开关以外的条件）。"""
    if column.scope is None or rule.scope is not column.scope:
        return False
    if rule.when.formats and column.fmt not in rule.when.formats:
        return False
    return not (rule.when.labels and column.labels is not None and not (rule.when.labels & column.labels))


def cell(step: Step, column: Column) -> Cell:
    rules = [rule for rule in REGISTRY if rule.id in step.ids and _applies(rule, column)]
    if not rules:
        return step.static.get(column.key, NO)
    active = [rule for rule in rules if _switches_hold(rule)]
    if not active:
        return NO
    if "R3.2" in step.ids and column.key == "file" and is_enabled(FILE_ADAPTER_BLOCKS):
        return T("PPT 同文本框或文本明确分段时限同块，缺块及字幕不变",
                 "Limited to slide text frames or explicit text paragraphs when available. Subtitles unchanged",
                 "Limité au cadre de texte ou au paragraphe explicite, si disponible. Sous-titres inchangés")
    if column.key in step.conditions:
        return step.conditions[column.key]
    if any(rule.when.modes is None or len(rule.when.modes) > 1 for rule in active):
        return YES
    if all(rule.when.modes == frozenset({MODE_TRANSLATION_ONLY}) for rule in active):
        return _ONLY_TRANSLATION
    return YES


def _cell_json(value: Cell) -> dict[str, Any]:
    if isinstance(value, Text3):
        return {"state": "part", "text": value.as_dict()}
    return {"state": "yes" if value else "no"}


def flow_table() -> dict[str, Any]:
    """接口 ``GET /api/translation-flow`` 的内容：三种语言都给，界面按当前语言取。"""
    return {
        "intro": INTRO.as_dict(),
        "note": NOTE.as_dict(),
        "columns": [{"key": column.key, "label": column.label.as_dict()} for column in COLUMNS],
        "stages": [
            {
                "title": stage.title.as_dict(),
                "desc": stage.desc.as_dict(),
                "steps": [
                    {"name": step.name.as_dict(), "ids": list(step.ids), "cells": [_cell_json(cell(step, column)) for column in COLUMNS]}
                    for step in stage.steps
                ],
            }
            for stage in STAGES
        ],
    }


def unlisted_rules() -> list[str]:
    """登记了、却既不在表里也不在 HIDDEN 里的工序编号（测试用）。"""
    listed = {rule_id for stage in STAGES for step in stage.steps for rule_id in step.ids}
    return sorted({rule.id for rule in REGISTRY} - listed - set(HIDDEN))
