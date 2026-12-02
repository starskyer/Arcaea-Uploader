import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from arcaea_uploader.media import (MediaError, create_preview, normalize_jacket, normalize_jacket_directory,
                                   preview_interval)


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()

    def tearDown(self):
        self.temp.cleanup()

    def test_already_sized_thumbnail_is_renamed_and_source_is_preserved(self):
        source = self.root / "base_256.jpg"
        Image.new("RGB", (384, 384), "blue").save(source)
        before = source.read_bytes()
        result = normalize_jacket(source, self.root / "work")
        self.assertEqual(result.name, "1080_base_256.jpg")
        self.assertEqual(result.read_bytes(), before)
        self.assertEqual(source.read_bytes(), before)

    def test_other_thumbnail_sizes_are_resized(self):
        source = self.root / "3_256.jpg"
        Image.new("RGB", (640, 640), "green").save(source)
        output = normalize_jacket(source, self.root / "work")
        with Image.open(output) as image:
            self.assertEqual(image.size, (384, 384))
        with Image.open(source) as image:
            self.assertEqual(image.size, (640, 640))

    def test_base_and_every_difficulty_use_1080_names_and_standard_sizes(self):
        for stem in ("base", "0", "1", "2", "3", "4"):
            for prefix in ("", "1080_"):
                for suffix, size in (("", (768, 768)), ("_256", (384, 384))):
                    with self.subTest(stem=stem, prefix=prefix, suffix=suffix):
                        source = self.root / (prefix + stem + suffix + ".jpg")
                        Image.new("RGBA", (140, 192), (20, 80, 120, 128)).save(source, format="PNG")
                        before = source.read_bytes()
                        output = normalize_jacket(source, self.root / "work", replace=True)
                        self.assertEqual(output.name, "1080_" + stem + suffix + ".jpg")
                        with Image.open(output) as im:
                            self.assertEqual((im.format, im.mode, im.size), ("JPEG", "RGB", size))
                        self.assertEqual(source.read_bytes(), before)

    def test_private_directory_repairs_legacy_names_and_missing_thumbnails_idempotently(self):
        folder = self.root / "work"
        folder.mkdir()
        for name in ("1080_base.jpg", "3.jpg"):
            Image.new("RGB", (640, 640), "green").save(folder / name)
        normalize_jacket_directory(folder)
        self.assertEqual({p.name for p in folder.iterdir()},
                         {"1080_base.jpg", "1080_base_256.jpg", "1080_3.jpg", "1080_3_256.jpg"})
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        normalize_jacket_directory(folder)
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)

    def test_conflicting_aliases_are_not_silently_overwritten(self):
        folder = self.root / "work"
        folder.mkdir()
        for name, color in (("3.jpg", "red"), ("1080_3.jpg", "blue")):
            Image.new("RGB", (140, 140), color).save(folder / name)
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        with self.assertRaisesRegex(MediaError, "不同内容"):
            normalize_jacket_directory(folder)
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)

    def test_preview_times_use_sparse_rating_class_and_inherit_missing_fields(self):
        song = {"audioPreview": 100, "audioPreviewEnd": 2000,
                "difficulties": [{"ratingClass": 3, "audioPreviewEnd": 1500}]}
        self.assertEqual(preview_interval(song, 3), (100, 1500))
        self.assertEqual(preview_interval(song), (100, 2000))
        with self.assertRaises(MediaError):
            preview_interval({"audioPreview": 2000, "audioPreviewEnd": 100})

    def test_failed_conversion_does_not_replace_prior_preview_or_remove_source(self):
        source = self.root / "base.ogg"
        source.write_bytes(b"full audio")
        target = self.root / "preview.ogg"
        target.write_bytes(b"old good preview")
        with patch("arcaea_uploader.media.resolve_ffmpeg", return_value="ffmpeg"), \
             patch("arcaea_uploader.media._run", side_effect=MediaError("conversion failed")):
            with self.assertRaises(MediaError):
                create_preview(source, target, {"audioPreview": 0, "audioPreviewEnd": 1000}, replace=True)
        self.assertEqual(source.read_bytes(), b"full audio")
        self.assertEqual(target.read_bytes(), b"old good preview")
        self.assertEqual(list(self.root.glob(".preview-*")), [])

    def test_existing_preview_requires_explicit_regeneration(self):
        source = self.root / "base.ogg"
        source.write_bytes(b"full audio")
        target = self.root / "preview.ogg"
        target.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            create_preview(source, target, {"audioPreview": 0, "audioPreviewEnd": 1000})
        with self.assertRaises(MediaError):
            create_preview(source, source, {"audioPreview": 0, "audioPreviewEnd": 1000}, replace=True)

    def test_real_ffmpeg_conversion_and_reviewed_preview_regeneration(self):
        ffmpeg = shutil.which(os.environ.get("ARCAEA_UPLOADER_TEST_FFMPEG", "ffmpeg"))
        if not ffmpeg:
            self.skipTest("Set ARCAEA_UPLOADER_TEST_FFMPEG or install FFmpeg for integration testing")
        source = self.root / "base.ogg"
        subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=3", "-c:a", "libvorbis", str(source)],
                       check=True, capture_output=True, timeout=30,
                       **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}))
        before = source.read_bytes()
        target = self.root / "preview.ogg"
        create_preview(source, target, {"audioPreview": 0, "audioPreviewEnd": 1000}, ffmpeg_path=ffmpeg)
        self.assertGreater(target.stat().st_size, 0)
        updated = create_preview(source, target, {"audioPreview": 500, "audioPreviewEnd": 1500},
                                 ffmpeg_path=ffmpeg, replace=True)
        self.assertEqual((updated.start_ms, updated.end_ms), (500, 1500))
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(list(self.root.glob(".preview-*")), [])
