class PatchParseError(ValueError):
    """补丁不是受支持的安全文本补丁。"""


class PatchFileLimitError(PatchParseError):
    """Begin Patch 在转换前已经超过文件数量上限。"""

    def __init__(self, count: int, limit: int) -> None:
        super().__init__(f"补丁涉及 {count} 个路径，超过上限 {limit}")
        self.count = count
        self.limit = limit
