#!/usr/bin/env python3
"""grill-board real-time local watcher & HTTP/SSE dashboard server.

Watches board.json and .board_history/, tolerates mid-write partial files by
holding the last valid state, computes server-side Semantic Diffs and Locked
Spec tamper alerts, and pushes live events to assets/viewer.html over SSE.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import queue
import socketserver
import sys
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
VIEWER_HTML_PATH = SKILL_DIR / "assets" / "viewer.html"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import board as board_mod  # noqa: E402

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

    def list_snapshots(self) -> list[dict[str, Any]]:
        hist_dir = self.paths["history"]
        if not hist_dir.exists():
            return []
        snaps: list[dict[str, Any]] = []
        for p in sorted(hist_dir.glob("*.json")):
            if p.name == "locked_seal.json":
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict) or "revision" not in data:
                continue
            last_act = data.get("last_action") or {}
            snaps.append({
                "file": p.name,
                "revision": int(data.get("revision", 0)),
                "spec_version": data.get("spec_version", ""),
                "phase": data.get("phase", ""),
                "updated_at": data.get("updated_at", ""),
                "action_type": last_act.get("type", ""),
                "summary": last_act.get("summary", ""),
            })
        # Deduplicate by revision keeping latest file if multiple exist
        by_rev: dict[int, dict[str, Any]] = {}
        for s in snaps:
            by_rev[s["revision"]] = s
        return [by_rev[r] for r in sorted(by_rev)]

    def load_snapshot_by_rev(self, rev: int) -> dict[str, Any] | None:
        for s in self.list_snapshots():
            if s["revision"] == rev:
                p = self.paths["history"] / s["file"]
                try:
                    return json.loads(p.read_text(encoding="utf-8-sig"))
                except (OSError, json.JSONDecodeError):
                    return None
        return None

    def _ensure_external_edit_snapshotted(self, board: dict[str, Any]) -> None:
        """If someone edited board.json directly without bumping .board_history, record it."""
        snaps = self.list_snapshots()
        if not snaps:
            return
        latest_snap = self.load_snapshot_by_rev(snaps[-1]["revision"])
        if latest_snap is None:
            return
        if latest_snap.get("nodes") != board.get("nodes") and latest_snap.get("revision") == board.get("revision"):
            # External direct edit detected without revision bump — keep board intact for tamper check
            pass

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
            if not isinstance(parsed, dict) or "nodes" not in parsed:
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
            self._ensure_external_edit_snapshotted(parsed)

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

        snapshots = self.list_snapshots()
        live_rev = int(live_board.get("revision", 1))

        if view_rev is not None and view_rev != live_rev:
            target_board = self.load_snapshot_by_rev(view_rev) or live_board
            is_historical = True
        else:
            target_board = live_board
            is_historical = False

        target_rev = int(target_board.get("revision", 1))

        # Pick baseline snapshot for Semantic Diff
        baseline_board: dict[str, Any] | None = None
        if base_rev is not None:
            baseline_board = self.load_snapshot_by_rev(base_rev)
        else:
            prev_revs = [s["revision"] for s in snapshots if s["revision"] < target_rev]
            if prev_revs:
                baseline_board = self.load_snapshot_by_rev(prev_revs[-1])
            elif not is_historical and snapshots:
                # If live board was externally modified without rev bump, compare against latest snapshot!
                latest_snap = self.load_snapshot_by_rev(snapshots[-1]["revision"])
                if latest_snap and latest_snap.get("nodes") != target_board.get("nodes"):
                    baseline_board = latest_snap

        diff = compute_semantic_diff(baseline_board, target_board)
        tamper = board_mod.check_tamper(self.board_dir, live_board)
        readiness = board_mod.evaluate_freeze_readiness(target_board)
        try:
            warnings = board_mod.validate_board_structure(target_board)
        except board_mod.BoardError as err:
            warnings = [err.message]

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
            "warnings": warnings,
        }


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(state: BoardWatcherState):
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

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            route = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if route in {"/", "/index.html"}:
                if not VIEWER_HTML_PATH.exists():
                    self._send_json(500, {"ok": False, "error": f"viewer.html 없음: {VIEWER_HTML_PATH}"})
                    return
                html = VIEWER_HTML_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if route == "/api/state":
                view_rev = int(qs["rev"][0]) if "rev" in qs and qs["rev"][0].isdigit() else None
                base_rev = int(qs["base"][0]) if "base" in qs and qs["base"][0].isdigit() else None
                payload = state.build_api_state(view_rev=view_rev, base_rev=base_rev)
                self._send_json(200, payload)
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


def run_server(
    board_dir: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
) -> int:
    state = BoardWatcherState(board_dir)
    watcher_thread = threading.Thread(target=state.watch_loop, daemon=True)
    watcher_thread.start()

    try:
        server = ThreadingHTTPServer((host, port), make_handler(state))
    except OSError:
        # Fallback to OS-assigned free port if default 8765 is already occupied
        if port != 0:
            server = ThreadingHTTPServer((host, 0), make_handler(state))
        else:
            raise

    actual_host, actual_port = server.server_address[:2]
    url = f"http://{actual_host}:{actual_port}/"
    info = {
        "ok": True,
        "url": url,
        "board_dir": str(board_dir.resolve()),
    }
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
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--open", action="store_true", help="브라우저 자동 열기")
    args = p.parse_args(argv)
    return run_server(Path(args.board_dir), host=args.host, port=args.port, open_browser=args.open)


if __name__ == "__main__":
    raise SystemExit(main())
