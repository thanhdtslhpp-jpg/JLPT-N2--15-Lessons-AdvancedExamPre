# -*- coding: utf-8 -*-
"""Widget Nihongo v2 — Desktop Flashcard 2 mặt đồng bộ 2 chiều với Anki."""

import ctypes
from ctypes import wintypes
import json
import os
import random
import re
import socket
import subprocess
import sys
import threading
import traceback
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime

from anki_client import AnkiClient, AnkiConnectError, DEFAULT_DECK
from audio_player import AudioPlayer
from cloud_anki_sync import CloudAnkiSync, CloudAnkiSyncError, DEFAULT_DB_URL
from themes import THEMES

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
VOCAB_FILE = os.path.join(BASE_DIR, "vocab.json")

WIDGET_WIDTH = 396
WIDGET_HEIGHT = 392
TRANSPARENT_KEY = "#000001"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

# Khai báo chuẩn Win32 API (64-bit safe) cho cơ chế ghim luôn nổi trên cùng
if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetAncestor.restype = wintypes.HWND

    _user32.GetParent.argtypes = [wintypes.HWND]
    _user32.GetParent.restype = wintypes.HWND

    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        _GetWindowLongPtr = _user32.GetWindowLongPtrW
        _GetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int]
        _GetWindowLongPtr.restype = ctypes.c_longlong
    else:
        _GetWindowLongPtr = _user32.GetWindowLongW
        _GetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int]
        _GetWindowLongPtr.restype = ctypes.c_long

    GA_ROOT = 2
    GWL_EXSTYLE = -20
    WS_EX_TOPMOST = 0x00000008
    HWND_TOPMOST = wintypes.HWND(-1)
    HWND_NOTOPMOST = wintypes.HWND(-2)
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOACTIVATE = 0x0010
else:
    _user32 = None


class AnkiWidgetApp:
    def __init__(self, root, lock_socket=None):
        self.root = root
        self.root.title("Nihongo Anki Widget")
        self.lock_socket = lock_socket

        self.config = self.load_config()
        self.deck_name = self.config.get("anki_deck", DEFAULT_DECK)
        self.theme_key = self.config.get("theme", "matcha")
        if self.theme_key not in THEMES:
            self.theme_key = "matcha"
        # Luôn mặc định ghim trên cùng mỗi lần khởi động; chỉ tắt khi người dùng chủ động bỏ ghim trong phiên
        self.always_on_top = True
        if self.config.get("always_on_top") is not True:
            self.config["always_on_top"] = True
            self.save_config()
        self.auto_sync = bool(self.config.get("auto_sync", False))
        self.auto_sync_minutes = int(self.config.get("auto_sync_minutes", 10))

        self.client = AnkiClient()
        self.audio = AudioPlayer()
        self.cloud_sync = CloudAnkiSync(
            sync_id=self.config.get("cloud_sync_id", ""),
            passphrase=self.config.get("cloud_sync_passphrase", ""),
            db_url=self.config.get("cloud_sync_db_url", DEFAULT_DB_URL),
            enabled=bool(self.config.get("cloud_sync_enabled", False)),
        )
        self._cloud_push_after_id = None
        self._is_cloud_pushing = False
        self._cloud_poll_after_id = None
        self._is_cloud_polling = False

        # Trạng thái phiên học
        self.view_state = "connecting"  # connecting | disconnected | front | back | waiting | done
        self.current_card = None
        self.stats = {"new_count": 0, "learn_count": 0, "review_count": 0, "total_in_deck": 0}
        self.practice_mode = False
        self.practice_cards = []
        self.practice_queue = []
        self.practice_remembered = 0
        self.practice_total = 0
        self.is_busy = False
        self.is_syncing = False
        self._is_exiting = False
        self.dirty_for_sync = False
        self._idle_sync_after_id = None
        self._periodic_sync_after_id = None
        self._reconnect_after_id = None
        self._learn_poll_after_id = None
        self._local_sync_after_id = None
        self._local_polling = False
        self._drag_x = 0
        self._drag_y = 0
        self._is_dragging = False
        self._translate_popup = None
        self._context_menu_open = False
        self._translate_cache = {}
        self._local_vocab_map = None
        self._kakasi = None

        # Cửa sổ không viền + bo góc qua transparent color
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", self.always_on_top)
        self.root.config(bg=TRANSPARENT_KEY)
        self.root.attributes("-transparentcolor", TRANSPARENT_KEY)

        if self.lock_socket:
            self.lock_socket.setblocking(False)
            self.root.after(1000, self._check_single_instance)

        self._build_ui()
        self.apply_theme()
        self.setup_window_position()
        self._bind_events()
        self.root.protocol("WM_DELETE_WINDOW", self.on_exit)

        # Ép ghim lên đỉnh Z-order ngay sau khi cửa sổ được dựng xong
        self.root.update_idletasks()
        self._apply_win_topmost(True, force_reset=True)
        self.root.after(250, lambda: self._enforce_topmost_once(force_reset=True))

        # Kết nối tới Anki & đồng bộ lần đầu
        self._set_status("Đang kết nối Anki...")
        self._run_async(self._task_initial_connect)

        # Duy trì trạng thái luôn nổi trên cùng (Windows Z-order) không chiếm focus
        self.root.after(1000, self._enforce_topmost_loop)

    # ------------------------------------------------------------------
    # Cấu hình & lưu trữ
    # ------------------------------------------------------------------
    def load_config(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def save_config(self):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=4, ensure_ascii=False)
        except Exception:
            pass

    def _c(self):
        return THEMES.get(self.theme_key, THEMES["matcha"])

    # ------------------------------------------------------------------
    # Xây dựng giao diện
    # ------------------------------------------------------------------
    def _build_ui(self):
        self.canvas = tk.Canvas(
            self.root,
            width=WIDGET_WIDTH,
            height=WIDGET_HEIGHT,
            bg=TRANSPARENT_KEY,
            highlightthickness=0,
        )
        self.canvas.pack(fill="both", expand=True)

        self.card_bg_item = self._draw_rounded_rect(
            6, 6, WIDGET_WIDTH - 6, WIDGET_HEIGHT - 6, radius=18, fill="#1e2320", outline="#2f3933", width=2
        )

        # Container chính đặt gọn bên trong nền bo góc
        self.main_frame = tk.Frame(self.root, bg="#1e2320")
        self.canvas.create_window(
            14, 14, anchor="nw", window=self.main_frame,
            width=WIDGET_WIDTH - 28, height=WIDGET_HEIGHT - 28
        )

        # ---- 1. Thanh tiêu đề (kéo thả + bộ đếm Anki + nút điều khiển) ----
        self.top_bar = tk.Frame(self.main_frame, height=28)
        self.top_bar.pack(fill="x", pady=(0, 4))
        self.top_bar.pack_propagate(False)

        self.counts_frame = tk.Frame(self.top_bar)
        self.counts_frame.pack(side="left", fill="y")

        self.lbl_new = tk.Label(self.counts_frame, text="0", font=("Segoe UI", 10, "bold"), padx=4)
        self.lbl_new.pack(side="left")
        self.lbl_sep1 = tk.Label(self.counts_frame, text="·", font=("Segoe UI", 10))
        self.lbl_sep1.pack(side="left")
        self.lbl_learn = tk.Label(self.counts_frame, text="0", font=("Segoe UI", 10, "bold"), padx=4)
        self.lbl_learn.pack(side="left")
        self.lbl_sep2 = tk.Label(self.counts_frame, text="·", font=("Segoe UI", 10))
        self.lbl_sep2.pack(side="left")
        self.lbl_rev = tk.Label(self.counts_frame, text="0", font=("Segoe UI", 10, "bold"), padx=4)
        self.lbl_rev.pack(side="left")

        self.lbl_status = tk.Label(self.top_bar, text="", font=("Segoe UI", 8), anchor="w")
        self.lbl_status.pack(side="left", fill="x", expand=True, padx=(6, 4))

        self.ctrl_frame = tk.Frame(self.top_bar)
        self.ctrl_frame.pack(side="right", fill="y")

        btn_cfg = dict(bd=0, relief="flat", cursor="hand2", font=("Segoe UI", 10), width=3)
        self.btn_hard = tk.Button(self.ctrl_frame, text="🔥", command=self.toggle_practice_mode, bd=0, relief="flat", cursor="hand2", font=("Segoe UI", 9), width=3)
        self.btn_sync = tk.Button(self.ctrl_frame, text="↻", command=self.trigger_manual_sync, **btn_cfg)
        self.btn_pin = tk.Button(self.ctrl_frame, text="📌", command=self.toggle_topmost, bd=0, relief="flat", cursor="hand2", font=("Segoe UI", 9), width=3)
        self.btn_setting = tk.Button(self.ctrl_frame, text="⚙", command=self.open_settings, **btn_cfg)
        self.btn_min = tk.Button(self.ctrl_frame, text="—", command=self.minimize_window, bd=0, relief="flat", cursor="hand2", font=("Segoe UI", 9), width=3)
        self.btn_close = tk.Button(self.ctrl_frame, text="✕", command=self.on_exit, bd=0, relief="flat", cursor="hand2", font=("Segoe UI", 9), width=3)

        for b in (self.btn_hard, self.btn_sync, self.btn_pin, self.btn_setting, self.btn_min, self.btn_close):
            b.pack(side="left", padx=1)

        # Đường phân cách mảnh dưới thanh tiêu đề
        self.top_divider = tk.Frame(self.main_frame, height=1)
        self.top_divider.pack(fill="x", pady=(0, 8))

        # ---- 2. Vùng nội dung thẻ (Content Area) ----
        self.content_frame = tk.Frame(self.main_frame)
        self.content_frame.pack(fill="both", expand=True)

        # --- Sub-view A: Card Study View (Front / Back) ---
        self.card_view = tk.Frame(self.content_frame)

        # Hàng trên: #ID bên trái + 2 nút nghe xếp dọc gọn bên phải
        self.meta_row = tk.Frame(self.card_view)
        self.meta_row.pack(fill="x", pady=(0, 2))

        self.lbl_card_id = tk.Label(self.meta_row, text="", font=("Segoe UI", 9, "bold"))
        self.lbl_card_id.pack(side="left", anchor="n", pady=(2, 0))

        self.audio_col = tk.Frame(self.meta_row)
        self.audio_col.pack(side="right", anchor="ne")

        self.btn_audio = tk.Button(
            self.audio_col, text="♪ Từ · R", font=("Segoe UI", 8, "bold"),
            bd=0, relief="flat", cursor="hand2", padx=8, pady=2, width=10,
            highlightthickness=1,
            command=self.replay_audio,
        )
        self.btn_audio.pack(side="top", fill="x")

        self.btn_ex_audio = tk.Button(
            self.audio_col, text="♪ Ví dụ · E", font=("Segoe UI", 8, "bold"),
            bd=0, relief="flat", cursor="hand2", padx=8, pady=2, width=10,
            highlightthickness=1,
            command=self.replay_example_audio,
        )
        self.btn_ex_audio.pack(side="top", fill="x", pady=(3, 0))

        # Khu vực trung tâm chứa từ vựng (căn giữa dọc đẹp mắt)
        self.word_block = tk.Frame(self.card_view)
        self.word_block.pack(fill="x", pady=(2, 4))

        # Cách đọc Kana / Cách chia ngữ pháp (chỉ pack khi ở mặt sau)
        self.lbl_kana = tk.Label(
            self.word_block,
            text="",
            font=("Meiryo", 10, "bold"),
            wraplength=WIDGET_WIDTH - 44,
            justify="center",
        )

        # Từ vựng Kanji (Entry readonly để bôi đen copy được)
        self.kanji_font = tkfont.Font(family="Meiryo", size=24, weight="bold")
        self.entry_kanji = tk.Entry(
            self.word_block,
            font=self.kanji_font,
            bd=0,
            highlightthickness=0,
            justify="center",
            insertwidth=0,
            exportselection=False,
            state="readonly",
        )
        self._bind_readonly_keys(self.entry_kanji)
        self.entry_kanji.pack(fill="x", pady=(2, 2))

        # Nghĩa tiếng Việt (chỉ pack khi ở mặt sau)
        self.lbl_meaning = tk.Label(
            self.word_block,
            text="",
            font=("Segoe UI", 11, "bold"),
            wraplength=WIDGET_WIDTH - 44,
            justify="center",
        )

        # ---- 3. Thanh nút hành động dưới cùng (PACK TRƯỚC ex_outer để luôn cố định không bị đẩy khuất!) ----
        self.action_bar = tk.Frame(self.card_view, height=44)
        self.action_bar.pack(fill="x", side="bottom", pady=(6, 0))
        self.action_bar.pack_propagate(False)

        # Khung ví dụ tiếng Nhật có thanh accent dọc bên trái (tự co giãn trong khoảng trống còn lại)
        self.ex_outer = tk.Frame(self.card_view)
        self.ex_outer.pack(fill="both", expand=True, pady=(4, 2))

        self.ex_accent = tk.Frame(self.ex_outer, width=3)
        self.ex_accent.pack(side="left", fill="y")

        self.ex_panel = tk.Frame(self.ex_outer, padx=11, pady=6)
        self.ex_panel.pack(side="left", fill="both", expand=True)

        self.txt_example = tk.Text(
            self.ex_panel,
            font=("Meiryo", 10),
            bd=0,
            highlightthickness=0,
            insertwidth=0,
            wrap="word",
            height=4,
            padx=0,
            pady=0,
            spacing1=1,
            spacing2=2,
            exportselection=False,
            cursor="xterm",
        )
        self._bind_readonly_keys(self.txt_example)
        self.txt_example.pack(fill="both", expand=True)

        # Nút mặt trước: gọn gàng vừa khít chữ, căn giữa, dịu mắt
        self.btn_show_answer = tk.Button(
            self.action_bar,
            text="Hiện đáp án  (Space)",
            font=("Segoe UI", 9, "bold"),
            bd=0,
            relief="flat",
            cursor="hand2",
            padx=20,
            pady=6,
            highlightthickness=1,
            command=self.on_show_answer,
        )

        # 4 nút mặt sau: Lại / Khó / Tốt / Dễ
        self.rating_frame = tk.Frame(self.action_bar)
        self.rating_buttons = []
        rating_defs = [
            (1, "1 · Lại"),
            (2, "2 · Khó"),
            (3, "3 · Tốt"),
            (4, "4 · Dễ"),
        ]
        for idx, (ease, title) in enumerate(rating_defs):
            btn = tk.Button(
                self.rating_frame,
                text=title,
                font=("Segoe UI", 9, "bold"),
                bd=0,
                relief="flat",
                cursor="hand2",
                command=lambda e=ease: self.on_answer(e),
            )
            btn.grid(row=0, column=idx, sticky="nsew", padx=(0 if idx == 0 else 4, 0))
            self.rating_frame.columnconfigure(idx, weight=1, uniform="rate")
            self.rating_buttons.append((ease, title, btn))
        self.rating_frame.rowconfigure(0, weight=1)

        # 2 nút mặt sau cho chế độ Ôn từ hay quên (không ảnh hưởng lịch FSRS)
        self.practice_action_frame = tk.Frame(self.action_bar)
        self.btn_prac_again = tk.Button(
            self.practice_action_frame,
            text="1 · Chưa nhớ (Lặp lại)",
            font=("Segoe UI", 9, "bold"),
            bd=0,
            relief="flat",
            cursor="hand2",
            command=lambda: self._on_practice_answer(False),
        )
        self.btn_prac_good = tk.Button(
            self.practice_action_frame,
            text="2 · Đã nhớ (Tiếp)",
            font=("Segoe UI", 9, "bold"),
            bd=0,
            relief="flat",
            cursor="hand2",
            command=lambda: self._on_practice_answer(True),
        )
        self.btn_prac_again.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        self.btn_prac_good.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        self.practice_action_frame.columnconfigure(0, weight=1, uniform="prac")
        self.practice_action_frame.columnconfigure(1, weight=1, uniform="prac")
        self.practice_action_frame.rowconfigure(0, weight=1)

        # --- Sub-view B: Message / Done / Disconnected View ---
        self.msg_view = tk.Frame(self.content_frame)
        self.lbl_msg_icon = tk.Label(self.msg_view, text="🔄", font=("Segoe UI", 26))
        self.lbl_msg_icon.pack(pady=(34, 6))
        self.lbl_msg_title = tk.Label(
            self.msg_view, text="Đang kết nối Anki...", font=("Segoe UI", 12, "bold"),
            wraplength=WIDGET_WIDTH - 56, justify="center",
        )
        self.lbl_msg_title.pack(pady=(0, 6))
        self.lbl_msg_sub = tk.Label(
            self.msg_view, text="", font=("Segoe UI", 9),
            wraplength=WIDGET_WIDTH - 56, justify="center",
        )
        self.lbl_msg_sub.pack(pady=(0, 18))

        self.msg_btn_frame = tk.Frame(self.msg_view)
        self.msg_btn_frame.pack()
        self.btn_msg_primary = tk.Button(
            self.msg_btn_frame, text="", font=("Segoe UI", 9, "bold"),
            bd=0, relief="flat", cursor="hand2", padx=14, pady=7,
        )
        self.btn_msg_secondary = tk.Button(
            self.msg_btn_frame, text="", font=("Segoe UI", 9),
            bd=0, relief="flat", cursor="hand2", padx=12, pady=7,
        )

        # Menu chuột phải
        self.menu = tk.Menu(self.root, tearoff=0, bg="#252b27", fg="white", activebackground="#3c4640", activeforeground="white")

    def _draw_rounded_rect(self, x1, y1, x2, y2, radius=16, **kwargs):
        points = [
            x1 + radius, y1,
            x2 - radius, y1,
            x2, y1,
            x2, y1 + radius,
            x2, y2 - radius,
            x2, y2,
            x2 - radius, y2,
            x1 + radius, y2,
            x1, y2,
            x1, y2 - radius,
            x1, y1 + radius,
            x1, y1,
        ]
        return self.canvas.create_polygon(points, **kwargs, smooth=True)

    def _copy_widget_selection(self, widget):
        text = self._get_widget_selection(widget)
        if text:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
            return "break"
        return None

    def _get_widget_selection(self, widget):
        if widget is None:
            return ""
        try:
            if isinstance(widget, tk.Text):
                ranges = widget.tag_ranges("sel")
                if ranges:
                    return widget.get(ranges[0], ranges[1]).strip()
            elif isinstance(widget, tk.Entry):
                if widget.selection_present():
                    return widget.selection_get().strip()
            return widget.selection_get().strip()
        except Exception:
            return ""

    def _bind_readonly_keys(self, widget):
        def _block(event):
            if event.state & 4:
                ks_low = (event.keysym or "").lower()
                if ks_low == "c" or getattr(event, "keycode", 0) == 67:
                    return self._copy_widget_selection(widget)
                if ks_low == "a" or getattr(event, "keycode", 0) == 65:
                    return None
            # Cho phép Esc đóng popup dịch và các phím tắt của Widget đi qua thay vì bị nuốt
            if event.keycode in (27, 32, 13, 49, 50, 51, 52, 69, 70, 82, 83, 97, 98, 99, 100):
                return self._on_global_key(event)
            if event.keysym in ("Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next", "Shift_L", "Shift_R", "Control_L", "Control_R"):
                return None
            return "break"
        widget.bind("<Key>", _block)
        widget.bind("<<Paste>>", lambda e: "break")
        widget.bind("<<Cut>>", lambda e: "break")
        widget.bind("<Button-2>", lambda e: "break")

    def _ensure_focus(self, event):
        # Đóng popup dịch nếu click ra ngoài popup
        if self._translate_popup is not None:
            try:
                if event.widget.winfo_toplevel() is not self._translate_popup:
                    self._close_translate_popup()
            except Exception:
                self._close_translate_popup()

        # Cửa sổ overrideredirect(True) trên Windows cần focus_force() khi click mới nhận phím tắt
        try:
            top = event.widget.winfo_toplevel()
            if top is self.root:
                self.root.focus_force()
                if event.widget in (self.txt_example, self.entry_kanji):
                    event.widget.focus_set()
        except Exception:
            pass

    def _bind_events(self):
        # Đảm bảo click bất kỳ đâu trên Widget đều lấy focus để dùng phím tắt ngay
        self.root.bind_all("<Button-1>", self._ensure_focus, add="+")

        # Kéo thả toàn bộ thanh tiêu đề
        for w in (self.top_bar, self.counts_frame, self.lbl_new, self.lbl_learn, self.lbl_rev, self.lbl_sep1, self.lbl_sep2, self.lbl_status):
            w.bind("<Button-1>", self._start_drag, add="+")
            w.bind("<B1-Motion>", self._on_drag)
            w.bind("<ButtonRelease-1>", self._end_drag)

        # Chuột phải mở menu
        for w in (self.canvas, self.main_frame, self.top_bar, self.card_view, self.ex_panel, self.entry_kanji, self.txt_example, self.msg_view):
            w.bind("<Button-3>", self.show_context_menu)

        # Phím tắt chuẩn Anki (bắt theo keycode để hoạt động ổn định cả khi bật bộ gõ Nhật/Việt)
        self.root.bind_all("<KeyPress>", self._on_global_key)

        # Khôi phục sau khi thu nhỏ
        self.root.bind("<Map>", self._on_map)

        # Tự động kéo lại lên trên ngay khi người dùng chuyển sang app khác hoặc bị cửa sổ khác che
        self.root.bind("<FocusOut>", self._on_focus_out)
        self.root.bind("<Visibility>", self._on_visibility)

    def _on_global_key(self, event):
        # Không chặn phím khi đang mở cửa sổ Cài đặt (Toplevel)
        try:
            if event.widget.winfo_toplevel() is not self.root:
                return None
        except Exception:
            pass

        # Bỏ qua nếu đang giữ Ctrl/Alt (ví dụ Ctrl+C copy)
        if event.state & (4 | 131072):
            return None

        kc = getattr(event, "keycode", 0)
        ks = (getattr(event, "keysym", "") or "").lower()

        if (kc == 27 or ks == "escape") and self._translate_popup is not None:
            self._close_translate_popup()
            return "break"

        # Space (32) hoặc Enter (13) -> Hiện đáp án (hoặc Đã nhớ khi đang ở mặt sau chế độ Ôn khó)
        if kc in (32, 13) or ks in ("space", "return", "kp_enter"):
            if self.view_state == "front":
                self.on_show_answer()
                return "break"
            if self.view_state == "back" and self.practice_mode:
                self._on_practice_answer(True)
                return "break"
            return None

        # Phím 1, 2, 3, 4 (hàng số chính 49-52 hoặc Numpad 97-100) -> Chấm điểm
        rate_map = {
            49: 1, 97: 1,
            50: 2, 98: 2,
            51: 3, 99: 3,
            52: 4, 100: 4,
        }
        ks_rate = {"1": 1, "2": 2, "3": 3, "4": 4, "kp_1": 1, "kp_2": 2, "kp_3": 3, "kp_4": 4}
        ease = rate_map.get(kc) or ks_rate.get(ks)
        if ease and self.view_state == "back":
            if self.practice_mode:
                self._on_practice_answer(ease != 1)
            else:
                self.on_answer(ease)
            return "break"

        # Phím F (70) -> Bật/tắt chế độ Ôn từ hay quên
        if kc == 70 or ks == "f":
            self.toggle_practice_mode()
            return "break"

        # Phím R (82) -> Nghe lại âm thanh từ vựng
        if kc == 82 or ks == "r":
            if self.view_state in ("front", "back"):
                self.replay_audio()
                return "break"

        # Phím E (69) -> Nghe âm thanh câu ví dụ
        if kc == 69 or ks == "e":
            if self.view_state in ("front", "back"):
                self.replay_example_audio()
                return "break"

        # Phím S (83) -> Đồng bộ AnkiWeb ngay
        if kc == 83 or ks == "s":
            self.trigger_manual_sync()
            return "break"

        return None

    # ------------------------------------------------------------------
    # Áp dụng theme
    # ------------------------------------------------------------------
    def apply_theme(self):
        c = self._c()
        bg = c["card_bg"]
        panel = c["panel_bg"]

        self.canvas.itemconfig(self.card_bg_item, fill=bg, outline=c["outline"])

        for w in (
            self.main_frame, self.top_bar, self.counts_frame, self.ctrl_frame,
            self.content_frame, self.card_view, self.meta_row, self.audio_col,
            self.word_block, self.ex_outer, self.action_bar, self.rating_frame,
            self.practice_action_frame, self.msg_view, self.msg_btn_frame,
        ):
            w.config(bg=bg)

        self.top_divider.config(bg=c["outline"])
        self.ex_accent.config(bg=c["accent"])

        self.lbl_new.config(bg=bg, fg=c["new_cnt"])
        self.lbl_learn.config(bg=bg, fg=c["learn_cnt"])
        self.lbl_rev.config(bg=bg, fg=c["rev_cnt"])
        self.lbl_sep1.config(bg=bg, fg=c["muted"])
        self.lbl_sep2.config(bg=bg, fg=c["muted"])
        self.lbl_status.config(bg=bg, fg=c["muted"])

        for b in (self.btn_sync, self.btn_setting, self.btn_min):
            b.config(bg=bg, fg=c["muted"], activebackground=c["btn_hover"], activeforeground=c["kanji"])
        self.btn_hard.config(
            bg=c["again_bg"] if self.practice_mode else bg,
            fg=c["again_fg"] if self.practice_mode else c["muted"],
            activebackground=c["btn_hover"],
            activeforeground=c["kanji"],
        )
        self.btn_pin.config(
            bg=bg,
            fg=c["accent"] if self.always_on_top else c["muted"],
            activebackground=c["btn_hover"],
            activeforeground=c["kanji"],
        )
        self.btn_close.config(bg=bg, fg=c["muted"], activebackground="#d9534f", activeforeground="#ffffff")

        self.lbl_card_id.config(bg=bg, fg=c["muted"])
        self.btn_audio.config(
            bg=c["btn_bg"], fg=c["kana"],
            activebackground=c["btn_hover"], activeforeground=c["kanji"],
            highlightbackground=c["outline"], highlightcolor=c["outline"],
        )
        self.btn_ex_audio.config(
            bg=c["btn_bg"], fg=c["meaning"],
            activebackground=c["btn_hover"], activeforeground=c["kanji"],
            highlightbackground=c["outline"], highlightcolor=c["outline"],
        )
        self.lbl_kana.config(bg=bg, fg=c["kana"])
        self.entry_kanji.config(
            fg=c["kanji"], bg=bg, readonlybackground=bg,
            selectbackground=c["accent"], selectforeground=c["accent_fg"],
        )
        self.lbl_meaning.config(bg=bg, fg=c["meaning"])

        self.ex_panel.config(bg=panel)
        self.txt_example.config(
            bg=panel, fg=c["ex"],
            selectbackground=c["accent"], selectforeground=c["accent_fg"],
            inactiveselectbackground=c["btn_hover"],
        )
        self.txt_example.tag_configure("jp", foreground=c["ex"], font=("Meiryo", 10), spacing1=1, spacing2=2)
        self.txt_example.tag_configure("vi", foreground=c["ex_vi"], font=("Segoe UI", 9, "italic"), spacing1=6, spacing2=2)

        act_bg = c.get("action_bg", c["btn_bg"])
        act_hover = c.get("action_hover", c["btn_hover"])
        act_fg = c.get("action_fg", c["accent"])
        act_border = c.get("action_border", c["outline"])
        self.btn_show_answer.config(
            bg=act_bg, fg=act_fg,
            activebackground=act_hover, activeforeground=c["kanji"],
            highlightbackground=act_border, highlightcolor=act_border,
        )

        rate_colors = [
            (c["again_bg"], c["again_fg"]),
            (c["hard_bg"], c["hard_fg"]),
            (c["good_bg"], c["good_fg"]),
            (c["easy_bg"], c["easy_fg"]),
        ]
        for idx, (_, _, btn) in enumerate(self.rating_buttons):
            rbg, rfg = rate_colors[idx]
            btn.config(bg=rbg, fg=rfg, activebackground=c["btn_hover"], activeforeground="#ffffff")

        self.btn_prac_again.config(bg=c["again_bg"], fg=c["again_fg"], activebackground=c["btn_hover"], activeforeground="#ffffff")
        self.btn_prac_good.config(bg=c["good_bg"], fg=c["good_fg"], activebackground=c["btn_hover"], activeforeground="#ffffff")

        self.lbl_msg_icon.config(bg=bg, fg=c["accent"])
        self.lbl_msg_title.config(bg=bg, fg=c["kanji"])
        self.lbl_msg_sub.config(bg=bg, fg=c["ex_vi"])
        self.btn_msg_primary.config(bg=c["accent"], fg=c["accent_fg"], activebackground=c["btn_hover"], activeforeground=c["kanji"])
        self.btn_msg_secondary.config(bg=c["btn_bg"], fg=c["kanji"], activebackground=c["btn_hover"], activeforeground=c["kanji"])

    # ------------------------------------------------------------------
    # Vị trí cửa sổ & kéo thả (có kiểm tra đa màn hình)
    # ------------------------------------------------------------------
    def _clamp_position(self, x, y):
        v_x = self.root.winfo_vrootx()
        v_y = self.root.winfo_vrooty()
        v_w = self.root.winfo_vrootwidth()
        v_h = self.root.winfo_vrootheight()
        if v_w > WIDGET_WIDTH and v_h > WIDGET_HEIGHT:
            cx = max(v_x, min(x, v_x + v_w - WIDGET_WIDTH))
            cy = max(v_y, min(y, v_y + v_h - WIDGET_HEIGHT))
        else:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            cx = max(0, min(x, sw - WIDGET_WIDTH))
            cy = max(0, min(y, sh - WIDGET_HEIGHT))
        return cx, cy

    def setup_window_position(self):
        x = self.config.get("window_x")
        y = self.config.get("window_y")
        if x is not None and y is not None:
            cx, cy = self._clamp_position(int(x), int(y))
            self.root.geometry(f"{WIDGET_WIDTH}x{WIDGET_HEIGHT}+{cx}+{cy}")
            if cx != x or cy != y:
                self.config["window_x"] = cx
                self.config["window_y"] = cy
                self.save_config()
        else:
            self.reset_to_default_position(save=False)

    def reset_to_default_position(self, save=True):
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        dx = sw - WIDGET_WIDTH - 24
        dy = sh - WIDGET_HEIGHT - 64
        self.root.geometry(f"{WIDGET_WIDTH}x{WIDGET_HEIGHT}+{dx}+{dy}")
        if save:
            self.config["window_x"] = dx
            self.config["window_y"] = dy
            self.save_config()
        self.root.lift()
        self.root.focus_force()

    def _start_drag(self, event):
        self._drag_x = event.x_root - self.root.winfo_x()
        self._drag_y = event.y_root - self.root.winfo_y()
        self._is_dragging = True

    def _on_drag(self, event):
        if self._is_dragging:
            nx = event.x_root - self._drag_x
            ny = event.y_root - self._drag_y
            self.root.geometry(f"+{nx}+{ny}")

    def _end_drag(self, event):
        if self._is_dragging:
            self._is_dragging = False
            self.config["window_x"] = self.root.winfo_x()
            self.config["window_y"] = self.root.winfo_y()
            self.save_config()

    def minimize_window(self):
        self.root.overrideredirect(False)
        self.root.wm_iconify()

    def _on_map(self, event):
        if event.widget is self.root:
            self.root.overrideredirect(True)
            self.root.attributes("-topmost", self.always_on_top)
            x = self.config.get("window_x")
            y = self.config.get("window_y")
            if x is not None and y is not None:
                cx, cy = self._clamp_position(int(x), int(y))
                self.root.geometry(f"+{cx}+{cy}")
            if self.always_on_top:
                self._apply_win_topmost(True, force_reset=True)
                self.root.after(80, lambda: self._enforce_topmost_once(force_reset=True))

    def _on_focus_out(self, event):
        if event.widget is self.root and self.always_on_top:
            self.root.after(80, self._enforce_topmost_once)

    def _on_visibility(self, event):
        if event.widget is self.root and self.always_on_top:
            # Nếu bị cửa sổ phần mềm khác che một phần hoặc toàn phần -> kéo nổi lên lại ngay
            state = str(getattr(event, "state", ""))
            if state and state != "VisibilityUnobscured":
                self.root.after(40, lambda: self._enforce_topmost_once(force_reset=True))

    def _get_top_hwnd(self):
        if os.name != "nt" or _user32 is None:
            return None
        try:
            raw_id = self.root.winfo_id()
            if not raw_id:
                return None
            hwnd = _user32.GetAncestor(wintypes.HWND(raw_id), GA_ROOT)
            if not hwnd:
                hwnd = _user32.GetParent(wintypes.HWND(raw_id)) or raw_id
            return wintypes.HWND(hwnd)
        except Exception:
            return None

    def toggle_topmost(self):
        self.always_on_top = not self.always_on_top
        self._apply_win_topmost(self.always_on_top, force_reset=self.always_on_top)
        self.apply_theme()

    def _apply_win_topmost(self, enable=True, force_reset=False):
        if os.name != "nt" or _user32 is None:
            try:
                self.root.attributes("-topmost", bool(enable))
            except Exception:
                pass
            return
        try:
            hwnd = self._get_top_hwnd()
            if not hwnd:
                self.root.attributes("-topmost", bool(enable))
                return
            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            if enable:
                ex_style = _GetWindowLongPtr(hwnd, GWL_EXSTYLE)
                is_already_topmost = bool(ex_style & WS_EX_TOPMOST)
                if force_reset or not is_already_topmost:
                    self.root.attributes("-topmost", True)
                    # Reset nhẹ NOTOPMOST -> TOPMOST để Windows buộc đưa lên đỉnh Z-order khi bị app khác đè
                    _user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
                _user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
            else:
                self.root.attributes("-topmost", False)
                _user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        except Exception:
            try:
                self.root.attributes("-topmost", bool(enable))
            except Exception:
                pass

    def _enforce_topmost_once(self, force_reset=False):
        try:
            if self._is_exiting or not self.always_on_top:
                return
            if self.root.state() != "normal":
                return
            # Không đè lên menu chuột phải, popup tra từ hoặc cửa sổ Cài đặt (Toplevel) nếu đang mở
            if getattr(self, "_context_menu_open", False):
                return
            if getattr(self, "_translate_popup", None) is not None:
                return
            has_modal = any(isinstance(w, tk.Toplevel) for w in self.root.winfo_children())
            if not has_modal:
                self._apply_win_topmost(True, force_reset=force_reset)
        except Exception:
            pass

    def _raise_popup_topmost(self, win):
        try:
            win.attributes("-topmost", True)
            win.lift()
            if os.name == "nt" and _user32 is not None:
                raw_id = win.winfo_id()
                if raw_id:
                    hwnd = _user32.GetAncestor(wintypes.HWND(raw_id), GA_ROOT) or raw_id
                    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                    _user32.SetWindowPos(wintypes.HWND(hwnd), HWND_TOPMOST, 0, 0, 0, 0, flags)
        except Exception:
            pass

    def _enforce_topmost_loop(self):
        self._enforce_topmost_once(force_reset=False)
        if not self._is_exiting:
            self.root.after(1000, self._enforce_topmost_loop)

    # ------------------------------------------------------------------
    # Luồng bất đồng bộ giao tiếp AnkiConnect
    # ------------------------------------------------------------------
    def _run_async(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def _ui(self, fn, *args, **kwargs):
        try:
            self.root.after(0, lambda: fn(*args, **kwargs))
        except Exception:
            pass

    def _set_status(self, text):
        self.lbl_status.config(text=text)

    def _update_counts_ui(self, stats):
        self.stats = stats
        self.lbl_new.config(text=str(stats.get("new_count", 0)))
        self.lbl_learn.config(text=str(stats.get("learn_count", 0)))
        self.lbl_rev.config(text=str(stats.get("review_count", 0)))

    def _task_initial_connect(self):
        if not self.client.is_connected():
            # Tự động mở Anki ở chế độ thu nhỏ và chờ AnkiConnect sẵn sàng (1-click)
            self._ui(self._show_connecting_view, "Đang mở Anki nền & kết nối...")
            started = self.client.launch_anki(minimized=True)
            if not started:
                self._ui(self._show_disconnected_view)
                return

            import time
            connected = False
            for _ in range(25):
                time.sleep(1)
                if self.client.is_connected():
                    connected = True
                    break
            if not connected:
                self._ui(self._show_disconnected_view)
                return

        # Nếu đã bật đồng bộ Cloud Web Tool -> kéo lượt ôn tối qua từ điện thoại về Anki Desktop trước khi hiện thẻ
        if self.cloud_sync.is_ready():
            try:
                self._ui(self._set_status, "Đang đồng bộ Web Tool...")
                cloud_res = self.cloud_sync.sync_with_cloud(self.client)
                applied = int(cloud_res.get("applied_count", 0))
                if applied > 0:
                    self._ui(self._set_status, f"Đã cập nhật {applied} thẻ từ ĐT")
            except CloudAnkiSyncError:
                self._ui(self._set_status, "Lỗi sync Cloud (dùng Anki)")

        # Luôn tải thẻ lên NGAY LẬP TỨC (không gọi AnkiWeb sync ngầm để tránh khóa AnkiConnect)
        ok = self._load_next_card_worker()
        if ok:
            self._ui(self._schedule_local_sync_poll)
            self._ui(self._schedule_periodic_sync)
            self._ui(self._schedule_cloud_ops_poll)

    def _schedule_local_sync_poll(self):
        if self._local_sync_after_id:
            try:
                self.root.after_cancel(self._local_sync_after_id)
            except Exception:
                pass
        # Đồng bộ 2 chiều cục bộ với Anki Desktop mỗi 2 giây (cực nhẹ, không gọi AnkiWeb)
        self._local_sync_after_id = self.root.after(2000, self._tick_local_sync)

    def _tick_local_sync(self):
        if (
            not self.practice_mode
            and not self.is_busy
            and not self.is_syncing
            and not self._local_polling
            and self.view_state in ("front", "back", "waiting", "done")
        ):
            self._local_polling = True
            self._run_async(self._local_sync_worker)
        self._schedule_local_sync_poll()

    def _local_sync_worker(self):
        try:
            if self.practice_mode:
                return
            stats = self.client.get_deck_stats(self.deck_name)
            if self.practice_mode:
                return
            if stats != self.stats:
                self._ui(self._update_counts_ui, stats)

            total_due = stats["new_count"] + stats["learn_count"] + stats["review_count"]

            # Trường hợp Anki Desktop vừa học xong hết bài hôm nay
            if total_due <= 0:
                if self.view_state != "done":
                    self.current_card = None
                    self._ui(self._show_done_view)
                return

            # Kiểm tra thẻ đang mở trên Anki Desktop có khác thẻ trên Widget không
            live = self.client.get_current_card()
            if live and live.get("deck_name") == self.deck_name:
                cur_id = self.current_card.get("card_id") if self.current_card else None
                if live.get("card_id") != cur_id or self.view_state in ("waiting", "done"):
                    self.current_card = live
                    self._ui(self._show_front_view, live)
                    self._ui(self._set_status, "")
            elif self.view_state in ("waiting", "done") and total_due > 0:
                # Có thẻ mới đến hạn (ví dụ thẻ Learning 1 phút / 10 phút hoặc vừa tăng giới hạn trên Anki)
                card = self.client.start_review(self.deck_name)
                if card:
                    self.current_card = card
                    self._ui(self._show_front_view, card)
                    self._ui(self._set_status, "")
                elif stats["learn_count"] > 0 and self.view_state != "waiting":
                    self._ui(self._show_waiting_learn_view, stats["learn_count"])
        except AnkiConnectError:
            # Bỏ qua lỗi mạng cục bộ thoáng qua khi người dùng đang thao tác hộp thoại trong Anki
            pass
        finally:
            self._local_polling = False

    def _cancel_learn_poll(self):
        if self._learn_poll_after_id:
            try:
                self.root.after_cancel(self._learn_poll_after_id)
            except Exception:
                pass
            self._learn_poll_after_id = None

    def _schedule_learn_poll(self):
        self._cancel_learn_poll()

        def _poll():
            if not self.practice_mode and self.view_state == "waiting" and not self.is_busy and not self.is_syncing:
                self._run_async(lambda: self._load_next_card_worker(use_existing_review=False))

        # Kiểm tra lại mỗi 20 giây để tự bật thẻ Learning (1 phút / 10 phút) ngay khi đến giờ
        self._learn_poll_after_id = self.root.after(20_000, _poll)

    def _load_next_card_worker(self, use_existing_review=False):
        try:
            self._ui(self._cancel_learn_poll)
            stats = self.client.get_deck_stats(self.deck_name)
            self._ui(self._update_counts_ui, stats)

            total_due = stats["new_count"] + stats["learn_count"] + stats["review_count"]
            if total_due <= 0:
                self.current_card = None
                self._ui(self._show_done_view)
                if self.dirty_for_sync and not self.is_syncing:
                    self._sync_worker(silent_reload=False)
                return True

            # Sau khi chấm điểm (use_existing_review=True), đọc thẳng thẻ kế tiếp mà không gọi lại guiDeckReview thừa
            card = None
            if use_existing_review:
                live_card = self.client.get_current_card()
                if live_card and live_card.get("deck_name") == self.deck_name:
                    card = live_card
            if not card:
                card = self.client.start_review(self.deck_name)

            if not card:
                self.current_card = None
                if stats["learn_count"] > 0:
                    # Còn thẻ Learning (1m / 10m) đang chờ đến giờ lặp lại -> tự quét lại mỗi 20s
                    self._ui(self._show_waiting_learn_view, stats["learn_count"])
                    self._ui(self._schedule_learn_poll)
                else:
                    self._ui(self._show_done_view)
                return True

            self.current_card = card
            self._ui(self._show_front_view, card)
            self._ui(self._set_status, "")
            return True
        except AnkiConnectError:
            if self.client.is_connected():
                self._ui(
                    self._show_busy_view,
                    "Anki đang mở hộp thoại (ví dụ: Đăng nhập AnkiWeb hoặc Cài đặt).\nHãy hoàn tất hoặc đóng hộp thoại trong cửa sổ Anki rồi bấm Thử lại.",
                )
            else:
                self._ui(self._show_disconnected_view)
            return False

    def on_show_answer(self):
        if self.is_busy or self.view_state != "front" or not self.current_card:
            return
        if self.practice_mode:
            self._show_back_view(self.current_card)
            return
        self.is_busy = True

        def _worker():
            try:
                expected_id = self.current_card.get("card_id")
                live = self.client.get_current_card()
                if not live or live.get("card_id") != expected_id:
                    # Người dùng đã đổi thẻ trực tiếp trên Anki -> đồng bộ lại thẻ mới
                    self._ui(self._set_status, "Đã cập nhật lại thẻ")
                    self._load_next_card_worker(use_existing_review=False)
                    return

                self.client.show_answer()
                updated = self.client.get_current_card()
                if updated:
                    self.current_card = updated
                self._ui(self._show_back_view, self.current_card)
            except AnkiConnectError:
                self._ui(self._show_disconnected_view)
            finally:
                self.is_busy = False

        self._run_async(_worker)

    def on_answer(self, ease):
        if self.is_busy or self.view_state != "back" or not self.current_card:
            return
        self.is_busy = True
        self.audio.stop()

        def _worker():
            try:
                # Kiểm tra khớp card_id trước khi chấm để tuyệt đối không chấm nhầm thẻ
                expected_id = self.current_card.get("card_id")
                live = self.client.get_current_card()
                if not live or live.get("card_id") != expected_id:
                    self._ui(self._set_status, "Thẻ đã đổi trên Anki")
                    self._load_next_card_worker(use_existing_review=False)
                    return

                self.client.answer_card(ease)
                self.dirty_for_sync = True
                self._ui(self._schedule_idle_sync)
                self._ui(self._schedule_cloud_snapshot_push)
                self._load_next_card_worker(use_existing_review=True)
            except AnkiConnectError:
                self._ui(self._show_disconnected_view)
            finally:
                self.is_busy = False

        self._run_async(_worker)

    def replay_audio(self):
        if not self.current_card:
            return
        self._play_media_file(self.current_card.get("audio_filename"))

    def replay_example_audio(self):
        if not self.current_card:
            return
        self._play_media_file(self.current_card.get("example_audio_filename"))

    def _play_media_file(self, fname):
        if not fname:
            return

        def _worker():
            try:
                media_dir = self.client.get_media_dir()
                if media_dir:
                    path = os.path.join(media_dir, fname)
                    self.audio.play(path)
            except AnkiConnectError:
                pass

        self._run_async(_worker)

    def trigger_manual_sync(self):
        if self.is_syncing:
            return
        self._run_async(lambda: self._sync_worker(silent_reload=True))

    def _sync_worker(self, silent_reload=True):
        if self.is_syncing:
            return
        self.is_syncing = True
        self._ui(self._set_status, "Đang đồng bộ...")
        try:
            if not self.client.is_connected():
                self._ui(self._show_disconnected_view)
                return

            cloud_msg = ""
            if self.cloud_sync.is_ready():
                try:
                    c_res = self.cloud_sync.sync_with_cloud(self.client)
                    applied = int(c_res.get("applied_count", 0))
                    if applied > 0:
                        cloud_msg = f" (+{applied} ĐT)"
                except CloudAnkiSyncError:
                    cloud_msg = " (lỗi Cloud)"

            try:
                self.client.sync()
            except AnkiConnectError:
                if not self.cloud_sync.is_ready():
                    raise

            self.dirty_for_sync = False
            now_str = datetime.now().strftime("%H:%M")
            self._ui(self._set_status, f"Đã sync {now_str}{cloud_msg}")
            if silent_reload and not self.practice_mode:
                self._load_next_card_worker()
        except AnkiConnectError as exc:
            msg = str(exc)
            if "AnkiWeb" in msg or "sync" in msg.lower():
                self._ui(self._set_status, "Chưa đăng nhập AnkiWeb")
            else:
                self._ui(self._set_status, "Lỗi sync")
        finally:
            self.is_syncing = False

    def _schedule_cloud_snapshot_push(self):
        """Đẩy nhanh Snapshot lên Firebase sau 4 giây kể từ lần chấm thẻ cuối ở PC."""
        if not self.cloud_sync.is_ready():
            return
        if self._cloud_push_after_id:
            try:
                self.root.after_cancel(self._cloud_push_after_id)
            except Exception:
                pass

        def _do_push():
            if self._is_cloud_pushing or self.is_syncing:
                return
            self._is_cloud_pushing = True

            def _worker():
                try:
                    if self.client.is_connected():
                        self.cloud_sync.push_snapshot_only(self.client)
                except Exception:
                    pass
                finally:
                    self._is_cloud_pushing = False

            self._run_async(_worker)

        self._cloud_push_after_id = self.root.after(4000, _do_push)

    def _schedule_idle_sync(self):
        if not self.auto_sync:
            return
        if self._idle_sync_after_id:
            self.root.after_cancel(self._idle_sync_after_id)
        # Tự động đẩy tiến độ lên AnkiWeb sau 90 giây không thao tác
        self._idle_sync_after_id = self.root.after(
            90_000, lambda: self._run_async(lambda: self._sync_worker(silent_reload=False)) if self.dirty_for_sync else None
        )

    def _schedule_periodic_sync(self):
        if self._periodic_sync_after_id:
            self.root.after_cancel(self._periodic_sync_after_id)
        if not self.auto_sync or self.auto_sync_minutes <= 0:
            return

        def _tick_sync():
            # Chỉ tự sync định kỳ khi không đang lật giữa chừng mặt sau hoặc đang ở chế độ Ôn khó
            if not self.practice_mode and self.view_state in ("front", "waiting", "done") and not self.is_busy and not self.is_syncing:
                self._run_async(lambda: self._sync_worker(silent_reload=True))
            self._schedule_periodic_sync()

        self._periodic_sync_after_id = self.root.after(self.auto_sync_minutes * 60_000, _tick_sync)

    def _schedule_cloud_ops_poll(self):
        """Kiểm tra siêu nhẹ pending_ops từ Web/ĐT mỗi 10 giây (chỉ đọc ~13 byte updatedAt)."""
        if self._cloud_poll_after_id:
            try:
                self.root.after_cancel(self._cloud_poll_after_id)
            except Exception:
                pass
            self._cloud_poll_after_id = None
        if self._is_exiting:
            return
        self._cloud_poll_after_id = self.root.after(10_000, self._tick_cloud_ops_poll)

    def _tick_cloud_ops_poll(self):
        if (
            self.cloud_sync.is_ready()
            and not self._is_exiting
            and not self.is_syncing
            and not self._is_cloud_polling
            and not self._is_cloud_pushing
            and not self.is_busy
            and self.view_state in ("front", "back", "waiting", "done")
        ):
            self._is_cloud_polling = True
            self._run_async(self._cloud_ops_poll_worker)
        self._schedule_cloud_ops_poll()

    def _cloud_ops_poll_worker(self):
        try:
            if not self.client.is_connected():
                return
            res = self.cloud_sync.check_and_apply_pending_ops(self.client)
            applied = int(res.get("applied_count", 0))
            if applied > 0:
                self.dirty_for_sync = True
                now_str = datetime.now().strftime("%H:%M")
                self._ui(self._set_status, f"Đã nhận +{applied} Web/ĐT ({now_str})")
                self._ui(self._schedule_idle_sync)
                # Chỉ tải lại thẻ trên Widget nếu không đang lật mặt sau giữa chừng hoặc đang Ôn khó
                if not self.practice_mode and self.view_state in ("front", "waiting", "done") and not self.is_busy:
                    self._load_next_card_worker()
        except Exception:
            pass
        finally:
            self._is_cloud_polling = False

    def launch_and_connect(self):
        if self.client.is_connected():
            self._set_status("Đang kết nối lại...")
            self._run_async(self._task_initial_connect)
            return

        self._set_status("Đang mở Anki...")
        self.btn_msg_primary.config(state="disabled", text="Đang khởi chạy Anki...")
        started = self.client.launch_anki()
        if not started:
            self.btn_msg_primary.config(state="normal", text="▶ Mở Anki & Kết nối")
            self._set_status("Không tìm thấy anki.exe")
            return

        def _poll(attempts=0):
            if self.client.is_connected():
                self._run_async(self._task_initial_connect)
            elif attempts < 20:
                self._reconnect_after_id = self.root.after(1000, lambda: _poll(attempts + 1))
            else:
                self.btn_msg_primary.config(state="normal", text="▶ Mở Anki & Kết nối")
                self._set_status("Hết thời gian chờ Anki")

        self._reconnect_after_id = self.root.after(1500, lambda: _poll(0))

    # ------------------------------------------------------------------
    # Chế độ Ôn từ hay quên (không làm lệch lịch FSRS của Anki)
    # ------------------------------------------------------------------
    def toggle_practice_mode(self):
        if self.practice_mode:
            self.exit_practice_mode()
        else:
            self.enter_practice_mode()

    def enter_practice_mode(self):
        if self.is_busy:
            return
        self.practice_mode = True
        self._cancel_learn_poll()
        self.audio.stop()
        self.apply_theme()
        self._set_status("Đang tải từ hay quên...")
        self._run_async(self._load_practice_cards_worker)

    def exit_practice_mode(self):
        self.practice_mode = False
        self.audio.stop()
        self.current_card = None
        self.apply_theme()
        self._set_status("")
        self._run_async(lambda: self._load_next_card_worker(use_existing_review=False))

    def _load_fallback_vocab_cards(self):
        ids = self.config.get("custom_selected_ids") or []
        if not ids or not os.path.exists(VOCAB_FILE):
            return []
        try:
            with open(VOCAB_FILE, "r", encoding="utf-8") as f:
                vocab = json.load(f)
        except Exception:
            return []
        id_set = {int(i) for i in ids if str(i).isdigit()}
        cards = []
        for item in vocab:
            vid = item.get("id")
            if vid in id_set:
                raw_kanji = str(item.get("kanji", ""))
                clean_kanji = re.sub(r"^#\d+\s*", "", raw_kanji).strip()
                cards.append({
                    "card_id": None,
                    "deck_name": self.deck_name,
                    "id_label": f"#{vid}",
                    "kanji": clean_kanji,
                    "kana": item.get("kana", ""),
                    "meaning": item.get("meaning", ""),
                    "example": item.get("example", ""),
                    "example_meaning": item.get("example_meaning", ""),
                    "audio_filename": None,
                    "example_audio_filename": None,
                    "intervals": ["", "", "", ""],
                    "buttons": [1, 2, 3, 4],
                    "lapses": 0,
                    "again_count": 0,
                })
        return cards

    def _load_practice_cards_worker(self):
        cards = []
        try:
            if self.client.is_connected():
                cards = self.client.get_hard_cards(self.deck_name, min_lapses=1, min_again=3)
                if cards:
                    extracted_ids = []
                    for c in cards:
                        m = re.search(r"\d+", str(c.get("id_label", "")))
                        if m:
                            extracted_ids.append(int(m.group(0)))
                    if extracted_ids:
                        self.config["custom_selected_ids"] = sorted(set(extracted_ids))
                        self.save_config()
        except AnkiConnectError:
            cards = []

        if not cards:
            cards = self._load_fallback_vocab_cards()

        if not self.practice_mode:
            return

        if not cards:
            self._ui(self._show_practice_empty_view)
            return

        self.practice_cards = cards
        self._ui(self._start_practice_round)

    def _start_practice_round(self):
        if not self.practice_mode:
            return
        self.practice_queue = list(self.practice_cards)
        random.shuffle(self.practice_queue)
        self.practice_total = len(self.practice_queue)
        self.practice_remembered = 0
        self._show_next_practice_card()

    def _show_next_practice_card(self):
        if not self.practice_mode:
            return
        if not self.practice_queue:
            self.current_card = None
            self._show_practice_done_view()
            return
        self.current_card = self.practice_queue.pop(0)
        self._set_status(f"Ôn khó · {self.practice_remembered}/{self.practice_total}")
        self._show_front_view(self.current_card)

    def _on_practice_answer(self, remembered):
        if not self.practice_mode or self.view_state != "back" or not self.current_card:
            return
        self.audio.stop()
        if remembered:
            self.practice_remembered += 1
        else:
            # Chèn lại thẻ sau 2–3 thẻ để ôn lặp lại ngay trong phiên
            insert_pos = min(3, len(self.practice_queue))
            self.practice_queue.insert(insert_pos, self.current_card)
        self._show_next_practice_card()

    def _show_practice_done_view(self):
        self.view_state = "done"
        self.card_view.pack_forget()
        self.msg_view.pack(fill="both", expand=True)

        self.lbl_msg_icon.config(text="🔥")
        self.lbl_msg_title.config(text=f"Đã ôn xong {self.practice_total} từ hay quên!")
        self.lbl_msg_sub.config(
            text="Chế độ này chỉ giúp củng cố trí nhớ\nvà không làm thay đổi lịch FSRS trên Anki."
        )
        self.btn_msg_primary.config(
            state="normal", text="🔁 Ôn lại vòng mới", command=self._start_practice_round
        )
        self.btn_msg_primary.pack(side="left", padx=4)
        self.btn_msg_secondary.config(
            state="normal", text="← Về học Anki", command=self.exit_practice_mode
        )
        self.btn_msg_secondary.pack(side="left", padx=4)
        self._set_status(f"Ôn khó · {self.practice_total}/{self.practice_total}")

    def _show_practice_empty_view(self):
        self.view_state = "done"
        self.card_view.pack_forget()
        self.msg_view.pack(fill="both", expand=True)

        self.lbl_msg_icon.config(text="✨")
        self.lbl_msg_title.config(text="Chưa có từ hay quên nào!")
        self.lbl_msg_sub.config(
            text="Bạn đang nhớ bài rất tốt.\nCác từ bấm Again ≥ 3 lần hoặc quên sẽ tự hiện ở đây."
        )
        self.btn_msg_primary.config(
            state="normal", text="← Về học Anki", command=self.exit_practice_mode
        )
        self.btn_msg_primary.pack(side="left", padx=4)
        self.btn_msg_secondary.pack_forget()
        self._set_status("Ôn khó · 0 từ")

    # ------------------------------------------------------------------
    # Hiển thị các trạng thái UI
    # ------------------------------------------------------------------
    def _set_kanji_text(self, text):
        # Tự co cỡ chữ nếu từ Kanji dài để không bị cắt
        size = 24
        if len(text) >= 12:
            size = 16
        elif len(text) >= 9:
            size = 18
        elif len(text) >= 7:
            size = 21
        self.kanji_font.configure(size=size)
        self.entry_kanji.config(state="normal")
        self.entry_kanji.delete(0, "end")
        self.entry_kanji.insert(0, text)
        self.entry_kanji.config(state="readonly")

    def _set_example_text(self, jp_text, vi_text=None):
        self.txt_example.config(state="normal")
        self.txt_example.delete("1.0", "end")
        if jp_text:
            self.txt_example.insert("end", jp_text, "jp")
        if vi_text:
            if jp_text:
                self.txt_example.insert("end", "\n", "jp")
            self.txt_example.insert("end", vi_text, "vi")
        self.txt_example.see("1.0")

    def _format_card_id_label(self, card):
        base = card.get("id_label", "")
        if self.practice_mode:
            again_cnt = card.get("again_count", 0)
            if again_cnt > 0:
                return f"{base}  ·  Quên {again_cnt} lần" if base else f"Quên {again_cnt} lần"
            return f"{base}  ·  Ôn khó" if base else "Ôn khó"
        return base

    def _show_front_view(self, card):
        self._close_translate_popup()
        self.view_state = "front"
        self.msg_view.pack_forget()
        self.card_view.pack(fill="both", expand=True)

        self.lbl_card_id.config(text=self._format_card_id_label(card))
        self.lbl_kana.pack_forget()
        self.lbl_meaning.pack_forget()
        self.entry_kanji.pack_configure(pady=(12, 10))
        self._set_kanji_text(card.get("kanji", ""))
        self._set_example_text(card.get("example", ""), None)

        if card.get("audio_filename"):
            self.btn_audio.pack(side="top", fill="x")
        else:
            self.btn_audio.pack_forget()

        if card.get("example_audio_filename"):
            self.btn_ex_audio.pack(side="top", fill="x", pady=(3, 0))
        else:
            self.btn_ex_audio.pack_forget()

        self.rating_frame.pack_forget()
        self.practice_action_frame.pack_forget()
        self.btn_show_answer.pack(anchor="center", pady=3)

    def _show_back_view(self, card):
        self.view_state = "back"
        self.msg_view.pack_forget()
        self.card_view.pack(fill="both", expand=True)

        self.lbl_card_id.config(text=self._format_card_id_label(card))
        kanji_val = card.get("kanji", "")
        kana_val = card.get("kana", "")
        self.lbl_kana.config(text=kana_val)
        self.lbl_meaning.config(text=card.get("meaning", ""))

        # Sắp xếp thứ tự mặt sau: chỉ hiện Kana nếu khác Kanji (tránh lặp như さっと / さっと)
        if kana_val and kana_val != kanji_val:
            self.lbl_kana.pack(fill="x", before=self.entry_kanji, pady=(0, 0))
        else:
            self.lbl_kana.pack_forget()
        self.entry_kanji.pack_configure(pady=(0, 2))
        self.lbl_meaning.pack(fill="x", after=self.entry_kanji, pady=(0, 4))

        self._set_kanji_text(card.get("kanji", ""))
        self._set_example_text(card.get("example", ""), card.get("example_meaning", ""))

        self.btn_show_answer.pack_forget()
        if self.practice_mode:
            self.rating_frame.pack_forget()
            self.practice_action_frame.pack(fill="both", expand=True)
        else:
            self.practice_action_frame.pack_forget()
            intervals = card.get("intervals", ["", "", "", ""])
            for idx, (ease, title, btn) in enumerate(self.rating_buttons):
                iv = intervals[idx] if idx < len(intervals) else ""
                label = f"{title}\n{iv}" if iv else title
                btn.config(text=label)
            self.rating_frame.pack(fill="both", expand=True)

    def _show_waiting_learn_view(self, learn_count):
        self.view_state = "waiting"
        self.card_view.pack_forget()
        self.msg_view.pack(fill="both", expand=True)

        self.lbl_msg_icon.config(text="⏳")
        self.lbl_msg_title.config(text=f"Còn {learn_count} thẻ đang chờ ôn lại")
        self.lbl_msg_sub.config(
            text="Các thẻ bước 1–10 phút sẽ tự động hiện lại\nngay khi đến giờ (tự kiểm tra mỗi 20 giây)."
        )
        self.btn_msg_primary.config(
            state="normal", text="↻ Kiểm tra ngay", command=lambda: self._run_async(lambda: self._load_next_card_worker(use_existing_review=False))
        )
        self.btn_msg_primary.pack(side="left", padx=4)
        self.btn_msg_secondary.config(
            state="normal", text="Đồng bộ ngay", command=self.trigger_manual_sync
        )
        self.btn_msg_secondary.pack(side="left", padx=4)
        self._set_status("Chờ thẻ lặp lại...")

    def _show_done_view(self):
        self.view_state = "done"
        self.card_view.pack_forget()
        self.msg_view.pack(fill="both", expand=True)

        self.lbl_msg_icon.config(text="🎉")
        self.lbl_msg_title.config(text="Hoàn thành mục tiêu hôm nay!")
        self.lbl_msg_sub.config(
            text=f"Bộ thẻ: {self.deck_name}\nMọi tiến độ đã được lưu vào Anki."
        )
        self.btn_msg_primary.config(
            state="normal", text="🔥 Ôn từ hay quên", command=self.enter_practice_mode
        )
        self.btn_msg_primary.pack(side="left", padx=4)
        self.btn_msg_secondary.config(
            state="normal", text="🔄 Đồng bộ", command=self.trigger_manual_sync
        )
        self.btn_msg_secondary.pack(side="left", padx=4)

    def _show_connecting_view(self, title_text="Đang kết nối Anki..."):
        self.view_state = "connecting"
        self.card_view.pack_forget()
        self.msg_view.pack(fill="both", expand=True)

        self.lbl_msg_icon.config(text="🔄")
        self.lbl_msg_title.config(text=title_text)
        self.lbl_msg_sub.config(text="Vui lòng đợi vài giây trong lúc Anki khởi động nền...")
        self.btn_msg_primary.pack_forget()
        self.btn_msg_secondary.pack_forget()
        self._set_status("Đang mở Anki...")

    def restart_anki_and_connect(self):
        self._show_connecting_view("Đang khởi động lại Anki...")

        def _worker():
            import time
            try:
                ps = (
                    "Get-CimInstance Win32_Process -Filter \"CommandLine LIKE '%aqt.run%' OR Name = 'anki.exe'\" "
                    "| Where-Object { $_.Name -notmatch 'powershell' } "
                    "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
                )
                subprocess.run(["powershell", "-NoProfile", "-Command", ps], creationflags=CREATE_NO_WINDOW)
            except Exception:
                pass
            time.sleep(1.0)
            self.client.launch_anki(minimized=True)
            for _ in range(25):
                time.sleep(1)
                if self.client.is_connected():
                    try:
                        # Chắc chắn main thread Anki thực sự phản hồi
                        self.client.get_decks()
                        self._load_next_card_worker()
                        self._ui(self._schedule_periodic_sync)
                        return
                    except AnkiConnectError:
                        pass
            self._ui(self._show_disconnected_view)

        self._run_async(_worker)

    def _show_busy_view(self, message):
        self.view_state = "disconnected"
        self.card_view.pack_forget()
        self.msg_view.pack(fill="both", expand=True)

        self.lbl_msg_icon.config(text="⏳")
        self.lbl_msg_title.config(text="Anki đang bận")
        self.lbl_msg_sub.config(text=message)
        self.btn_msg_primary.config(
            state="normal", text="↻ Thử kết nối lại", command=lambda: self._run_async(self._task_initial_connect)
        )
        self.btn_msg_primary.pack(side="left", padx=4)
        self.btn_msg_secondary.config(
            state="normal", text="Khởi động lại Anki", command=self.restart_anki_and_connect
        )
        self.btn_msg_secondary.pack(side="left", padx=4)
        self._set_status("Anki đang bận")

    def _show_disconnected_view(self):
        self.view_state = "disconnected"
        self.card_view.pack_forget()
        self.msg_view.pack(fill="both", expand=True)

        self.lbl_msg_icon.config(text="🔌")
        self.lbl_msg_title.config(text="Chưa kết nối được Anki")
        self.lbl_msg_sub.config(
            text="Mở Anki Desktop (có thể thu nhỏ xuống thanh tác vụ)\nđể đồng bộ lịch học FSRS và điện thoại."
        )
        self.btn_msg_primary.config(
            state="normal", text="▶ Mở Anki & Kết nối", command=self.launch_and_connect
        )
        self.btn_msg_primary.pack(side="left", padx=4)
        self.btn_msg_secondary.config(
            state="normal", text="Thử lại", command=lambda: self._run_async(self._task_initial_connect)
        )
        self.btn_msg_secondary.pack(side="left", padx=4)
        self._set_status("Offline")

    # ------------------------------------------------------------------
    # Menu chuột phải & Cài đặt
    # ------------------------------------------------------------------
    def show_context_menu(self, event):
        self._close_translate_popup()
        selected_text = self._get_widget_selection(getattr(event, "widget", None))
        if not selected_text:
            selected_text = self._get_widget_selection(self.txt_example)
        if not selected_text:
            selected_text = self._get_widget_selection(self.entry_kanji)
        if not selected_text:
            selected_text = self._get_widget_selection(self.root.focus_get())

        self.menu.delete(0, "end")
        if selected_text:
            preview = selected_text if len(selected_text) <= 18 else selected_text[:18] + "…"
            self.menu.add_command(
                label="📋 Sao chép (Copy)",
                command=lambda t=selected_text: (
                    self.root.clipboard_clear(),
                    self.root.clipboard_append(t),
                    self.root.update_idletasks(),
                ),
            )
            self.menu.add_command(
                label=f'🔍 Dịch "{preview}"',
                command=lambda t=selected_text, x=event.x_root, y=event.y_root: self.show_translate_popup(t, x, y),
            )
            self.menu.add_separator()

        prac_lbl = "← Quay lại học Anki (F)" if self.practice_mode else "🔥 Ôn từ hay quên (F)"
        self.menu.add_command(label=prac_lbl, command=self.toggle_practice_mode)
        self.menu.add_command(label="🔄 Đồng bộ AnkiWeb ngay (S)", command=self.trigger_manual_sync)
        self.menu.add_command(label="🔊 Nghe từ vựng (R)", command=self.replay_audio)
        self.menu.add_command(label="🔊 Nghe câu ví dụ (E)", command=self.replay_example_audio)
        self.menu.add_separator()
        pin_lbl = "✓ Luôn hiện trên cùng" if self.always_on_top else "Luôn hiện trên cùng"
        self.menu.add_command(label=pin_lbl, command=self.toggle_topmost)

        startup_lbl = "✓ Khởi động cùng Windows" if self._is_startup_enabled() else "Khởi động cùng Windows"
        self.menu.add_command(label=startup_lbl, command=self.toggle_startup)
        self.menu.add_command(label="📍 Đưa về góc phải màn hình", command=self.reset_to_default_position)
        self.menu.add_separator()
        self.menu.add_command(label="⚙ Cài đặt", command=self.open_settings)
        self.menu.add_command(label="🚪 Thoát", command=self.on_exit)
        self._context_menu_open = True
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self.menu.grab_release()
            except Exception:
                pass
            self.root.after(150, lambda: setattr(self, "_context_menu_open", False))

    # ------------------------------------------------------------------
    # Popup dịch nhanh (Hiragana + Nghĩa tiếng Việt)
    # ------------------------------------------------------------------
    def _close_translate_popup(self):
        pop = getattr(self, "_translate_popup", None)
        if pop is not None:
            self._translate_popup = None
            try:
                if pop.winfo_exists():
                    pop.destroy()
            except Exception:
                pass

    def _check_popup_focus(self):
        pop = getattr(self, "_translate_popup", None)
        if pop is None:
            return
        try:
            if not pop.winfo_exists():
                self._translate_popup = None
                return
            focused = self.root.focus_get()
            if focused is None or focused.winfo_toplevel() is not pop:
                self._close_translate_popup()
        except Exception:
            self._close_translate_popup()

    def _position_translate_popup(self, pop, x_root=None, y_root=None):
        pop.update_idletasks()
        pw = max(pop.winfo_reqwidth(), 240)
        ph = pop.winfo_reqheight()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()

        wx = self.root.winfo_rootx()
        wy = self.root.winfo_rooty()
        ww = self.root.winfo_width()
        wh = self.root.winfo_height()
        gap = 10

        # Đặt popup sang bên cạnh TRÁI của cửa sổ widget
        px = wx - pw - gap
        if px < 8:
            # Dự phòng nếu widget sát mép trái màn hình thì mở bên cạnh phải
            px = min(wx + ww + gap, max(8, sw - pw - 8))

        if y_root is not None:
            py = y_root - 20
            if wh >= ph:
                py = max(wy, min(py, wy + wh - ph))
        else:
            py = wy + 36
        py = max(8, min(py, max(8, sh - ph - 16)))

        pop.geometry(f"+{int(px)}+{int(py)}")
        self._raise_popup_topmost(pop)

    def show_translate_popup(self, word, x_root, y_root):
        word = (word or "").strip()
        if not word:
            return
        self._close_translate_popup()

        c = self._c()
        bg = c["card_bg"]
        border = c["accent"]
        panel = c["panel_bg"]

        pop = tk.Toplevel(self.root)
        self._translate_popup = pop
        pop.overrideredirect(True)
        pop.attributes("-topmost", True)
        pop.config(bg=border)

        outer = tk.Frame(pop, bg=bg, padx=12, pady=10)
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        header = tk.Frame(outer, bg=bg)
        header.pack(fill="x", pady=(0, 4))

        lbl_word = tk.Label(
            header,
            text=word,
            font=("Meiryo", 12, "bold"),
            fg=c["kanji"],
            bg=bg,
            anchor="w",
        )
        lbl_word.pack(side="left", fill="x", expand=True)

        btn_x = tk.Button(
            header,
            text="✕",
            font=("Segoe UI", 9),
            fg=c["muted"],
            bg=bg,
            activebackground=c["btn_hover"],
            activeforeground=c["kanji"],
            bd=0,
            relief="flat",
            cursor="hand2",
            padx=4,
            command=self._close_translate_popup,
        )
        btn_x.pack(side="right", padx=(8, 0))

        lbl_hira = tk.Label(
            outer,
            text="⏳ Đang tra...",
            font=("Meiryo", 10, "bold"),
            fg=c["kana"],
            bg=bg,
            anchor="w",
            justify="left",
            wraplength=260,
        )
        lbl_hira.pack(fill="x", pady=(0, 4))

        sep = tk.Frame(outer, bg=c["outline"], height=1)
        sep.pack(fill="x", pady=(2, 6))

        mean_box = tk.Frame(outer, bg=panel, padx=8, pady=6)
        mean_box.pack(fill="x")

        lbl_mean = tk.Label(
            mean_box,
            text="Đang tìm nghĩa tiếng Việt...",
            font=("Segoe UI", 10),
            fg=c["meaning"],
            bg=panel,
            anchor="w",
            justify="left",
            wraplength=250,
        )
        lbl_mean.pack(fill="x")

        pop.bind("<Escape>", lambda e: (self._close_translate_popup(), "break")[1])
        pop.bind("<FocusOut>", lambda e: self.root.after(60, self._check_popup_focus))

        self._position_translate_popup(pop, x_root, y_root)
        pop.lift()
        pop.focus_force()

        def _worker():
            hira, mean = self._lookup_japanese_word(word)

            def _apply():
                if self._translate_popup is not pop or not pop.winfo_exists():
                    return
                lbl_hira.config(text=f"【{hira}】" if hira else "")
                lbl_mean.config(text=mean if mean else "Không tìm thấy nghĩa tiếng Việt.")
                self._position_translate_popup(pop, x_root, y_root)

            self._ui(_apply)

        self._run_async(_worker)

    def _get_local_vocab_map(self):
        if self._local_vocab_map is not None:
            return self._local_vocab_map
        mapping = {}
        try:
            if os.path.exists(VOCAB_FILE):
                with open(VOCAB_FILE, "r", encoding="utf-8") as f:
                    items = json.load(f)
                for item in items:
                    raw_k = (item.get("kanji") or "").strip()
                    clean_k = re.sub(r"^#\d+\s*", "", raw_k).strip()
                    kana = (item.get("kana") or "").strip()
                    meaning = (item.get("meaning") or "").strip()
                    if clean_k and meaning:
                        mapping[clean_k] = (kana, meaning)
                    if kana and meaning and kana not in mapping:
                        mapping[kana] = (kana, meaning)
        except Exception:
            pass
        self._local_vocab_map = mapping
        return mapping

    def _to_hiragana(self, text):
        try:
            if self._kakasi is None:
                import pykakasi
                self._kakasi = pykakasi.kakasi()
            res = self._kakasi.convert(text)
            return "".join(part.get("hira", "") for part in res).strip()
        except Exception:
            return ""

    def _lookup_japanese_word(self, word):
        if word in self._translate_cache:
            return self._translate_cache[word]

        hira = ""
        meaning = ""

        # 1. Lấy phiên âm Hiragana (ưu tiên kana chuẩn trong vocab.json nếu khớp, còn lại dùng pykakasi)
        local_map = self._get_local_vocab_map()
        local_hira, local_mean = local_map.get(word, ("", ""))
        hira = local_hira or self._to_hiragana(word)

        # 2. Ưu tiên dùng Google Translate cho nghĩa tiếng Việt
        try:
            import requests
            resp = requests.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "ja", "tl": "vi", "dt": "t", "q": word},
                timeout=5,
            )
            if resp.status_code == 200:
                payload = resp.json()
                if payload and isinstance(payload[0], list):
                    meaning = "".join(seg[0] for seg in payload[0] if seg and seg[0]).strip()
        except Exception:
            pass

        # 3. Dự phòng từ vocab.json cục bộ nếu Google Translate không kết nối được
        if not meaning and local_mean:
            meaning = local_mean

        if hira or meaning:
            self._translate_cache[word] = (hira, meaning)
        return hira, meaning

    def _startup_shortcut_path(self):
        startup_dir = os.path.join(os.environ["APPDATA"], r"Microsoft\Windows\Start Menu\Programs\Startup")
        return os.path.join(startup_dir, "NihongoWidget.lnk")

    def _is_startup_enabled(self):
        return os.path.exists(self._startup_shortcut_path())

    def toggle_startup(self):
        shortcut = self._startup_shortcut_path()
        if os.path.exists(shortcut):
            try:
                os.remove(shortcut)
            except Exception:
                pass
            return

        launcher = os.path.join(BASE_DIR, "launch.vbs")
        ps_cmd = (
            f'$s = (New-Object -ComObject WScript.Shell).CreateShortcut("{shortcut}"); '
            f'$s.TargetPath = "wscript.exe"; '
            f'$s.Arguments = """{launcher}"""; '
            f'$s.WorkingDirectory = "{BASE_DIR}"; '
            f'$s.Save()'
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                check=True,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass

    def open_settings(self):
        c = self._c()
        bg = c["card_bg"]
        fg = c["kanji"]

        win = tk.Toplevel(self.root)
        win.title("Cài đặt Nihongo Anki Widget")
        win.transient(self.root)
        if self.always_on_top:
            win.attributes("-topmost", True)
        win.grab_set()
        win.resizable(False, False)
        win.config(bg=bg)

        w_w, w_h = 380, 505
        sx = (win.winfo_screenwidth() - w_w) // 2
        sy = (win.winfo_screenheight() - w_h) // 2
        win.geometry(f"{w_w}x{w_h}+{sx}+{sy}")

        tk.Label(win, text="CÀI ĐẶT WIDGET ANKI", font=("Segoe UI", 11, "bold"), fg=c["accent"], bg=bg).pack(pady=(14, 10))
        body = tk.Frame(win, bg=bg)
        body.pack(fill="both", expand=True, padx=20)

        # 1. Chọn bộ thẻ Anki (tải danh sách bộ thẻ trên luồng nền để không bao giờ đơ UI)
        tk.Label(body, text="Bộ thẻ Anki đang học:", font=("Segoe UI", 9, "bold"), fg=fg, bg=bg, anchor="w").pack(fill="x", pady=(2, 4))
        var_deck = tk.StringVar(value=self.deck_name)
        om_deck = tk.OptionMenu(body, var_deck, self.deck_name)
        om_deck.config(bg=c["btn_bg"], fg=fg, activebackground=c["btn_hover"], activeforeground=fg, bd=0, highlightthickness=0, font=("Segoe UI", 9))
        om_deck["menu"].config(bg=c["btn_bg"], fg=fg, activebackground=c["accent"], activeforeground=c["accent_fg"], bd=0)
        om_deck.pack(fill="x", pady=(0, 10))

        def _populate_decks_async():
            try:
                decks = self.client.get_decks()
            except AnkiConnectError:
                return
            if self.deck_name not in decks:
                decks.insert(0, self.deck_name)

            def _apply():
                if not win.winfo_exists():
                    return
                menu = om_deck["menu"]
                menu.delete(0, "end")
                for d in decks:
                    menu.add_command(label=d, command=lambda v=d: var_deck.set(v))

            self._ui(_apply)

        self._run_async(_populate_decks_async)

        # 2. Chọn giao diện màu
        tk.Label(body, text="Giao diện màu sắc:", font=("Segoe UI", 9, "bold"), fg=fg, bg=bg, anchor="w").pack(fill="x", pady=(2, 4))
        theme_name_to_key = {v["name"]: k for k, v in THEMES.items()}
        current_theme_name = THEMES[self.theme_key]["name"]
        var_theme = tk.StringVar(value=current_theme_name)
        om_theme = tk.OptionMenu(body, var_theme, *theme_name_to_key.keys())
        om_theme.config(bg=c["btn_bg"], fg=fg, activebackground=c["btn_hover"], activeforeground=fg, bd=0, highlightthickness=0, font=("Segoe UI", 9))
        om_theme["menu"].config(bg=c["btn_bg"], fg=fg, activebackground=c["accent"], activeforeground=c["accent_fg"], bd=0)
        om_theme.pack(fill="x", pady=(0, 10))

        # 3. Tự động đồng bộ AnkiWeb
        var_autosync = tk.BooleanVar(value=self.auto_sync)
        cb_sync = tk.Checkbutton(
            body, text="Tự động đồng bộ AnkiWeb (PC ↔ Điện thoại)",
            variable=var_autosync, bg=bg, fg=fg, selectcolor=c["btn_bg"],
            activebackground=bg, activeforeground=fg, font=("Segoe UI", 9), anchor="w",
        )
        cb_sync.pack(fill="x", pady=(4, 4))

        # Chu kỳ sync
        sync_row = tk.Frame(body, bg=bg)
        sync_row.pack(fill="x", pady=(0, 8))
        tk.Label(sync_row, text="Chu kỳ tự đồng bộ (phút):", font=("Segoe UI", 9), fg=c["ex_vi"], bg=bg).pack(side="left")
        var_interval = tk.StringVar(value=str(self.auto_sync_minutes))
        tk.Entry(sync_row, textvariable=var_interval, width=6, justify="center", bg=c["btn_bg"], fg=fg, insertbackground=fg, bd=0, font=("Segoe UI", 9)).pack(side="left", padx=8)

        # 4. Luôn nổi trên cùng
        var_topmost = tk.BooleanVar(value=self.always_on_top)
        tk.Checkbutton(
            body, text="Luôn hiển thị trên các cửa sổ khác (Always on Top)",
            variable=var_topmost, bg=bg, fg=fg, selectcolor=c["btn_bg"],
            activebackground=bg, activeforeground=fg, font=("Segoe UI", 9), anchor="w",
        ).pack(fill="x", pady=(2, 8))

        # 5. Đồng bộ 3 chiều với Web Tool (Firebase E2EE)
        tk.Frame(body, height=1, bg=c["outline"]).pack(fill="x", pady=(2, 8))
        var_cloud_en = tk.BooleanVar(value=bool(self.config.get("cloud_sync_enabled", False)))
        tk.Checkbutton(
            body, text="☁ Đồng bộ Web Tool điện thoại (Firebase E2EE)",
            variable=var_cloud_en, bg=bg, fg=c["accent"], selectcolor=c["btn_bg"],
            activebackground=bg, activeforeground=c["accent"], font=("Segoe UI", 9, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, 4))

        row_sid = tk.Frame(body, bg=bg)
        row_sid.pack(fill="x", pady=(0, 4))
        tk.Label(row_sid, text="Sync ID:", width=11, anchor="w", font=("Segoe UI", 8), fg=c["ex_vi"], bg=bg).pack(side="left")
        var_cloud_id = tk.StringVar(value=self.config.get("cloud_sync_id", ""))
        tk.Entry(row_sid, textvariable=var_cloud_id, bg=c["btn_bg"], fg=fg, insertbackground=fg, bd=0, font=("Segoe UI", 9)).pack(side="left", fill="x", expand=True, ipady=3)

        row_pass = tk.Frame(body, bg=bg)
        row_pass.pack(fill="x", pady=(0, 4))
        tk.Label(row_pass, text="Passphrase:", width=11, anchor="w", font=("Segoe UI", 8), fg=c["ex_vi"], bg=bg).pack(side="left")
        var_cloud_pass = tk.StringVar(value=self.config.get("cloud_sync_passphrase", ""))
        tk.Entry(row_pass, textvariable=var_cloud_pass, show="•", bg=c["btn_bg"], fg=fg, insertbackground=fg, bd=0, font=("Segoe UI", 9)).pack(side="left", fill="x", expand=True, ipady=3)

        tk.Label(
            body,
            text="Nhập đúng Sync ID & Mật khẩu của mục Đồng Bộ Cloud trên Web Tool.",
            font=("Segoe UI", 7), fg=c["muted"], bg=bg, anchor="w", wraplength=330, justify="left",
        ).pack(fill="x", pady=(0, 4))

        def _save():
            new_deck = var_deck.get()
            new_theme = theme_name_to_key.get(var_theme.get(), "matcha")
            new_autosync = bool(var_autosync.get())
            try:
                new_interval = max(1, min(120, int(var_interval.get())))
            except ValueError:
                new_interval = 10
            new_topmost = bool(var_topmost.get())

            new_cloud_en = bool(var_cloud_en.get())
            new_cloud_id = var_cloud_id.get().strip()
            new_cloud_pass = var_cloud_pass.get().strip()

            deck_changed = new_deck != self.deck_name
            self.deck_name = new_deck
            self.theme_key = new_theme
            self.auto_sync = new_autosync
            self.auto_sync_minutes = new_interval
            self.always_on_top = new_topmost

            self.config["anki_deck"] = self.deck_name
            self.config["theme"] = self.theme_key
            self.config["auto_sync"] = self.auto_sync
            self.config["auto_sync_minutes"] = self.auto_sync_minutes
            self.config["cloud_sync_enabled"] = new_cloud_en
            self.config["cloud_sync_id"] = new_cloud_id
            self.config["cloud_sync_passphrase"] = new_cloud_pass
            self.save_config()

            self.cloud_sync.configure(
                sync_id=new_cloud_id,
                passphrase=new_cloud_pass,
                db_url=self.config.get("cloud_sync_db_url", DEFAULT_DB_URL),
                enabled=new_cloud_en,
            )

            self._apply_win_topmost(self.always_on_top, force_reset=self.always_on_top)
            self.apply_theme()
            self._schedule_periodic_sync()
            win.destroy()

            if self.cloud_sync.is_ready():
                self._run_async(lambda: self._sync_worker(silent_reload=True))
            elif deck_changed:
                if self.practice_mode:
                    self._run_async(self._load_practice_cards_worker)
                else:
                    self._run_async(self._load_next_card_worker)

        btn_row = tk.Frame(win, bg=bg)
        btn_row.pack(pady=14)
        tk.Button(
            btn_row, text="Lưu cài đặt", font=("Segoe UI", 9, "bold"),
            bg=c["accent"], fg=c["accent_fg"], bd=0, padx=16, pady=6, cursor="hand2",
            command=_save,
        ).pack(side="left", padx=6)
        tk.Button(
            btn_row, text="Hủy", font=("Segoe UI", 9),
            bg=c["btn_bg"], fg=fg, bd=0, padx=16, pady=6, cursor="hand2",
            command=win.destroy,
        ).pack(side="left", padx=6)

    # ------------------------------------------------------------------
    # Single-instance & thoát an toàn
    # ------------------------------------------------------------------
    def _check_single_instance(self):
        if not self.lock_socket:
            return
        try:
            conn, _ = self.lock_socket.accept()
            conn.setblocking(False)
            try:
                msg = conn.recv(1024)
                if msg in (b"RESET_POSITION", b"BRING_TO_FRONT"):
                    self.root.deiconify()
                    self.root.overrideredirect(True)
                    self.root.lift()
                    self._apply_win_topmost(True, force_reset=True)
                    self.root.focus_force()
                    if not self.always_on_top:
                        self.root.after(200, lambda: self._apply_win_topmost(False))
            except Exception:
                pass
            finally:
                conn.close()
        except OSError:
            pass
        self.root.after(800, self._check_single_instance)

    def on_exit(self):
        if self._is_exiting:
            return
        self._is_exiting = True
        self._close_translate_popup()
        self.audio.stop()

        # Hủy toàn bộ timer nền tránh gọi ngược khi đang đóng
        for attr in (
            "_idle_sync_after_id",
            "_periodic_sync_after_id",
            "_reconnect_after_id",
            "_learn_poll_after_id",
            "_local_sync_after_id",
            "_cloud_push_after_id",
            "_cloud_poll_after_id",
        ):
            tid = getattr(self, attr, None)
            if tid:
                try:
                    self.root.after_cancel(tid)
                except Exception:
                    pass
                setattr(self, attr, None)

        # Luôn đồng bộ về Anki Desktop (làm mới màn hình bộ thẻ) & đẩy lên AnkiWeb trước khi tắt
        self._set_status("Đang đồng bộ Anki...")
        self.root.update_idletasks()

        def _sync_then_close():
            try:
                if self.client.is_connected():
                    # Đưa Anki Desktop về màn hình Danh sách bộ thẻ để cập nhật ngay số thẻ đã học
                    try:
                        self.client.invoke("guiDeckBrowser", timeout=5)
                    except AnkiConnectError:
                        pass
                    # Đẩy Snapshot mới nhất lên Firebase cho Web Tool trước khi đóng
                    if self.cloud_sync.is_ready():
                        try:
                            self.cloud_sync.push_snapshot_only(self.client)
                        except Exception:
                            pass
                    # Đồng bộ tiến độ lên AnkiWeb (chờ tối đa 15s để không bị treo nếu mất mạng)
                    if not self.is_syncing:
                        self.is_syncing = True
                        try:
                            self.client.invoke("sync", timeout=15)
                            self.dirty_for_sync = False
                        finally:
                            self.is_syncing = False
            except AnkiConnectError:
                pass
            self._ui(self._finalize_exit)

        self._run_async(_sync_then_close)

    def _finalize_exit(self):
        if self.lock_socket:
            try:
                self.lock_socket.close()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    # Khóa tiến trình duy nhất bằng Windows Named Mutex (bảo đảm 100% không mở 2 cửa sổ)
    ERROR_ALREADY_EXISTS = 183
    mutex_handle = None
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        mutex_handle = kernel32.CreateMutexW(None, False, "Local\\NihongoAnkiWidget_SingleInstance_v2")
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            # Báo cho cửa sổ đang chạy nổi lên trên
            try:
                c_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                c_sock.settimeout(1.0)
                c_sock.connect(("127.0.0.1", 28473))
                c_sock.sendall(b"BRING_TO_FRONT")
                c_sock.close()
            except Exception:
                pass
            # Hiện thông báo rõ ràng cho người dùng
            MB_OK = 0x0
            MB_ICONINFORMATION = 0x40
            MB_TOPMOST = 0x40000
            ctypes.windll.user32.MessageBoxW(
                0,
                "Widget Nihongo đang được mở sẵn rồi!\n(Không thể mở song song 2 cửa sổ.)",
                "Nihongo Anki Widget",
                MB_OK | MB_ICONINFORMATION | MB_TOPMOST,
            )
            sys.exit(0)

    lock_sock = None
    try:
        lock_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lock_sock.bind(("127.0.0.1", 28473))
        lock_sock.listen(2)
    except socket.error:
        lock_sock = None

    try:
        root = tk.Tk()
        app = AnkiWidgetApp(root, lock_sock)
        root.mainloop()
    except Exception:
        try:
            with open(os.path.join(BASE_DIR, "crash_log.txt"), "w", encoding="utf-8") as f:
                traceback.print_exc(file=f)
        except Exception:
            pass
    finally:
        if mutex_handle and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(mutex_handle)
            except Exception:
                pass
