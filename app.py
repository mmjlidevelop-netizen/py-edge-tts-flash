"""Simple desktop UI demo using Microsoft Edge 'Xiaoxiao' Neural TTS with low-latency streaming playback."""

from __future__ import annotations

import asyncio
import ctypes
import io
import os
import queue
import re
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

import aiohttp
import edge_tts
import pygame

from voices import (
    VoiceEntry,
    add_local_voice,
    fetch_edge_voices,
    filter_catalog,
    load_voices,
    preview_sample_for_locale,
    remove_local_voice,
)

SAMPLE_TEXT = (
    "你好！我是微软晓晓语音助手。请在这里粘贴任何中文或中英文混合段落，"
    "调整下方的语速滑块，然后点击“朗读”按钮即可收听自然流畅的语音播报。"
)

# Keep the first chunk short so speech starts in ~0.3-0.6s,
# then use larger sentence-aligned chunks for smooth, natural prosody.
FIRST_CHUNK_MAX_CHARS = 40
NEXT_CHUNK_MAX_CHARS = 120
PREFETCH_CONCURRENCY = 3
READY_QUEUE_MAXSIZE = 6
PLAYBACK_POLL_MS = 40

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;…])\s*")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[，、,：:])\s*")
_SPEAKABLE_RE = re.compile(r"[\w\u4e00-\u9fff]")


def format_rate(rate_percent: int) -> str:
    """Format an integer percentage (e.g. -20, 0, 30) for edge-tts."""
    return f"{rate_percent:+d}%"


def rate_description(rate_percent: int) -> str:
    """Human-readable label for the speed slider."""
    multiplier = 1.0 + rate_percent / 100.0
    if rate_percent == 0:
        return "Normal (1.0x)"
    return f"{multiplier:.1f}x ({rate_percent:+d}%)"


def _split_long_piece(piece: str, max_chars: int) -> list[str]:
    """Split a long sentence along clause punctuation, spaces, or hard boundaries."""
    piece = piece.strip()
    if len(piece) <= max_chars:
        return [piece] if piece else []

    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(piece) if c.strip()]
    results: list[str] = []
    current = ""

    for clause in clauses:
        if len(clause) > max_chars:
            if current:
                results.append(current)
                current = ""
            # Hard-wrap very long text without punctuation (preferring spaces for English)
            remaining = clause
            while len(remaining) > max_chars:
                cut = remaining.rfind(" ", max_chars // 2, max_chars + 1)
                if cut == -1:
                    cut = max_chars
                part = remaining[:cut].strip()
                if part:
                    results.append(part)
                remaining = remaining[cut:].strip()
            if remaining:
                current = remaining
        elif not current:
            current = clause
        elif len(current) + len(clause) <= max_chars:
            current = f"{current}{clause}"
        else:
            results.append(current)
            current = clause

    if current:
        results.append(current)
    return results


def split_text_for_streaming(
    text: str,
    first_max_chars: int = FIRST_CHUNK_MAX_CHARS,
    next_max_chars: int = NEXT_CHUNK_MAX_CHARS,
) -> list[str]:
    """Split text into speakable chunks with a short first chunk for fast time-to-first-audio."""
    paragraphs = [p.strip() for p in re.split(r"\n+", text.strip()) if p.strip()]
    raw_sentences: list[str] = []
    for para in paragraphs:
        for sentence in _SENTENCE_SPLIT_RE.split(para):
            sentence = sentence.strip()
            if sentence and _SPEAKABLE_RE.search(sentence):
                raw_sentences.append(sentence)

    if not raw_sentences:
        return []

    chunks: list[str] = []
    current = ""

    for sentence in raw_sentences:
        limit = first_max_chars if not chunks else next_max_chars

        # If we don't have the first chunk yet and the opening sentence is long,
        # split it early so playback begins right away.
        if not chunks and not current and len(sentence) > first_max_chars:
            parts = _split_long_piece(sentence, first_max_chars)
            if parts:
                chunks.append(parts[0])
                remainder = "".join(parts[1:]).strip()
                if remainder:
                    for sub in _split_long_piece(remainder, next_max_chars):
                        if not current:
                            current = sub
                        elif len(current) + len(sub) <= next_max_chars:
                            current = f"{current} {sub}" if current[-1].isascii() and sub[0].isascii() else f"{current}{sub}"
                        else:
                            chunks.append(current)
                            current = sub
            continue

        if len(sentence) > limit:
            if current:
                chunks.append(current)
                current = ""
            sub_limit = first_max_chars if not chunks else next_max_chars
            for sub in _split_long_piece(sentence, sub_limit):
                if not chunks:
                    chunks.append(sub)
                elif not current:
                    current = sub
                elif len(current) + len(sub) <= next_max_chars:
                    current = f"{current} {sub}" if current[-1].isascii() and sub[0].isascii() else f"{current}{sub}"
                else:
                    chunks.append(current)
                    current = sub
            continue

        if not current:
            current = sentence
            # Flush the first chunk quickly once it has enough text (~15+ chars)
            if not chunks and len(current) >= 15:
                chunks.append(current)
                current = ""
        elif len(current) + len(sentence) <= limit:
            sep = " " if current[-1].isascii() and sentence[0].isascii() else ""
            current = f"{current}{sep}{sentence}"
            if not chunks and len(current) >= 15:
                chunks.append(current)
                current = ""
        else:
            chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)

    return [c for c in chunks if _SPEAKABLE_RE.search(c)]


async def synthesize_bytes(
    text: str,
    voice: str,
    rate: str,
    connector: aiohttp.TCPConnector | None = None,
) -> bytes:
    """Synthesize speech with edge-tts and return raw MP3 bytes."""
    communicate = edge_tts.Communicate(
        text=text,
        voice=voice,
        rate=rate,
        connector=connector,
    )
    buf = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            buf.extend(chunk["data"])
    if not buf:
        raise RuntimeError("No audio returned by Microsoft TTS service.")
    return bytes(buf)


async def synthesize_to_file(text: str, voice: str, rate: str, output_path: Path) -> None:
    """Synthesize speech with edge-tts and write an MP3 file."""
    data = await synthesize_bytes(text, voice, rate)
    output_path.write_bytes(data)


class VoiceBrowserDialog(tk.Toplevel):
    """Modal dialog to search, preview, add, and remove Microsoft Edge Neural voices."""

    def __init__(
        self,
        parent: tk.Tk,
        app: XiaoxiaoTTSApp,
        initial_catalog: list[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.title("Browse & Add Microsoft Edge Voices")
        self.geometry("760x480")
        self.minsize(620, 400)
        self.transient(parent)
        self.grab_set()

        self._catalog: list[dict[str, str]] = list(initial_catalog) if initial_catalog else []
        self._filtered: list[dict[str, str]] = []
        self._row_to_item: dict[str, dict[str, str]] = {}
        self._closed = False
        self._preview_req_id = 0

        self.search_var = tk.StringVar()
        self.locale_var = tk.StringVar(value="All")
        self.info_var = tk.StringVar(value="Loading Microsoft Edge voices...")

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        if self._catalog:
            self._populate_locales()
            self._refresh_table()
        else:
            self._load_catalog_async()

    def _build_ui(self) -> None:
        container = ttk.Frame(self, padding=14)
        container.pack(fill=tk.BOTH, expand=True)

        # Search & locale filter bar
        filter_row = ttk.Frame(container)
        filter_row.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(filter_row, text="Search:").pack(side=tk.LEFT, padx=(0, 6))
        self.search_entry = ttk.Entry(filter_row, textvariable=self.search_var)
        self.search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 12))
        self.search_entry.bind("<KeyRelease>", lambda _e: self._refresh_table())

        ttk.Label(filter_row, text="Language:").pack(side=tk.LEFT, padx=(0, 6))
        self.locale_combo = ttk.Combobox(
            filter_row,
            textvariable=self.locale_var,
            values=["All"],
            state="readonly",
            width=14,
        )
        self.locale_combo.pack(side=tk.LEFT)
        self.locale_combo.bind("<<ComboboxSelected>>", lambda _e: self._refresh_table())

        # Voices table
        table_frame = ttk.Frame(container)
        table_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        columns = ("name", "id", "locale", "gender", "status")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")
        self.tree.heading("name", text="Voice Name")
        self.tree.heading("id", text="Voice ID")
        self.tree.heading("locale", text="Locale")
        self.tree.heading("gender", text="Gender")
        self.tree.heading("status", text="Status")

        self.tree.column("name", width=290, anchor=tk.W)
        self.tree.column("id", width=185, anchor=tk.W)
        self.tree.column("locale", width=75, anchor=tk.W)
        self.tree.column("gender", width=70, anchor=tk.W)
        self.tree.column("status", width=75, anchor=tk.CENTER)

        scrollbar = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_buttons())
        self.tree.bind("<Double-1>", lambda _e: self._on_add_clicked())

        # Action bar
        btn_row = ttk.Frame(container)
        btn_row.pack(fill=tk.X, pady=(0, 6))

        self.preview_btn = ttk.Button(
            btn_row, text="Preview", command=self._on_preview_clicked, state=tk.DISABLED
        )
        self.preview_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.add_btn = ttk.Button(
            btn_row, text="Add Voice", command=self._on_add_clicked, state=tk.DISABLED
        )
        self.add_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.remove_btn = ttk.Button(
            btn_row, text="Remove", command=self._on_remove_clicked, state=tk.DISABLED
        )
        self.remove_btn.pack(side=tk.LEFT)

        ttk.Button(btn_row, text="Close", command=self._on_close).pack(side=tk.RIGHT)

        ttk.Label(container, textvariable=self.info_var, foreground="#444444").pack(
            fill=tk.X, anchor=tk.W
        )

    def _load_catalog_async(self) -> None:
        def worker() -> None:
            try:
                catalog = asyncio.run(fetch_edge_voices())
            except Exception as exc:  # noqa: BLE001
                self.after(0, self._on_catalog_error, str(exc))
                return
            self.after(0, self._on_catalog_loaded, catalog)

        threading.Thread(target=worker, daemon=True).start()

    def _on_catalog_loaded(self, catalog: list[dict[str, str]]) -> None:
        if self._closed:
            return
        self._catalog = catalog
        self.app._edge_catalog = catalog
        self._populate_locales()
        self._refresh_table()

    def _on_catalog_error(self, error_message: str) -> None:
        if self._closed:
            return
        self.info_var.set("Failed to load online voice list.")
        messagebox.showerror(
            "Load Voices Error",
            f"Could not fetch voices from Microsoft Edge TTS.\n\nDetails:\n{error_message}",
            parent=self,
        )

    def _populate_locales(self) -> None:
        locales = sorted({item["locale"] for item in self._catalog if item.get("locale")})
        self.locale_combo.config(values=["All", *locales])

    def _voice_source_map(self) -> dict[str, str]:
        return {entry.id: entry.source for entry in self.app._voices}

    def _refresh_table(self) -> None:
        selected = self._selected_item()
        selected_id = selected["id"] if selected else None

        self._filtered = filter_catalog(
            self._catalog,
            query=self.search_var.get(),
            locale=self.locale_var.get(),
        )
        source_map = self._voice_source_map()

        self.tree.delete(*self.tree.get_children())
        self._row_to_item.clear()
        reselect_iid: str | None = None

        for item in self._filtered:
            source = source_map.get(item["id"])
            status = "Default" if source == "default" else ("Added" if source == "local" else "")
            iid = self.tree.insert(
                "",
                tk.END,
                values=(item["label"], item["id"], item["locale"], item["gender"], status),
            )
            self._row_to_item[iid] = item
            if item["id"] == selected_id:
                reselect_iid = iid

        if reselect_iid:
            self.tree.selection_set(reselect_iid)
            self.tree.see(reselect_iid)

        self.info_var.set(
            f"Showing {len(self._filtered)} of {len(self._catalog)} Microsoft Edge voices. "
            "Added voices are saved to voices.local.json."
        )
        self._update_buttons()

    def _selected_item(self) -> dict[str, str] | None:
        sel = self.tree.selection()
        if not sel:
            return None
        return self._row_to_item.get(sel[0])

    def _update_buttons(self) -> None:
        item = self._selected_item()
        if item is None:
            self.preview_btn.config(state=tk.DISABLED)
            self.add_btn.config(state=tk.DISABLED)
            self.remove_btn.config(state=tk.DISABLED)
            return

        source = self._voice_source_map().get(item["id"])
        self.preview_btn.config(state=tk.NORMAL)
        self.add_btn.config(state=tk.DISABLED if source is not None else tk.NORMAL)
        self.remove_btn.config(state=tk.NORMAL if source == "local" else tk.DISABLED)

    def _on_preview_clicked(self) -> None:
        item = self._selected_item()
        if item is None:
            return

        self.app._stop_for_preview()
        self._preview_req_id += 1
        req_id = self._preview_req_id
        sample_text = preview_sample_for_locale(item["locale"])
        voice_id = item["id"]
        rate = format_rate(self.app.speed_var.get())

        self.info_var.set(f"Previewing {item['label']}...")

        def worker() -> None:
            try:
                audio = asyncio.run(synthesize_bytes(sample_text, voice_id, rate))
            except Exception as exc:  # noqa: BLE001
                self.after(0, self._on_preview_error, req_id, str(exc))
                return
            self.after(0, self._on_preview_ready, req_id, item["label"], audio)

        threading.Thread(target=worker, daemon=True).start()

    def _on_preview_ready(self, req_id: int, label: str, audio: bytes) -> None:
        if self._closed or req_id != self._preview_req_id:
            return
        if self.app._play_preview_bytes(audio):
            self.info_var.set(f"Playing preview: {label}")

    def _on_preview_error(self, req_id: int, error_message: str) -> None:
        if self._closed or req_id != self._preview_req_id:
            return
        self.info_var.set("Preview failed.")
        messagebox.showerror("Preview Error", f"Could not preview voice:\n{error_message}", parent=self)

    def _on_add_clicked(self) -> None:
        item = self._selected_item()
        if item is None:
            return
        if item["id"] in self._voice_source_map():
            return
        updated = add_local_voice(self.app._base_dir, item["label"], item["id"])
        self.app._apply_voice_list(updated, select_voice_id=item["id"])
        self._refresh_table()
        self.info_var.set(f"Added '{item['label']}' to voices.local.json.")

    def _on_remove_clicked(self) -> None:
        item = self._selected_item()
        if item is None:
            return
        if self._voice_source_map().get(item["id"]) != "local":
            return
        updated = remove_local_voice(self.app._base_dir, item["id"])
        self.app._apply_voice_list(updated)
        self._refresh_table()
        self.info_var.set(f"Removed '{item['label']}' from voices.local.json.")

    def _on_close(self) -> None:
        self._closed = True
        self._preview_req_id += 1
        self.app._stop_for_preview()
        self.destroy()


class XiaoxiaoTTSApp:
    """Tkinter GUI for pasting paragraphs and reading them aloud with Xiaoxiao."""

    def __init__(self, root: tk.Tk, base_dir: Path | None = None) -> None:
        self.root = root
        self._base_dir = base_dir or Path(__file__).resolve().parent
        self.root.title("Xiaoxiao TTS Reader (微软晓晓语音朗读)")
        self.root.geometry("720x540")
        self.root.minsize(560, 440)

        self._mixer_ready = False
        self._is_playing = False
        self._is_paused = False
        self._is_saving = False
        self._request_id = 0
        self._cancel_event: threading.Event | None = None

        # Streaming playback state
        self._audio_queue: queue.Queue[tuple[int, bytes | None]] | None = None
        self._active_buffer: io.BytesIO | None = None
        self._total_chunks = 0
        self._current_chunk_idx = 0
        self._stream_finished = False
        self._waiting_for_chunk = False

        # In-memory cache for instant replay & MP3 export
        self._cache_key: tuple[str, str, str] | None = None
        self._cached_chunks: list[bytes] = []
        self._cache_complete = False
        self._edge_catalog: list[dict[str, str]] | None = None

        self._voices: list[VoiceEntry]
        self._voices, config_warning = load_voices(self._base_dir)
        self._voice_label_to_id: dict[str, str] = {v.label: v.id for v in self._voices}
        self.voice_var = tk.StringVar(value=self._voices[0].label)
        self.speed_var = tk.IntVar(value=0)
        self.speed_display_var = tk.StringVar(value=rate_description(0))
        initial_status = (
            f"Ready ({config_warning})"
            if config_warning
            else "Ready — paste a paragraph and click Read Aloud."
        )
        self.status_var = tk.StringVar(value=initial_status)

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # Warm up audio device right after UI paints so first click has zero mixer init delay
        self.root.after(50, self._warm_mixer)

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")

        container = ttk.Frame(self.root, padding=16)
        container.pack(fill=tk.BOTH, expand=True)

        # Header
        header_frame = ttk.Frame(container)
        header_frame.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(
            header_frame,
            text="Paste paragraph to read aloud:",
            font=("Segoe UI", 11, "bold"),
        ).pack(side=tk.LEFT)

        ttk.Button(header_frame, text="Clear", command=self._clear_text).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(header_frame, text="Paste", command=self._paste_text).pack(side=tk.RIGHT)

        # Paragraph text area
        self.text_box = scrolledtext.ScrolledText(
            container,
            wrap=tk.WORD,
            font=("Microsoft YaHei UI", 11),
            height=11,
            padx=10,
            pady=8,
        )
        self.text_box.pack(fill=tk.BOTH, expand=True, pady=(0, 14))
        self.text_box.insert("1.0", SAMPLE_TEXT)

        # Voice options card
        options_frame = ttk.LabelFrame(container, text="Voice options", padding=12)
        options_frame.pack(fill=tk.X, pady=(0, 14))

        # Speed row
        speed_header = ttk.Frame(options_frame)
        speed_header.pack(fill=tk.X)
        ttk.Label(speed_header, text="Speed", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        ttk.Label(speed_header, textvariable=self.speed_display_var).pack(side=tk.RIGHT)

        speed_scale = ttk.Scale(
            options_frame,
            from_=-50,
            to=100,
            orient=tk.HORIZONTAL,
            command=self._on_speed_change,
        )
        speed_scale.set(0)
        speed_scale.pack(fill=tk.X, pady=(4, 0))

        ticks_frame = ttk.Frame(options_frame, height=20)
        ticks_frame.pack(fill=tk.X, pady=(2, 10))
        ticks_frame.pack_propagate(False)
        ttk.Label(ticks_frame, text="Slow", foreground="#555555").place(relx=0.0, rely=0.0, anchor="nw")
        ttk.Label(ticks_frame, text="Normal", foreground="#555555").place(relx=1 / 3, rely=0.0, anchor="n")
        ttk.Label(ticks_frame, text="Fast", foreground="#555555").place(relx=1.0, rely=0.0, anchor="ne")

        # Voice dropdown row
        ttk.Label(options_frame, text="Choose a voice", font=("Segoe UI", 9, "bold")).pack(anchor=tk.W)
        voice_row = ttk.Frame(options_frame)
        voice_row.pack(fill=tk.X, pady=(4, 0))
        self.voice_combo = ttk.Combobox(
            voice_row,
            textvariable=self.voice_var,
            values=[entry.label for entry in self._voices],
            state="readonly",
        )
        self.voice_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(
            voice_row,
            text="+ Add Voice...",
            command=self._open_voice_browser,
        ).pack(side=tk.RIGHT)

        # Action buttons
        controls_frame = ttk.Frame(container)
        controls_frame.pack(fill=tk.X, pady=(0, 8))

        self.read_btn = ttk.Button(controls_frame, text="Read Aloud", command=self._on_read_clicked)
        self.read_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.pause_btn = ttk.Button(
            controls_frame,
            text="Pause",
            command=self._on_pause_clicked,
            state=tk.DISABLED,
        )
        self.pause_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.stop_btn = ttk.Button(
            controls_frame,
            text="Stop",
            command=self._on_stop_clicked,
            state=tk.DISABLED,
        )
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.save_btn = ttk.Button(controls_frame, text="Save MP3...", command=self._on_save_clicked)
        self.save_btn.pack(side=tk.RIGHT)

        # Status bar
        status_label = ttk.Label(container, textvariable=self.status_var, foreground="#333333")
        status_label.pack(fill=tk.X, anchor=tk.W)

    def _warm_mixer(self) -> None:
        try:
            self._ensure_mixer()
        except pygame.error:
            pass

    def _ensure_mixer(self) -> None:
        if not self._mixer_ready:
            pygame.mixer.init()
            self._mixer_ready = True

    def _apply_voice_list(self, voices: list[VoiceEntry], select_voice_id: str | None = None) -> None:
        current_id = self._voice_label_to_id.get(self.voice_var.get())
        self._voices = voices
        self._voice_label_to_id = {v.label: v.id for v in voices}
        labels = [v.label for v in voices]
        self.voice_combo.config(values=labels)

        target_id = select_voice_id or current_id
        for entry in voices:
            if entry.id == target_id:
                self.voice_var.set(entry.label)
                return
        if labels:
            self.voice_var.set(labels[0])

    def _open_voice_browser(self) -> None:
        VoiceBrowserDialog(self.root, self, initial_catalog=self._edge_catalog)

    def _stop_for_preview(self) -> None:
        self._cancel_active_stream()
        self._stop_audio()

    def _play_preview_bytes(self, data: bytes) -> bool:
        try:
            self._ensure_mixer()
            if self._active_buffer is not None:
                pygame.mixer.music.unload()
            buf = io.BytesIO(data)
            pygame.mixer.music.load(buf, "mp3")
            pygame.mixer.music.play()
        except pygame.error as exc:
            messagebox.showerror("Playback Error", f"Could not play audio preview:\n{exc}")
            return False
        self._active_buffer = buf
        return True

    def _on_speed_change(self, raw_value: str) -> None:
        snapped = int(round(float(raw_value) / 10.0) * 10)
        self.speed_var.set(snapped)
        self.speed_display_var.set(rate_description(snapped))

    def _paste_text(self) -> None:
        try:
            clipboard_text = self.root.clipboard_get()
        except tk.TclError:
            self.status_var.set("Clipboard is empty or does not contain text.")
            return
        self.text_box.delete("1.0", tk.END)
        self.text_box.insert("1.0", clipboard_text)
        self.status_var.set("Pasted text from clipboard.")

    def _clear_text(self) -> None:
        self.text_box.delete("1.0", tk.END)
        self.status_var.set("Cleared text.")

    def _get_inputs(self) -> tuple[str, str, str] | None:
        text = self.text_box.get("1.0", tk.END).strip()
        if not text:
            messagebox.showinfo("No text", "Please paste or type a paragraph to read aloud.")
            return None
        voice_id = self._voice_label_to_id[self.voice_var.get()]
        rate = format_rate(self.speed_var.get())
        return text, voice_id, rate

    def _cancel_active_stream(self) -> None:
        self._request_id += 1
        if self._cancel_event is not None:
            self._cancel_event.set()
            self._cancel_event = None
        self._audio_queue = None
        self._stream_finished = False
        self._waiting_for_chunk = False

    def _stop_audio(self) -> None:
        self._is_playing = False
        self._is_paused = False
        self._waiting_for_chunk = False
        if self._mixer_ready:
            try:
                pygame.mixer.music.stop()
                pygame.mixer.music.unload()
            except pygame.error:
                pass
        self._active_buffer = None
        self.pause_btn.config(text="Pause", state=tk.DISABLED)
        self.stop_btn.config(state=tk.DISABLED)

    def _on_read_clicked(self) -> None:
        inputs = self._get_inputs()
        if inputs is None:
            return
        text, voice_id, rate = inputs

        chunks = split_text_for_streaming(text)
        if not chunks:
            messagebox.showinfo("No readable text", "Please include readable words or sentences.")
            return

        self._cancel_active_stream()
        self._stop_audio()

        req_id = self._request_id
        cache_key = (text, voice_id, rate)

        # Instant replay from memory if exact same text, voice, and speed were already synthesized
        if self._cache_key == cache_key and self._cache_complete and self._cached_chunks:
            self._total_chunks = len(self._cached_chunks)
            self._current_chunk_idx = 0
            self._stream_finished = True
            self._audio_queue = queue.Queue()
            for idx, data in enumerate(self._cached_chunks, start=1):
                self._audio_queue.put((idx, data))
            self._audio_queue.put((0, None))
            self._is_playing = True
            self._waiting_for_chunk = True
            self.stop_btn.config(state=tk.NORMAL)
            self._advance_playback(req_id)
            return

        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        audio_q: queue.Queue[tuple[int, bytes | None]] = queue.Queue(maxsize=READY_QUEUE_MAXSIZE)
        self._audio_queue = audio_q
        self._total_chunks = len(chunks)
        self._current_chunk_idx = 0
        self._stream_finished = False
        self._cache_key = cache_key
        self._cached_chunks = []
        self._cache_complete = False

        self._is_playing = True
        self._waiting_for_chunk = True
        self.pause_btn.config(text="Pause", state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)
        self.status_var.set("Connecting to Microsoft Xiaoxiao...")

        threading.Thread(
            target=self._run_streaming_worker,
            args=(req_id, chunks, voice_id, rate, audio_q, cancel_event),
            daemon=True,
        ).start()

        self.root.after(PLAYBACK_POLL_MS, self._poll_playback, req_id)

    def _run_streaming_worker(
        self,
        req_id: int,
        chunks: list[str],
        voice_id: str,
        rate: str,
        audio_q: queue.Queue[tuple[int, bytes | None]],
        cancel_event: threading.Event,
    ) -> None:
        try:
            asyncio.run(self._produce_chunks(req_id, chunks, voice_id, rate, audio_q, cancel_event))
        except Exception as exc:  # noqa: BLE001
            if not cancel_event.is_set():
                self.root.after(0, self._on_stream_error, req_id, str(exc))

    async def _produce_chunks(
        self,
        req_id: int,
        chunks: list[str],
        voice_id: str,
        rate: str,
        audio_q: queue.Queue[tuple[int, bytes | None]],
        cancel_event: threading.Event,
    ) -> None:
        connector = aiohttp.TCPConnector(limit=PREFETCH_CONCURRENCY)
        sem = asyncio.Semaphore(PREFETCH_CONCURRENCY)
        in_flight: dict[int, asyncio.Task[bytes]] = {}

        async def synth_one(chunk_text: str) -> bytes:
            async with sem:
                return await synthesize_bytes(chunk_text, voice_id, rate, connector=connector)

        def schedule_ahead(start_idx: int) -> None:
            end_idx = min(len(chunks), start_idx + PREFETCH_CONCURRENCY)
            for idx in range(start_idx, end_idx):
                if idx not in in_flight:
                    in_flight[idx] = asyncio.create_task(synth_one(chunks[idx]))

        try:
            # Start chunk 0 immediately alongside a small prefetch window
            schedule_ahead(0)

            for idx in range(len(chunks)):
                if cancel_event.is_set():
                    return

                task = in_flight.pop(idx)
                # Keep prefetch window full while waiting for current chunk
                schedule_ahead(idx + 1)

                while not task.done():
                    if cancel_event.is_set():
                        task.cancel()
                        return
                    done, _ = await asyncio.wait({task}, timeout=0.05)
                    if done:
                        break

                audio_bytes = await task
                if cancel_event.is_set():
                    return

                # Push into bounded queue while remaining responsive to cancellation
                while not cancel_event.is_set():
                    try:
                        audio_q.put((idx + 1, audio_bytes), timeout=0.05)
                        break
                    except queue.Full:
                        await asyncio.sleep(0.05)

            if not cancel_event.is_set():
                while not cancel_event.is_set():
                    try:
                        audio_q.put((0, None), timeout=0.05)
                        break
                    except queue.Full:
                        await asyncio.sleep(0.05)
                self.root.after(0, self._on_stream_producer_done, req_id)
        finally:
            for pending in in_flight.values():
                pending.cancel()
            if in_flight:
                await asyncio.gather(*in_flight.values(), return_exceptions=True)
            await connector.close()

    def _on_stream_producer_done(self, req_id: int) -> None:
        if req_id != self._request_id:
            return
        self._stream_finished = True

    def _on_stream_error(self, req_id: int, error_message: str) -> None:
        if req_id != self._request_id:
            return
        self._cancel_active_stream()
        self._stop_audio()
        self.status_var.set("Synthesis failed.")
        messagebox.showerror(
            "TTS Error",
            f"Could not synthesize speech. Make sure you have internet access.\n\nDetails:\n{error_message}",
        )

    def _play_chunk_bytes(self, req_id: int, chunk_num: int, data: bytes) -> bool:
        try:
            self._ensure_mixer()
            if self._active_buffer is not None:
                pygame.mixer.music.unload()
            buf = io.BytesIO(data)
            pygame.mixer.music.load(buf, "mp3")
            pygame.mixer.music.play()
        except pygame.error as exc:
            self._cancel_active_stream()
            self._stop_audio()
            self.status_var.set("Audio playback failed.")
            messagebox.showerror("Playback Error", f"Could not play audio:\n{exc}")
            return False

        self._active_buffer = buf
        self._current_chunk_idx = chunk_num
        self._waiting_for_chunk = False
        self._is_paused = False
        self.pause_btn.config(text="Pause", state=tk.NORMAL)
        self.stop_btn.config(state=tk.NORMAL)
        if self._total_chunks > 1:
            self.status_var.set(f"Playing ({chunk_num}/{self._total_chunks})...")
        else:
            self.status_var.set("Playing...")
        return True

    def _advance_playback(self, req_id: int) -> None:
        if req_id != self._request_id or not self._is_playing or self._audio_queue is None:
            return

        try:
            chunk_num, data = self._audio_queue.get_nowait()
        except queue.Empty:
            self._waiting_for_chunk = True
            if self._current_chunk_idx > 0 and self._total_chunks > 1:
                self.status_var.set(f"Buffering ({self._current_chunk_idx + 1}/{self._total_chunks})...")
            self.root.after(PLAYBACK_POLL_MS, self._poll_playback, req_id)
            return

        if data is None:
            # All chunks have finished playing
            if len(self._cached_chunks) == self._total_chunks and self._total_chunks > 0:
                self._cache_complete = True
            self._stop_audio()
            self.status_var.set("Finished reading.")
            return

        if not self._cache_complete and len(self._cached_chunks) == chunk_num - 1:
            self._cached_chunks.append(data)

        if self._play_chunk_bytes(req_id, chunk_num, data):
            self.root.after(PLAYBACK_POLL_MS, self._poll_playback, req_id)

    def _poll_playback(self, req_id: int) -> None:
        if req_id != self._request_id or not self._is_playing:
            return
        if self._is_paused:
            self.root.after(PLAYBACK_POLL_MS, self._poll_playback, req_id)
            return
        if self._waiting_for_chunk or not (self._mixer_ready and pygame.mixer.music.get_busy()):
            self._advance_playback(req_id)
        else:
            self.root.after(PLAYBACK_POLL_MS, self._poll_playback, req_id)

    def _on_pause_clicked(self) -> None:
        if not self._is_playing or not self._mixer_ready:
            return
        if self._is_paused:
            pygame.mixer.music.unpause()
            self._is_paused = False
            self.pause_btn.config(text="Pause")
            if self._total_chunks > 1:
                self.status_var.set(f"Playing ({self._current_chunk_idx}/{self._total_chunks})...")
            else:
                self.status_var.set("Playing...")
        else:
            pygame.mixer.music.pause()
            self._is_paused = True
            self.pause_btn.config(text="Resume")
            self.status_var.set("Paused.")

    def _on_stop_clicked(self) -> None:
        self._cancel_active_stream()
        self._stop_audio()
        self.status_var.set("Stopped.")

    def _on_save_clicked(self) -> None:
        if self._is_saving:
            return
        inputs = self._get_inputs()
        if inputs is None:
            return
        text, voice_id, rate = inputs

        dest = filedialog.asksaveasfilename(
            title="Save MP3",
            defaultextension=".mp3",
            initialfile="xiaoxiao_tts.mp3",
            filetypes=[("MP3 Audio", "*.mp3"), ("All Files", "*.*")],
        )
        if not dest:
            return
        dest_path = Path(dest)

        # Write directly from in-memory cache if complete and matching
        if self._cache_key == (text, voice_id, rate) and self._cache_complete and self._cached_chunks:
            dest_path.write_bytes(b"".join(self._cached_chunks))
            self.status_var.set(f"Saved MP3 to {dest_path.name}")
            return

        self._is_saving = True
        self.save_btn.config(state=tk.DISABLED)
        self.status_var.set("Generating MP3...")

        def worker() -> None:
            try:
                asyncio.run(synthesize_to_file(text, voice_id, rate, dest_path))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, self._on_save_error, str(exc))
                return
            self.root.after(0, self._on_save_done, dest_path)

        threading.Thread(target=worker, daemon=True).start()

    def _on_save_done(self, dest_path: Path) -> None:
        self._is_saving = False
        self.save_btn.config(state=tk.NORMAL)
        self.status_var.set(f"Saved MP3 to {dest_path.name}")

    def _on_save_error(self, error_message: str) -> None:
        self._is_saving = False
        self.save_btn.config(state=tk.NORMAL)
        self.status_var.set("Save failed.")
        messagebox.showerror("Save Error", f"Could not save MP3:\n{error_message}")

    def _on_close(self) -> None:
        self._cancel_active_stream()
        self._stop_audio()
        if self._mixer_ready:
            try:
                pygame.mixer.quit()
            except pygame.error:
                pass
        self.root.destroy()


def enable_windows_dpi_awareness() -> None:
    """Keep the Tkinter UI sharp on Windows High-DPI displays."""
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    enable_windows_dpi_awareness()
    root = tk.Tk()
    XiaoxiaoTTSApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
