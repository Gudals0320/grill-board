import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "grill-board"
BOARD_PY = SKILL_DIR / "scripts" / "board.py"
SERVE_PY = SKILL_DIR / "scripts" / "serve.py"


def _load_serve():
    spec = importlib.util.spec_from_file_location("grill_board_serve_under_test", SERVE_PY)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


serve = _load_serve()


def run_board(*args, stdin_obj=None):
    inp = json.dumps(stdin_obj, ensure_ascii=False).encode("utf-8") if stdin_obj is not None else None
    proc = subprocess.run([sys.executable, str(BOARD_PY), *args], input=inp, capture_output=True)
    if proc.returncode != 0:
        raise AssertionError(
            f"board.py {args} failed ({proc.returncode}):\n"
            f"{proc.stdout.decode('utf-8', 'replace')}\n{proc.stderr.decode('utf-8', 'replace')}"
        )
    return json.loads(proc.stdout.decode("utf-8"))


def init_board(bdir: Path, title: str) -> None:
    run_board("init", str(bdir), "--title", title, "--from-json", "-", stdin_obj={
        "title": title,
        "nodes": [
            {"id": "S1", "zone": "spec", "kind": "invariant", "epistemic": "locked", "title": "불변식"},
            {"id": "M1", "zone": "milestone", "kind": "h2", "epistemic": "locked", "title": "단계 1", "gate": "g"},
        ],
    })


def http_get(url: str, headers: dict | None = None, read_body: bool = True):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        resp = urllib.request.urlopen(req, timeout=5)
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", "replace")
        return err.code, err.headers, body
    with resp:
        body = resp.read().decode("utf-8", "replace") if read_body else resp.readline().decode("utf-8")
        return resp.status, resp.headers, body


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class InProcessServer:
    def __init__(self, bdir: Path, **kwargs):
        self.server, self.state, self.info = serve.create_server(bdir, host="127.0.0.1", port=0, **kwargs)
        self.port = self.info["port"]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.state.stop_event.set()
        self.server.shutdown()
        self.server.server_close()


class ServePortTests(unittest.TestCase):
    def test_second_server_on_busy_port_falls_back_to_free_port(self):
        """Regression: SO_REUSEADDR on Windows let two boards LISTEN on the same port."""
        with tempfile.TemporaryDirectory() as tmp:
            dir_a, dir_b = Path(tmp) / "a", Path(tmp) / "b"
            init_board(dir_a, "BOARD-A")
            init_board(dir_b, "BOARD-B")
            port = free_port()
            procs = []
            try:
                infos = []
                for d in (dir_a, dir_b):
                    p = subprocess.Popen(
                        [sys.executable, str(SERVE_PY), str(d), "--port", str(port)],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p)
                    line = p.stdout.readline().decode("utf-8")
                    self.assertTrue(line, p.stderr.read().decode("utf-8", "replace") if p.poll() is not None else "no output")
                    infos.append(json.loads(line))
                info_a, info_b = infos
                port_a = urllib.parse.urlparse(info_a["url"]).port
                port_b = urllib.parse.urlparse(info_b["url"]).port
                self.assertEqual(port_a, port)
                self.assertNotEqual(port_b, port, "second server must not share the busy port")
                for info, title in ((info_a, "BOARD-A"), (info_b, "BOARD-B")):
                    for _ in range(3):
                        status, _, body = http_get(info["url"].rstrip("/") + "/api/state")
                        self.assertEqual(status, 200)
                        self.assertEqual(json.loads(body)["board"]["title"], title)
                self.assertEqual(info_b["port"], port_b)
                self.assertEqual(info_b["requested_port"], port)
                self.assertIn("note", info_b)
                self.assertNotIn("requested_port", info_a)
            finally:
                for p in procs:
                    p.terminate()
                    p.wait(timeout=5)
                    p.stdout.close()
                    p.stderr.close()

    def test_startup_json_is_utf8_regardless_of_console_encoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "열유속-✓-𝔾"
            init_board(bdir, "유니코드 보드")
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
            p = subprocess.Popen(
                [sys.executable, str(SERVE_PY), str(bdir), "--port", "0"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                line = p.stdout.readline()
                if not line:
                    p.wait(timeout=5)
                    self.fail("serve.py printed nothing: " + p.stderr.read().decode("utf-8", "replace"))
                info = json.loads(line.decode("utf-8"))
                self.assertEqual(Path(info["board_dir"]).name, "열유속-✓-𝔾")
            finally:
                p.terminate()
                p.wait(timeout=5)
                p.stdout.close()
                p.stderr.close()


class ServeSecurityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.bdir = Path(self._tmp.name) / "board"
        init_board(self.bdir, "보안 테스트")

    def tearDown(self):
        self._tmp.cleanup()

    def test_loopback_rejects_foreign_host_header(self):
        srv = InProcessServer(self.bdir)
        try:
            self.assertNotIn("token", srv.info["url"])
            for path in ("/", "/api/state", "/events"):
                status, _, body = http_get(srv.base + path, headers={"Host": f"rebind.attacker.example:{srv.port}"})
                self.assertEqual(status, 403, path)
                self.assertEqual(json.loads(body)["error_code"], "FORBIDDEN_HOST")
            # Same name but wrong port is also foreign.
            status, _, _ = http_get(srv.base + "/api/state", headers={"Host": f"127.0.0.1:{srv.port + 1}"})
            self.assertEqual(status, 403)
            for host in (f"127.0.0.1:{srv.port}", f"localhost:{srv.port}", f"LOCALHOST:{srv.port}", f"[::1]:{srv.port}"):
                status, _, body = http_get(srv.base + "/api/state", headers={"Host": host})
                self.assertEqual(status, 200, host)
                self.assertEqual(json.loads(body)["board"]["title"], "보안 테스트")
        finally:
            srv.close()

    def test_token_mode_requires_cookie_or_token(self):
        srv = InProcessServer(self.bdir, token_required=True)
        try:
            token = srv.info["url"].split("?token=", 1)[1]
            self.assertTrue(srv.info.get("token_required"))
            self.assertGreaterEqual(len(token), 20)

            for path in ("/", "/api/state", "/events", "/?token=wrong", "/api/state?token=wrong"):
                status, _, body = http_get(srv.base + path)
                self.assertEqual(status, 403, path)
                self.assertEqual(json.loads(body)["error_code"], "TOKEN_REQUIRED")

            status, headers, html = http_get(srv.base + "/?token=" + token)
            self.assertEqual(status, 200)
            self.assertIn("<html", html)
            cookie = headers.get("Set-Cookie", "")
            self.assertIn(f"gb_token_{srv.port}={token}", cookie)
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=Strict", cookie)
            cookie_hdr = {"Cookie": f"gb_token_{srv.port}={token}"}

            status, _, body = http_get(srv.base + "/api/state", headers=cookie_hdr)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["board"]["title"], "보안 테스트")
            status, _, _ = http_get(srv.base + "/api/state?token=" + token)
            self.assertEqual(status, 200)
            status, _, _ = http_get(srv.base + "/", headers=cookie_hdr)
            self.assertEqual(status, 200)
            # A cookie for another board's port does not unlock this one.
            status, _, _ = http_get(srv.base + "/api/state", headers={"Cookie": f"gb_token_{srv.port + 1}={token}"})
            self.assertEqual(status, 403)

            status, headers, first_line = http_get(srv.base + "/events", headers=cookie_hdr, read_body=False)
            self.assertEqual(status, 200)
            self.assertIn("text/event-stream", headers.get("Content-Type", ""))
            self.assertEqual(first_line.strip(), "event: connected")
        finally:
            srv.close()

    def test_non_loopback_bind_requires_token_by_default(self):
        for host in ("127.0.0.1", "localhost", "::1", "[::1]"):
            sec = serve.security_for_host(host)
            self.assertIsNone(sec.token, host)
            self.assertTrue(sec.check_host, host)
        for host in ("0.0.0.0", "", "::", "192.168.0.10", "10.1.2.3"):
            sec = serve.security_for_host(host)
            self.assertTrue(sec.token, host)
            self.assertFalse(sec.check_host, host)
        self.assertNotEqual(serve.security_for_host("0.0.0.0").token, serve.security_for_host("0.0.0.0").token)


class ServeStateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.bdir = Path(self._tmp.name) / "board"
        init_board(self.bdir, "상태 테스트")
        run_board("patch", str(self.bdir), "--file", "-", stdin_obj={"upsert": [{"id": "G1", "zone": "grill", "title": "질문", "anchor": "S1"}]})

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_revision_is_an_error_not_the_live_board(self):
        st = serve.BoardWatcherState(self.bdir)
        res = st.build_api_state(view_rev=999)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "REV_NOT_FOUND")
        self.assertEqual(res["live_revision"], 2)
        self.assertNotIn("board", res)

        hist = st.build_api_state(view_rev=1)
        self.assertTrue(hist["ok"])
        self.assertTrue(hist["is_historical"])
        self.assertEqual(hist["board"]["revision"], 1)

        live = st.build_api_state(view_rev=2)
        self.assertFalse(live["is_historical"])

        srv = InProcessServer(self.bdir)
        try:
            status, _, body = http_get(srv.base + "/api/state?rev=999")
            self.assertEqual(status, 404)
            self.assertEqual(json.loads(body)["error_code"], "REV_NOT_FOUND")
        finally:
            srv.close()

    def test_snapshot_files_are_parsed_once_until_they_change(self):
        st = serve.BoardWatcherState(self.bdir)
        st.build_api_state()
        with mock.patch.object(serve.json, "loads", wraps=json.loads) as loads:
            st.build_api_state()
            st.build_api_state(view_rev=1)
            st.list_snapshots()
            self.assertEqual(loads.call_count, 0)

        snaps = sorted((self.bdir / ".board_history").glob("0001_*.json"))
        self.assertTrue(snaps)
        data = json.loads(snaps[0].read_text(encoding="utf-8"))
        data["last_action"]["summary"] = "다시 쓴 스냅샷 요약"
        snaps[0].write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(serve.json, "loads", wraps=json.loads) as loads:
            listed = st.list_snapshots()
            self.assertEqual(loads.call_count, 1)
        self.assertEqual(listed[0]["summary"], "다시 쓴 스냅샷 요약")

    def test_malformed_board_still_answers_api_state(self):
        raw = json.loads((self.bdir / "board.json").read_text(encoding="utf-8"))
        raw["nodes"].append({"zone": "spec", "title": "id 없음", "links": [{"kind": "feeds"}]})
        (self.bdir / "board.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        st = serve.BoardWatcherState(self.bdir)
        res = st.build_api_state()
        self.assertTrue(res["ok"])
        self.assertTrue(res["warnings"])

    def test_noop_external_edit_hook_removed(self):
        self.assertFalse(hasattr(serve.BoardWatcherState, "_ensure_external_edit_snapshotted"))


class SealCommitWindowTests(unittest.TestCase):
    """board.py writes the seal before board.json; that half-written window is not tampering."""

    def test_seal_ahead_of_board_suppresses_tamper_only_briefly(self):
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "board"
            run_board("init", str(bdir), "--from-json", "-", stdin_obj={"title": "봉인 창", "nodes": [
                {"id": "S2", "zone": "spec", "kind": "target", "epistemic": "locked", "title": "목표", "gate": "err<=0.02"},
                {"id": "M1", "zone": "milestone", "kind": "h2", "epistemic": "locked", "title": "단계", "gate": "g",
                 "links": [{"to": "S2", "kind": "verifies"}]},
            ]})
            run_board("freeze", str(bdir))
            run_board("propose-spec", str(bdir), "--to", "v1.1", "--reason", "완화", "--file", "-",
                      stdin_obj={"changes": [{"op": "update", "target_id": "S2", "patch": {"gate": "err<=0.03"}}]})
            pre_rev = json.loads((bdir / "board.json").read_text(encoding="utf-8"))["revision"]
            run_board("signoff-spec", str(bdir))

            # Recreate the moment between "seal written" and "board.json written".
            probe = serve.BoardWatcherState(bdir)
            pre_file = next(s["file"] for s in probe.list_snapshots() if s["revision"] == pre_rev)
            (bdir / "board.json").write_bytes((bdir / ".board_history" / pre_file).read_bytes())
            stale_board = json.loads((bdir / "board.json").read_text(encoding="utf-8"))
            self.assertTrue(serve.board_mod.check_tamper(bdir, stale_board), "fixture must look tampered to check_tamper")

            st = serve.BoardWatcherState(bdir)
            clock = [1000.0]
            with mock.patch.object(serve.time, "monotonic", side_effect=lambda: clock[0]):
                res = st.build_api_state()
                self.assertFalse(res["tamper_detected"])
                self.assertTrue(res["updating"])
                clock[0] += serve.SEAL_COMMIT_GRACE_SEC + 0.5
                late = st.build_api_state()
            self.assertTrue(late["tamper_detected"], "a seal stuck ahead of board.json must still raise the banner")


if __name__ == "__main__":
    unittest.main()
