"""按明确长度读文件，允许大文件在处理当前块时预读下一块。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

_PREFETCH_AT = 100 * 1024 * 1024


def read_exact(fin, length):
    data = fin.read(length)
    if len(data) != length:
        raise ValueError("文件不完整或读取期间发生变化")
    return data


def read_blocks(fin, size, block_size, *, prefetch, tag_size=0):
    """逐块返回 (数据, 是否末块)。size 不含每块附加的认证标签。"""
    use_reader = prefetch and size >= _PREFETCH_AT and size > block_size
    with ThreadPoolExecutor(max_workers=1) if use_reader else nullcontext() as reader:
        pending = None
        remaining = size
        while remaining:
            count = min(remaining, block_size)
            data = pending.result() if pending else read_exact(fin, count + tag_size)
            remaining -= count
            if reader and remaining:
                next_size = min(remaining, block_size) + tag_size
                pending = reader.submit(read_exact, fin, next_size)
            yield data, remaining == 0
