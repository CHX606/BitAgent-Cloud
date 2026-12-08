"""Git quoted path encoding and decoding."""

from .errors import PatchParseError

_GIT_ESCAPES = {
    "a": 7,
    "b": 8,
    "t": 9,
    "n": 10,
    "v": 11,
    "f": 12,
    "r": 13,
    '"': 34,
    "\\": 92,
}


def _quote_git_path(path: str) -> str:
    """按 Git C 风格路径规则编码空格、控制字符和非 ASCII 字节。"""
    data = path.encode("utf-8")
    needs_quotes = any(byte <= 32 or byte >= 127 or byte in {34, 92} for byte in data)
    if not needs_quotes:
        return path

    encoded: list[str] = []
    escapes = {9: r"\t", 10: r"\n", 13: r"\r", 34: r"\"", 92: r"\\"}
    for byte in data:
        if byte in escapes:
            encoded.append(escapes[byte])
        elif 32 <= byte < 127:
            encoded.append(chr(byte))
        else:
            encoded.append(f"\\{byte:03o}")
    return f'"{"".join(encoded)}"'


def _decode_quoted_git_path(text: str, start: int) -> tuple[str, int]:
    """解码 Git 使用的双引号和 C 风格转义路径。"""
    data = bytearray()
    index = start + 1

    while index < len(text):
        character = text[index]
        if character == '"':
            try:
                return data.decode("utf-8"), index + 1
            except UnicodeDecodeError as exc:
                raise PatchParseError("补丁路径不是有效的 UTF-8") from exc

        if character != "\\":
            data.extend(character.encode("utf-8"))
            index += 1
            continue

        index += 1
        if index >= len(text):
            raise PatchParseError("补丁路径包含不完整的转义字符")

        escaped = text[index]
        if escaped in _GIT_ESCAPES:
            data.append(_GIT_ESCAPES[escaped])
            index += 1
            continue

        if escaped in "01234567":
            digits = escaped
            index += 1
            while index < len(text) and len(digits) < 3 and text[index] in "01234567":
                digits += text[index]
                index += 1
            data.append(int(digits, 8))
            continue

        raise PatchParseError("补丁路径包含不支持的转义字符")

    raise PatchParseError("补丁路径缺少结束引号")


def _split_git_words(text: str) -> list[str]:
    """切分 diff --git 行中的路径，同时保留安全的 Git 引号语义。"""
    words: list[str] = []
    index = 0

    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break

        if text[index] == '"':
            word, index = _decode_quoted_git_path(text, index)
        else:
            end = index
            while end < len(text) and not text[end].isspace():
                end += 1
            word = text[index:end]
            index = end

        if not word:
            raise PatchParseError("补丁包含空文件路径")
        words.append(word)

    return words


def _normalize_patch_path(path: str) -> str | None:
    if path == "/dev/null":
        return None
    if path.startswith(("a/", "b/")):
        path = path[2:]
    if not path:
        raise PatchParseError("补丁包含空文件路径")
    return path


def _parse_header_path(value: str) -> str | None:
    words = _split_git_words(value)
    if len(words) != 1:
        raise PatchParseError("补丁文件路径格式无效")
    return _normalize_patch_path(words[0])
