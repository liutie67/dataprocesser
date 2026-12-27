"""VCF3 分块 AES-256-GCM。固定头作为每条记录的 AAD，文件内序号作为 nonce。"""

import os
import struct
from contextlib import closing
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from video_crypt.streams import read_blocks, read_exact


MAGIC = b"VCF3"
_AES_256_GCM = 1
# 魔数、算法、每文件随机盐、明文块大小、原始大小、UTF-8 文件名长度。
_HEADER = struct.Struct(">4sB32sIQH")
_TAG_SIZE = 16
_MAX_BLOCK = 16 * 1024 * 1024


def _cipher(key, salt):
    file_key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt, info=b"video_crypt:VCF3:AES-256-GCM",
    ).derive(key)
    return AESGCM(file_key)


@dataclass(frozen=True)
class VCF3:
    header: bytes
    cipher: AESGCM
    size: int
    block_size: int

    @classmethod
    def write_header(cls, fout, key, name, size, block_size):
        salt = os.urandom(32)
        block_size = min(block_size, _MAX_BLOCK)
        header = _HEADER.pack(MAGIC, _AES_256_GCM, salt, block_size, size, len(name))
        cipher = _cipher(key, salt)
        # 序号 0 专用于文件名，空文件也有完整的认证标签。
        fout.write(header + cipher.encrypt(bytes(12), name, header))
        return cls(header, cipher, size, block_size)

    @classmethod
    def read_header(cls, fin, key):
        """调用方已读过魔数。先认证文件名，再用它构造目标路径。"""
        header = MAGIC + read_exact(fin, _HEADER.size - len(MAGIC))
        _, algorithm, salt, block_size, size, name_len = _HEADER.unpack(header)
        if algorithm != _AES_256_GCM:
            raise ValueError(f"不支持的 VCF3 算法编号: {algorithm}")
        if not 16 <= block_size <= _MAX_BLOCK or not name_len:
            raise ValueError("VCF3 文件头无效")
        cipher = _cipher(key, salt)
        encrypted_name = read_exact(fin, name_len + _TAG_SIZE)
        try:
            name = cipher.decrypt(bytes(12), encrypted_name, header).decode("utf-8")
        except InvalidTag as exc:
            raise ValueError("VCF3 文件头认证失败，密钥错误或文件已损坏") from exc

        blocks = (size + block_size - 1) // block_size
        if os.fstat(fin.fileno()).st_size != fin.tell() + size + blocks * _TAG_SIZE:
            raise ValueError("VCF3 密文长度与文件头不符")
        return cls(header, cipher, size, block_size), name

    def process(self, fin, fout, *, encrypt, prefetch):
        """最多预读一块。预检时 fout 为 None，仍逐块验证全部标签。"""
        input_extra = 0 if encrypt else _TAG_SIZE
        output_extra = _TAG_SIZE if encrypt else 0
        transform = self.cipher.encrypt_into if encrypt else self.cipher.decrypt_into
        output = memoryview(bytearray(min(self.block_size, self.size) + output_extra))
        blocks = read_blocks(fin, self.size, self.block_size, prefetch=prefetch, tag_size=input_extra)
        with closing(blocks):
            for index, (data, _) in enumerate(blocks, start=1):
                block = output[:len(data) - input_extra + output_extra]
                try:
                    transform(index.to_bytes(12, "big"), data, self.header, block)
                except InvalidTag as exc:
                    raise ValueError(f"VCF3 第 {index} 块认证失败，文件可能已损坏") from exc
                if fout is not None:
                    fout.write(block)
        if fin.read(1):
            raise ValueError("文件尾存在多余数据或读取期间文件大小发生变化")
