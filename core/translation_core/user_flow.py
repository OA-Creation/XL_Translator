"""设置「翻译流程」表：给用户看的「一份文件翻译时经过哪些步骤、各格式有没有这一步」（整体审查 12-05 第 12 条）。

表按登记表（``registry.REGISTRY``）生成，跟着内部开关当前的值走：开关批测后改成默认开，表自动跟着变。

- 每一行写给用户看的一句话（中、英、法），``ids`` 列出这一行包含的登记工序。某一列有没有这一步：
  那种走法（按文件、整个任务、每页、每张图纸）里有这些编号的规则、条件满足（开关开着、格式对得上）就打勾；
  只在「仅译文」时做的写「仅译文时」。
- 骨架步骤（S 编号）和格式自己在执行器里做的工序（不在登记表里，例如 Word 的段内格式、Excel 的跳过目标语言）
  写在 ``static`` 里，只在登记表对那一列一条都没有时才用。
- 登记表里的每道工序都必须出现在某一行的 ``ids`` 里，或者写进 :data:`HIDDEN` 并说明为什么不给用户看
  （``tests/test_translation_flow_table.py`` 盯着）。以后登记新工序，同一个 PR 在这里加说明。

列：Excel、Word、PPT/文本/字幕（以及装的扩展，按文件走）、CAD、PDF 图纸页（原位替换，每页走）、
PDF 文字页（段落重排组件；接进统一核心之前，这一列全是 ``static``）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from core.internal_switches import DEDUP_ACROSS_FILES, PDF_REFLOW_CORE, is_enabled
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
    #: 这一列走 ``scope`` 要看的内部开关：关着时这一列当不走统一核心（只看 static）。
    switch: str = ""

    def core_scope(self) -> DedupScope | None:
        if self.switch and not is_enabled(self.switch):
            return None
        return self.scope


COLUMNS: tuple[Column, ...] = (
    Column("excel", Text3("Excel", "Excel", "Excel"), DedupScope.TASK, "excel", frozenset()),
    Column("word", Text3("Word", "Word", "Word"), DedupScope.TASK, "word", frozenset({HEADER_FOOTER, TABLE_CELL})),
    Column("file", Text3("PPT、文本、字幕", "PowerPoint, text, subtitles", "PowerPoint, texte, sous-titres"), DedupScope.FILE),
    Column("cad", Text3("CAD", "CAD", "CAO"), DedupScope.DRAWING),
    Column("pdf_page", Text3("PDF 图纸页", "PDF drawing pages", "PDF : pages de plans"), DedupScope.PAGE),
    # 段落重排的页：段落交给「按文件」的统一核心（core/pdf_reflow_core.py），页面检查、退到转 Word 在格式那边。
    Column("pdf_text", Text3("PDF 文字页", "PDF text pages", "PDF : pages de texte"), DedupScope.FILE,
           switch=PDF_REFLOW_CORE),
)

_ONLY_TRANSLATION = Text3("仅译文时", "Translation only", "Traduction seule")


@dataclass(frozen=True)
class Step:
    name: Text3
    #: 这一行包含的登记工序编号。
    ids: tuple[str, ...] = ()
    #: 登记表对那一列一条都没有时用的格子（骨架步骤、格式在执行器里自己做的）。没写的列算「没有」。
    static: dict[str, Cell] = field(default_factory=dict)
    #: 某一列随内部开关变的格子：列 → (开关名, 开着时的格子)。关着时用 static。
    switched: dict[str, tuple[str, Cell]] = field(default_factory=dict)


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

#: 文本服务里做的步骤（不按走法登记）：PDF 文字页接进统一核心后也有。
_REFLOW_CORE: dict[str, tuple[str, Cell]] = {"pdf_text": (PDF_REFLOW_CORE, YES)}

STAGES: tuple[Stage, ...] = (
    Stage(
        T("读取文件", "Read the file", "Lecture du fichier"),
        T("读出要翻译的文字，先排除不需要翻译的内容。",
          "Read the text to translate and leave out what needs no translation.",
          "Lire le texte à traduire et écarter ce qui n'a pas besoin d'être traduit."),
        (
            Step(T("旧格式（.xls、.doc、.ppt、DWG）先转换为新格式",
                   "Convert old formats (.xls, .doc, .ppt, DWG) to the new ones first",
                   "Convertir d'abord les anciens formats (.xls, .doc, .ppt, DWG)"),
                 static=_four()),  # S3
            Step(T("自动识别原文语言", "Detect the source language automatically", "Détecter automatiquement la langue source"),
                 static=_all(YES)),  # S5
            Step(T("跳过数字、型号代码、标准号、网址等不需要翻译的内容",
                   "Skip numbers, model codes, standard numbers, web addresses and other text that needs no translation",
                   "Ignorer les nombres, références, numéros de norme, adresses web et autres textes à ne pas traduire"),
                 ids=("R1.1",), static=_all(YES, pdf_text=NO)),  # Excel、Word、CAD、PDF 图纸页在格式那边判断
            Step(T("跳过已经是目标语言的内容", "Skip text already in the target language", "Ignorer le texte déjà dans la langue cible"),
                 ids=("R1.2",), static=_four(YES, file=NO)),  # 按文件的走法跟开关；Excel、Word、CAD 在格式那边判断
            Step(T("相同的句子只翻译一次，各处译法相同", "Translate identical sentences once, the same way everywhere",
                   "Traduire une seule fois les phrases identiques, de la même façon partout"),
                 static=_all(T("整批文件", "Whole batch", "Tout le lot"),
                             file=T("单个文件内", "Within a file", "Dans un fichier"),
                             cad=T("单张图纸内", "Within a drawing", "Dans un plan"),
                             pdf_page=T("单页内", "Within a page", "Dans une page"), pdf_text=NO),
                 switched={"file": (DEDUP_ACROSS_FILES, T("整批文件", "Whole batch", "Tout le lot")),
                           "pdf_text": (PDF_REFLOW_CORE, T("单个文件内", "Within a file", "Dans un fichier"))}),  # S4
            Step(T("记忆库中已有的整句直接采用", "Reuse whole sentences already in the translation memory",
                   "Reprendre les phrases déjà présentes dans la mémoire de traduction"),
                 static=_all(YES, pdf_text=NO), switched=_REFLOW_CORE),  # S7
            Step(T("夹杂多种语言的内容单独翻译，不用记忆库", "Translate mixed-language text separately, without the memory",
                   "Traduire à part le texte en plusieurs langues, sans la mémoire"),
                 ids=("R1.4",), static=_four(YES)),  # CAD 分语种两路（S5）
        ),
    ),
    Stage(
        T("准备上下文", "Prepare the context", "Préparation du contexte"),
        T("把有助于译准的信息随每批内容一起发给模型。",
          "Send information that helps accuracy along with each batch.",
          "Envoyer avec chaque lot les informations qui aident à bien traduire."),
        (
            Step(T("开启「自动识别场景」时先通读全文，写一段文档说明",
                   "With “Detect scenario” on, read the whole document first and write a short description",
                   "Avec « Détecter le contexte » activé, lire d'abord tout le document et en rédiger une description"),
                 static=_all(YES, pdf_page=T("按页", "Per page", "Par page"), pdf_text=NO), switched=_REFLOW_CORE),  # S6
            Step(T("「自动识别场景」时，反复出现的词先确定统一译法",
                   "With “Detect scenario” on, settle one translation for recurring terms first",
                   "Avec « Détecter le contexte » activé, fixer d'abord une traduction unique des termes récurrents"),
                 ids=("R7.1",), static={"cad": YES}),  # CAD 在图纸执行器里定
            Step(T("附上本批涉及的记忆库词条和您的补充要求", "Attach the memory entries used in the batch and your extra instructions",
                   "Joindre les entrées de mémoire concernées et vos consignes supplémentaires"),
                 static=_all(YES, pdf_text=T("仅补充要求和「始终采用」词条", "Only extra instructions and “Always use” entries",
                                             "Seulement consignes et entrées « Toujours utiliser »")), switched=_REFLOW_CORE),  # R4.1 R4.6
            Step(T("附上前后文和表头；其中记忆库已有的词附上既定译法",
                   "Attach nearby text and table headers, with the saved translation of words already in the memory",
                   "Joindre le texte voisin et les en-têtes, avec la traduction enregistrée des mots déjà en mémoire"),
                 ids=("R3.5",)),
            Step(T("短文字附上它在页面上和相邻文字连起来的样子，只供理解",
                   "For short text, attach how it reads with its neighbours on the page, for understanding only",
                   "Pour un texte court, joindre la façon dont il se lit avec ses voisins, pour compréhension seulement"),
                 ids=("P3.1",)),
            Step(T("人名地名、示例数据、日期、代码原样保留", "Keep names, places, sample data, dates and codes unchanged",
                   "Conserver tels quels noms, lieux, données d'exemple, dates et codes"),
                 ids=("P4.1",), static={"pdf_text": YES}),  # 段落重排组件的 LITERAL_RULES
            Step(T("加粗、链接等段内格式随文字发出，译后放回原位",
                   "Send bold, links and other inline formatting with the text and put it back after translation",
                   "Envoyer le gras, les liens et autres mises en forme avec le texte et les remettre en place"),
                 ids=("R2.1", "R4.5", "R2.2"), static={"word": YES}),  # Word 在写回那一步补标记
            Step(T("行内代码、链接地址、字幕时间标签等原样保留，没原样回来的标为需复核",
                   "Keep inline code, link addresses and subtitle tags unchanged; flag any that come back altered",
                   "Conserver code en ligne, adresses de liens et balises de sous-titres ; signaler ceux qui reviennent modifiés"),
                 ids=("R2.3", "R4.4", "R2.3/R5.10")),
        ),
    ),
    Stage(
        T("翻译", "Translate", "Traduction"),
        T("分批发给模型翻译。", "Send to the model in batches.", "Envoyer au modèle par lots."),
        (
            Step(T("请求失败时自动重发，内容过长时拆小再试", "Resend failed requests and split content that is too long",
                   "Renvoyer les requêtes échouées et découper le contenu trop long"),
                 static=_all(YES)),  # S9 S10
            Step(T("超长段落按句子切开分别翻译", "Split very long paragraphs into sentences",
                   "Découper les paragraphes très longs en phrases"),
                 static={"word": YES}),  # R2.6
        ),
    ),
    Stage(
        T("逐条检查", "Check each translation", "Vérification de chaque traduction"),
        T("每条译文都先过规则检查，规则拿不准的交给模型复查。",
          "Every translation goes through rule checks; uncertain ones go to the model for review.",
          "Chaque traduction passe des contrôles ; les cas incertains sont revus par le modèle."),
        (
            Step(T("规则检查：译文为空、与原文相同、数字对不上、出现乱码",
                   "Rule checks: empty translation, same as the source, numbers that differ, garbled text",
                   "Contrôles : traduction vide, identique à l'original, chiffres différents, caractères illisibles"),
                 ids=("R5.8", "R5.9"), static=_all(YES, pdf_text=T("整页检查", "Whole-page check", "Contrôle par page"))),  # R5.2
            Step(T("规则未通过的交给模型复查，意思一致即采用", "Send rule failures to the model; keep them if the meaning matches",
                   "Faire revoir par le modèle les échecs de règle ; garder si le sens correspond"),
                 static=_all(YES, pdf_text=NO), switched=_REFLOW_CORE),  # R5.3
            Step(T("复查时附上前后文", "Include nearby text when reviewing", "Joindre le texte voisin lors de la révision"),
                 ids=("R3.2",), static={"excel": YES, "word": YES}),  # Excel：上下文包（3a）；Word：恢复池
            Step(T("程序拿不准是不是已是目标语言的，请模型确认", "Ask the model when unsure whether text is already in the target language",
                   "Demander au modèle en cas de doute sur la langue du texte"),
                 ids=("R5.6",)),
            Step(T("核对证件号、日期、人名等关键信息", "Check key details such as ID numbers, dates and names",
                   "Vérifier les informations clés : numéros d'identité, dates, noms"),
                 ids=("R5.12",)),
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
            Step(T("带着复查意见重新翻译；多轮仍未通过的保留最后一版并标为需复核",
                   "Retranslate with the review notes; after several failed rounds keep the last version and flag it",
                   "Retraduire avec les remarques ; après plusieurs échecs, garder la dernière version et la signaler"),
                 static=_all(YES, pdf_text=NO), switched=_REFLOW_CORE),  # R6.3 R6.4
            Step(T("译文中残留的原文自动补译", "Translate leftover source text in the translation",
                   "Traduire le texte source resté dans la traduction"),
                 ids=("R6.2", "R6.1")),
            Step(T("仅译文时，表格一格的译文行数和原文对不上的重新对齐",
                   "In translation-only output, realign table cells whose line count differs from the source",
                   "En traduction seule, réaligner les cellules dont le nombre de lignes diffère"),
                 ids=("R6.8",)),
            Step(T("图纸仅译文时，短标签要缩得太小才放得下的，按位置算出字数请模型改短，并标为需复核",
                   "In translation-only drawings, ask the model to shorten short labels that only fit when shrunk too far, and flag them",
                   "Sur les plans en traduction seule, faire raccourcir par le modèle les libellés qui ne tiennent qu'en rétrécissant trop, et les signaler"),
                 ids=("R6.9",)),
            Step(T("图纸译文明显不是目标语言的（例如该译成法文却成了英文），提醒模型重译一次；还不是就标为需复核",
                   "When a drawing's translation is clearly not in the target language (e.g. English instead of French), "
                   "retranslate once; flag it if it still is not",
                   "Quand la traduction d'un plan n'est manifestement pas dans la langue cible (p. ex. de l'anglais au lieu "
                   "du français), retraduire une fois ; la signaler si elle ne l'est toujours pas"),
                 ids=("R6.10",)),
            Step(T("目标为繁体中文时，把简体字改为繁体", "Convert Simplified characters when the target is Traditional Chinese",
                   "Convertir les caractères simplifiés quand la cible est le chinois traditionnel"),
                 static=_all(YES, pdf_text=NO), switched=_REFLOW_CORE),  # R6.5（引擎层共用）
            Step(T("按目标语言整理标点和空格，例如法文问号、冒号前的空格",
                   "Tidy punctuation and spacing for the target language, e.g. the space before French “?” and “:”",
                   "Harmoniser ponctuation et espaces selon la langue cible, p. ex. l'espace avant « ? » et « : »"),
                 ids=("Q7",)),
        ),
    ),
    Stage(
        T("全文统一", "Make the whole document consistent", "Cohérence du document"),
        T("整份文件译完后，再统一前后不一致的地方。", "After the whole file is translated, fix inconsistencies.",
          "Une fois tout le fichier traduit, corriger les incohérences."),
        (
            Step(T("整份译完后分段通读，改掉前后不连贯、漏句（全文审校）",
                   "Read the whole translation in sections and fix breaks in flow and missing sentences (full review)",
                   "Relire toute la traduction par sections et corriger ruptures et phrases manquantes (relecture complète)"),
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
            Step(T("写完后检查成品中是否还有未翻译的原文", "After writing, check the result for untranslated source text",
                   "Après écriture, vérifier qu'il ne reste pas de texte non traduit"),
                 ids=("R5.15",), static={"excel": YES, "word": YES, "cad": YES}),
            Step(T("整句译文存入记忆库，供以后复用", "Save whole-sentence translations to the memory for reuse",
                   "Enregistrer les phrases traduites dans la mémoire pour les réutiliser"),
                 ids=("R9.1",)),
            Step(T("「自动识别场景」下短词的译法存成记忆库词条", "With “Detect scenario” on, save short-term translations as memory entries",
                   "Avec « Détecter le contexte », enregistrer la traduction des termes courts dans la mémoire"),
                 ids=("R9.3", "R9.5")),
            Step(T("中途停止后可以继续，只翻译未完成的部分", "After a stop, continue and translate only what is left",
                   "Après un arrêt, reprendre et ne traduire que ce qui reste"),
                 static=_all(YES, file=NO)),  # S16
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
    "每份文件翻译时依次经过下面七个阶段。各格式的处理大体相同，个别步骤只用于部分格式。表格按程序里登记的工序生成，随版本更新。",
    "Every file goes through the seven stages below. The formats are handled much the same way; a few steps apply "
    "only to some of them. The table is built from the steps registered in the app and updates with each version.",
    "Chaque fichier passe par les sept étapes ci-dessous. Les formats sont traités de façon semblable ; quelques étapes "
    "ne concernent que certains d'entre eux. Le tableau est généré à partir des étapes enregistrées dans l'application.",
)
#: 开关 pdf_reflow_core 关着时：段落重排组件自己问模型。
NOTE_REFLOW_ALONE = Text3(
    "PDF 的文字页由「段落重排组件」翻译，目前只带补充要求、「始终采用」词条和整页检查。扫描页和图片用图像翻译：先读出页面上的字，"
    "按「PDF 图纸页」这一列翻好，再交给图像模型照着译文重绘；见 PDF 页「翻译方式」旁的图文说明。",
    "PDF text pages are translated by the Paragraph reflow component, which currently uses only your extra instructions, "
    "“Always use” entries and a whole-page check. Scanned pages and pictures use image translation: the text on the page is "
    "read and translated as in the “PDF drawing pages” column, then the image model redraws the page from that translation; "
    "see the guide next to “Method” on the PDF page.",
    "Les pages de texte PDF sont traduites par le composant de remise en page, qui n'utilise pour l'instant que vos consignes, "
    "les entrées « Toujours utiliser » et un contrôle par page. Les pages numérisées et les images passent par la traduction "
    "d'image : le texte de la page est lu puis traduit comme dans la colonne « PDF : pages de plans », et le modèle d'image "
    "redessine la page à partir de cette traduction ; voir le guide à côté de « Méthode » sur la page PDF.",
)


NOTE = Text3(
    "PDF 的文字页由「段落重排组件」取出段落、排回原来的版面；段落和「PPT、文本、字幕」走同一套流程翻译，排好后再整页检查，"
    "没过的页改经 Word 重新排版。扫描页和图片用图像翻译：先读出页面上的字，按「PDF 图纸页」这一列翻好，再交给图像模型照着"
    "译文重绘；见 PDF 页「翻译方式」旁的图文说明。",
    "On PDF text pages the Paragraph reflow component takes out the paragraphs and puts the translation back in the original "
    "layout; the paragraphs are translated the same way as in the “PowerPoint, text, subtitles” column, then each page is "
    "checked, and pages that fail are laid out again through Word. Scanned pages and pictures use image translation: the text "
    "on the page is read and translated as in the “PDF drawing pages” column, then the image model redraws the page from that "
    "translation; see the guide next to “Method” on the PDF page.",
    "Sur les pages de texte PDF, le composant de remise en page extrait les paragraphes et replace la traduction dans la mise "
    "en page d'origine ; les paragraphes sont traduits comme dans la colonne « PowerPoint, texte, sous-titres », puis chaque "
    "page est contrôlée et celles qui échouent sont remises en page via Word. Les pages numérisées et les images passent par "
    "la traduction d'image : le texte de la page est lu puis traduit comme dans la colonne « PDF : pages de plans », et le "
    "modèle d'image redessine la page à partir de cette traduction ; voir le guide à côté de « Méthode » sur la page PDF.",
)


def _switches_hold(rule: Rule) -> bool:
    when = rule.when
    if when.switch and not is_enabled(when.switch):
        return False
    return not (when.switch_off and is_enabled(when.switch_off))


def _applies(rule: Rule, column: Column) -> bool:
    """这条规则会不会在这一列的格式上跑（开关以外的条件）。"""
    if column.core_scope() is None or rule.scope is not column.core_scope():
        return False
    if rule.when.formats and column.fmt not in rule.when.formats:
        return False
    return not (rule.when.labels and column.labels is not None and not (rule.when.labels & column.labels))


def cell(step: Step, column: Column) -> Cell:
    rules = [rule for rule in REGISTRY if rule.id in step.ids and _applies(rule, column)]
    if not rules:
        if column.key in step.switched:
            switch, value = step.switched[column.key]
            if is_enabled(switch):
                return value
        return step.static.get(column.key, NO)
    active = [rule for rule in rules if _switches_hold(rule)]
    if not active:
        return NO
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
        "note": (NOTE if is_enabled(PDF_REFLOW_CORE) else NOTE_REFLOW_ALONE).as_dict(),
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
