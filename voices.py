"""Voice configuration loading, local persistence, and Edge TTS catalog discovery."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import edge_tts

DEFAULT_VOICES_FILE = "voices.json"
LOCAL_VOICES_FILE = "voices.local.json"

DEFAULT_VOICES: list[tuple[str, str]] = [
    ("Microsoft 晓晓 Online (Natural) - Chinese (Mainland)", "zh-CN-XiaoxiaoNeural"),
    ("Microsoft 云希 Online (Natural) - Chinese (Mainland)", "zh-CN-YunxiNeural"),
    ("Microsoft 云扬 Online (Natural) - Chinese (Mainland)", "zh-CN-YunyangNeural"),
    ("Microsoft 晓伊 Online (Natural) - Chinese (Mainland)", "zh-CN-XiaoyiNeural"),
]

_LOCALE_SAMPLES: dict[str, str] = {
    "zh-TW": "你好，這是一段語音試聽範例，歡迎使用語音朗讀工具。",
    "zh-HK": "你好，呢段係語音試聽示範，歡迎使用語音朗讀工具。",
    "zh": "你好！这是一段语音试听示例，欢迎使用微软神经语音朗读工具。",
    "en": "Hello! This is a quick voice preview sample for the TTS reader.",
    "ja": "こんにちは。これは音声プレビューのサンプルです。",
    "ko": "안녕하세요. 음성 미리듣기 샘플입니다.",
    "fr": "Bonjour ! Ceci est un aperçu vocal pour tester cette voix.",
    "de": "Hallo! Dies ist eine kurze Sprachvorschau zum Testen dieser Stimme.",
    "es": "¡Hola! Esta es una breve muestra de voz para probar la lectura.",
}


@dataclass(frozen=True)
class VoiceEntry:
    """A configured TTS voice entry shown in the main dropdown."""

    label: str
    id: str
    source: Literal["default", "local"] = "default"


def _parse_voice_file(path: Path, source: Literal["default", "local"]) -> tuple[list[VoiceEntry], str | None]:
    if not path.exists():
        return [], None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], f"Could not read {path.name}: {exc}"

    if not isinstance(raw, list):
        return [], f"{path.name} must contain a JSON list of voice objects."

    entries: list[VoiceEntry] = []
    skipped = 0
    for item in raw:
        if not isinstance(item, dict):
            skipped += 1
            continue
        label = item.get("label")
        voice_id = item.get("id")
        if (
            isinstance(label, str)
            and isinstance(voice_id, str)
            and label.strip()
            and voice_id.strip()
        ):
            entries.append(VoiceEntry(label=label.strip(), id=voice_id.strip(), source=source))
        else:
            skipped += 1

    warning = f"Skipped {skipped} invalid entry(s) in {path.name}." if skipped else None
    return entries, warning


def _deduplicate_and_disambiguate(entries: list[VoiceEntry]) -> list[VoiceEntry]:
    seen_ids: set[str] = set()
    unique: list[VoiceEntry] = []
    for entry in entries:
        if entry.id not in seen_ids:
            seen_ids.add(entry.id)
            unique.append(entry)

    # Disambiguate colliding labels with different voice IDs
    label_counts: dict[str, int] = {}
    for entry in unique:
        label_counts[entry.label] = label_counts.get(entry.label, 0) + 1

    result: list[VoiceEntry] = []
    for entry in unique:
        if label_counts[entry.label] > 1:
            result.append(VoiceEntry(label=f"{entry.label} ({entry.id})", id=entry.id, source=entry.source))
        else:
            result.append(entry)
    return result


def load_voices(base_dir: Path) -> tuple[list[VoiceEntry], str | None]:
    """Load default voices from voices.json and merge optional voices.local.json."""
    warnings: list[str] = []

    default_path = base_dir / DEFAULT_VOICES_FILE
    defaults, default_warn = _parse_voice_file(default_path, source="default")
    if default_warn:
        warnings.append(default_warn)

    if not defaults:
        if default_path.exists() and not default_warn:
            warnings.append(f"{DEFAULT_VOICES_FILE} had no valid voices; using built-in defaults.")
        elif not default_path.exists():
            warnings.append(f"{DEFAULT_VOICES_FILE} not found; using built-in defaults.")
        defaults = [VoiceEntry(label=label, id=vid, source="default") for label, vid in DEFAULT_VOICES]

    local_path = base_dir / LOCAL_VOICES_FILE
    locals_, local_warn = _parse_voice_file(local_path, source="local")
    if local_warn:
        warnings.append(local_warn)

    merged = _deduplicate_and_disambiguate(defaults + locals_)
    warning_msg = " ".join(warnings) if warnings else None
    return merged, warning_msg


def _write_local_voices(base_dir: Path, entries: list[VoiceEntry]) -> None:
    local_path = base_dir / LOCAL_VOICES_FILE
    payload = [{"label": e.label, "id": e.id} for e in entries]
    tmp_path = local_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(local_path)


def add_local_voice(base_dir: Path, label: str, voice_id: str) -> list[VoiceEntry]:
    """Add a voice to voices.local.json (if not already configured) and return merged voices."""
    label = label.strip()
    voice_id = voice_id.strip()
    if not label or not voice_id:
        raise ValueError("Both label and voice_id must be non-empty.")

    existing_merged, _ = load_voices(base_dir)
    if any(e.id == voice_id for e in existing_merged):
        return existing_merged

    local_entries, _ = _parse_voice_file(base_dir / LOCAL_VOICES_FILE, source="local")
    local_entries.append(VoiceEntry(label=label, id=voice_id, source="local"))
    _write_local_voices(base_dir, local_entries)

    updated, _ = load_voices(base_dir)
    return updated


def remove_local_voice(base_dir: Path, voice_id: str) -> list[VoiceEntry]:
    """Remove a user-added voice from voices.local.json and return merged voices."""
    local_entries, _ = _parse_voice_file(base_dir / LOCAL_VOICES_FILE, source="local")
    remaining = [e for e in local_entries if e.id != voice_id]
    if len(remaining) != len(local_entries):
        _write_local_voices(base_dir, remaining)

    updated, _ = load_voices(base_dir)
    return updated


async def fetch_edge_voices() -> list[dict[str, str]]:
    """Fetch all non-deprecated Microsoft Edge Neural voices via edge-tts."""
    raw_voices: list[Any] = await edge_tts.list_voices()
    catalog: list[dict[str, str]] = []
    for v in raw_voices:
        if v.get("Status") == "Deprecated":
            continue
        short_name = str(v.get("ShortName", "")).strip()
        friendly_name = str(v.get("FriendlyName", "") or short_name).strip()
        locale = str(v.get("Locale", "")).strip()
        gender = str(v.get("Gender", "")).strip()
        if not short_name:
            continue
        catalog.append(
            {
                "label": friendly_name,
                "id": short_name,
                "locale": locale,
                "gender": gender,
            }
        )
    catalog.sort(key=lambda item: (item["locale"].lower(), item["label"].lower()))
    return catalog


def filter_catalog(
    catalog: list[dict[str, str]],
    query: str = "",
    locale: str = "All",
) -> list[dict[str, str]]:
    """Filter fetched Edge voice catalog entries by search query and locale."""
    q = query.strip().lower()
    loc = locale.strip()
    filtered: list[dict[str, str]] = []
    for item in catalog:
        if loc and loc != "All" and item.get("locale", "") != loc:
            continue
        if q:
            haystack = " ".join(
                (
                    item.get("label", ""),
                    item.get("id", ""),
                    item.get("locale", ""),
                    item.get("gender", ""),
                )
            ).lower()
            if q not in haystack:
                continue
        filtered.append(item)
    return filtered


def preview_sample_for_locale(locale: str) -> str:
    """Return a short localized sample sentence for previewing a voice."""
    if locale in _LOCALE_SAMPLES:
        return _LOCALE_SAMPLES[locale]
    prefix = locale.split("-", 1)[0].lower() if locale else ""
    if prefix in _LOCALE_SAMPLES:
        return _LOCALE_SAMPLES[prefix]
    return _LOCALE_SAMPLES["en"]
