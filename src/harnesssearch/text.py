"""索引和查询共同使用的文本规则。保留原字符串用于展示。"""

import re
import unicodedata


HAN = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f"
HAN_RUN = re.compile(f"[{HAN}]+")
# 先提取连续汉字，再提取其余字母、数字和下划线。避免中英混排时粘在一起。
TOKEN = re.compile(f"[{HAN}]+|(?:(?![{HAN}])\\w)+")
CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def words(text: str):
    """产生 (类别, 规范化词)。完整标识符和拆分词可同时用于查找。"""
    for token in TOKEN.findall(unicodedata.normalize("NFKC", text)):
        if HAN_RUN.fullmatch(token):
            yield "han", token
            continue

        yield "word", token.casefold()
        pieces = CAMEL_BOUNDARY.sub(" ", token).replace("_", " ").split()
        for piece in pieces:
            if piece != token:
                yield "word", piece.casefold()


def bigrams(text: str) -> set[str]:
    """两个相邻字符为一组。只作为粗筛，最后仍要核对原字符串。"""
    return {text[i : i + 2] for i in range(len(text) - 1)}
