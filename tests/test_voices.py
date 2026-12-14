"""Unit tests for voice configuration loading, local persistence, and catalog filtering."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from voices import (
    DEFAULT_VOICES,
    DEFAULT_VOICES_FILE,
    LOCAL_VOICES_FILE,
    add_local_voice,
    filter_catalog,
    load_voices,
    preview_sample_for_locale,
    remove_local_voice,
)


class VoiceConfigTests(unittest.TestCase):
    def test_load_default_and_merge_local_voices(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / DEFAULT_VOICES_FILE).write_text(
                json.dumps([{"label": "Xiaoxiao", "id": "zh-CN-XiaoxiaoNeural"}]),
                encoding="utf-8",
            )
            (base / LOCAL_VOICES_FILE).write_text(
                json.dumps(
                    [
                        {"label": "Duplicate Xiaoxiao", "id": "zh-CN-XiaoxiaoNeural"},
                        {"label": "HsiaoChen (TW)", "id": "zh-TW-HsiaoChenNeural"},
                    ]
                ),
                encoding="utf-8",
            )

            voices, warning = load_voices(base)
            self.assertIsNone(warning)
            self.assertEqual([v.id for v in voices], ["zh-CN-XiaoxiaoNeural", "zh-TW-HsiaoChenNeural"])
            self.assertEqual([v.source for v in voices], ["default", "local"])

    def test_disambiguate_colliding_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / DEFAULT_VOICES_FILE).write_text(
                json.dumps(
                    [
                        {"label": "Same Name", "id": "zh-CN-XiaoxiaoNeural"},
                        {"label": "Same Name", "id": "zh-TW-HsiaoChenNeural"},
                    ]
                ),
                encoding="utf-8",
            )

            voices, warning = load_voices(base)
            self.assertIsNone(warning)
            self.assertEqual(
                [v.label for v in voices],
                ["Same Name (zh-CN-XiaoxiaoNeural)", "Same Name (zh-TW-HsiaoChenNeural)"],
            )

    def test_fallback_on_missing_or_corrupt_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            voices, warning = load_voices(base)
            self.assertIsNotNone(warning)
            self.assertEqual(len(voices), len(DEFAULT_VOICES))

            (base / DEFAULT_VOICES_FILE).write_text("{not valid json", encoding="utf-8")
            voices2, warning2 = load_voices(base)
            self.assertIsNotNone(warning2)
            self.assertEqual(len(voices2), len(DEFAULT_VOICES))

    def test_add_and_remove_local_voice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / DEFAULT_VOICES_FILE).write_text(
                json.dumps([{"label": "Xiaoxiao", "id": "zh-CN-XiaoxiaoNeural"}]),
                encoding="utf-8",
            )

            after_add = add_local_voice(base, "Jenny (US)", "en-US-JennyNeural")
            self.assertEqual([v.id for v in after_add], ["zh-CN-XiaoxiaoNeural", "en-US-JennyNeural"])
            self.assertTrue((base / LOCAL_VOICES_FILE).exists())

            # Re-adding an already present ID is a no-op
            after_dup = add_local_voice(base, "Jenny Again", "en-US-JennyNeural")
            self.assertEqual(len(after_dup), 2)

            after_remove = remove_local_voice(base, "en-US-JennyNeural")
            self.assertEqual([v.id for v in after_remove], ["zh-CN-XiaoxiaoNeural"])

    def test_filter_catalog_and_preview_samples(self) -> None:
        catalog = [
            {"label": "Microsoft Xiaoxiao", "id": "zh-CN-XiaoxiaoNeural", "locale": "zh-CN", "gender": "Female"},
            {"label": "Microsoft HsiaoChen", "id": "zh-TW-HsiaoChenNeural", "locale": "zh-TW", "gender": "Female"},
            {"label": "Microsoft Jenny", "id": "en-US-JennyNeural", "locale": "en-US", "gender": "Female"},
            {"label": "Microsoft Guy", "id": "en-US-GuyNeural", "locale": "en-US", "gender": "Male"},
        ]

        self.assertEqual(len(filter_catalog(catalog, locale="en-US")), 2)
        self.assertEqual(
            [v["id"] for v in filter_catalog(catalog, query="male", locale="en-US")],
            ["en-US-JennyNeural", "en-US-GuyNeural"],
        )
        self.assertEqual(
            [v["id"] for v in filter_catalog(catalog, query="hsiao")],
            ["zh-TW-HsiaoChenNeural"],
        )

        self.assertIn("試聽", preview_sample_for_locale("zh-TW"))
        self.assertIn("preview", preview_sample_for_locale("en-US").lower())
        self.assertTrue(len(preview_sample_for_locale("xx-YY")) > 0)


if __name__ == "__main__":
    unittest.main()
