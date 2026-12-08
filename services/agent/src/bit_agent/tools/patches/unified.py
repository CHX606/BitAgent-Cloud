"""Inspect unified diff headers independently of hunk contents."""

import re

from .errors import PatchParseError
from .paths import _normalize_patch_path, _parse_header_path, _split_git_words

_HUNK_HEADER = re.compile(
    r"^@@ -(?:\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?:\d+)(?:,(?P<new_count>\d+))? @@"
)


_MISSING = object()


def _consume_hunk(line: str, old: int, new: int) -> tuple[int, int]:
    if not line or line[0] not in " +-":
        raise PatchParseError("补丁区块内容格式无效")
    old -= line[0] in " -"
    new -= line[0] in " +"
    if min(old, new) < 0:
        raise PatchParseError("补丁区块行数与头部不一致")
    return old, new


class _Headers:
    def __init__(self):
        self.paths: dict[str, None] = {}
        self.old = _MISSING
        self.deletes = False

    def add(self, path: str | None) -> None:
        if path is not None:
            self.paths[path] = None

    def read(self, line: str) -> None:
        if line.startswith("diff --git "):
            if self.old is not _MISSING:
                raise PatchParseError("补丁缺少新文件路径")
            words = _split_git_words(line.removeprefix("diff --git "))
            if len(words) != 2:
                raise PatchParseError("diff --git 必须包含两个文件路径")
            for word in words:
                self.add(_normalize_patch_path(word))
        elif line.startswith("--- "):
            if self.old is not _MISSING:
                raise PatchParseError("补丁文件头不完整")
            self.old = _parse_header_path(line[4:])
        elif line.startswith("+++ "):
            if self.old is _MISSING:
                raise PatchParseError("补丁缺少旧文件路径")
            new = _parse_header_path(line[4:])
            self.deletes |= isinstance(self.old, str) and new is None
            self.add(self.old)
            self.add(new)
            self.old = _MISSING
        elif line.startswith("deleted file mode "):
            self.deletes = True
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            self.add(_parse_header_path(line.split(" ", 2)[2]))
        elif line.startswith(("GIT binary patch", "Binary files ")):
            raise PatchParseError("第一版 apply_patch 不支持二进制补丁")


def _parse_patch_changes(patch: str) -> tuple[list[str], bool]:
    headers = _Headers()
    old = new = 0
    for line in patch.splitlines():
        if line == r"\ No newline at end of file":
            continue
        if old or new:
            old, new = _consume_hunk(line, old, new)
        elif line.startswith("@@"):
            match = _HUNK_HEADER.match(line)
            if match is None:
                raise PatchParseError("补丁区块头格式无效")
            old, new = (int(match[name] or "1") for name in ("old_count", "new_count"))
        else:
            headers.read(line)
    if headers.old is not _MISSING:
        raise PatchParseError("补丁缺少新文件路径")
    if old or new:
        raise PatchParseError("补丁区块内容不完整")
    if not headers.paths:
        raise PatchParseError("补丁中没有可识别的文件路径")
    return list(headers.paths), headers.deletes


def affected_paths(patch: str) -> list[str]:
    """解析补丁涉及的全部旧路径和新路径。"""
    return _parse_patch_changes(patch)[0]


def patch_deletes_files(normalized_patch: str) -> bool:
    """供权限关卡识别已规范化补丁的删除语义。"""
    return _parse_patch_changes(normalized_patch)[1]


def patch_changed_lines(patch: object) -> int:
    """补丁新增和删除的行数（git diff 与 *** Begin Patch 两种格式），用于判断改动大小。"""
    if not isinstance(patch, str):
        return 0
    return sum(
        1
        for line in patch.splitlines()
        if line[:1] in {"+", "-"} and not line.startswith(("+++", "---"))
    )
