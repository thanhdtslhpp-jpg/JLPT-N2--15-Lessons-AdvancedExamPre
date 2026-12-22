# -*- coding: utf-8 -*-
"""Đồng bộ 2 chiều E2EE (AES-256-GCM) giữa Widget PC / Anki Desktop và Web Tool JLPT N2 qua Firebase Realtime DB."""

import base64
import datetime
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DEFAULT_DB_URL = "https://jlpt-n215-lessons-default-rtdb.firebaseio.com"
BIDI_RE = re.compile(r"[\u2066-\u2069\u200e\u200f]")

SYNC_DECKS = [
    {
        "key": "vocab",
        "name": "Nihongo N2 - Mimi Kara Oboeru (Chuẩn hóa)",
    },
    {
        "key": "grammar",
        "name": "Nihongo N2 - Ngữ Pháp Cốt Lõi (153 Mẫu)",
    },
]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "cloud_sync_state.json")


class CloudAnkiSyncError(Exception):
    """Lỗi đồng bộ đám mây Firebase."""


class CloudAnkiSync:
    """Module đồng bộ 3 chiều: Web Tool (Mobile) <-> Firebase E2EE <-> Widget PC <-> Anki Desktop."""

    def __init__(self, sync_id="", passphrase="", db_url=DEFAULT_DB_URL, enabled=False):
        self.sync_id = (sync_id or "").strip()
        self.passphrase = (passphrase or "").strip()
        self.db_url = (db_url or DEFAULT_DB_URL).rstrip("/")
        self.enabled = bool(enabled)
        self._state = self._load_state()
        self._last_seen_pending_ts = 0
        self._lock = threading.Lock()

    def configure(self, sync_id, passphrase, db_url=DEFAULT_DB_URL, enabled=True):
        self.sync_id = (sync_id or "").strip()
        self.passphrase = (passphrase or "").strip()
        self.db_url = (db_url or DEFAULT_DB_URL).rstrip("/")
        self.enabled = bool(enabled)
        self._last_seen_pending_ts = 0

    def is_ready(self):
        return bool(self.enabled and self.sync_id and self.passphrase)

    # ------------------------------------------------------------------
    # Trạng thái cục bộ (lưu danh sách opId đã chấm vào Anki để chống lặp)
    # ------------------------------------------------------------------
    def _load_state(self):
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
            except Exception:
                pass
        return {"applied_op_ids": [], "last_cloud_sync": 0}

    def _save_state(self):
        try:
            # Chỉ giữ tối đa 500 opId gần nhất cho gọn
            applied = self._state.get("applied_op_ids", [])
            if len(applied) > 500:
                self._state["applied_op_ids"] = applied[-500:]
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(self._state, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Mã hóa đầu cuối tương thích 100% với cloud_sync.js (Web Crypto API)
    # ------------------------------------------------------------------
    @staticmethod
    def hash_id(sync_id):
        digest = hashlib.sha256(sync_id.strip().lower().encode("utf-8")).hexdigest()
        return digest[:24]

    @staticmethod
    def _derive_key(passphrase, salt_bytes):
        return hashlib.pbkdf2_hmac(
            "sha256",
            passphrase.encode("utf-8"),
            salt_bytes,
            100000,
            dklen=32,
        )

    def encrypt(self, data_obj):
        plaintext = json.dumps(data_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        salt = os.urandom(16)
        iv = os.urandom(12)
        key = self._derive_key(self.passphrase, salt)
        aesgcm = AESGCM(key)
        ciphertext = aesgcm.encrypt(iv, plaintext, None)
        return {
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
            "iv": base64.b64encode(iv).decode("ascii"),
            "salt": base64.b64encode(salt).decode("ascii"),
            "updatedAt": int(time.time() * 1000),
            "version": "2.0",
            "device": "DesktopWidget",
        }

    def decrypt(self, payload):
        if not isinstance(payload, dict):
            return None
        if not payload.get("ciphertext") or not payload.get("iv") or not payload.get("salt"):
            return None
        try:
            ciphertext = base64.b64decode(payload["ciphertext"])
            iv = base64.b64decode(payload["iv"])
            salt = base64.b64decode(payload["salt"])
            key = self._derive_key(self.passphrase, salt)
            aesgcm = AESGCM(key)
            plaintext = aesgcm.decrypt(iv, ciphertext, None)
            return json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise CloudAnkiSyncError(f"Sai Mật khẩu mã hóa (Passphrase) hoặc dữ liệu hỏng: {exc}") from exc

    # ------------------------------------------------------------------
    # Firebase REST API
    # ------------------------------------------------------------------
    def _node_url(self, subpath):
        user_hash = self.hash_id(self.sync_id)
        return f"{self.db_url}/jlpt_users/{user_hash}_anki_{subpath}.json"

    def _http_get(self, subpath, timeout=12):
        url = self._node_url(subpath)
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CloudAnkiSyncError(f"Lỗi kết nối Firebase (GET {subpath}): {exc}") from exc

    def _http_get_field(self, subpath, field, timeout=8):
        """Đọc siêu nhẹ 1 trường con (ví dụ updatedAt) chỉ tốn ~13 byte."""
        user_hash = self.hash_id(self.sync_id)
        url = f"{self.db_url}/jlpt_users/{user_hash}_anki_{subpath}/{field}.json"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CloudAnkiSyncError(f"Lỗi kết nối Firebase (GET {subpath}/{field}): {exc}") from exc

    def _http_put(self, subpath, payload_obj, timeout=15):
        url = self._node_url(subpath)
        data = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="PUT",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp.read()
                return True
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CloudAnkiSyncError(f"Lỗi kết nối Firebase (PUT {subpath}): {exc}") from exc

    # ------------------------------------------------------------------
    # Trích xuất Snapshot chuẩn từ Anki Desktop qua AnkiConnect
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_intervals(next_reviews):
        raw = next_reviews or []
        out = [BIDI_RE.sub("", str(iv)).strip() for iv in raw]
        while len(out) < 4:
            out.append("")
        return out[:4]

    @staticmethod
    def _anki_day_key():
        now = datetime.datetime.now()
        if now.hour < 4:
            now -= datetime.timedelta(days=1)
        return now.strftime("%Y-%m-%d")

    def build_snapshot_from_anki(self, anki_client):
        """Thu thập trạng thái hàng đợi hôm nay + thống kê từ Anki Desktop."""
        decks_data = {}
        day_key = self._anki_day_key()

        for d in SYNC_DECKS:
            deck_name = d["name"]
            deck_key = d["key"]
            stats = anki_client.get_deck_stats(deck_name)
            try:
                cfg = anki_client.invoke("getDeckConfig", deck=deck_name) or {}
                new_per_day = int(cfg.get("new", {}).get("perDay", 15))
            except Exception:
                new_per_day = 15

            # Lấy danh sách thẻ theo đúng trạng thái trong Anki
            learn_ids = anki_client.invoke("findCards", query=f'deck:"{deck_name}" is:learn -is:suspended -is:buried') or []
            due_ids = anki_client.invoke("findCards", query=f'deck:"{deck_name}" is:due -is:learn -is:suspended -is:buried') or []
            new_ids = anki_client.invoke("findCards", query=f'deck:"{deck_name}" is:new -is:suspended -is:buried') or []
            studied_ids = anki_client.invoke("findCards", query=f'deck:"{deck_name}" -is:new -is:suspended') or []
            mature_ids = anki_client.invoke("findCards", query=f'deck:"{deck_name}" prop:ivl>=21 -is:suspended') or []
            studied_today_ids = anki_client.invoke("findCards", query=f'deck:"{deck_name}" rated:1') or []

            # Cắt đúng số thẻ mới được phép học hôm nay theo thứ tự Anki
            new_limit = max(0, int(stats.get("new_count", 0)))
            selected_new_ids = []
            if new_limit > 0 and new_ids:
                # Lấy thông tin vị trí due của new cards để xếp đúng thứ tự Anki
                new_info = []
                for i in range(0, len(new_ids), 400):
                    new_info.extend(anki_client.invoke("cardsInfo", cards=new_ids[i : i + 400]) or [])
                new_info.sort(key=lambda c: (int(c.get("due", 0)), int(c.get("cardId", 0))))
                selected_new_ids = [int(c["cardId"]) for c in new_info[:new_limit]]

            rev_limit = max(0, int(stats.get("review_count", 0)))
            selected_due_ids = [int(x) for x in due_ids[:rev_limit]] if rev_limit > 0 else []
            selected_learn_ids = [int(x) for x in learn_ids]

            # Gom toàn bộ ID cần lấy nextReviews FSRS (thường < 100 thẻ -> rất nhanh)
            active_ids = []
            seen = set()
            for cid in selected_learn_ids + selected_due_ids + selected_new_ids:
                if cid not in seen:
                    seen.add(cid)
                    active_ids.append(cid)

            info_map = {}
            if active_ids:
                for i in range(0, len(active_ids), 200):
                    chunk = anki_client.invoke("cardsInfo", cards=active_ids[i : i + 200]) or []
                    for c in chunk:
                        info_map[int(c["cardId"])] = c

            queue = []
            for cid in selected_learn_ids:
                c = info_map.get(cid, {})
                queue.append({
                    "id": cid,
                    "qType": "learn",
                    "intervals": self._clean_intervals(c.get("nextReviews")),
                })
            for cid in selected_due_ids:
                if cid in selected_learn_ids:
                    continue
                c = info_map.get(cid, {})
                queue.append({
                    "id": cid,
                    "qType": "review",
                    "intervals": self._clean_intervals(c.get("nextReviews")),
                })
            for cid in selected_new_ids:
                c = info_map.get(cid, {})
                queue.append({
                    "id": cid,
                    "qType": "new",
                    "intervals": self._clean_intervals(c.get("nextReviews")),
                })

            # Danh sách thẻ hay quên (lapses >= 1 hoặc Again >= 3)
            hard_ids = []
            try:
                hard_cards = anki_client.get_hard_cards(deck_name, min_lapses=1, min_again=3)
                hard_ids = [
                    {
                        "id": int(hc["card_id"]),
                        "lapses": int(hc.get("lapses", 0)),
                        "again": int(hc.get("again_count", 0)),
                    }
                    for hc in hard_cards[:80]
                    if hc.get("card_id")
                ]
            except Exception:
                hard_ids = []

            decks_data[deck_key] = {
                "name": deck_name,
                "newCount": int(stats.get("new_count", 0)),
                "learnCount": int(stats.get("learn_count", 0)),
                "reviewCount": int(stats.get("review_count", 0)),
                "total": int(stats.get("total_in_deck", 0)),
                "studied": len(studied_ids),
                "mature": len(mature_ids),
                "young": max(0, len(studied_ids) - len(mature_ids)),
                "newPerDay": new_per_day,
                "queue": queue,
                "studiedTodayIds": [int(x) for x in studied_today_ids],
                "hardCards": hard_ids,
            }

        # Thống kê chuỗi streak & lượt ôn hôm nay
        reviewed_today = 0
        streak = 0
        studied_today = False
        try:
            reviewed_today = int(anki_client.invoke("getNumCardsReviewedToday") or 0)
            by_day = anki_client.invoke("getNumCardsReviewedByDay") or []
            active_days = {row[0] for row in by_day if len(row) >= 2 and int(row[1]) > 0}
            today_date = datetime.date.fromisoformat(day_key)
            studied_today = day_key in active_days
            cur_d = today_date if studied_today else (today_date - datetime.timedelta(days=1))
            while cur_d.isoformat() in active_days:
                streak += 1
                cur_d -= datetime.timedelta(days=1)
        except Exception:
            pass

        return {
            "version": 1,
            "updatedAt": int(time.time() * 1000),
            "dayKey": day_key,
            "sourceDevice": "DesktopWidget",
            "stats": {
                "streak": streak,
                "studiedToday": studied_today,
                "reviewedToday": reviewed_today,
            },
            "decks": decks_data,
            "appliedOpIds": self._state.get("applied_op_ids", [])[-300:],
        }

    # ------------------------------------------------------------------
    # Đồng bộ 2 chiều: Kéo pending_ops từ điện thoại -> Chấm vào Anki -> Đẩy Snapshot mới
    # ------------------------------------------------------------------
    def _apply_pending_ops_locked(self, anki_client):
        """Kéo và chấm bù pending_ops từ Firebase vào Anki Desktop (yêu cầu đang giữ self._lock)."""
        applied_set = set(self._state.get("applied_op_ids", []))
        applied_now = []
        failed_ops = []

        remote_pending_enc = self._http_get("pending_ops")
        remote_ops = []
        remote_ts = 0
        if isinstance(remote_pending_enc, dict):
            remote_ts = int(remote_pending_enc.get("updatedAt") or 0)
            decrypted = self.decrypt(remote_pending_enc)
            if isinstance(decrypted, dict) and isinstance(decrypted.get("ops"), list):
                remote_ops = decrypted["ops"]

        remote_ops.sort(key=lambda op: int(op.get("reviewedAt", 0)))

        for op in remote_ops:
            op_id = str(op.get("opId") or "")
            card_id = op.get("cardId")
            ease = op.get("ease")
            if not op_id or op_id in applied_set:
                continue
            try:
                cid_int = int(card_id)
                ease_int = int(ease)
                if ease_int not in (1, 2, 3, 4):
                    applied_set.add(op_id)
                    continue
                anki_client.invoke("answerCards", answers=[{"cardId": cid_int, "ease": ease_int}])
                # Dù thẻ đã không còn ở trạng thái hợp lệ (res=[False]) vẫn đánh dấu đã xử lý để tránh kẹt vòng lặp
                applied_set.add(op_id)
                applied_now.append(op_id)
            except Exception:
                failed_ops.append(op)

        if applied_now:
            self._state["applied_op_ids"] = list(applied_set)[-500:]
            self._save_state()

            # Xóa các op đã xử lý khỏi Firebase (giữ lại op nào mới phát sinh hoặc lỗi)
            try:
                latest_enc = self._http_get("pending_ops")
                latest_ops = []
                if latest_enc:
                    latest_dec = self.decrypt(latest_enc)
                    if isinstance(latest_dec, dict) and isinstance(latest_dec.get("ops"), list):
                        latest_ops = latest_dec["ops"]
                remaining = [op for op in latest_ops if str(op.get("opId") or "") not in applied_set]
                cleaned_enc = self.encrypt({"ops": remaining})
                self._http_put("pending_ops", cleaned_enc)
                remote_ts = int(cleaned_enc.get("updatedAt") or remote_ts)
            except Exception:
                pass

        if remote_ts > self._last_seen_pending_ts:
            self._last_seen_pending_ts = remote_ts

        return applied_now, failed_ops

    def sync_with_cloud(self, anki_client):
        """Thực hiện chu trình đồng bộ đầy đủ PC <-> Firebase <-> Mobile."""
        if not self.is_ready():
            return {"skipped": True, "applied_count": 0, "snapshot_pushed": False}

        with self._lock:
            applied_now, _ = self._apply_pending_ops_locked(anki_client)

            # Tạo Snapshot mới nhất từ Anki Desktop và đẩy lên Firebase
            snapshot = self.build_snapshot_from_anki(anki_client)
            self._http_put("snapshot", self.encrypt(snapshot))
            self._state["last_cloud_sync"] = int(time.time() * 1000)
            self._save_state()

            total_due = sum(
                d["newCount"] + d["learnCount"] + d["reviewCount"]
                for d in snapshot["decks"].values()
            )
            return {
                "skipped": False,
                "applied_count": len(applied_now),
                "snapshot_pushed": True,
                "total_due": total_due,
            }

    def check_and_apply_pending_ops(self, anki_client):
        """Kiểm tra siêu nhẹ mỗi 10 giây: chỉ đụng Anki & đẩy Snapshot khi thực sự có thẻ mới từ Web/ĐT."""
        if not self.is_ready():
            return {"has_changes": False, "applied_count": 0}

        if not self._lock.acquire(blocking=False):
            return {"has_changes": False, "applied_count": 0}

        try:
            remote_ts = self._http_get_field("pending_ops", "updatedAt", timeout=8)
            remote_ts_int = int(remote_ts) if remote_ts else 0
            if remote_ts_int <= self._last_seen_pending_ts:
                return {"has_changes": False, "applied_count": 0}

            applied_now, _ = self._apply_pending_ops_locked(anki_client)
            if not applied_now:
                return {"has_changes": False, "applied_count": 0}

            # Chỉ tạo & đẩy Snapshot mới khi thực sự vừa chấm bù thẻ vào Anki
            snapshot = self.build_snapshot_from_anki(anki_client)
            self._http_put("snapshot", self.encrypt(snapshot))
            self._state["last_cloud_sync"] = int(time.time() * 1000)
            self._save_state()
            return {"has_changes": True, "applied_count": len(applied_now)}
        finally:
            self._lock.release()

    def push_snapshot_only(self, anki_client):
        """Đẩy nhanh Snapshot từ Anki lên Firebase sau khi chấm thẻ ở công ty."""
        if not self.is_ready():
            return False
        with self._lock:
            snapshot = self.build_snapshot_from_anki(anki_client)
            self._http_put("snapshot", self.encrypt(snapshot))
            self._state["last_cloud_sync"] = int(time.time() * 1000)
            self._save_state()
            return True
