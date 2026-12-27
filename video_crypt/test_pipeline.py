import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from Crypto.Cipher import AES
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
        encrypt_file_with_name(target, source, self.key)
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
              patch("video_crypt.crypt.AES.new") as cipher):
            failures = self.process(encrypt=True, dry_run=True, save_mapping=True,
                                    save_preview=True, detached_prevew=detached, logging=True,
                                    mapping_pictures=True, delete_source=True)
            preview.assert_not_called()
            cipher.assert_not_called()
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
