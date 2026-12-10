#!/usr/bin/env python3
"""grill-board real-time local watcher & HTTP/SSE dashboard server.

Watches board.json and .board_history/, tolerates mid-write partial files by
holding the last valid state, computes server-side Semantic Diffs and Locked
Spec tamper alerts, and pushes live events to assets/viewer.html over SSE.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.cookies
import http.server
import ipaddress
import json
import os
import queue
import secrets
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import OrderedDict
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
VIEWER_HTML_PATH = SKILL_DIR / "assets" / "viewer.html"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import board as board_mod  # noqa: E402

# board.py writes locked_seal.json before board.json, so for a moment the seal is one revision
# ahead and the old board looks "tampered". Hide that window, but never for longer than this.
SEAL_COMMIT_GRACE_SEC = 3.0

DIFF_TRACKED_FIELDS = (
    "zone",
    "kind",
    "epistemic",
    "exec_status",
    "group",
    "parent",
    "anchor",
    "title",
    "summary",
    "thread",
    "recommendation",
    "ask",
    "gate",
    "branch_on_fail",
    "options",
    "evidence",
    "links",
    "body",
)


def compute_semantic_diff(
    baseline: dict[str, Any] | None,
    current: dict[str, Any],
) -> dict[str, Any]:
    if not baseline:
        return {
            "has_baseline": False,
            "baseline_revision": None,
            "added": [],
            "modified": {},
            "killed_this_turn": [],
            "ghost_nodes": [],
        }

    base_all = {n["id"]: n for n in baseline.get("nodes", [])}
    cur_all = {n["id"]: n for n in current.get("nodes", [])}

    added: list[str] = []
    modified: dict[str, dict[str, dict[str, Any]]] = {}
    killed_this_turn: list[str] = []
    ghost_nodes: list[dict[str, Any]] = []

    for nid, cur_node in cur_all.items():
        base_node = base_all.get(nid)
        if base_node is None:
            if cur_node.get("zone") != "killed":
                added.append(nid)
            continue

        was_killed = base_node.get("zone") == "killed"
        now_killed = cur_node.get("zone") == "killed"
        if not was_killed and now_killed:
            killed_this_turn.append(nid)
            ghost = dict(base_node)
            ghost["killed_reason"] = cur_node.get("killed_reason") or "이번 턴에 기각/해소됨"
            ghost["ghost_kind"] = "killed"
            ghost_nodes.append(ghost)
            continue

        field_changes: dict[str, dict[str, Any]] = {}
        for f in DIFF_TRACKED_FIELDS:
            b_val = base_node.get(f)
            c_val = cur_node.get(f)
            if b_val != c_val:
                field_changes[f] = {"before": b_val, "after": c_val}
        if field_changes:
            modified[nid] = field_changes

    # Hard-deleted nodes (if any raw edit deleted a node without moving to killed)
    for nid, base_node in base_all.items():
        if nid not in cur_all and base_node.get("zone") != "killed":
            ghost = dict(base_node)
            ghost["killed_reason"] = "보드에서 삭제됨"
            ghost["ghost_kind"] = "deleted"
            ghost_nodes.append(ghost)

    return {
        "has_baseline": True,
        "baseline_revision": baseline.get("revision"),
        "baseline_spec_version": baseline.get("spec_version"),
        "added": added,
        "modified": modified,
        "killed_this_turn": killed_this_turn,
        "ghost_nodes": ghost_nodes,
    }


class BoardWatcherState:
    def __init__(self, board_dir: Path):
        self.board_dir = board_dir.resolve()
        self.paths = board_mod.board_paths(self.board_dir)
        self.lock = threading.RLock()
        self.subscribers: list[queue.Queue[tuple[str, dict[str, Any]]]] = []
        self.stop_event = threading.Event()

        self.last_valid_board: dict[str, Any] | None = None
        self.last_hash: str = ""
        self.is_updating_mid_write: bool = False
        self.last_parse_error: str | None = None

        # Snapshot caches keyed by file name and validated by (mtime_ns, size), so that
        # /api/state does not re-parse every .board_history file on every request.
        self._snap_lock = threading.Lock()
        self._snap_meta_cache: dict[str, tuple[tuple[int, int], dict[str, Any] | None]] = {}
        self._snap_data_cache: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()
        self._seal_ahead: tuple[int, float] | None = None  # (seal revision, first seen monotonic)

        self._poll_once(initial=True)

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=32)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def _broadcast(self, event: str, payload: dict[str, Any]) -> None:
        with self.lock:
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.put_nowait((event, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((event, payload))
                except queue.Empty:
                    pass

    _SNAP_DATA_CACHE_MAX = 8

    def _remember_snapshot_data(self, key: tuple[str, int, int], data: dict[str, Any]) -> None:
        # caller holds self._snap_lock
        self._snap_data_cache[key] = data
        self._snap_data_cache.move_to_end(key)
        while len(self._snap_data_cache) > self._SNAP_DATA_CACHE_MAX:
            self._snap_data_cache.popitem(last=False)

    def _read_snapshot(self, p: Path, sig: tuple[int, int]) -> dict[str, Any] | None:
        # caller holds self._snap_lock
        key = (p.name, sig[0], sig[1])
        cached = self._snap_data_cache.get(key)
        if cached is not None:
            self._snap_data_cache.move_to_end(key)
            return cached
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        self._remember_snapshot_data(key, data)
        return data

    @staticmethod
    def _snapshot_meta(name: str, data: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(data, dict) or "revision" not in data:
            return None
        try:
            revision = int(data.get("revision", 0))
        except (TypeError, ValueError):
            return None
        last_act = data.get("last_action")
        if not isinstance(last_act, dict):
            last_act = {}
        return {
            "file": name,
            "revision": revision,
            "spec_version": data.get("spec_version", ""),
            "phase": data.get("phase", ""),
            "updated_at": data.get("updated_at", ""),
            "action_type": last_act.get("type", ""),
            "summary": last_act.get("summary", ""),
        }

    def _snapshot_index(self) -> dict[int, tuple[dict[str, Any], tuple[int, int]]]:
        """revision -> (meta, (mtime_ns, size)); later file names win for duplicate revisions."""
        hist_dir = self.paths["history"]
        try:
            files = sorted(p for p in hist_dir.glob("*.json") if p.name != "locked_seal.json")
        except OSError:
            files = []
        by_rev: dict[int, tuple[dict[str, Any], tuple[int, int]]] = {}
        seen: set[str] = set()
        with self._snap_lock:
            for p in files:
                try:
                    st = p.stat()
                except OSError:
                    continue
                sig = (st.st_mtime_ns, st.st_size)
                seen.add(p.name)
                cached = self._snap_meta_cache.get(p.name)
                if cached is not None and cached[0] == sig:
                    meta = cached[1]
                else:
                    meta = self._snapshot_meta(p.name, self._read_snapshot(p, sig))
                    self._snap_meta_cache[p.name] = (sig, meta)
                if meta is not None:
                    by_rev[meta["revision"]] = (meta, sig)
            for stale in [name for name in self._snap_meta_cache if name not in seen]:
                del self._snap_meta_cache[stale]
        return by_rev

    def list_snapshots(self) -> list[dict[str, Any]]:
        index = self._snapshot_index()
        return [dict(index[r][0]) for r in sorted(index)]

    def load_snapshot_by_rev(
        self,
        rev: int,
        index: dict[int, tuple[dict[str, Any], tuple[int, int]]] | None = None,
    ) -> dict[str, Any] | None:
        if index is None:
            index = self._snapshot_index()
        entry = index.get(rev)
        if entry is None:
            return None
        meta, sig = entry
        with self._snap_lock:
            return self._read_snapshot(self.paths["history"] / meta["file"], sig)

    def _seal_revision(self) -> int | None:
        try:
            seal = json.loads(self.paths["seal"].read_text(encoding="utf-8-sig"))
            return int(seal.get("revision"))
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def _commit_in_flight(self, live_rev: int) -> bool:
        """True while the seal is ahead of board.json for less than SEAL_COMMIT_GRACE_SEC."""
        seal_rev = self._seal_revision()
        now = time.monotonic()
        with self.lock:
            if seal_rev is None or seal_rev <= live_rev:
                self._seal_ahead = None
                return False
            if self._seal_ahead is None or self._seal_ahead[0] != seal_rev:
                self._seal_ahead = (seal_rev, now)
            return now - self._seal_ahead[1] < SEAL_COMMIT_GRACE_SEC

    def _poll_once(self, initial: bool = False) -> None:
        bpath = self.paths["board"]
        if not bpath.exists():
            return
        try:
            raw_bytes = bpath.read_bytes()
        except OSError:
            return
        cur_hash = hashlib.sha256(raw_bytes).hexdigest()
        if not initial and cur_hash == self.last_hash:
            return

        try:
            text = raw_bytes.decode("utf-8-sig")
            parsed = json.loads(text)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("nodes"), list):
                raise ValueError("board.json 최상위 구조에 nodes가 없습니다.")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            # Mid-write or temporarily invalid JSON: hold last valid state and emit `updating`
            with self.lock:
                was_updating = self.is_updating_mid_write
                self.is_updating_mid_write = True
                self.last_parse_error = str(exc)
                self.last_hash = cur_hash
            if not was_updating and not initial:
                self._broadcast("updating", {"updating": True})
            return

        with self.lock:
            self.last_valid_board = parsed
            self.last_hash = cur_hash
            self.is_updating_mid_write = False
            self.last_parse_error = None

        if not initial:
            self._broadcast(
                "update",
                {
                    "updating": False,
                    "revision": parsed.get("revision"),
                    "spec_version": parsed.get("spec_version"),
                    "phase": parsed.get("phase"),
                },
            )

    def watch_loop(self, interval: float = 0.25) -> None:
        while not self.stop_event.is_set():
            self._poll_once(initial=False)
            self.stop_event.wait(interval)

    def build_api_state(
        self,
        view_rev: int | None = None,
        base_rev: int | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            live_board = self.last_valid_board
            updating = self.is_updating_mid_write
            parse_error = self.last_parse_error

        if live_board is None:
            return {
                "ok": False,
                "updating": updating,
                "error": parse_error or f"board.json을 아직 찾을 수 없습니다: {self.paths['board']}",
            }

        index = self._snapshot_index()
        snapshots = [dict(index[r][0]) for r in sorted(index)]
        try:
            live_rev = int(live_board.get("revision", 1))
        except (TypeError, ValueError):
            live_rev = 1

        if view_rev is not None and view_rev != live_rev:
            snap_board = self.load_snapshot_by_rev(view_rev, index)
            if snap_board is None:
                # Never pass the live board off as a historical snapshot.
                return {
                    "ok": False,
                    "error_code": "REV_NOT_FOUND",
                    "error": f"리비전 r{view_rev} 스냅샷을 찾을 수 없습니다 (현재 LIVE r{live_rev}).",
                    "updating": updating,
                    "live_revision": live_rev,
                    "requested_revision": view_rev,
                }
            target_board = snap_board
            is_historical = True
        else:
            target_board = live_board
            is_historical = False

        try:
            target_rev = int(target_board.get("revision", 1))
        except (TypeError, ValueError):
            target_rev = live_rev

        # Pick baseline snapshot for Semantic Diff
        baseline_board: dict[str, Any] | None = None
        if base_rev is not None:
            baseline_board = self.load_snapshot_by_rev(base_rev, index)
        else:
            prev_revs = [s["revision"] for s in snapshots if s["revision"] < target_rev]
            if prev_revs:
                baseline_board = self.load_snapshot_by_rev(prev_revs[-1], index)
            elif not is_historical and snapshots:
                # If live board was externally modified without rev bump, compare against latest snapshot!
                latest_snap = self.load_snapshot_by_rev(snapshots[-1]["revision"], index)
                if latest_snap and latest_snap.get("nodes") != target_board.get("nodes"):
                    baseline_board = latest_snap

        # A hand-edited board may be structurally broken; report it instead of dropping the
        # connection (which the viewer would misreport as "offline").
        server_warnings: list[str] = []
        try:
            diff = compute_semantic_diff(baseline_board, target_board)
        except Exception as exc:  # noqa: BLE001
            diff = compute_semantic_diff(None, target_board)
            server_warnings.append(f"Semantic Diff 계산 실패: {exc!r}")
        try:
            tamper = board_mod.check_tamper(self.board_dir, live_board)
        except Exception as exc:  # noqa: BLE001
            tamper = [{"id": "__board__", "issue": f"변조 검사 실패(보드 구조 오류): {exc!r}"}]
        if tamper and self._commit_in_flight(live_rev):
            # A board.py commit is half-written (seal first, board.json next): not tampering.
            tamper = []
            updating = True
        try:
            readiness = board_mod.evaluate_freeze_readiness(target_board)
        except Exception as exc:  # noqa: BLE001
            readiness = {"ready": False, "blockers": [f"동결 준비도 계산 실패(보드 구조 오류): {exc!r}"]}
        try:
            warnings = board_mod.validate_board_structure(target_board)
        except board_mod.BoardError as err:
            warnings = [err.message]
        except Exception as exc:  # noqa: BLE001
            warnings = [f"보드 구조 검사 실패: {exc!r}"]

        return {
            "ok": True,
            "updating": updating,
            "is_historical": is_historical,
            "live_revision": live_rev,
            "board_dir": str(self.board_dir),
            "board": target_board,
            "snapshots": snapshots,
            "diff": diff,
            "tamper_detected": len(tamper) > 0,
            "tamper_violations": tamper,
            "freeze_readiness": readiness,
            "warnings": server_warnings + warnings,
        }


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second process bind a port that is already LISTENING,
    # so two boards would silently share one port and the busy-port fallback would never run.
    # Bind exclusively there; on POSIX SO_REUSEADDR only allows rebinding over TIME_WAIT.
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


class ThreadingHTTPServerV6(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def is_loopback_host(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _is_wildcard_host(host: str) -> bool:
    return (host or "").strip().strip("[]") in {"", "0.0.0.0", "::"}


def _url_host(host: str) -> str:
    h = host.strip().strip("[]")
    return f"[{h}]" if ":" in h else h


def _guess_lan_ip() -> str:
    # UDP connect sends no packets; it only asks the OS which interface would route out.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))
            return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"


class ServerSecurity:
    """Per-run access policy.

    - Loopback bind: only Host headers naming the bound loopback host:port are served
      (blocks DNS-rebinding pages from reading /api/state).
    - Non-loopback bind (LAN/mobile): a random per-run token is required, either as
      ?token=... or as the HttpOnly SameSite=Strict cookie set on first page load.
    """

    def __init__(self, check_host: bool, token: str | None, bound_host: str = "127.0.0.1"):
        self.check_host = check_host
        self.token = token
        self.bound_host = bound_host

    def cookie_name(self, port: int) -> str:
        # Cookies are not port-scoped, so two boards on one host must not share a name.
        return f"gb_token_{port}"

    def allowed_hosts(self, port: int) -> set[str]:
        names = {"127.0.0.1", "localhost", "[::1]", _url_host(self.bound_host).lower()}
        allowed = {f"{n}:{port}" for n in names}
        if port == 80:
            allowed |= names
        return allowed

    def host_ok(self, host_header: str | None, port: int) -> bool:
        if not self.check_host:
            return True
        return (host_header or "").strip().lower() in self.allowed_hosts(port)

    def token_ok(self, query_token: str | None, cookie_header: str | None, port: int) -> bool:
        if not self.token:
            return True
        expected = self.token.encode("utf-8")
        if query_token and hmac.compare_digest(query_token.encode("utf-8"), expected):
            return True
        if cookie_header:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(cookie_header)
            except http.cookies.CookieError:
                return False
            morsel = jar.get(self.cookie_name(port))
            if morsel is not None and hmac.compare_digest(morsel.value.encode("utf-8"), expected):
                return True
        return False


def security_for_host(host: str, token_required: bool | None = None) -> ServerSecurity:
    bind_host = (host or "").strip().strip("[]")
    loopback = is_loopback_host(bind_host)
    need_token = (not loopback) if token_required is None else bool(token_required)
    return ServerSecurity(
        check_host=loopback,
        token=secrets.token_urlsafe(24) if need_token else None,
        bound_host=bind_host or "0.0.0.0",
    )


def make_handler(state: BoardWatcherState, security: ServerSecurity | None = None):
    sec = security or ServerSecurity(check_host=False, token=None)

    class GrillBoardHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Any) -> None:
            body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorize(self, qs: dict[str, list[str]]) -> bool:
            port = int(self.server.server_address[1])
            if not sec.host_ok(self.headers.get("Host"), port):
                self._send_json(403, {
                    "ok": False,
                    "error_code": "FORBIDDEN_HOST",
                    "error": "허용되지 않은 Host 헤더입니다. serve가 출력한 127.0.0.1/localhost 주소로 접속하세요.",
                })
                return False
            if not sec.token_ok((qs.get("token") or [""])[0], self.headers.get("Cookie"), port):
                self._send_json(403, {
                    "ok": False,
                    "error_code": "TOKEN_REQUIRED",
                    "error": "접속 토큰이 없거나 틀렸습니다. serve가 출력한 URL(?token=… 포함)로 접속하세요.",
                })
                return False
            return True

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            route = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if not self._authorize(qs):
                return

            if route in {"/", "/index.html"}:
                if not VIEWER_HTML_PATH.exists():
                    self._send_json(500, {"ok": False, "error": f"viewer.html 없음: {VIEWER_HTML_PATH}"})
                    return
                html = VIEWER_HTML_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                if sec.token:
                    port = int(self.server.server_address[1])
                    self.send_header(
                        "Set-Cookie",
                        f"{sec.cookie_name(port)}={sec.token}; Path=/; HttpOnly; SameSite=Strict",
                    )
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if route == "/api/state":
                view_rev = int(qs["rev"][0]) if "rev" in qs and qs["rev"][0].isdigit() else None
                base_rev = int(qs["base"][0]) if "base" in qs and qs["base"][0].isdigit() else None
                payload = state.build_api_state(view_rev=view_rev, base_rev=base_rev)
                status = 404 if payload.get("error_code") == "REV_NOT_FOUND" else 200
                self._send_json(status, payload)
                return

            if route == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-store")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                sub_q = state.subscribe()
                try:
                    hello = json.dumps({"connected": True}, ensure_ascii=False)
                    self.wfile.write(f"event: connected\ndata: {hello}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not state.stop_event.is_set():
                        try:
                            ev, data = sub_q.get(timeout=15.0)
                            msg = f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                            self.wfile.write(msg.encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    state.unsubscribe(sub_q)
                return

            self._send_json(404, {"ok": False, "error": f"Not found: {route}"})

    return GrillBoardHandler


def _force_utf8_stdio() -> None:
    # The startup JSON carries Korean paths/titles; a cp949/cp1252 console must not crash it.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass


def create_server(
    board_dir: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    token_required: bool | None = None,
) -> tuple[ThreadingHTTPServer, BoardWatcherState, dict[str, Any]]:
    """Bind the server (falling back to a free port if `port` is busy) and start the watcher.

    token_required=None means: require a token exactly when `host` is not loopback.
    """
    bind_host = (host or "").strip().strip("[]")
    security = security_for_host(bind_host, token_required)

    state = BoardWatcherState(Path(board_dir))
    handler = make_handler(state, security)
    server_cls = ThreadingHTTPServerV6 if ":" in bind_host else ThreadingHTTPServer
    port_fallback = False
    try:
        server = server_cls((bind_host, port), handler)
    except OSError:
        # Requested port (default 8765) is busy, e.g. another board's server: use a free one.
        if port == 0:
            raise
        server = server_cls((bind_host, 0), handler)
        port_fallback = True

    actual_port = int(server.server_address[1])
    shown_host = _guess_lan_ip() if _is_wildcard_host(bind_host) else bind_host
    url = f"http://{_url_host(shown_host)}:{actual_port}/"
    if security.token:
        url += f"?token={security.token}"

    info: dict[str, Any] = {
        "ok": True,
        "url": url,
        "port": actual_port,
        "board_dir": str(state.board_dir),
    }
    if security.token:
        info["token_required"] = True
    if port_fallback:
        info["requested_port"] = port
        info["note"] = f"요청한 포트({port})가 이미 사용 중이어서 빈 포트({actual_port})로 자동 전환했습니다."

    threading.Thread(target=state.watch_loop, daemon=True).start()
    return server, state, info


def run_server(
    board_dir: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
    token_required: bool | None = None,
) -> int:
    _force_utf8_stdio()
    server, state, info = create_server(board_dir, host=host, port=port, token_required=token_required)
    url = info["url"]
    sys.stdout.write(json.dumps(info, ensure_ascii=False) + "\n")
    sys.stdout.flush()

    if open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        state.stop_event.set()
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="grill-board 로컬 실시간 뷰어 서버")
    p.add_argument("board_dir", help="board.json이 위치한 폴더")
    p.add_argument("--host", default="127.0.0.1", help="바인딩 호스트 (루프백이 아니면 접속 토큰 필요)")
    p.add_argument("--port", type=int, default=8765, help="포트 (사용 중이면 빈 포트로 자동 전환, 0이면 자동 할당)")
    p.add_argument("--open", action="store_true", help="브라우저 자동 열기")
    args = p.parse_args(argv)
    return run_server(Path(args.board_dir), host=args.host, port=args.port, open_browser=args.open)


if __name__ == "__main__":
    raise SystemExit(main())
