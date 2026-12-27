import hashlib
import hmac
import io
import struct
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from Crypto.Cipher import AES
from Crypto.Hash import SHA256
from Crypto.Protocol.KDF import HKDF
from Crypto.Util.Padding import pad

from video_crypt import (
    decrypt_file_with_name,
    encrypt_file_with_name,
    generate_and_save_key,
    mediatranscryption,
)


class MediaTranscryptionTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.key_path = self.base / "test.aes"
        self.key = generate_and_save_key(self.key_path)
        self.src = self.base / "source"
        self.src.mkdir()
        self.dst = self.base / "target"

    def process(self, encrypt=False, **kwargs):
        return mediatranscryption(
            self.src, self.dst, encrypt=encrypt, key_path=self.key_path, **kwargs,
        )

    def legacy(self, name, data, *, padded=True):
        content = AES.new(self.key, AES.MODE_CBC)
        filename = AES.new(self.key, AES.MODE_CBC)
        encrypted_name = filename.encrypt(pad(name.encode(), AES.block_size))
        return (content.iv + filename.iv + len(encrypted_name).to_bytes(2, "big")
                + encrypted_name + content.encrypt(pad(data, AES.block_size) if padded else data))

    def v2(self, name, data):
        # 按历史格式构造，不能依赖当前默认写入版本。
        legacy = self.legacy(name, data)
        payload = b"VCF2" + legacy[:34] + len(data).to_bytes(8, "big") + legacy[34:]
        mac_key = hashlib.sha256(b"video_crypt:v2:hmac:" + self.key).digest()
        return payload + hmac.digest(mac_key, payload, "sha256")

    def test_mixed_formats_and_existing_keys(self):
        for size in (16, 24, 32):
            with self.subTest(key_bytes=size):
                self.key_path = self.base / f"key-{size}.aes"
                self.key = generate_and_save_key(self.key_path, size=size)
                before = self.key_path.read_bytes()
                data = bytes(range(256)) * 4097
                (self.src / "legacy").write_bytes(self.legacy("old.dat", data))
                (self.src / "v2").write_bytes(self.v2("v2.dat", data))
                original = self.base / "中文.dat"
                original.write_bytes(data)
                encrypt_file_with_name(original, self.src / "v3", self.key)
                self.assertEqual((self.src / "v3").read_bytes()[:4], b"VCF3")
                self.assertFalse(self.process(dry_run=True))
                self.assertFalse(self.process(delete_source=True))
                for name in ("old.dat", "v2.dat", original.name):
                    self.assertEqual((self.dst / name).read_bytes(), data)
                self.assertEqual(self.key_path.read_bytes(), before)
                self.assertFalse(list(self.src.iterdir()))

    def test_v3_chunk_boundaries_and_random_salt(self):
        original = self.base / "视频.mp4"
        encrypted = self.src / "encrypted"
        for size in (0, 1, 15, 16, 17, 255, 256, 257, 513):
            with self.subTest(size=size):
                data = b"x" * size
                original.write_bytes(data)
                encrypt_file_with_name(original, encrypted, self.key, chunk_size=16)
                first = encrypted.read_bytes()
                encrypt_file_with_name(original, encrypted, self.key, chunk_size=16)
                self.assertNotEqual(first, encrypted.read_bytes())
                # 解密按头中的块大小读取，无须重复传入加密时的 chunk_size。
                decrypt_file_with_name(encrypted, self.dst, self.key)
                self.assertEqual((self.dst / original.name).read_bytes(), data)

    def test_v3_format_matches_independent_aes_gcm(self):
        # 用 PyCryptodome 独立生成预期字节，防止读写实现同时偏离格式。
        plain = self.src / "片段.mp4"
        data = bytes(range(33))
        plain.write_bytes(data)
        encrypt_file_with_name(plain, self.dst, self.key, chunk_size=4)
        actual = self.dst.read_bytes()
        salt = actual[5:37]
        name = plain.name.encode()
        header = struct.pack(">4sB32sIQH", b"VCF3", 1, salt, 16, len(data), len(name))
        key = HKDF(self.key, 32, salt, SHA256, context=b"video_crypt:VCF3:AES-256-GCM")
        expected = header
        for index, record in enumerate((name, data[:16], data[16:32], data[32:])):
            cipher = AES.new(key, AES.MODE_GCM, nonce=index.to_bytes(12, "big"))
            cipher.update(header)
            ciphertext, tag = cipher.encrypt_and_digest(record)
            expected += ciphertext + tag
        self.assertEqual(actual, expected)

    def test_v3_rejects_tampering_without_replacing_or_deleting(self):
        self.dst.mkdir()
        target = self.dst / "clip"
        target.write_bytes(b"a" * 256 + b"b" * 256)
        source = self.src / "bad"
        encrypt_file_with_name(target, source, self.key, chunk_size=16)
        target.write_bytes(b"keep")
        data = source.read_bytes()
        wrong_key = bytes(x ^ 1 for x in self.key)
        with self.assertRaisesRegex(ValueError, "认证失败"):
            decrypt_file_with_name(source, self.dst, wrong_key)
        # 文件头、文件名、内容、末块标签、长度、记录顺序。
        record = 256 + 16
        swapped = data[:-2 * record] + data[-record:] + data[-2 * record:-record]
        cases = [data[:7], data[:-1], data + b"x", swapped]
        for offset in (4, 5, 52, -record - 1, -1):
            bad = bytearray(data)
            bad[offset] ^= 1
            cases.append(bytes(bad))
        for index, bad in enumerate(cases):
            source.write_bytes(bad)
            for dry_run in (True, False):
                with self.subTest(case=index, dry_run=dry_run):
                    failures = self.process(dry_run=dry_run, delete_source=True,
                                            allow_legacy_unpadded=True)
                    self.assertEqual([p for p, _ in failures], [str(source)])
                    self.assertEqual(source.read_bytes(), bad)
                    self.assertEqual(target.read_bytes(), b"keep")
                    self.assertEqual(list(self.dst.iterdir()), [target])

    def test_prefetch_and_single_thread(self):
        original = self.src / "data"
        original.write_bytes(b"p" * (2**20 + 1))
        with (patch("video_crypt.streams._PREFETCH_AT", 1024),
              patch("video_crypt.streams.ThreadPoolExecutor", wraps=ThreadPoolExecutor) as pool):
            self.assertFalse(self.process(encrypt=True, use_multithreading=False))
            self.assertFalse(self.process(encrypt=True, num_threads=1))
            pool.assert_not_called()
            self.assertFalse(self.process(encrypt=True, num_threads=2))
            pool.assert_called_once_with(max_workers=1)
            self.src, self.dst = self.dst, self.base / "recovered"
            self.assertFalse(self.process(num_threads=2))
            self.assertEqual(pool.call_count, 2)
        self.assertEqual((self.dst / original.name).read_bytes(), original.read_bytes())

    def test_prefetch_failure_preserves_source_and_cleans_temp(self):
        original = self.src / "data"
        original.write_bytes(b"x" * (2**20 + 1))
        with (patch("video_crypt.streams._PREFETCH_AT", 1024),
              patch("video_crypt.streams.read_exact", side_effect=[
                  b"x" * 2**20, OSError("模拟预读失败"),
              ])):
            failures = self.process(encrypt=True, num_threads=2, delete_source=True)
        self.assertIsInstance(failures[0][1], OSError)
        self.assertTrue(original.exists())
        self.assertFalse(list(self.dst.iterdir()))

    def test_dry_run_distinguishes_legacy_padding(self):
        padded = self.src / "padded"
        raw = self.src / "raw"
        padded.write_bytes(self.legacy("图片.jpg", b"photo"))
        raw.write_bytes(self.legacy("video.mp4", b"x" * 32, padded=False))
        before = {p: p.read_bytes() for p in self.src.iterdir()}
        failures = self.process(dry_run=True, delete_source=True)
        self.assertEqual([p for p, _ in failures], [str(raw)])
        self.assertIn("allow_legacy_unpadded", str(failures[0][1]))
        self.assertIn(f"(legacy): {padded}", self.log.getvalue())
        self.assertFalse(self.process(dry_run=True, allow_legacy_unpadded=True, delete_source=True))
        self.assertEqual(before, {p: p.read_bytes() for p in self.src.iterdir()})
        self.assertFalse(self.dst.exists())

    def test_delete_only_successes_in_compatibility_mode(self):
        (self.src / "raw").write_bytes(self.legacy("raw.txt", b"x" * 16, padded=False))
        modern = self.base / "v2.txt"
        modern.write_bytes(b"modern")
        encrypt_file_with_name(modern, self.src / "modern", self.key)
        broken = self.src / "broken"
        broken.write_bytes(b"bad")
        failures = self.process(allow_legacy_unpadded=True, delete_source=True)
        self.assertEqual([p for p, _ in failures], [str(broken)])
        self.assertEqual(list(self.src.iterdir()), [broken])
        self.assertEqual((self.dst / "raw.txt").read_bytes(), b"x" * 16)
        self.assertEqual((self.dst / "v2.txt").read_bytes(), b"modern")

    def test_strict_legacy_failure_preserves_source_and_existing_target(self):
        self.dst.mkdir()
        target = self.dst / "old.txt"
        target.write_bytes(b"keep")
        source = self.src / "raw"
        source.write_bytes(self.legacy("old.txt", b"x" * 16, padded=False))
        failures = self.process(overwrite=True, delete_source=True)
        self.assertEqual([p for p, _ in failures], [str(source)])
        self.assertTrue(source.exists())
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertEqual(list(self.dst.iterdir()), [target])
        self.assertFalse(self.process(overwrite=True, allow_legacy_unpadded=True))
        self.assertTrue(source.exists())
        self.assertEqual(target.read_bytes(), b"x" * 16)

    def test_overwrite_cannot_replace_own_source(self):
        source = self.src / "same"
        original = self.legacy("same", b"keep")
        source.write_bytes(original)
        self.dst = self.src
        for dry_run in (True, False):
            failures = self.process(overwrite=True, delete_source=True, dry_run=dry_run)
            self.assertEqual([p for p, _ in failures], [str(source)])
            self.assertEqual(source.read_bytes(), original)

    def test_repeat_decrypt(self):
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                name = f"{legacy}.txt"
                src = self.src / name
                original = self.base / name
                original.write_bytes(b"data")
                if legacy:
                    src.write_bytes(self.legacy(name, b"data"))
                else:
                    encrypt_file_with_name(original, src, self.key)
                self.assertFalse(self.process())
                target = self.dst / name
                target.write_bytes(b"old")
                self.assertFalse(self.process(dry_run=True))
                self.assertIn(f"将覆盖已有文件: {target}", self.log.getvalue())
                self.assertEqual(target.read_bytes(), b"old")
                self.assertFalse(self.process())
                self.assertEqual(target.read_bytes(), b"data")
                duplicate = self.dst / f"{legacy} (1).txt"
                self.assertFalse(duplicate.exists())
                self.assertFalse(self.process(overwrite=False))
                self.assertEqual(duplicate.read_bytes(), b"data")
                self.assertTrue(src.exists())
                src.unlink()

    def test_single_file_overwrites_by_default(self):
        source = self.src / "encrypted"
        source.write_bytes(self.legacy("same.txt", b"new"))
        self.dst.mkdir()
        target = self.dst / "same.txt"
        target.write_bytes(b"old")
        decrypt_file_with_name(source, self.dst, self.key)
        self.assertEqual(target.read_bytes(), b"new")
        self.assertEqual(list(self.dst.iterdir()), [target])

    def test_corrupt_v2_keeps_both_files(self):
        self.dst.mkdir()
        target = self.dst / "test.txt"
        target.write_bytes(b"x" * (2 ** 20 + 1))
        source = self.src / "bad"
        source.write_bytes(self.v2(target.name, target.read_bytes()))
        data = bytearray(source.read_bytes())
        data[100] ^= 1
        source.write_bytes(data)
        target.write_bytes(b"keep")
        for dry_run in (True, False):
            failures = self.process(dry_run=dry_run, overwrite=True, delete_source=True,
                                    allow_legacy_unpadded=True, use_multithreading=False)
            self.assertIn("HMAC", str(failures[0][1]))
            self.assertEqual(target.read_bytes(), b"keep")
            self.assertEqual(list(self.dst.iterdir()), [target])
            self.assertEqual(source.read_bytes(), data)

    def test_parallel_decrypt_reserves_names_before_writing(self):
        contents = {b"x" * i for i in range(1, 9)}
        for index, data in enumerate(contents):
            (self.src / str(index)).write_bytes(self.legacy("same.txt", data))
        self.assertFalse(self.process(dry_run=True, overwrite=False))
        self.assertIn("same (7).txt", self.log.getvalue())
        self.assertFalse(self.dst.exists())
        self.assertFalse(self.process(delete_source=True, overwrite=False))
        self.assertEqual({p.read_bytes() for p in self.dst.iterdir()}, contents)
        self.assertFalse(list(self.src.iterdir()))

    def test_nested_round_trip_and_dry_run(self):
        folder = self.src / "素材"
        folder.mkdir()
        for size in (0, 16, 2 ** 20 + 17):
            (folder / f"{size}.txt").write_bytes(b"a" * size)
        self.assertFalse(self.process(encrypt=True))
        for path in self.dst.rglob("*"):
            if path.is_file():
                with path.open("rb") as fin:
                    self.assertEqual(fin.read(4), b"VCF3")
        output = self.base / "output"
        for dry_run in (True, False):
            failures = mediatranscryption(
                self.dst, output, key_path=self.key_path, encrypt=False, dry_run=dry_run,
            )
            self.assertFalse(failures)
            self.assertEqual(output.exists(), not dry_run)
        for file in folder.iterdir():
            self.assertEqual((output / folder.name / file.name).read_bytes(), file.read_bytes())

    def test_dry_run_checks_names_under_missing_target(self):
        (self.src / "long").write_bytes(self.legacy("x" * 300, b"data"))
        failures = self.process(dry_run=True)
        self.assertEqual(len(failures), 1)
        self.assertFalse(self.dst.exists())

    def test_encrypt_dry_run_no_side_effects(self):
        folder = self.src / "中文"
        folder.mkdir()
        (folder / "clip.mp4").write_bytes(b"video")
        (folder / "photo.jpg").write_bytes(b"picture")
        detached = self.base / "preview"
        with (patch("video_crypt.pipeline.generate_video_preview") as preview,
              patch("video_crypt.crypt.AES.new") as cipher,
              patch("video_crypt.vcf3._cipher") as v3_cipher):
            failures = self.process(encrypt=True, dry_run=True, save_mapping=True,
                                    save_preview=True, detached_prevew=detached, logging=True,
                                    mapping_pictures=True, delete_source=True)
            preview.assert_not_called()
            cipher.assert_not_called()
            v3_cipher.assert_not_called()
        self.assertFalse(failures)
        self.assertFalse(self.dst.exists())
        self.assertFalse(detached.exists())
        self.assertEqual(len(list(folder.iterdir())), 2)

    def test_folder_prompt_visible_before_input_and_progress_resumes(self):
        folder = self.src / "23-12-2025-tmp-25"
        folder.mkdir()
        for i in range(4):
            (folder / str(i)).write_bytes(self.legacy(f"{i}.txt", b"x" * 16, padded=False))

        answers = iter(["?", "y"])

        def answer():
            text = self.log.getvalue()
            self.assertIn(f"无法解密文件夹名: {folder.name}", text)
            self.assertTrue(text.endswith("选择操作 [y=保持原名 / n=跳过 / end=停止解密 / all=全部保持]:\n"))
            return next(answers)

        with patch("builtins.input", side_effect=answer):
            self.assertFalse(self.process(num_threads=2, allow_legacy_unpadded=True, delete_source=True))
        text = self.log.getvalue()
        self.assertIn("无效选项", text)
        self.assertIn("6/6", text.split("选择操作")[-1])
        self.assertEqual(len(list((self.dst / folder.name).iterdir())), 4)

    def test_all_keeps_subdirectories_without_prompting_again(self):
        folder = self.src / "plain" / "nested"
        folder.mkdir(parents=True)
        (folder / "file").write_bytes(self.legacy("data.txt", b"data"))
        with patch("builtins.input", return_value="all") as prompt:
            self.assertFalse(self.process())
        prompt.assert_called_once()
        self.assertEqual((self.dst / "plain" / "nested" / "data.txt").read_bytes(), b"data")
        self.assertIn("4/4", self.log.getvalue())

    def test_skip_counts_entire_subtree_in_progress(self):
        folder = self.src / "plain" / "nested"
        folder.mkdir(parents=True)
        (folder / "file").write_bytes(self.legacy("data.txt", b"data"))
        with patch("builtins.input", return_value="n") as prompt:
            self.assertFalse(self.process())
        prompt.assert_called_once()
        self.assertFalse((self.dst / "plain").exists())
        self.assertIn("4/4", self.log.getvalue())

    def test_end_stops_before_decrypting_folder(self):
        folder = self.src / "plain"
        folder.mkdir()
        source = folder / "file"
        source.write_bytes(self.legacy("data.txt", b"data"))
        with patch("builtins.input", return_value="end"):
            self.assertFalse(self.process(delete_source=True))
        self.assertIn("用户终止解密", self.log.getvalue())
        self.assertTrue(source.exists())
        self.assertFalse((self.dst / "plain").exists())

    def test_dry_run_reports_bad_names_without_prompt(self):
        folder = self.src / "plain"
        folder.mkdir()
        bad = folder / "bad"
        bad.write_bytes(self.legacy("../escape", b"bad"))
        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            failures = self.process(dry_run=True, use_multithreading=False)
        self.assertEqual([p for p, _ in failures], [str(folder), str(bad)])
        self.assertFalse(self.dst.exists())
        self.assertFalse((self.base / "escape").exists())


if __name__ == "__main__":
    unittest.main()
