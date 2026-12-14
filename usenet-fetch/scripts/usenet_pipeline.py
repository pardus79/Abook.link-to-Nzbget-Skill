#!/usr/bin/env python3
import argparse
import base64
import json
import os
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.utils import parsedate_to_datetime
from xml.dom import minidom

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_dotenv_files():
    """Load key=value pairs from .env files (stdlib only, never overrides existing env vars)."""
    candidates = [
        os.path.join(SKILL_DIR, ".env"),
        os.path.join(os.path.dirname(SKILL_DIR), ".env"),
        os.path.join(os.getcwd(), ".env"),
    ]
    seen = set()
    for path in candidates:
        norm = os.path.normcase(os.path.abspath(path))
        if norm in seen or not os.path.isfile(path):
            continue
        seen.add(norm)
        try:
            with open(path, "r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val = val.strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                        val = val[1:-1]
                    if key:
                        os.environ.setdefault(key, val)
        except Exception:
            pass


_load_dotenv_files()

# ================= CONFIGURATION =================
# Configure via environment variables or a .env file (see .env.example).
NNTP_HOST = os.getenv("NNTP_HOST", "").strip()
NNTP_PORT = int(os.getenv("NNTP_PORT", "563"))
USE_SSL = os.getenv("NNTP_USE_SSL", "true").strip().lower() not in ("0", "false", "no", "off")
NNTP_USER = os.getenv("NNTP_USER", "")
NNTP_PASS = os.getenv("NNTP_PASS", "")
DEFAULT_NEWSGROUP = os.getenv("USENET_DEFAULT_GROUP", "alt.binaries.mp3.abooks").strip()

NZBGET_URL = os.getenv("NZBGET_URL", "").strip()
NZBGET_USER = os.getenv("NZBGET_USER", "")
NZBGET_PASS = os.getenv("NZBGET_PASS", "")
DEFAULT_NZBGET_CATEGORY = os.getenv("NZBGET_CATEGORY", "Audiobooks")

ABOOK_URL = os.getenv("ABOOK_URL", "https://abook.link").strip().rstrip("/")
ABOOK_API_KEY = os.getenv("ABOOK_API_KEY", "").strip()
ABOOK_DAILY_UNLOCK_LIMIT = int(os.getenv("ABOOK_DAILY_UNLOCK_LIMIT", "50"))
# =================================================

CACHE_FILE = os.path.join(tempfile.gettempdir(), "usenet_pipeline_last_search.json")
UNLOCK_STATE_FILE = os.path.join(SKILL_DIR, "unlock_state.json")


class SimpleNNTP:
    def __init__(self, host, port, use_ssl, user, password):
        if not host:
            raise RuntimeError(
                "NNTP_HOST is not configured. Copy .env.example to .env (or set NNTP_HOST in your environment)."
            )
        raw_sock = socket.create_connection((host, port), timeout=15)
        if use_ssl:
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            self.sock = raw_sock
        self.file = self.sock.makefile("rb")
        self._read_line()
        if user:
            self._cmd(f"AUTHINFO USER {user}")
            if password:
                self._cmd(f"AUTHINFO PASS {password}")

    def _read_line(self):
        line = self.file.readline().decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            raise ConnectionError("Connection closed by NNTP server")
        return line

    def _cmd(self, command):
        self.sock.sendall((command + "\r\n").encode("utf-8"))
        resp = self._read_line()
        if resp.startswith(("4", "5")):
            safe_cmd = "AUTHINFO PASS ***" if command.startswith("AUTHINFO PASS") else command
            raise RuntimeError(f"NNTP Error on '{safe_cmd}': {resp}")
        return resp

    def _read_multiline(self):
        lines = []
        while True:
            line = self._read_line()
            if line == ".":
                break
            if line.startswith(".."):
                line = line[1:]
            lines.append(line)
        return lines

    def select_group(self, group):
        resp = self._cmd(f"GROUP {group}")
        parts = resp.split()
        return int(parts[1]), int(parts[2]), int(parts[3])

    def get_article_date(self, art_id):
        try:
            self._cmd(f"XHDR Date {art_id}-{art_id}")
            lines = self._read_multiline()
            if not lines:
                return None
            date_str = lines[0].split(" ", 1)[1]
            dt = parsedate_to_datetime(date_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return None

    def xover(self, start_id, end_id):
        self._cmd(f"XOVER {start_id}-{end_id}")
        for line in self._read_multiline():
            cols = line.split("\t")
            if len(cols) >= 8:
                yield {
                    "num": int(cols[0]),
                    "subject": decode_mime(cols[1]),
                    "poster": decode_mime(cols[2]),
                    "date": cols[3],
                    "msg_id": cols[4].strip("<>"),
                    "bytes": int(cols[6]) if cols[6].isdigit() else 0,
                }

    def close(self):
        try:
            self._cmd("QUIT")
        except Exception:
            pass
        self.file.close()
        self.sock.close()


def decode_mime(text):
    try:
        parts = decode_header(text)
        out = []
        for content, charset in parts:
            if isinstance(content, bytes):
                out.append(content.decode(charset or "utf-8", errors="replace"))
            else:
                out.append(content)
        return "".join(out)
    except Exception:
        return text


def find_id_for_date(nntp, low, high, target_dt, find_upper=False):
    best = high if find_upper else low
    while low <= high:
        mid = (low + high) // 2
        dt = None
        for offset in range(0, 50):
            if mid + offset <= high:
                dt = nntp.get_article_date(mid + offset)
                if dt:
                    mid = mid + offset
                    break
        if not dt:
            break
        if dt < target_dt:
            if find_upper:
                best = mid
            low = mid + 1
        else:
            if not find_upper:
                best = mid
            high = mid - 1
    return best


SEGMENT_RE = re.compile(r"[\(\[](\d+)/(\d+)[\)\]]")


def _find_segment_match(subject):
    yenc_match = re.search(r"yEnc\s*[\(\[](\d+)/(\d+)[\)\]]", subject, re.IGNORECASE)
    if yenc_match:
        inner = SEGMENT_RE.search(subject, yenc_match.start())
        if inner:
            return inner
    matches = list(SEGMENT_RE.finditer(subject))
    return matches[-1] if matches else None


def clean_base_subject(subject):
    m = _find_segment_match(subject)
    if m:
        cleaned = subject[: m.start()] + subject[m.end() :]
    else:
        cleaned = subject
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_segment_num(subject):
    m = _find_segment_match(subject)
    if m:
        return int(m.group(1)), int(m.group(2))
    return 1, 1


def human_size(num_bytes):
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if num_bytes < 1024:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} PB"


def build_nzb_bytes(selected_groups, newsgroup):
    nzb = ET.Element("nzb", xmlns="http://www.newzbin.com/DTD/2003/nzb")
    for group_item in selected_groups:
        file_el = ET.SubElement(
            nzb,
            "file",
            poster=group_item["poster"],
            date=str(int(group_item["timestamp"])),
            subject=group_item["sample_subject"],
        )
        groups_el = ET.SubElement(file_el, "groups")
        ET.SubElement(groups_el, "group").text = newsgroup

        segments_el = ET.SubElement(file_el, "segments")
        for seg in sorted(group_item["segments"], key=lambda s: s["part"]):
            seg_el = ET.SubElement(
                segments_el,
                "segment",
                bytes=str(seg["bytes"]),
                number=str(seg["part"]),
            )
            seg_el.text = seg["msg_id"]

    return minidom.parseString(ET.tostring(nzb, encoding="utf-8")).toprettyxml(
        indent="  ", encoding="utf-8"
    )


def _nzbget_rpc(method, params=None):
    if not NZBGET_URL:
        raise RuntimeError(
            "NZBGET_URL is not configured. Copy .env.example to .env (or set NZBGET_URL in your environment)."
        )
    payload = {
        "version": "1.1",
        "method": method,
        "params": params if params is not None else [],
    }
    req = urllib.request.Request(
        NZBGET_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    if NZBGET_USER or NZBGET_PASS:
        auth_str = base64.b64encode(f"{NZBGET_USER}:{NZBGET_PASS}".encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {auth_str}")

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"NZBGet HTTP {e.code} ({e.reason}): {body}") from e


def _verify_nzb_password(nzb_id, expected_password):
    groups = _nzbget_rpc("listgroups").get("result", [])
    for grp in groups:
        if grp.get("NZBID") == nzb_id:
            params = {p.get("Name"): p.get("Value") for p in grp.get("Parameters") or []}
            return params.get("*Unpack:Password") == expected_password
    return None


def push_to_nzbget(nzb_filename, nzb_bytes, category="", password="", add_paused=False):
    if not nzb_filename.lower().endswith(".nzb"):
        nzb_filename += ".nzb"

    b64_content = base64.b64encode(nzb_bytes).decode("ascii")
    # NZBGet JSON-RPC append() parses PPParameters as raw string key/value pairs
    # (e.g. [{"*Unpack:Password": "..."}]), NOT [{"Name": ..., "Value": ...}].
    pp_params = [{"*Unpack:Password": password}] if password else []

    # Positional params required by NZBGet JSON-RPC append():
    # Filename, Content, Category, Priority, AddToTop, AddPaused, DupeKey, DupeScore, DupeMode, AutoCategory, PPParameters
    resp = _nzbget_rpc(
        "append",
        [
            nzb_filename,
            b64_content,
            category,
            0,          # Priority (0 = Normal)
            False,      # AddToTop
            add_paused, # AddPaused
            "",         # DupeKey
            0,          # DupeScore
            "SCORE",    # DupeMode
            False,      # AutoCategory
            pp_params,
        ],
    )

    nzb_id = resp.get("result")
    password_verified = None
    if password and isinstance(nzb_id, int) and nzb_id > 0:
        password_verified = _verify_nzb_password(nzb_id, password)
        if password_verified is False:
            # Fallback: set parameter explicitly via editqueue and re-verify
            _nzbget_rpc("editqueue", ["GroupSetParameter", f"*Unpack:Password={password}", [nzb_id]])
            password_verified = _verify_nzb_password(nzb_id, password)

    return resp, password_verified


class AbookUnlockLimitError(RuntimeError):
    def __init__(self, message, retry_after=None, retry_at_utc=None, retry_at_local=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.retry_at_utc = retry_at_utc
        self.retry_at_local = retry_at_local


def _load_unlock_state():
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)
    state = {"unlocks": [], "last_limit_hit": None}
    if os.path.exists(UNLOCK_STATE_FILE):
        try:
            with open(UNLOCK_STATE_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                state["last_limit_hit"] = raw.get("last_limit_hit")
                for entry in raw.get("unlocks") or []:
                    dt = _parse_iso_date(entry.get("unlockedAt"))
                    if dt and dt > cutoff:
                        state["unlocks"].append(entry)
        except Exception:
            pass
    return state


def _save_unlock_state(state):
    try:
        with open(UNLOCK_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass


def _record_unlock(discussion_id, name=""):
    state = _load_unlock_state()
    state["unlocks"].append(
        {
            "discussionId": str(discussion_id),
            "name": name,
            "unlockedAt": datetime.now(timezone.utc).isoformat(),
        }
    )
    _save_unlock_state(state)
    return state


def _record_unlock_limit_hit(discussion_id, retry_after_seconds):
    now_utc = datetime.now(timezone.utc)
    retry_after = int(retry_after_seconds) if retry_after_seconds is not None else None
    retry_dt_utc = (now_utc + timedelta(seconds=retry_after)) if retry_after is not None else None
    retry_at_utc = retry_dt_utc.isoformat() if retry_dt_utc else None
    retry_at_local = retry_dt_utc.astimezone().isoformat() if retry_dt_utc else None

    state = _load_unlock_state()
    state["last_limit_hit"] = {
        "discussionId": str(discussion_id),
        "hitAtUtc": now_utc.isoformat(),
        "hitAtLocal": now_utc.astimezone().isoformat(),
        "retryAfterSeconds": retry_after,
        "retryAtUtc": retry_at_utc,
        "retryAtLocal": retry_at_local,
    }
    _save_unlock_state(state)
    return retry_after, retry_at_utc, retry_at_local


def get_unlock_quota_summary():
    state = _load_unlock_state()
    unlocks = state["unlocks"]
    used = len(unlocks)
    remaining = max(0, ABOOK_DAILY_UNLOCK_LIMIT - used)

    next_slot_utc = None
    next_slot_local = None
    if unlocks:
        oldest = min(_parse_iso_date(u["unlockedAt"]) for u in unlocks if _parse_iso_date(u.get("unlockedAt")))
        slot_dt = oldest + timedelta(hours=24)
        next_slot_utc = slot_dt.isoformat()
        next_slot_local = slot_dt.astimezone().isoformat()

    limit_hit = state.get("last_limit_hit")
    active_cooldown = None
    if limit_hit and limit_hit.get("retryAtUtc"):
        retry_dt = _parse_iso_date(limit_hit["retryAtUtc"])
        if retry_dt and retry_dt > datetime.now(timezone.utc):
            active_cooldown = limit_hit

    return {
        "daily_limit": ABOOK_DAILY_UNLOCK_LIMIT,
        "tracked_unlocks_last_24h": used,
        "estimated_remaining": remaining,
        "oldest_unlock_expires_utc": next_slot_utc,
        "oldest_unlock_expires_local": next_slot_local,
        "active_unlock_limit_cooldown": active_cooldown,
        "last_limit_hit": limit_hit,
        "state_file": UNLOCK_STATE_FILE,
    }


def _abook_request(path, params=None, method="GET", _retry_rate_limit=True):
    if not ABOOK_API_KEY:
        raise RuntimeError(
            "ABOOK_API_KEY is not configured. Copy .env.example to .env (or set ABOOK_API_KEY in your environment)."
        )

    url = f"{ABOOK_URL}{path}"
    if params:
        filtered = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
        if filtered:
            url = f"{url}?{urllib.parse.urlencode(filtered)}"

    headers = {
        "Authorization": f"Bearer {ABOOK_API_KEY}",
        "Accept": "application/json",
        "User-Agent": "usenet-pipeline/1.0",
    }
    data = b"" if method == "POST" else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        retry_after_hdr = e.headers.get("Retry-After") if e.headers else None
        retry_after_sec = int(retry_after_hdr) if (retry_after_hdr and retry_after_hdr.isdigit()) else None

        err_code = None
        err_msg = body
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                err_code = parsed["error"].get("code")
                err_msg = parsed["error"].get("message") or body
        except Exception:
            pass

        if e.code == 429 and err_code == "rate_limited" and _retry_rate_limit:
            wait_s = min(retry_after_sec or 5, 65)
            time.sleep(wait_s)
            return _abook_request(path, params=params, method=method, _retry_rate_limit=False)

        if e.code == 429 and err_code == "unlock_limit":
            disc_match = re.search(r"/books/([^/]+)/unlock", path)
            disc_id = disc_match.group(1) if disc_match else "unknown"
            r_sec, r_utc, r_local = _record_unlock_limit_hit(disc_id, retry_after_sec)
            raise AbookUnlockLimitError(
                f"abook.link daily unlock limit reached (429 unlock_limit): {err_msg}. "
                f"Retry after {r_sec}s (at {r_local or r_utc}).",
                retry_after=r_sec,
                retry_at_utc=r_utc,
                retry_at_local=r_local,
            ) from e

        extra = f" (Retry-After: {retry_after_hdr}s)" if retry_after_hdr else ""
        raise RuntimeError(f"abook.link HTTP {e.code} ({e.reason}){extra}: {body}") from e


def sanitize_filename(name):
    cleaned = re.sub(r'[<>:"/\\|?*]', " ", name)
    return re.sub(r"\s+", " ", cleaned).strip(" .")


def format_abook_name(book, fallback_subject=""):
    """Format NZB name as: [Author] - [Title (Year)] - [Series Position]"""
    book = book or {}
    author = (book.get("author") or "").strip()
    title = (book.get("title") or "").strip()
    year = str(book.get("year") or "").strip()
    series = (book.get("series") or "").strip()
    series_num = str(book.get("seriesNumber") or "").strip().lstrip("#")
    # Strip redundant leading zero on integer series numbers (e.g. "09" -> "9", keep "0" or "0.5")
    if re.fullmatch(r"0+[1-9]\d*", series_num):
        series_num = str(int(series_num))

    if not title and fallback_subject:
        return sanitize_filename(fallback_subject)

    # Strip trailing release tags (e.g. "[mp3 Rip]", "[m4b Rip]") from older subject-parsed titles
    title = re.sub(r"(?:\s*\[[^\]]+\])+\s*$", "", title).strip()

    # Extract trailing "(YYYY)" from title if year wasn't parsed separately (or avoid duplicating it)
    ym = re.search(r"\s*\(((?:19|20)\d{2})\)\s*$", title)
    if ym:
        if not year:
            year = ym.group(1)
        title = title[: ym.start()].strip()

    title_part = f"{title} ({year})" if (title and year) else title

    series_part = ""
    if series and series_num:
        series_part = f"{series} #{series_num}"
    elif series:
        series_part = series

    parts = [p for p in [author, title_part, series_part] if p]
    return sanitize_filename(" - ".join(parts) if parts else fallback_subject)


def _parse_iso_date(iso_str):
    if not iso_str:
        return None
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except Exception:
        return None


def run_usenet_search(group, start_str, end_str, query, literal=False):
    start_dt = datetime.strptime(start_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end_dt = datetime.strptime(end_str, "%Y-%m-%d").replace(
        hour=23, minute=59, second=59, tzinfo=timezone.utc
    )
    pattern = re.compile(re.escape(query) if literal else query, re.IGNORECASE)

    nntp = SimpleNNTP(NNTP_HOST, NNTP_PORT, USE_SSL, NNTP_USER, NNTP_PASS)
    try:
        _, first_id, last_id = nntp.select_group(group)
        range_start = find_id_for_date(nntp, first_id, last_id, start_dt, find_upper=False)
        range_end = find_id_for_date(nntp, range_start, last_id, end_dt, find_upper=True)

        grouped_results = defaultdict(
            lambda: {
                "poster": "",
                "timestamp": 0,
                "date_str": "",
                "sample_subject": "",
                "total_bytes": 0,
                "expected_parts": 1,
                "segments": [],
            }
        )

        chunk_size = 25000
        for chunk_start in range(range_start, range_end + 1, chunk_size):
            chunk_end = min(chunk_start + chunk_size - 1, range_end)
            for hdr in nntp.xover(chunk_start, chunk_end):
                if pattern.search(hdr["subject"]):
                    base_subj = clean_base_subject(hdr["subject"])
                    part_num, total_parts = extract_segment_num(hdr["subject"])
                    key = (base_subj, hdr["poster"])

                    entry = grouped_results[key]
                    if not entry["sample_subject"]:
                        entry["sample_subject"] = hdr["subject"]
                        entry["poster"] = hdr["poster"]
                        entry["date_str"] = hdr["date"]
                        entry["expected_parts"] = total_parts
                        try:
                            entry["timestamp"] = parsedate_to_datetime(hdr["date"]).timestamp()
                        except Exception:
                            entry["timestamp"] = 0

                    entry["total_bytes"] += hdr["bytes"]
                    entry["segments"].append(
                        {
                            "part": part_num,
                            "bytes": hdr["bytes"],
                            "msg_id": hdr["msg_id"],
                        }
                    )

        results_list = list(grouped_results.values())
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"newsgroup": group, "results": results_list}, f)

        summary = [
            {
                "index": idx,
                "subject": item["sample_subject"],
                "size": human_size(item["total_bytes"]),
                "parts": f"{len(item['segments'])}/{item['expected_parts']}",
                "date": item["date_str"],
            }
            for idx, item in enumerate(results_list, 1)
        ]
        return results_list, summary
    finally:
        nntp.close()


def cmd_search(args):
    _, summary = run_usenet_search(
        group=args.group,
        start_str=args.start,
        end_str=args.end,
        query=args.query,
        literal=args.literal,
    )
    print(json.dumps({"count": len(summary), "matches": summary}, indent=2))


def cmd_abook_capabilities(_args):
    resp = _abook_request("/api/abook/v1/capabilities")
    print(json.dumps(resp, indent=2))


def cmd_abook_search(args):
    params = {
        "q": args.query,
        "title": args.title,
        "author": args.author,
        "narrator": args.narrator,
        "series": args.series,
        "board": args.board,
        "limit": args.limit,
        "before": args.before,
    }
    resp = _abook_request("/api/abook/v1/books", params=params)
    items = []
    for item in resp.get("items") or []:
        book = item.get("book") or {}
        items.append(
            {
                "id": item.get("id"),
                "subject": item.get("subject"),
                "createdAt": item.get("createdAt"),
                "url": item.get("url"),
                "board": item.get("board"),
                "book": {
                    "author": book.get("author"),
                    "title": book.get("title"),
                    "year": book.get("year"),
                    "series": book.get("series"),
                    "seriesNumber": book.get("seriesNumber"),
                    "narrator": book.get("narrator"),
                    "format": book.get("format"),
                    "duration": book.get("duration"),
                    "abridged": book.get("abridged"),
                },
                "suggested_name": format_abook_name(book, item.get("subject") or ""),
            }
        )
    print(json.dumps({"count": len(items), "nextBefore": resp.get("nextBefore"), "items": items}, indent=2))


def cmd_abook_info(args):
    resp = _abook_request(f"/api/abook/v1/books/{urllib.parse.quote(str(args.id))}")
    item = resp.get("item") if isinstance(resp, dict) and "item" in resp else resp
    book = item.get("book") or {}
    out = {
        "item": item,
        "suggested_name": format_abook_name(book, item.get("subject") or ""),
    }
    print(json.dumps(out, indent=2))


def cmd_abook_quota(_args):
    print(json.dumps(get_unlock_quota_summary(), indent=2))


def cmd_abook_unlock(args):
    try:
        resp = _abook_request(f"/api/abook/v1/books/{urllib.parse.quote(str(args.id))}/unlock", method="POST")
    except AbookUnlockLimitError as e:
        print(
            json.dumps(
                {
                    "status": "unlock_limit_reached",
                    "discussionId": str(args.id),
                    "retry_after_seconds": e.retry_after,
                    "retry_at_utc": e.retry_at_utc,
                    "retry_at_local": e.retry_at_local,
                    "quota": get_unlock_quota_summary(),
                },
                indent=2,
            )
        )
        sys.exit(42)

    if resp.get("thanked"):
        _record_unlock(args.id)

    out = {
        "discussionId": resp.get("discussionId"),
        "postId": resp.get("postId"),
        "thanked": resp.get("thanked"),
        "has_searchString": bool(resp.get("searchString")),
        "has_password": bool(resp.get("password")),
        "quota": get_unlock_quota_summary(),
    }
    if args.show_secrets:
        out["searchString"] = resp.get("searchString")
        out["password"] = resp.get("password")
    print(json.dumps(out, indent=2))


def _derive_search_queries(search_string):
    s = (search_string or "").strip()
    candidates = [s] if s else []
    # If formatted like "abook.link - <token>" or similar prefix, add fallback token
    if " - " in s:
        tail = s.rsplit(" - ", 1)[-1].strip()
        if tail and len(tail) >= 6 and tail not in candidates:
            candidates.append(tail)
    return candidates


def cmd_abook_fetch(args):
    # 1. Fetch release metadata
    info_resp = _abook_request(f"/api/abook/v1/books/{urllib.parse.quote(str(args.id))}")
    item = info_resp.get("item") if isinstance(info_resp, dict) and "item" in info_resp else info_resp
    book = item.get("book") or {}
    nzb_name = args.name or format_abook_name(book, item.get("subject") or f"abook_{args.id}")

    # 2. Unlock release (in memory so password never touches CLI args)
    try:
        unlock_resp = _abook_request(f"/api/abook/v1/books/{urllib.parse.quote(str(args.id))}/unlock", method="POST")
    except AbookUnlockLimitError as e:
        print(
            json.dumps(
                {
                    "status": "unlock_limit_reached",
                    "discussionId": str(args.id),
                    "nzb_name": nzb_name,
                    "retry_after_seconds": e.retry_after,
                    "retry_at_utc": e.retry_at_utc,
                    "retry_at_local": e.retry_at_local,
                    "quota": get_unlock_quota_summary(),
                },
                indent=2,
            )
        )
        sys.exit(42)

    if unlock_resp.get("thanked"):
        _record_unlock(args.id, nzb_name)

    search_string = (unlock_resp.get("searchString") or "").strip()
    password = unlock_resp.get("password") or ""

    if not search_string:
        raise RuntimeError(f"Unlock succeeded for discussion {args.id}, but no searchString was returned.")

    # 3. Determine date window(s) from createdAt unless explicitly supplied
    if args.start and args.end:
        windows = [(args.start, args.end)]
    else:
        created_dt = _parse_iso_date(item.get("createdAt"))
        if not created_dt:
            raise RuntimeError("Release has no createdAt timestamp; specify --start and --end manually.")
        pad_before = args.pad_days
        pad_after = max(1, args.pad_days)
        w1_start = (created_dt - timedelta(days=pad_before)).strftime("%Y-%m-%d")
        w1_end = (created_dt + timedelta(days=pad_after)).strftime("%Y-%m-%d")
        windows = [(w1_start, w1_end)]
        if args.auto_widen:
            w2_start = (created_dt - timedelta(days=max(5, pad_before * 4))).strftime("%Y-%m-%d")
            w2_end = (created_dt + timedelta(days=2)).strftime("%Y-%m-%d")
            windows.append((w2_start, w2_end))

    # 4. Run Usenet search
    queries = _derive_search_queries(search_string)
    results_list = []
    summary = []
    used_window = None

    for w_start, w_end in windows:
        for q in queries:
            results_list, summary = run_usenet_search(
                group=args.group,
                start_str=w_start,
                end_str=w_end,
                query=q,
                literal=True,
            )
            used_window = (w_start, w_end)
            if results_list:
                break
        if results_list:
            break

    result_out = {
        "discussionId": str(args.id),
        "thanked": unlock_resp.get("thanked"),
        "nzb_name": nzb_name,
        "group": args.group,
        "category": args.category,
        "date_window": {"start": used_window[0], "end": used_window[1]} if used_window else None,
        "matched_count": len(summary),
        "matches": summary,
        "has_password": bool(password),
    }

    if not results_list:
        result_out["status"] = "not_found_on_usenet"
        print(json.dumps(result_out, indent=2))
        return

    if args.dry_run:
        result_out["status"] = "dry_run"
        print(json.dumps(result_out, indent=2))
        return

    # 5. Build NZB and push to NZBGet
    nzb_bytes = build_nzb_bytes(results_list, args.group)
    if args.save_local:
        out_path = nzb_name if nzb_name.lower().endswith(".nzb") else f"{nzb_name}.nzb"
        with open(out_path, "wb") as f:
            f.write(nzb_bytes)

    rpc_resp, password_verified = push_to_nzbget(
        nzb_filename=nzb_name,
        nzb_bytes=nzb_bytes,
        category=args.category,
        password=password,
    )
    result_out["status"] = "pushed"
    result_out["nzbget_response"] = rpc_resp
    if password:
        result_out["password_verified"] = password_verified
    print(json.dumps(result_out, indent=2))


def cmd_push(args):
    if not os.path.exists(CACHE_FILE):
        raise FileNotFoundError("No cached search results found. Run 'search' first.")

    with open(CACHE_FILE, "r", encoding="utf-8") as f:
        cached = json.load(f)

    results_list = cached["results"]
    newsgroup = cached["newsgroup"]

    if args.indices.strip().lower() == "all":
        chosen = results_list
    else:
        idxs = [int(x.strip()) - 1 for x in args.indices.split(",") if x.strip().isdigit()]
        chosen = [results_list[i] for i in idxs if 0 <= i < len(results_list)]

    if not chosen:
        raise ValueError("No valid indices selected.")

    nzb_bytes = build_nzb_bytes(chosen, newsgroup)
    if args.save_local:
        out_path = args.name if args.name.lower().endswith(".nzb") else f"{args.name}.nzb"
        with open(out_path, "wb") as f:
            f.write(nzb_bytes)

    rpc_resp, password_verified = push_to_nzbget(
        nzb_filename=args.name,
        nzb_bytes=nzb_bytes,
        category=args.category,
        password=args.password,
    )
    out = {"status": "pushed", "nzb_name": args.name, "nzbget_response": rpc_resp}
    if args.password:
        out["password_verified"] = password_verified
    print(json.dumps(out, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Usenet & abook.link Header Search and NZBGet Pusher")
    sub = parser.add_subparsers(dest="command", required=True)

    p_search = sub.add_parser("search")
    p_search.add_argument(
        "--group",
        default=DEFAULT_NEWSGROUP,
        help=f"Target newsgroup (default: USENET_DEFAULT_GROUP = {DEFAULT_NEWSGROUP})",
    )
    p_search.add_argument("--start", required=True)
    p_search.add_argument("--end", required=True)
    p_search.add_argument("--query", required=True)
    p_search.add_argument("--literal", action="store_true", help="Treat --query as literal substring instead of regex")

    p_push = sub.add_parser("push")
    p_push.add_argument("--indices", required=True, help="Comma-separated indices (e.g. 1,2,3) or 'all'")
    p_push.add_argument("--name", required=True, help="Target NZB filename in NZBGet")
    p_push.add_argument(
        "--category",
        default=DEFAULT_NZBGET_CATEGORY,
        help=f"NZBGet category (default: NZBGET_CATEGORY = {DEFAULT_NZBGET_CATEGORY!r})",
    )
    p_push.add_argument("--password", default="", help="Archive unpack password")
    p_push.add_argument("--save-local", action="store_true", help="Also save .nzb file locally")

    sub.add_parser("abook-capabilities", help="Check abook.link API key scopes and capabilities")
    sub.add_parser("abook-quota", help="Show tracked rolling 24h abook.link unlock count and cooldown status")

    p_ab_search = sub.add_parser("abook-search", help="Search the abook.link catalogue")
    p_ab_search.add_argument("--query", "-q", default="", help="Words matching thread title in any order")
    p_ab_search.add_argument("--title", default="", help="Filter by book title")
    p_ab_search.add_argument("--author", default="", help="Filter by author")
    p_ab_search.add_argument("--narrator", default="", help="Filter by narrator (structured releases only)")
    p_ab_search.add_argument("--series", default="", help="Filter by series")
    p_ab_search.add_argument("--board", default="", help="Filter by board slug")
    p_ab_search.add_argument("--limit", type=int, default=20, help="Results per page (1-50, default: 20)")
    p_ab_search.add_argument("--before", default="", help="Pagination cursor (nextBefore)")

    p_ab_info = sub.add_parser("abook-info", help="Get full public details for a single abook.link discussion ID")
    p_ab_info.add_argument("--id", required=True, help="Discussion ID")

    p_ab_unlock = sub.add_parser("abook-unlock", help="Thank and unlock an abook.link discussion ID")
    p_ab_unlock.add_argument("--id", required=True, help="Discussion ID")
    p_ab_unlock.add_argument("--show-secrets", action="store_true", help="Include raw searchString and password in output")

    p_ab_fetch = sub.add_parser("abook-fetch", help="Unlock abook.link release, search Usenet, rename, and push to NZBGet")
    p_ab_fetch.add_argument("--id", required=True, help="Discussion ID from abook-search")
    p_ab_fetch.add_argument(
        "--group",
        default=DEFAULT_NEWSGROUP,
        help=f"Target newsgroup (default: USENET_DEFAULT_GROUP = {DEFAULT_NEWSGROUP})",
    )
    p_ab_fetch.add_argument(
        "--category",
        default=DEFAULT_NZBGET_CATEGORY,
        help=f"NZBGet category (default: NZBGET_CATEGORY = {DEFAULT_NZBGET_CATEGORY!r})",
    )
    p_ab_fetch.add_argument("--name", default="", help="Override auto-formatted NZB name")
    p_ab_fetch.add_argument("--start", default="", help="Override Usenet search start date (YYYY-MM-DD)")
    p_ab_fetch.add_argument("--end", default="", help="Override Usenet search end date (YYYY-MM-DD)")
    p_ab_fetch.add_argument("--pad-days", type=int, default=1, help="Days around createdAt to search on first pass (default: 1)")
    p_ab_fetch.add_argument("--no-widen", dest="auto_widen", action="store_false", help="Disable auto-widening date range if 0 matches")
    p_ab_fetch.add_argument("--dry-run", action="store_true", help="Unlock and search Usenet without pushing to NZBGet")
    p_ab_fetch.add_argument("--save-local", action="store_true", help="Also save .nzb file locally")

    args = parser.parse_args()
    if args.command == "search":
        cmd_search(args)
    elif args.command == "push":
        cmd_push(args)
    elif args.command == "abook-capabilities":
        cmd_abook_capabilities(args)
    elif args.command == "abook-quota":
        cmd_abook_quota(args)
    elif args.command == "abook-search":
        cmd_abook_search(args)
    elif args.command == "abook-info":
        cmd_abook_info(args)
    elif args.command == "abook-unlock":
        cmd_abook_unlock(args)
    elif args.command == "abook-fetch":
        cmd_abook_fetch(args)


if __name__ == "__main__":
    main()
