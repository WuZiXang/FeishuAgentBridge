"""Feishu cannot open links into the agent's filesystem. Never resolve or read their targets."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from urllib.parse import unquote

from bridge.feishu.outbox import DOC_EXTS, IMAGE_EXTS


_CODE = re.compile(
    r"(?ms)^ {0,3}(?P<back>\x60{3,})[^\x60\n]*\n.*?(?:^ {0,3}(?P=back)\x60*[ \t]*\r?$|\Z)"
    r"|^ {0,3}(?P<tilde>~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=tilde)~*[ \t]*\r?$|\Z)"
    r"|(?<!\x60)(?P<tick>\x60+)(?!\x60)[^\n]*?(?<!\x60)(?P=tick)(?!\x60)"
)
_LOCAL_PREFIX = r"(?:file:/{1,3}|sandbox:/|vscode:(?://)?|/?[a-z]:[/\\]|\\\\)"
_LINK = re.compile(
    r'!?\[(?P<label>(?:\\[^\n]|[^\\\[\]\n]|\[[^\]\n]*\])*)\]\(\s*'
    rf'|<(?!/[a-z][\w:-]*\s*>)(?P<angle>(?:{_LOCAL_PREFIX}|[.~]?\.?/)[^<>\r\n]+)>'
    r'|(?P<web>https?://[^\s<>\[\]，。；！？]+)'
    rf'|(?<![a-z0-9_])(?P<bare>{_LOCAL_PREFIX}(?:'
    r'[^<>\r\n|，。；！？、]*?\.[a-z0-9]{1,12}(?::\d+(?::\d+)?)?(?=$|[\s.,;:!?，。；！？、)）》」])'
    r'|[^\s<>()，。；]+))', re.I,
)
_HTML_LINK = re.compile(
    r"""<a\s+[^>]*?\bhref\s*=\s*(?P<q>["'])(?P<target>.*?)(?P=q)[^>]*>(?P<label>.*?)</a\s*>""",
    re.I | re.S,
)
_REFERENCE = re.compile(
    r"""(?m)^ {0,3}\[(?!\^)([^\]\n]+)\]:[ \t]*(<[^>\n]+>|[^\s]+)"""
    r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*\r?$"""
)
_TITLE = re.compile(r"""\s+(?:"[^"]*"|'[^']*'|\([^()]*\))$""")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)
_FORMATS = DOC_EXTS | IMAGE_EXTS | {".mp4"}
_NAMED_FILE = re.compile(r"附件[ \t：:]*[《「]([^《》「」\n/\\]+)[》」]")
_DELIVERY_REQUEST = re.compile(
    r"发(?:回|给我|我)|(?:请|帮我|麻烦)?发(?:一份|一下|下)?(?:完整|分析|测试|原始|逐场)?"
    r"(?:数据|文件|报告|表格|明细|附件)|(?:生成|导出|交付|下载).{0,10}(?:文件|表格|报告|文档|明细)|"
    r"(?:附件|文件|报告|数据|表格).{0,5}(?:已保存|已生成|给我)|(?:作为|作为一个|见|详见|请查收)附件|"
    r"附件[：:《]|(?:attach|export|deliver|download)\b", re.I,
)


def delivery_requested(request: str, reply: str) -> bool:
    """Source citations are cleaned too, but do not initiate a second model turn."""
    if re.search(r"(?:不要|无需|不用|不发|不需要).{0,3}(?:附件|发文件)", request):
        return False
    return bool(_DELIVERY_REQUEST.search(request) or _DELIVERY_REQUEST.search(reply)
                or re.search(r"[/\\](?:\.tmpfiles|outbox)[/\\]|sandbox:/mnt/data/", reply, re.I))


def _local_name(target: str) -> str:
    value = unquote(_TITLE.sub("", target).strip("<> ")).replace("\\", "/")
    if not value or value.startswith("#") or target.startswith("//"):
        return ""
    if re.match(r"^(?:www\.|(?:[a-z0-9-]+\.)+[a-z]{2,}/)", value, re.I):
        return ""
    if _SCHEME.match(value) and not re.match(_LOCAL_PREFIX, value, re.I):
        return ""
    path = re.split(r"[?#]", value, maxsplit=1)[0]
    name = PurePosixPath(re.sub(r":\d+(?::\d+)?$", "", path)).name
    if "/" not in path and not PurePosixPath(name).suffix:
        return ""
    return name or "本地文件"


def feishu_text(text: str, artifacts: set[str] | None = None) -> str:
    """Keep readable labels. Collect candidate filenames separately for delivery reconciliation."""
    if not text or not any(token in text.lower() for token in ("[", ":", "\\", "<", "《", "「")):
        return text
    # Keep code opaque inside prose and allow inline-code filenames inside link labels.
    marker = "\ue000"
    decoded = unquote(text)
    while marker in decoded:
        marker += "\ue001"
    samples = []

    def protect(match: re.Match) -> str:
        samples.append(match[0])
        return f"{marker}{len(samples)-1};"

    masked = _CODE.sub(protect, text)
    if artifacts is not None:
        for match in _NAMED_FILE.finditer(masked):
            name = match[1].strip()
            if PurePosixPath(name).suffix.lower() in _FORMATS:
                artifacts.add(name)
    placeholders = re.compile(re.escape(marker) + r"(\d+);")

    def restore(value: str) -> str:
        return placeholders.sub(lambda m: samples[int(m[1])], value)

    def label(name: str, caption: str = "") -> str:
        if artifacts is not None and PurePosixPath(name).suffix.lower() in _FORMATS:
            artifacts.add(name)
        if not caption or re.match(r"^(?:/?[a-z]:[/\\]|[/\\~.]|file:|sandbox:)", restore(caption).strip("\x60"), re.I):
            return name
        return caption

    refs = {match[1].casefold(): name for match in _REFERENCE.finditer(masked)
            if (name := _local_name(match[2]))}

    def reference(match: re.Match) -> str:
        name = refs.get((match[2] or match[1]).casefold())
        return label(name, match[1]) if name else match[0]

    if refs:
        masked = _REFERENCE.sub(lambda m: "" if m[1].casefold() in refs else m[0], masked)
        masked = re.sub(r"!?\[([^\]\n]+)\](?:\[([^\]\n]*)\]|(?![\[(]))", reference, masked)
    masked = _HTML_LINK.sub(
        lambda m: label(name, m["label"]) if (name := _local_name(m["target"])) else m[0], masked
    )
    pieces = []
    start = 0
    for match in _LINK.finditer(masked):
        if match.start() < start:
            continue
        end = match.end()
        if match["web"]:
            pieces.append(masked[start:end])
            start = end
            continue
        target = match["angle"] or match["bare"]
        if target is None:
            # Match the entire destination, including balanced parentheses in filenames.
            pos = end
            depth = 1
            angle = masked.startswith("<", pos)
            while pos < len(masked) and masked[pos] != "\n":
                char = masked[pos]
                if angle:
                    angle = char != ">"
                elif char == "\\" and masked[pos + 1:pos + 2] in ("(", ")"):
                    pos += 1
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if not depth:
                        break
                pos += 1
            if depth:
                continue
            target = masked[end:pos].strip()
            end = pos + 1
        name = _local_name(target)
        pieces.extend((masked[start:match.start()], label(name, match["label"] or "") if name else masked[match.start():end]))
        start = end
    pieces.append(masked[start:])
    return restore("".join(pieces))
