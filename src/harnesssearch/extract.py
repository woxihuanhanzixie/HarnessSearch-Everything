"""把不同格式转换为带来源的文本。调用方只保存词项和代表性位置。"""

from __future__ import annotations

import ast
import re
import warnings
from contextlib import closing
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

import pypdfium2 as pdfium
from tree_sitter import Language, Parser, Query, QueryCursor
import tree_sitter_c
import tree_sitter_cpp
import tree_sitter_java


CODE = {
    ".c": "C",
    ".h": "C/C++",
    ".cc": "C++",
    ".cpp": "C++",
    ".cxx": "C++",
    ".hpp": "C++",
    ".hxx": "C++",
    ".hh": "C++",
    ".py": "Python",
    ".pyw": "Python",
    ".java": "Java",
}
FORMATS = {".md": "Markdown", ".markdown": "Markdown", ".pdf": "PDF", ".docx": "Word"}
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@dataclass(slots=True)
class Unit:
    field: str
    location: str
    text: str


@dataclass
class Extraction:
    units: list[Unit] = field(default_factory=list)
    status: str = "indexed"
    detail: str = ""


def file_type(path: Path) -> str:
    ext = path.suffix.lower()
    return CODE.get(ext) or FORMATS.get(ext, "other")


def decode_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if b"\0" in raw[:8192]:
        raise ValueError("文本含二进制空字节")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("gb18030")


def word_document(path: Path) -> Extraction:
    with ZipFile(path) as package:
        with package.open("word/document.xml") as stream:
            root = ElementTree.parse(stream).getroot()
    result = Extraction()
    table_paragraphs = {p for t in root.iter(W + "tbl") for p in t.iter(W + "p")}
    for number, paragraph in enumerate(root.iter(W + "p"), 1):
        text = "".join(node.text or "" for node in paragraph.iter(W + "t"))
        if not text.strip():
            continue
        style = paragraph.find(f"{W}pPr/{W}pStyle")
        field_name = "body"
        if paragraph in table_paragraphs:
            field_name = "table"
        elif style is not None:
            value = style.get(W + "val", "").casefold()
            if value.startswith(("heading", "title", "标题")):
                field_name = "heading"
        result.units.append(Unit(field_name, f"段落 {number}", text))
    return result


def pdf_document(path: Path) -> Extraction:
    result = Extraction()
    empty_pages = 0
    failures = 0
    with pdfium.PdfDocument(path) as document:
        for index in range(len(document)):
            try:
                with closing(document[index]) as page, closing(page.get_textpage()) as text_page:
                    content = text_page.get_text_bounded()
            except Exception:
                failures += 1
                continue
            if content.strip():
                result.units.append(Unit("body", f"第 {index + 1} 页", content))
            else:
                empty_pages += 1

    if failures or empty_pages:
        if result.units:
            result.status = "partial"
        else:
            result.status = "error" if failures else "no_text"
        result.detail = f"{empty_pages} 页无提取文字，{failures} 页提取失败"
    return result


@lru_cache(maxsize=3)
def source_grammar(kind: str):
    if kind == "Java":
        language = Language(tree_sitter_java.language())
        patterns = """
          (method_declaration name: (identifier) @name)
          (constructor_declaration name: (identifier) @name)
          (class_declaration name: (identifier) @name)
          (interface_declaration name: (identifier) @name)
          (enum_declaration name: (identifier) @name)
          (record_declaration name: (identifier) @name)
        """
    else:
        language = Language(tree_sitter_c.language() if kind == "C" else tree_sitter_cpp.language())
        patterns = """
          (function_declarator declarator: (_) @declarator)
          (struct_specifier name: (type_identifier) @name)
          (enum_specifier name: (type_identifier) @name)
        """
        if kind != "C":
            patterns += "(class_specifier name: (type_identifier) @name)"
    return Parser(language), Query(language, patterns)


def declarator_name(node):
    # C/C++ 中限定名和指针声明会把标识符包在其他语法节点里面。
    while node is not None:
        if node.type in {
            "identifier",
            "field_identifier",
            "type_identifier",
            "destructor_name",
            "operator_name",
        }:
            return node
        node = node.child_by_field_name("name") or node.child_by_field_name("declarator")
    return None


def source_code(text: str, kind: str) -> Extraction:
    result = Extraction(
        [
            Unit("code", f"行 {line}", content)
            for line, content in enumerate(text.splitlines(), 1)
            if content.strip()
        ]
    )
    if kind == "Python":
        try:
            # 被索引源码的编译警告仅限这一次解析，语法错误仍进入原有的部分提取分支。
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                module = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            result.status, result.detail = "partial", "语法分析失败，已保留代码文本"
            return result
        for node in ast.walk(module):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                result.units.append(Unit("symbol", f"{node.name} · 行 {node.lineno}", node.name))
        return result

    parser, query = source_grammar("C++" if kind == "C/C++" else kind)
    tree = parser.parse(text.encode("utf-8"))
    if tree.root_node.has_error:
        result.status, result.detail = "partial", "部分语法未解析，已保留代码文本"
    for capture, nodes in QueryCursor(query).captures(tree.root_node).items():
        for node in nodes:
            name = declarator_name(node) if capture == "declarator" else node
            if name is not None:
                symbol = name.text.decode("utf-8")
                result.units.append(
                    Unit("symbol", f"{symbol} · 行 {name.start_point.row + 1}", symbol)
                )
    return result


def extract(path: Path, kind: str) -> Extraction:
    if kind == "other":
        return Extraction(status="metadata")
    if kind == "Word":
        # 有些下载资料把 PDF 保存成了 .docx。保留原路径，同时按真实格式提取页码。
        with path.open("rb") as source:
            is_pdf = source.read(5) == b"%PDF-"
        if is_pdf:
            result = pdf_document(path)
            result.detail = "扩展名为 .docx，实际按 PDF 文字层提取。" + result.detail
        else:
            result = word_document(path)
    elif kind == "PDF":
        result = pdf_document(path)
    elif kind == "Markdown":
        text = decode_text(path)
        result = Extraction()
        for line, content in enumerate(text.splitlines(), 1):
            if content.strip():
                field_name = "heading" if re.match(r"^\s{0,3}#{1,6}\s", content) else "body"
                result.units.append(Unit(field_name, f"行 {line}", content))
    else:
        result = source_code(decode_text(path), kind)
    if not result.units and result.status == "indexed":
        result.status = "no_text"
    return result
