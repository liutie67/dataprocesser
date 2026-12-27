import base64
import hashlib
import hmac
import os
import uuid
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from threading import Lock

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from tqdm import tqdm

from video_crypt.key_manager import load_key
from video_crypt.streams import read_blocks
from video_crypt.utils import string_to_hash
from video_crypt.vcf3 import MAGIC as V3_MAGIC, VCF3


_V2_MAGIC = b"VCF2"
_MAC_SIZE = 32
_ORIGINAL_SIZE_BYTES = 8

_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_path_component(name, replacement="_", max_length=240):
    """清理单段路径名称，避免当前系统不支持的文件名字符。"""
    if name in (".", "..") or "/" in name or "\0" in name:
        raise ValueError(f"无效的路径名称: {name!r}")
    if os.name != "nt":
        return name or "unnamed"

    invalid_chars = '<>:"/\\|?*'
    sanitized = "".join(
        replacement if char in invalid_chars or ord(char) < 32 else char
        for char in name
    )
    sanitized = sanitized.rstrip(" .")
    if not sanitized:
        sanitized = "unnamed"

    stem, ext = os.path.splitext(sanitized)
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        sanitized = f"_{sanitized}"

    if len(sanitized) > max_length:
        stem, ext = os.path.splitext(sanitized)
        keep = max(1, max_length - len(ext))
        sanitized = f"{stem[:keep]}{ext}"

    return sanitized


class DecryptionTargets:
    """同一批次共享已分配的路径，预检及并发解密时目标可能还未写入。"""

    def __init__(self):
        self._paths = set()
        self._lock = Lock()

    def claim(self, path, overwrite):
        with self._lock:
            candidate = path
            if overwrite:
                if path in self._paths:
                    tqdm.write(f"注意：本批次多个文件将覆盖同一目标: {path}")
            else:
                stem, ext = os.path.splitext(path)
                counter = 1
                while candidate in self._paths or os.path.lexists(candidate):
                    candidate = f"{stem} ({counter}){ext}"
                    counter += 1
            self._paths.add(candidate)
            return candidate


def _temp_path_for(output_path):
    """为目标文件生成同目录临时文件路径，便于成功后原子替换。"""
    folder = os.path.dirname(output_path) or "."
    filename = os.path.basename(output_path)
    return os.path.join(folder, f".{filename}.{os.getpid()}.{uuid.uuid4().hex}.tmp")


def _chunk_bytes(chunk_size):
    """将分块大小对齐到 AES block，保证中间块可直接加解密。"""
    size = max(AES.block_size, chunk_size * chunk_size)
    return size - (size % AES.block_size)


def _new_file_hmac(key):
    mac_key = hashlib.sha256(b"video_crypt:v2:hmac:" + key).digest()
    return hmac.new(mac_key, digestmod=hashlib.sha256)


def check_output_path(path, *, directory=False):
    """预检尚未创建的目录和文件，检查已有父目录、权限和路径长度。"""
    target = Path(path).absolute()
    if not directory and target.is_dir():
        raise IsADirectoryError(path)
    parent = target if directory else target.parent
    while not parent.exists():
        if parent.is_symlink() or parent == parent.parent:
            raise FileNotFoundError(parent)
        parent = parent.parent
    if not parent.is_dir():
        raise NotADirectoryError(parent)
    if not os.access(parent, os.W_OK | os.X_OK):
        raise PermissionError(parent)
    # 由目标文件系统判断各段是否合法。APFS 的名称长度不能按 UTF-8 字节数判断。
    for part in target.relative_to(parent).parts:
        try:
            os.lstat(parent / part)
        except FileNotFoundError:
            pass
    if hasattr(os, "pathconf"):
        path_max = os.pathconf(parent, "PC_PATH_MAX")
        if path_max > 0 and len(os.fsencode(target)) >= path_max:
            raise ValueError(f"路径过长: {target}")


def _output_path_for_name(input_path, output_dir, original_name, dry_run, overwrite, targets):
    safe_name = sanitize_path_component(original_name)
    path = os.path.join(output_dir, safe_name)
    output_path = targets.claim(path, overwrite)
    if overwrite and os.path.exists(path) and os.path.samefile(input_path, path):
        raise ValueError("解密目标与源文件相同，无法覆盖")
    if safe_name != original_name:
        tqdm.write(f"文件名调整: {original_name} -> {safe_name}")
    if dry_run:
        if output_path != path:
            tqdm.write(f"[预检] 目标已存在，将自动改名: {path} -> {output_path}")
        elif os.path.exists(path):
            tqdm.write(f"[预检] 将覆盖已有文件: {path}")
        check_output_path(output_path)
        check_output_path(_temp_path_for(output_path))
    else:
        os.makedirs(output_dir, exist_ok=True)
    return output_path


@contextmanager
def _atomic_output(path):
    """只发布完整文件。异常时保留已有目标，清理本次的私有临时文件。"""
    temp_path = _temp_path_for(path)
    fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fout:
            yield fout
        os.replace(temp_path, path)
    except BaseException:
        Path(temp_path).unlink(missing_ok=True)
        raise


def encrypt_file_with_name(input_path, output_path, key, chunk_size=1024, *, dry_run=False,
                           prefetch=True):
    """使用 VCF3 加密文件名和内容。chunk_size 沿用原来的平方字节计法。"""
    if len(key) not in AES.key_size:
        raise ValueError("无效的 AES 密钥长度")
    name = os.path.basename(input_path).encode("utf-8")
    if dry_run:
        with open(input_path, "rb"):
            pass
        check_output_path(output_path)
        check_output_path(_temp_path_for(output_path))
        if os.path.exists(output_path):
            tqdm.write(f"[预检] 将覆盖已有密文: {output_path}")
        return output_path

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with _atomic_output(output_path) as fout, open(input_path, "rb") as fin:
        size = os.fstat(fin.fileno()).st_size
        stream = VCF3.write_header(fout, key, name, size, _chunk_bytes(chunk_size))
        stream.process(fin, fout, encrypt=True, prefetch=prefetch)
    return output_path


def _verify_mac(fin, file_mac):
    expected_mac = fin.read(_MAC_SIZE)
    if len(expected_mac) != _MAC_SIZE:
        raise ValueError("加密文件缺少 HMAC 校验")
    if not hmac.compare_digest(file_mac.digest(), expected_mac):
        raise ValueError("加密文件 HMAC 校验失败，文件可能已损坏")


def _last_plain_block(fin, key, content_iv, start, length):
    """预检只需解密最后一块。CBC 的前一密文块就是该块的 IV。"""
    if length < AES.block_size or length % AES.block_size:
        raise ValueError("加密文件内容不完整")
    fin.seek(start + length - min(length, 2 * AES.block_size))
    iv = content_iv if length == AES.block_size else fin.read(AES.block_size)
    return AES.new(key, AES.MODE_CBC, iv=iv).decrypt(fin.read(AES.block_size))


def _decrypt_v2_file(fin, resolve_path, key, chunk_size, dry_run, prefetch):
    content_iv = fin.read(AES.block_size)
    name_iv = fin.read(AES.block_size)
    name_len_bytes = fin.read(2)
    original_size_bytes = fin.read(_ORIGINAL_SIZE_BYTES)
    if (
        len(content_iv) != AES.block_size
        or len(name_iv) != AES.block_size
        or len(name_len_bytes) != 2
        or len(original_size_bytes) != _ORIGINAL_SIZE_BYTES
    ):
        raise ValueError("加密文件头不完整")

    name_len = int.from_bytes(name_len_bytes, "big")
    encrypted_name = fin.read(name_len)
    if len(encrypted_name) != name_len:
        raise ValueError("加密文件头不完整")

    header = b"".join(
        [
            _V2_MAGIC,
            content_iv,
            name_iv,
            name_len_bytes,
            original_size_bytes,
            encrypted_name,
        ]
    )
    file_mac = _new_file_hmac(key)
    file_mac.update(header)

    name_cipher = AES.new(key, AES.MODE_CBC, iv=name_iv)
    original_name = unpad(name_cipher.decrypt(encrypted_name), AES.block_size).decode("utf-8")
    output_path = resolve_path(original_name)

    ciphertext_start = fin.tell()
    ciphertext_len = os.fstat(fin.fileno()).st_size - ciphertext_start - _MAC_SIZE
    if ciphertext_len < AES.block_size or ciphertext_len % AES.block_size != 0:
        raise ValueError("加密文件内容不完整")

    chunk_bytes = _chunk_bytes(chunk_size)
    original_size = int.from_bytes(original_size_bytes, "big")

    blocks = read_blocks(fin, ciphertext_len, chunk_bytes, prefetch=prefetch)
    if dry_run:
        with closing(blocks):
            for chunk, _ in blocks:
                file_mac.update(chunk)
        _verify_mac(fin, file_mac)
        last = _last_plain_block(fin, key, content_iv, ciphertext_start, ciphertext_len)
        if ciphertext_len - AES.block_size + len(unpad(last, AES.block_size)) != original_size:
            raise ValueError("加密文件大小校验失败，文件可能已损坏")
        return output_path

    decryptor = Cipher(algorithms.AES(key), modes.CBC(content_iv)).decryptor()
    with _atomic_output(output_path) as fout, closing(blocks):
        for chunk, last in blocks:
            file_mac.update(chunk)
            if last:
                _verify_mac(fin, file_mac)
            plain = decryptor.update(chunk)
            if last:
                plain = unpad(plain + decryptor.finalize(), AES.block_size)
            fout.write(plain)
        if fout.tell() != original_size:
            raise ValueError("加密文件大小校验失败，文件可能已损坏")
    return output_path


def _unpad_legacy(data, allow_legacy_unpadded, path):
    try:
        return unpad(data, AES.block_size)
    except ValueError as exc:
        if not allow_legacy_unpadded:
            raise ValueError(
                "旧版文件 padding 校验失败，文件可能已损坏；"
                "仅在确认这是旧版无 padding 文件时开启 allow_legacy_unpadded。"
            ) from exc
        tqdm.write(f"旧版无 padding 兼容模式，无法校验完整性: {path}")
        return data


def _decrypt_legacy_file(fin, resolve_path, key, chunk_size, allow_legacy_unpadded, dry_run, prefetch):
    content_iv = fin.read(AES.block_size)
    name_iv = fin.read(AES.block_size)
    name_len_bytes = fin.read(2)
    name_len = int.from_bytes(name_len_bytes, "big")
    encrypted_name = fin.read(name_len)

    if (
        len(content_iv) != AES.block_size
        or len(name_iv) != AES.block_size
        or len(name_len_bytes) != 2
        or len(encrypted_name) != name_len
    ):
        raise ValueError("加密文件头不完整")

    name_cipher = AES.new(key, AES.MODE_CBC, iv=name_iv)
    original_name = unpad(name_cipher.decrypt(encrypted_name), AES.block_size).decode("utf-8")

    if dry_run:
        tqdm.write(f"[预检] 旧版格式 (legacy): {fin.name}")
    output_path = resolve_path(original_name)
    start = fin.tell()
    length = os.fstat(fin.fileno()).st_size - start
    if dry_run:
        last = _last_plain_block(fin, key, content_iv, start, length)
        _unpad_legacy(last, allow_legacy_unpadded, fin.name)
        return output_path

    if length < AES.block_size or length % AES.block_size:
        raise ValueError("加密文件内容不完整")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(content_iv)).decryptor()
    blocks = read_blocks(fin, length, _chunk_bytes(chunk_size), prefetch=prefetch)
    with _atomic_output(output_path) as fout, closing(blocks):
        for chunk, last in blocks:
            plain = decryptor.update(chunk)
            if last:
                plain = _unpad_legacy(plain + decryptor.finalize(), allow_legacy_unpadded, fin.name)
            fout.write(plain)
        if fin.read(1):
            raise ValueError("读取期间文件大小发生变化")
    return output_path


def decrypt_file_with_name(input_path, output_dir, key, chunk_size=1024, allow_legacy_unpadded=False,
                           *, dry_run=False, overwrite=True, targets=None, prefetch=True):
    """解密成功后默认覆盖同名文件。overwrite=False 时追加序号。dry_run 只校验并返回预计输出路径。"""
    if targets is None:
        targets = DecryptionTargets()

    def resolve_path(original_name):
        return _output_path_for_name(input_path, output_dir, original_name, dry_run, overwrite, targets)

    with open(input_path, "rb") as fin:
        magic = fin.read(len(_V2_MAGIC))
        if magic == V3_MAGIC:
            stream, name = VCF3.read_header(fin, key)
            output_path = resolve_path(name)
            with nullcontext() if dry_run else _atomic_output(output_path) as fout:
                stream.process(fin, fout, encrypt=False, prefetch=prefetch)
            return output_path
        if magic == _V2_MAGIC:
            return _decrypt_v2_file(fin, resolve_path, key, chunk_size, dry_run, prefetch)

        fin.seek(0)
        return _decrypt_legacy_file(fin, resolve_path, key, chunk_size, allow_legacy_unpadded, dry_run, prefetch)


def encrypt_folder_name(folder_name, key, *, dry_run=False):
    """
    加密文件夹名称（使用随机IV）
    :param key: 32字节AES密钥
    :param folder_name: 要加密的文件夹名
    :return: 固定长度的安全Base64字符串（无等号，特殊字符已替换）
    """
    padded = pad(folder_name[:30].encode("utf-8"), AES.block_size)
    if dry_run:
        if len(key) not in AES.key_size:
            raise ValueError("无效的 AES 密钥长度")
        # 以等长随机数据模拟目录名，预检不执行加密。
        combined = os.urandom(AES.block_size + len(padded))
    else:
        cipher = AES.new(key, AES.MODE_CBC)
        combined = cipher.iv + cipher.encrypt(padded)
    b64_str = base64.b64encode(combined).decode("utf-8")
    safe_str = b64_str.replace("+", "-").replace("/", "_").rstrip("=")

    return safe_str


def decrypt_folder_name(encrypted_str, key):
    """
    解密文件夹名称
    :param key: 32字节AES密钥
    :param encrypted_str: encrypt_folder_name()返回的字符串
    :return: 原始文件夹名
    """
    restored = encrypted_str.replace("-", "+").replace("_", "/")
    padding = "=" * ((4 - len(restored) % 4) % 4)
    combined = base64.b64decode(restored + padding)

    iv = combined[:AES.block_size]
    encrypted = combined[AES.block_size:]

    cipher = AES.new(key, AES.MODE_CBC, iv)
    decrypted = unpad(cipher.decrypt(encrypted), AES.block_size)

    return decrypted.decode("utf-8")


if __name__ == "__main__":
    import time

    key = load_key()
    print(f"使用的秘钥：\n{key}")
    print(type(key))
    print(len(key))
    print(base64.b64encode(key))

    input_path = "/path/to/video.mp4"
    filename = input_path.split("/")[-1].split(".")[0]
    enc_name = string_to_hash(filename, 16)
    start_time = time.time()
    encrypt_file_with_name(input_path, f"encrypted/encrypted-{enc_name}", key)
    encrypt_time = time.time() - start_time

    decrypt_file_with_name(f"encrypted/encrypted-{enc_name}", "decrypted", key)
    decrypt_time = time.time() - start_time

    file_size = os.path.getsize(input_path) / (1024 * 1024)
    print(f"加密过程，用时:{encrypt_time:.1f}，速度:{file_size / encrypt_time:.2f} MB/s")
    print(f"解密过程，用时:{decrypt_time:.1f}，速度:{file_size / decrypt_time:.2f} MB/s")
