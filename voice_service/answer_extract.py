"""答案提取模块（F2 / T2）。

从 Anki 卡片 HTML 中提取标准答案清单，并给正面挖空编号：

- ``extract_answers(back_html)``：按 DOM 顺序提取全部 ``span.ans`` 的文本
  （class 按空白切分后包含 ``ans`` 才算；嵌套标签取纯文本；HTML 实体反转义；
  首尾 strip，中间空白保留；空文本保留为 ``""``）。
- ``annotate_blanks(front_html)``：把每个 ``span.blank`` 按出现顺序替换为
  ``[空1]``、``[空2]``…；其余 HTML 原样保留（字符串切片，不重新序列化）。
- ``extract_card(front_html, back_html)``：组合上述两者并校验空位数与答案数
  一致，不一致抛 :class:`AnswerExtractError`。

仅使用标准库（``html.parser``）。
"""
from __future__ import annotations

from html.parser import HTMLParser

__all__ = [
    "AnswerExtractError",
    "extract_answers",
    "annotate_blanks",
    "extract_card",
]


class AnswerExtractError(ValueError):
    """答案提取/校验失败（如空位数与答案数不一致）。"""


def _class_tokens(attrs) -> list[str]:
    """从 (name, value) 属性列表中取出 class 的空白切分 token 列表。"""
    for name, value in attrs:
        if name == "class" and value:
            return value.split()
    return []


def _pos_to_offset(html: str, pos) -> int:
    """把 HTMLParser 的 (line, col) 位置换算为字符串绝对偏移。"""
    line, col = pos
    offset = 0
    for _ in range(line - 1):
        idx = html.find("\n", offset)
        if idx == -1:
            break
        offset = idx + 1
    return offset + col


def _find_gt(html: str, pos: int) -> int:
    """从 pos（指向 '<'）起找到标签结束 '>' 之后的偏移（考虑引号内的 '>'）。"""
    i = pos + 1
    quote = None
    while i < len(html):
        c = html[i]
        if quote is not None:
            if c == quote:
                quote = None
        elif c in "\"'":
            quote = c
        elif c == ">":
            return i + 1
        i += 1
    return len(html)


# ----------------------------- extract_answers ----------------------------- #
class _AnswerParser(HTMLParser):
    """收集 span.ans 的文本（含嵌套标签内文本，实体已反转义）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[bool] = []  # 每层 span 是否为 ans span
        self._buf: list[str] = []
        self.answers: list[str] = []

    def _in_ans(self) -> bool:
        return any(self._stack)

    def handle_starttag(self, tag, attrs):
        if tag == "span":
            self._stack.append("ans" in _class_tokens(attrs))

    def handle_startendtag(self, tag, attrs):
        # 自闭合写法 <span class="ans"/>：视为空答案
        if tag == "span" and "ans" in _class_tokens(attrs):
            self.answers.append("")

    def handle_endtag(self, tag):
        if tag == "span" and self._stack:
            was_ans = self._stack.pop()
            if was_ans:
                self.answers.append("".join(self._buf))
                self._buf.clear()

    def handle_data(self, data):
        if self._in_ans():
            self._buf.append(data)


def extract_answers(back_html: str) -> list[str]:
    """按 DOM 顺序返回反面 HTML 中全部 span.ans 的文本清单。"""
    parser = _AnswerParser()
    parser.feed(back_html)
    parser.close()
    return [text.strip() for text in parser.answers]


# ----------------------------- annotate_blanks ----------------------------- #
class _BlankAnnotator(HTMLParser):
    """记录每个 span.blank 的起止偏移，供字符串切片替换。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._html = ""
        self._stack: list[tuple[bool, int]] = []  # (is_blank, start_offset)
        self.spans: list[tuple[int, int]] = []  # (start_offset, end_offset)

    def handle_starttag(self, tag, attrs):
        if tag == "span":
            start = _pos_to_offset(self._html, self.getpos())
            self._stack.append(("blank" in _class_tokens(attrs), start))

    def handle_startendtag(self, tag, attrs):
        if tag == "span" and "blank" in _class_tokens(attrs):
            start = _pos_to_offset(self._html, self.getpos())
            self.spans.append((start, _find_gt(self._html, start)))

    def handle_endtag(self, tag):
        if tag == "span" and self._stack:
            is_blank, start = self._stack.pop()
            if is_blank:
                end = _find_gt(self._html, _pos_to_offset(self._html, self.getpos()))
                self.spans.append((start, end))

    def feed_html(self, html: str) -> None:
        self._html = html
        self.feed(html)
        self.close()


def _annotate(front_html: str) -> tuple[str, int]:
    """返回（带 [空n] 标注的正面 HTML，空位数量）。"""
    annotator = _BlankAnnotator()
    annotator.feed_html(front_html)

    result = front_html
    for idx, (start, end) in enumerate(reversed(annotator.spans), start=1):
        number = len(annotator.spans) - idx + 1
        result = result[:start] + f"[空{number}]" + result[end:]
    return result, len(annotator.spans)


def annotate_blanks(front_html: str) -> str:
    """把正面 HTML 中每个 span.blank 按顺序替换为 [空1]、[空2]…。"""
    return _annotate(front_html)[0]


# ------------------------------ extract_card ------------------------------- #
def extract_card(front_html: str, back_html: str) -> dict:
    """提取卡片：返回 {"front", "answers", "count"}，数量不一致抛错。"""
    annotate_front, n_blanks = _annotate(front_html)
    answers = extract_answers(back_html)
    if n_blanks != len(answers):
        raise AnswerExtractError(
            f"正面空位 {n_blanks} 个，反面答案 {len(answers)} 个，数量不一致"
        )
    return {"front": annotate_front, "answers": answers, "count": len(answers)}