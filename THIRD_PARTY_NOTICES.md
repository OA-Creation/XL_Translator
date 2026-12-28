# 第三方组件许可

Copyright (C) 2026 OA

Translator 自己的代码按 [LICENSE](LICENSE)（GPL-3.0，仅第 3 版）发布，另有[附加许可](ADDITIONAL_PERMISSIONS.md)；
扩展接口 `translator_adapter/` 和扩展模板 `cli/adapter_template/` 按 MIT 发布。V11.5.2 及更早的版本按 MIT 发布，许可不变。
下面这些第三方组件随程序一起分发，各自沿用原来的许可，Translator 的许可不改变它们。

| 组件 | 用途 | 许可 | 源码 |
| --- | --- | --- | --- |
| Tesseract 词表（core/pdf_vector/lexicon） | 原位替换判断识别出的词是否成词 | Apache-2.0 | https://github.com/tesseract-ocr/tessdata_fast |
| pypinyin 汉字读音表（core/pinyin_readings.py，由 pypinyin 0.55.0 的 pinyin_dict 生成） | 核对译文里人名的汉字和原文拼音是否对得上 | MIT | https://github.com/mozillazg/python-pinyin |
| OpenCC 简繁字词表（core/zh_hant/opencc_s2twp.txt.gz，取自 opencc-js 1.4.2 所带的 OpenCC 词典） | 繁體中文译文里漏出的简体字改成繁体 | Apache-2.0 | https://github.com/BYVoid/OpenCC |
| opencc-js 1.4.2（界面按需加载，含 OpenCC 词典） | 繁體中文界面：把界面文字换成繁体 | MIT（程序）、Apache-2.0（OpenCC 词典） | https://github.com/nk2028/opencc-js |
| CAD_translator（拆行标签的判断阈值，core/formats/cad/cad_text_merge.py） | 把拆成几行的图纸标签合成一句 | MIT | https://github.com/etianwang/CAD_translator |
| Python 3.11 和标准库 | 运行文档处理引擎 | PSF-2.0 | https://github.com/python/cpython |
| OpenSSL 3 | 加密连接 | Apache-2.0 | https://github.com/openssl/openssl |
| Python 软件包（完整名单和版本见 constraints-release-py311.txt；其中 pytest 类测试工具不进安装包） | 读写 Office 文件、联网、本机接口等 | MIT、BSD、Apache-2.0、PSF-2.0、MIT-CMU；certifi 为 MPL-2.0，appscript 为公有领域。许可文件在安装包的 `*.dist-info` 文件夹里 | https://pypi.org |
| xlwings（只含开源部分，不含 `xlwings.pro`） | 控制本机的 Excel | BSD-3-Clause | https://github.com/xlwings/xlwings |
| PDFium（随 pypdfium2） | 显示 PDF 页面 | BSD-3-Clause、Apache-2.0 等 | https://pdfium.googlesource.com/pdfium |
| PyInstaller 启动程序 | 打包文档处理引擎 | GPL-2.0-or-later，带允许分发任何许可程序的例外 | https://github.com/pyinstaller/pyinstaller |
| Tauri 和它用到的 Rust 库（完整名单和版本见 src-tauri/Cargo.lock） | 桌面外壳 | 多为 MIT 或 Apache-2.0；cssparser、selectors、dtoa-short、option-ext 为 MPL-2.0，ICU4X 为 Unicode-3.0，webpki-root-certs 为 CDLA-Permissive-2.0 | https://github.com/tauri-apps/tauri |
| WebView2 加载库（仅 Windows） | 打开系统自带的网页组件 | BSD-3-Clause（Microsoft） | https://www.nuget.org/packages/Microsoft.Web.WebView2 |
| Microsoft C/C++ 运行库（仅 Windows） | Python 和各原生库运行时要用 | Microsoft 可再发行组件许可（不是开源软件，见附加许可第 1 条） | https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist |

Rust、npm 库和 Python 的许可全文在安装包的 `sidecar/THIRD_PARTY_LICENSES.txt` 里，打包时由 `scripts/collect_licenses.py` 生成。

## 不随程序分发的可选组件

下面这些组件不在安装包里。用户需要时在「插件」页安装：「一键安装」从原发布渠道（PDF 处理组件
来自 PyPI，文字识别组件来自 PyPI、conda-forge 和 tessdata_fast，段落重排组件来自 PyPI、BabelDOC-Assets、
Hugging Face 和 OpenAI 的公开下载地址，官方源连不上时用国内镜像；图纸转换工具
来自 ODA 官网）下载原版文件，核对文件大小和 SHA-256（图纸转换工具核对 ODA 的数字签名）后解压到
本机的应用数据目录；也可以自行安装，再用「选择安装位置」连接。它们各自沿用原来的许可，Translator 的许可不改变它们。

| 组件 | 所属插件 | 用途 | 许可 | 源码 |
| --- | --- | --- | --- | --- |
| PyMuPDF | PDF 处理组件 | PDF「原位替换」、页面分类和「转成 Word 再翻译」读写 PDF | AGPL-3.0 | https://github.com/pymupdf/PyMuPDF |
| pdf2docx | PDF 处理组件 | PDF 转成 Word | MIT | https://github.com/ArtifexSoftware/pdf2docx |
| OpenCV（opencv-python-headless） | PDF 处理组件 | pdf2docx 的依赖 | Apache-2.0 | https://github.com/opencv/opencv-python |
| NumPy | PDF 处理组件 | pdf2docx 的依赖 | BSD-3-Clause | https://github.com/numpy/numpy |
| fontTools | PDF 处理组件 | pdf2docx 的依赖 | MIT | https://github.com/fonttools/fonttools |
| Tesseract OCR | 文字识别组件 | 识别图纸里画成线条的文字 | Apache-2.0 | https://github.com/tesseract-ocr/tesseract |
| tessdata_fast（英、法、德、西、意、葡） | 文字识别组件 | Tesseract 的识别数据 | Apache-2.0 | https://github.com/tesseract-ocr/tessdata_fast |
| PP-OCRv6 识别模型（检测、识别各一个，PaddleOCR 训练，取自 RapidOCR 3.10.0 的发布包） | 文字识别组件 | 识别图纸里画成线条的中文、日文和西文 | Apache-2.0 | https://github.com/PaddlePaddle/PaddleOCR 、https://github.com/RapidAI/RapidOCR |
| PP-OCRv5 韩文、西里尔文、阿拉伯文识别模型（PaddleOCR 训练，RapidOCR 3.10.0 转成的 ONNX，取自它在 ModelScope 的发布目录） | 文字识别组件 | 识别图纸里画成线条的韩文、俄文等西里尔文、阿拉伯文 | Apache-2.0 | https://github.com/PaddlePaddle/PaddleOCR 、https://www.modelscope.cn/models/RapidAI/RapidOCR |
| ONNX Runtime | 文字识别组件 | 运行识别模型 | MIT | https://github.com/microsoft/onnxruntime |
| Microsoft Visual C++ 运行库（conda-forge 的 vc14_runtime，仅 Windows） | 文字识别组件 | ONNX Runtime 和 Tesseract 运行时要用 | Microsoft Visual C++ 可再发行组件许可 | https://github.com/conda-forge/vc-feedstock |
| BabelDOC 0.8.2 | 段落重排组件 | 在原 PDF 上按段落重排译文，公式、图和表格线原样保留 | AGPL-3.0 | https://github.com/funstory-ai/BabelDOC |
| BabelDOC 的依赖（PyPI 上发布的原版 wheel，约 80 个，逐个列在 core/babeldoc_component_manifest.py） | 段落重排组件 | BabelDOC 运行时要用 | 各自的许可（多为 MIT、BSD、Apache-2.0） | https://pypi.org |
| BabelDOC-Assets 的字体（思源黑体、思源宋体、霞鹜文楷、Go Noto 等 34 个）和 CMap 表 | 段落重排组件 | 排译文用的字体；读 PDF 里的字形编码 | 各字体自己的许可（多为 SIL OFL-1.1）；CMap 表来自 Adobe cmap-resources（BSD-3-Clause） | https://github.com/funstory-ai/BabelDOC-Assets |
| DocLayout-YOLO 版面识别模型（DocStructBench，ONNX 版） | 段落重排组件 | 找出页面上正文、公式、图和表格的位置 | AGPL-3.0 | https://github.com/opendatalab/DocLayout-YOLO 、https://huggingface.co/wybxc/DocLayout-YOLO-DocStructBench-onnx |
| tiktoken o200k_base 词表 | 段落重排组件 | BabelDOC 估算每批文字的长度 | MIT | https://github.com/openai/tiktoken |
| ODA File Converter | 图纸转换工具 | DWG 和 DXF 互转 | Open Design Alliance 的专有许可（免费提供，不是开源软件；一键安装前由用户确认 ODA 的使用条款） | https://www.opendesign.com/guestfiles/oda_file_converter |
| Tesseract 用到的库（conda-forge 编译版） | 文字识别组件 | Leptonica、libarchive、libcurl、OpenSSL、ICU、libxml2、libtiff、libpng、libjpeg-turbo、libwebp、OpenJPEG、giflib、zlib、zstd、lz4、xz、bzip2、LZO、libiconv、Kerberos 等 | 各自的许可（多为 BSD、MIT、Apache-2.0；LZO 为 GPL-2.0，libiconv 为 LGPL） | https://conda-forge.org |

PyMuPDF 按 AGPL-3.0 使用：本程序没有修改它，一键安装下载的是 PyPI 上发布的原版；它的完整
源码见上面的链接。Translator 在单独的进程里调用 pdf2docx，并在需要时加载用户本机已安装的
PyMuPDF。Tesseract OCR 以单独的程序运行，Translator 只调用它的命令行；一键安装取的是
conda-forge 发布的原样文件，没有修改。识别模型和 ONNX Runtime 只在单独的识别进程里加载：一键安装取的是
PyPI 上发布的原版文件，模型从 RapidOCR 的包里原样取出，没有修改；core/ppocr_engine.py 里模型前后的
图像处理按 PaddleOCR / RapidOCR 公开的做法实现。ODA File Converter 不随本程序分发：一键安装由用户确认
ODA 的使用条款后，从 ODA 官网的公开下载地址直接下载到用户自己的电脑，不经过第三方，不做修改。

BabelDOC 和 DocLayout-YOLO 模型按 AGPL-3.0 使用：本程序没有修改它们，一键安装下载的是原发布渠道的原版
文件（BabelDOC 来自 PyPI），完整源码见上面的链接。BabelDOC 只在单独的进程里运行，它要译文时由
Translator 转给用户自己设置的文本翻译模型；组件不装也能翻译 PDF，可提取文字的页照旧转成 Word。

Translator 的代码和 AGPL-3.0 的 PyMuPDF、BabelDOC 一起运行，依据是 GPL-3.0 第 13 条：两种许可的代码可以合在一起使用，
各部分沿用各自的许可。

## 须随程序保留的 MIT 声明

- pypinyin：Copyright (c) 2016 mozillazg, 闲耘 <hotoo.cn@gmail.com>
- opencc-js：Copyright (c) 2020-2021 The nk2028 Project
- CAD_translator：Copyright (c) 2026 etianwang

```
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## WebView2 加载库的声明（仅 Windows）

```
Copyright (C) Microsoft Corporation. All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are
met:

   * Redistributions of source code must retain the above copyright
notice, this list of conditions and the following disclaimer.
   * Redistributions in binary form must reproduce the above
copyright notice, this list of conditions and the following disclaimer
in the documentation and/or other materials provided with the
distribution.
   * The name of Microsoft Corporation, or the names of its contributors
may not be used to endorse or promote products derived from this
software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
"AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
(INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```
