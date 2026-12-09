import json
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "grill-board"
BOARD_PY = SKILL_DIR / "scripts" / "board.py"
SERVE_PY = SKILL_DIR / "scripts" / "serve.py"
VIEWER_HTML = SKILL_DIR / "assets" / "viewer.html"


def run_cli(args: list[str], stdin_obj=None, expect_code: int = 0) -> dict:
    inp = json.dumps(stdin_obj, ensure_ascii=False).encode("utf-8") if stdin_obj is not None else None
    proc = subprocess.run([sys.executable, str(BOARD_PY), *args], input=inp, capture_output=True)
    out_text = proc.stdout.decode("utf-8", errors="replace")
    err_text = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != expect_code:
        raise AssertionError(
            f"CLI {args} expected {expect_code}, got {proc.returncode}\nSTDOUT:\n{out_text}\nSTDERR:\n{err_text}"
        )
    return json.loads(out_text)


class GrillBoardLifecycleTests(unittest.TestCase):
    def test_full_lifecycle_and_live_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / ".grill-board"
            draft = {
                "title": "열유속 역추정 검증 연구",
                "domain": "research",
                "nodes": [
                    {
                        "id": "S1",
                        "zone": "spec",
                        "kind": "invariant",
                        "epistemic": "locked",
                        "title": "축대칭 압축성 지배방정식",
                        "summary": "마하 2.4 정상 유동, 입구 전압력 1.2 MPa 고정",
                    },
                    {
                        "id": "S2",
                        "zone": "spec",
                        "kind": "target",
                        "epistemic": "assumption",
                        "title": "벽면 열유속 복원 오차",
                        "summary": "SNR 30dB 기준 상대 RMSE 2.0% 이하",
                        "gate": "rel_rmse <= 0.02",
                    },
                    {
                        "id": "S3",
                        "zone": "spec",
                        "kind": "invariant",
                        "epistemic": "assumption",
                        "title": "900K 벽면 복사 손실 무시 여부",
                        "summary": "복사 기여도 0.5% 미만 가정",
                    },
                    {
                        "id": "D1",
                        "zone": "spec",
                        "kind": "deliverable",
                        "epistemic": "locked",
                        "title": "Fig.3 잡음별 복원 오차 곡선",
                        "summary": "기존 기법 대비 오차 절반 입증",
                    },
                    {
                        "id": "M1",
                        "zone": "milestone",
                        "kind": "h2",
                        "epistemic": "locked",
                        "exec_status": "active",
                        "title": "정문제 격자 수렴 검증",
                        "summary": "기준 해 확보 및 복사 항 판별",
                        "gate": "GCI < 0.5%",
                        "links": [{"to": "S1", "kind": "verifies"}],
                    },
                    {
                        "id": "M1.1",
                        "zone": "milestone",
                        "kind": "h3",
                        "parent": "M1",
                        "epistemic": "locked",
                        "exec_status": "active",
                        "title": "3단계 격자 GCI 평가",
                        "summary": "2만/8만/32만 셀 비교",
                        "gate": "GCI < 0.5%",
                    },
                    {
                        "id": "M2",
                        "zone": "milestone",
                        "kind": "h2",
                        "epistemic": "locked",
                        "exec_status": "pending",
                        "title": "역문제 복원 벤치마크",
                        "summary": "SNR 스윕 몬테카를로 검증",
                        "gate": "rel_rmse <= 2.0%",
                        "links": [
                            {"to": "M1", "kind": "depends_on"},
                            {"to": "S2", "kind": "verifies"},
                            {"to": "D1", "kind": "feeds"},
                        ],
                    },
                    {
                        "id": "G1",
                        "zone": "grill",
                        "kind": "grill_pin",
                        "anchor": "S2",
                        "title": "목표 오차 2%, 실측 노이즈 감안하면 너무 빡빡하지 않을까?",
                        "thread": [
                            "열전대 센서 자체 불확도가 이미 1.5%야.",
                            "전체를 2.0%로 묶으면 실측에서 과적합 위험이 있어.",
                        ],
                        "recommendation": "합성 벤치마크 기준 2.0%로 먼저 고정하는 걸 추천해.",
                        "ask": "합성 데이터 2.0% 기준으로 확정할까?",
                    },
                    {
                        "id": "G2",
                        "zone": "grill",
                        "kind": "grill_pin",
                        "anchor": "S3",
                        "title": "900K 복사 열손실, 지금 말로 정할까 실험으로 판별할까?",
                        "thread": ["방사율 조건에 따라 0.3~3%로 갈려."],
                        "recommendation": "M1 하위 비교 실험(To-Be-Tested)으로 넘기는 걸 추천해.",
                        "ask": "단일 케이스 예비 실험으로 판별할까?",
                    },
                ],
            }

            res = run_cli(["init", str(bdir), "--from-json", "-"], stdin_obj=draft)
            self.assertTrue(res["ok"])

            # Freeze blocked while G1, G2, S2, S3 unresolved
            blocked = run_cli(["freeze", str(bdir)], expect_code=2)
            self.assertEqual(blocked["error_code"], "FREEZE_GATE_BLOCKED")

            # Patch answers
            p_res = run_cli(
                ["patch", str(bdir), "--file", "-"],
                stdin_obj={
                    "resolve": [
                        {
                            "id": "G1",
                            "action": "lock",
                            "note": "합성 기준 2.0% 확정",
                            "apply_to": [{"id": "S2", "epistemic": "locked"}],
                        },
                        {
                            "id": "G2",
                            "action": "test",
                            "note": "M1.2 비교 실험으로 승격",
                            "create_h3": {
                                "id": "M1.2",
                                "parent": "M1",
                                "title": "복사 항 유무 단일 비교",
                                "summary": "방사율 0.8 편차 측정",
                                "gate": "편차 < 0.5%",
                            },
                        },
                    ]
                },
            )
            self.assertTrue(p_res["freeze_ready"])

            # Freeze v1.0
            f_res = run_cli(["freeze", str(bdir), "--version", "v1.0"])
            self.assertEqual(f_res["spec_version"], "v1.0")

            # Block unauthorized Spec mutation
            denied = run_cli(
                ["patch", str(bdir), "--file", "-"],
                stdin_obj={"upsert": [{"id": "S2", "summary": "몰래 완화"}]},
                expect_code=2,
            )
            self.assertEqual(denied["error_code"], "LOCKED_MUTATION_DENIED")

            # Complete H2 & lock verified hypothesis S3
            run_cli(["patch", str(bdir), "--file", "-"], stdin_obj={"upsert": [{"id": "M1.1", "exec_status": "passed"}, {"id": "M1.2", "exec_status": "passed"}]})
            comp = run_cli(["complete-h2", str(bdir), "M1", "--summary", "검증 통과", "--metric", "GCI=0.31%", "--lock-verified"])
            self.assertIn("S3", comp["locked_verified_specs"])

            # Propose & signoff Spec v1.1
            run_cli(
                ["propose-spec", str(bdir), "--to", "v1.1", "--reason", "박리점 특이성 반영", "--file", "-"],
                stdin_obj={
                    "impacted_nodes": ["S2", "M2"],
                    "changes": [{"op": "update", "target_id": "S2", "patch": {"summary": "RMSE 2.5% 이하", "gate": "rel_rmse <= 0.025"}}],
                },
            )
            sign = run_cli(["signoff-spec", str(bdir), "--note", "승인"])
            self.assertEqual(sign["spec_version"], "v1.1")

            # Test live watcher server & tamper detection
            srv = subprocess.Popen(
                [sys.executable, str(SERVE_PY), str(bdir), "--port", "0"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            try:
                url = json.loads(srv.stdout.readline().strip())["url"].rstrip("/")
                html = urllib.request.urlopen(url + "/", timeout=5).read().decode("utf-8")
                self.assertIn("SPEC MUTATION DETECTED", html)

                st = json.loads(urllib.request.urlopen(url + "/api/state", timeout=5).read().decode("utf-8"))
                self.assertFalse(st["tamper_detected"])

                # Simulate external tamper on S1
                raw = json.loads((bdir / "board.json").read_text(encoding="utf-8"))
                for n in raw["nodes"]:
                    if n["id"] == "S1":
                        n["summary"] = "무단 변경"
                (bdir / "board.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
                time.sleep(0.45)

                st_tamper = json.loads(urllib.request.urlopen(url + "/api/state", timeout=5).read().decode("utf-8"))
                self.assertTrue(st_tamper["tamper_detected"])
            finally:
                srv.terminate()
                srv.wait(timeout=5)
                if srv.stdout:
                    srv.stdout.close()
                if srv.stderr:
                    srv.stderr.close()


if __name__ == "__main__":
    unittest.main()
