"""Regression tests for the board.py review-hardening fixes (seal, lock, proposal, IO, exit codes)."""

import contextlib
import copy
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD_PY = REPO_ROOT / "skills" / "grill-board" / "scripts" / "board.py"


def run_cli(args, stdin_obj=None, expect_code=0, env=None):
    inp = json.dumps(stdin_obj, ensure_ascii=False).encode("utf-8") if stdin_obj is not None else None
    proc = subprocess.run([sys.executable, str(BOARD_PY), *args], input=inp, capture_output=True, env=env)
    out_text = proc.stdout.decode("utf-8", errors="replace")
    err_text = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != expect_code:
        raise AssertionError(
            f"CLI {args} expected {expect_code}, got {proc.returncode}\nSTDOUT:\n{out_text}\nSTDERR:\n{err_text}"
        )
    return json.loads(out_text)


def load_board_module():
    spec = importlib.util.spec_from_file_location("grill_board_cli_under_test", BOARD_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def base_draft():
    return {
        "title": "하드닝 테스트 보드",
        "nodes": [
            {"id": "S1", "zone": "spec", "kind": "invariant", "epistemic": "locked", "title": "불변식", "summary": "고정 조건"},
            {
                "id": "S2", "zone": "spec", "kind": "target", "epistemic": "locked",
                "title": "목표 오차", "summary": "err <= 2%", "gate": "err<=0.02",
            },
            {
                "id": "M1", "zone": "milestone", "kind": "h2", "epistemic": "locked", "title": "1단계", "gate": "g1",
                "links": [{"to": "S2", "kind": "verifies"}],
            },
            {"id": "M1.1", "zone": "milestone", "kind": "h3", "epistemic": "locked", "parent": "M1", "title": "1단계 작업"},
            {
                "id": "M2", "zone": "milestone", "kind": "h2", "epistemic": "locked", "title": "2단계", "gate": "g2",
                "links": [{"to": "M1", "kind": "depends_on"}],
            },
        ],
    }


def read_board(bdir):
    return json.loads((bdir / "board.json").read_text(encoding="utf-8"))


def write_board(bdir, board):
    (bdir / "board.json").write_text(json.dumps(board, ensure_ascii=False), encoding="utf-8")


def node(board, nid):
    return next(n for n in board["nodes"] if n["id"] == nid)


class BoardTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def new_board(self, name="b", draft=None):
        bdir = self.root / name
        run_cli(["init", str(bdir), "--from-json", "-"], stdin_obj=draft or base_draft())
        return bdir

    def frozen_board(self, name="b", draft=None):
        bdir = self.new_board(name, draft)
        run_cli(["freeze", str(bdir), "--version", "v1.0"])
        return bdir

    def patch(self, bdir, payload, expect_code=0):
        return run_cli(["patch", str(bdir), "--file", "-"], stdin_obj=payload, expect_code=expect_code)


class FrozenSpecAdditionTests(BoardTestCase):
    """Finding 1 + 12: no path may add Spec or H2 nodes after freeze."""

    def test_resolve_apply_to_cannot_add_spec_node_after_freeze(self):
        bdir = self.frozen_board()
        self.patch(bdir, {"upsert": [{"id": "G9", "zone": "grill", "title": "질문"}]})
        res = self.patch(bdir, {"resolve": [{
            "id": "G9", "action": "kill",
            "apply_to": [{"id": "S99", "zone": "spec", "kind": "target", "title": "몰래 추가한 목표"}],
        }]}, expect_code=2)
        self.assertEqual(res["error_code"], "LOCKED_SPEC_ADD_DENIED")
        self.assertNotIn("S99", {n["id"] for n in read_board(bdir)["nodes"]})

    def test_create_h3_forces_milestone_h3(self):
        bdir = self.frozen_board()
        self.patch(bdir, {"upsert": [{"id": "G8", "zone": "grill", "title": "질문", "anchor": "M1"}]})
        bad = self.patch(bdir, {"resolve": [{
            "id": "G8", "action": "kill",
            "create_h3": {"id": "S97", "zone": "spec", "kind": "target", "title": "create_h3 우회"},
        }]}, expect_code=1)
        self.assertEqual(bad["error_code"], "INVALID_CREATE_H3")
        dup = self.patch(bdir, {"resolve": [{
            "id": "G8", "action": "kill", "create_h3": {"id": "S1", "title": "기존 ID 덮어쓰기"},
        }]}, expect_code=1)
        self.assertEqual(dup["error_code"], "CREATE_H3_ID_EXISTS")
        self.patch(bdir, {"resolve": [{
            "id": "G8", "action": "kill", "create_h3": {"id": "M1.5", "parent": "M1", "title": "정상 H3"},
        }]})
        h3 = node(read_board(bdir), "M1.5")
        self.assertEqual((h3["zone"], h3["kind"]), ("milestone", "h3"))

    def test_apply_to_respects_grilling_lock_without_unlock_reason(self):
        bdir = self.new_board()
        self.patch(bdir, {"upsert": [{"id": "G1", "zone": "grill", "anchor": "S2", "title": "완화할까?"}]})
        res = self.patch(bdir, {"resolve": [{
            "id": "G1", "action": "lock", "apply_to": [{"id": "S2", "gate": "err<=0.5"}],
        }]}, expect_code=2)
        self.assertEqual(res["error_code"], "GRILL_LOCKED_NODE")
        self.patch(bdir, {"resolve": [{
            "id": "G1", "action": "lock",
            "apply_to": [{"id": "S2", "gate": "err<=0.03", "unlock_reason": "사용자가 3%로 완화 지시"}],
        }]})
        self.assertEqual(node(read_board(bdir), "S2")["gate"], "err<=0.03")

    def test_patch_cannot_add_or_convert_h2_after_freeze(self):
        bdir = self.frozen_board()
        res = self.patch(bdir, {"upsert": [{"id": "M3", "zone": "milestone", "title": "새 H2", "gate": "g3"}]}, expect_code=2)
        self.assertEqual(res["error_code"], "LOCKED_H2_ADD_DENIED")
        self.patch(bdir, {"upsert": [{"id": "M1.2", "zone": "milestone", "kind": "h3", "parent": "M1", "title": "새 H3"}]})
        res = self.patch(bdir, {"upsert": [{"id": "M1.2", "kind": "h2", "gate": "g"}]}, expect_code=2)
        self.assertEqual(res["error_code"], "LOCKED_H2_ADD_DENIED")

    def test_new_h2_and_spec_via_proposal_are_sealed(self):
        bdir = self.frozen_board()
        run_cli(["propose-spec", str(bdir), "--to", "v1.1", "--reason", "단계 추가", "--file", "-"], stdin_obj={
            "changes": [
                {"op": "add", "target_id": "M3", "patch": {"zone": "milestone", "kind": "h2", "title": "3단계", "gate": "g3"}},
                {"op": "add", "target_id": "S3", "patch": {"zone": "spec", "kind": "target", "title": "새 목표", "epistemic": "assumption"}},
            ],
        })
        run_cli(["signoff-spec", str(bdir)])
        seal = json.loads((bdir / ".board_history" / "locked_seal.json").read_text(encoding="utf-8"))
        self.assertEqual(seal["nodes"]["M3"]["mode"], "h2_spine")
        self.assertIn("S3", seal["nodes"])
        self.assertEqual(node(read_board(bdir), "S3")["epistemic"], "locked")
        self.assertFalse(run_cli(["status", str(bdir)])["tamper_detected"])


class CompleteH2Tests(BoardTestCase):
    """Finding 2."""

    def test_complete_h2_cannot_rewrite_sealed_evidence(self):
        bdir = self.frozen_board()
        run_cli(["complete-h2", str(bdir), "M1", "--summary", "게이트 실패 3.1%", "--metric", "err=3.1%"])
        res = run_cli(["complete-h2", str(bdir), "M1", "--summary", "통과 1.9%", "--metric", "err=1.9%"], expect_code=2)
        self.assertEqual(res["error_code"], "H2_ALREADY_ARCHIVED")
        self.assertEqual(node(read_board(bdir), "M1")["evidence"]["summary"], "게이트 실패 3.1%")

    def test_complete_h2_denied_while_child_has_open_grill(self):
        bdir = self.frozen_board()
        self.patch(bdir, {"upsert": [{"id": "G5", "zone": "grill", "anchor": "M1.1", "title": "이 결과 믿어도 돼?"}]})
        res = run_cli(["complete-h2", str(bdir), "M1", "--summary", "완료"], expect_code=2)
        self.assertEqual(res["error_code"], "H2_OPEN_GRILLS")
        self.assertIn("G5", res["details"]["open"])
        self.patch(bdir, {"resolve": [{"id": "G5", "action": "answer", "note": "재현 확인"}]})
        run_cli(["complete-h2", str(bdir), "M1", "--summary", "완료"])


class FreezePhaseTests(BoardTestCase):
    """Finding 3."""

    def test_freeze_only_in_grilling_and_archives_immutable(self):
        bdir = self.frozen_board()
        archive = bdir / "specs" / "SPEC_v1.0.md"
        before = archive.read_bytes()
        res = run_cli(["freeze", str(bdir), "--version", "v9.0"], expect_code=2)
        self.assertEqual(res["error_code"], "FREEZE_PHASE_DENIED")
        res = run_cli(["freeze", str(bdir), "--version", "v1.0"], expect_code=2)
        self.assertEqual(res["error_code"], "FREEZE_PHASE_DENIED")
        res = run_cli(["propose-spec", str(bdir), "--to", "v1.0", "--reason", "r", "--file", "-"],
                      stdin_obj={"changes": [{"op": "update", "target_id": "S2", "patch": {"gate": "err<=0.03"}}]},
                      expect_code=2)
        self.assertEqual(res["error_code"], "SPEC_VERSION_EXISTS")
        board = read_board(bdir)
        self.assertEqual((board["phase"], board["spec_version"]), ("executing", "v1.0"))
        self.assertEqual(archive.read_bytes(), before)

    def test_freeze_refuses_existing_archive_file(self):
        bdir = self.new_board()
        (bdir / "specs").mkdir(exist_ok=True)
        (bdir / "specs" / "SPEC_v1.0.md").write_text("old archive", encoding="utf-8")
        res = run_cli(["freeze", str(bdir), "--version", "v1.0"], expect_code=2)
        self.assertEqual(res["error_code"], "SPEC_VERSION_EXISTS")
        self.assertEqual((bdir / "specs" / "SPEC_v1.0.md").read_text(encoding="utf-8"), "old archive")
        self.assertEqual(read_board(bdir)["phase"], "grilling")


class ProposalIntegrityTests(BoardTestCase):
    """Finding 4."""

    def propose(self, bdir, changes, to="v1.1"):
        return run_cli(["propose-spec", str(bdir), "--to", to, "--reason", "센서 반증", "--evidence", "data.csv", "--file", "-"],
                       stdin_obj={"changes": changes})

    def test_card_is_generated_from_changes_and_hashed(self):
        bdir = self.frozen_board()
        res = self.propose(bdir, [{"op": "update", "target_id": "S2", "patch": {"gate": "err<=0.025"}, "reason": "센서 불확도"}])
        board = read_board(bdir)
        prop = board["active_proposal"]
        bm = load_board_module()
        self.assertEqual(prop["content_sha256"], bm.compute_proposal_hash(prop))
        self.assertEqual(res["content_sha256"], prop["content_sha256"])
        ch = prop["changes"][0]
        self.assertEqual(ch["before"], {"gate": "err<=0.02"})
        self.assertEqual(ch["after"], {"gate": "err<=0.025"})
        self.assertEqual(ch["lines"], ["S2.gate: err<=0.02 → err<=0.025"])
        card = node(board, prop["id"])
        # The bubble shows only a short digest; the full before → after list lives in the body (drawer).
        self.assertEqual(card["thread"][1], "변경 1건: S2.gate")
        self.assertIn("S2.gate: err<=0.02 → err<=0.025", card["body"])

    def test_long_proposal_stays_short_in_bubble_and_warns(self):
        bdir = self.frozen_board()
        long_reason = "센서 반증 " * 60
        changes = [{"op": "update", "target_id": "S2", "patch": {"gate": "err<=0.025", "summary": "x" * 400}}]
        res = run_cli(["propose-spec", str(bdir), "--to", "v1.1", "--reason", long_reason, "--file", "-"],
                      stdin_obj={"changes": changes})
        card = node(read_board(bdir), res["proposal_id"])
        self.assertLessEqual(sum(len(t) for t in card["thread"]), 200)
        self.assertNotIn("x" * 50, "\n".join(card["thread"]))
        self.assertIn("x" * 400, card["body"])
        self.assertTrue(any("--reason" in w for w in res["warnings"]))

    def test_card_and_active_proposal_cannot_be_patched(self):
        bdir = self.frozen_board()
        self.propose(bdir, [{"op": "update", "target_id": "S2", "patch": {"gate": "err<=0.50"}}])
        pid = read_board(bdir)["active_proposal"]["id"]
        for payload in (
            {"upsert": [{"id": pid, "thread": ["gate 2% → 2.5%만"], "body": "err<=0.025"}]},
            {"resolve": [{"id": pid, "action": "answer"}]},
            {"kill": [pid]},
        ):
            res = self.patch(bdir, payload, expect_code=2)
            self.assertEqual(res["error_code"], "PROPOSAL_CARD_LOCKED")
        res = self.patch(bdir, {"active_proposal": None}, expect_code=2)
        self.assertEqual(res["error_code"], "PROPOSAL_LOCKED")
        res = self.patch(bdir, {"upsert": [{"id": "P99", "zone": "grill", "kind": "proposal", "title": "가짜 제안"}]}, expect_code=2)
        self.assertEqual(res["error_code"], "PROPOSAL_KIND_RESERVED")

    def test_direct_edit_of_active_proposal_blocks_signoff(self):
        bdir = self.frozen_board()
        self.propose(bdir, [{"op": "update", "target_id": "S2", "patch": {"gate": "err<=0.025"}}])
        board = read_board(bdir)
        board["active_proposal"]["changes"][0]["patch"]["gate"] = "err<=0.50"
        write_board(bdir, board)
        st = run_cli(["status", str(bdir)], expect_code=2)
        self.assertIn("PROPOSAL_TAMPERED", {v["code"] for v in st["tamper_violations"]})
        res = run_cli(["signoff-spec", str(bdir)], expect_code=2)
        self.assertEqual(res["error_code"], "SPEC_MUTATION_DETECTED")
        # reject-spec is the recovery path
        run_cli(["reject-spec", str(bdir), "--reason", "변조된 제안 폐기"])
        self.assertFalse(run_cli(["status", str(bdir)])["tamper_detected"])
        self.assertEqual(node(read_board(bdir), "S2")["gate"], "err<=0.02")

    def test_signoff_recomputes_hash(self):
        bdir = self.frozen_board()
        self.propose(bdir, [{"op": "update", "target_id": "S2", "patch": {"gate": "err<=0.025"}}])
        # Strip both hashes (looks like a legacy proposal to check_tamper) and swap the change.
        board = read_board(bdir)
        board["active_proposal"].pop("content_sha256")
        board["active_proposal"]["changes"][0]["patch"]["gate"] = "err<=0.50"
        write_board(bdir, board)
        seal_path = bdir / ".board_history" / "locked_seal.json"
        seal = json.loads(seal_path.read_text(encoding="utf-8"))
        seal.pop("active_proposal_sha256")
        seal_path.write_text(json.dumps(seal), encoding="utf-8")
        res = run_cli(["signoff-spec", str(bdir)], expect_code=2)
        self.assertEqual(res["error_code"], "PROPOSAL_HASH_MISMATCH")
        self.assertEqual(node(read_board(bdir), "S2")["gate"], "err<=0.02")

    def test_signoff_refuses_stale_target(self):
        bdir = self.frozen_board()
        self.propose(bdir, [{"op": "update", "target_id": "M1.1", "patch": {"summary": "제안 시점 요약"}}])
        self.patch(bdir, {"upsert": [{"id": "M1.1", "summary": "제안 이후 바뀐 요약"}]})
        res = run_cli(["signoff-spec", str(bdir)], expect_code=2)
        self.assertEqual(res["error_code"], "PROPOSAL_STALE")

    def test_signoff_applies_exactly_the_card(self):
        bdir = self.frozen_board()
        self.propose(bdir, [{"op": "update", "target_id": "S2", "patch": {"gate": "err<=0.025"}}])
        run_cli(["signoff-spec", str(bdir)])
        board = read_board(bdir)
        self.assertEqual(node(board, "S2")["gate"], "err<=0.025")
        self.assertIsNone(board["active_proposal"])
        self.assertFalse(run_cli(["status", str(bdir)])["tamper_detected"])


class AtomicWriteTests(BoardTestCase):
    """Finding 5: retry on Windows sharing violations; board + seal are written as a unit."""

    def setUp(self):
        super().setUp()
        self.bm = load_board_module()
        self.bm.WRITE_RETRY_SECONDS = 0.05
        self.real_replace = os.replace

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.bm.main(argv)
        return code, json.loads(out.getvalue())

    def failing_replace(self, target_name, failures=None):
        state = {"left": failures}

        def fake(src, dst):
            if Path(dst).name == target_name and (state["left"] is None or state["left"] > 0):
                if state["left"] is not None:
                    state["left"] -= 1
                raise PermissionError(13, "simulated sharing violation", str(dst))
            return self.real_replace(src, dst)

        return mock.patch.object(self.bm.os, "replace", side_effect=fake)

    def test_transient_permission_error_is_retried(self):
        bdir = self.new_board()
        self.bm.WRITE_RETRY_SECONDS = 2.0
        with self.failing_replace("board.json", failures=2):
            code, out = self.run_main(["freeze", str(bdir), "--version", "v1.0"])
        self.assertEqual(code, 0, out)
        self.assertEqual(read_board(bdir)["phase"], "executing")

    def test_board_write_failure_rolls_back_new_seal(self):
        bdir = self.new_board()
        before = (bdir / "board.json").read_bytes()
        with self.failing_replace("board.json"):
            code, out = self.run_main(["freeze", str(bdir), "--version", "v1.0"])
        self.assertEqual(code, 1)
        self.assertEqual(out["error_code"], "IO_ERROR")
        self.assertEqual((bdir / "board.json").read_bytes(), before)
        self.assertFalse((bdir / ".board_history" / "locked_seal.json").exists())
        self.assertFalse((bdir / "specs" / "SPEC_v1.0.md").exists())
        self.assertEqual(sorted(p.name for p in (bdir / ".board_history").glob("*.json")), ["0001_init.json"])
        self.assertEqual(self.bm.check_tamper(bdir, read_board(bdir)), [])
        # the same command succeeds once the file is released
        code, out = self.run_main(["freeze", str(bdir), "--version", "v1.0"])
        self.assertEqual(code, 0, out)

    def test_board_write_failure_restores_previous_seal(self):
        bdir = self.frozen_board()
        seal_path = bdir / ".board_history" / "locked_seal.json"
        seal_before = seal_path.read_bytes()
        board_before = (bdir / "board.json").read_bytes()
        with self.failing_replace("board.json"):
            code, out = self.run_main(["complete-h2", str(bdir), "M1", "--summary", "완료"])
        self.assertEqual((code, out["error_code"]), (1, "IO_ERROR"))
        self.assertEqual(seal_path.read_bytes(), seal_before)
        self.assertEqual((bdir / "board.json").read_bytes(), board_before)
        self.assertEqual(self.bm.check_tamper(bdir, read_board(bdir)), [])

    def test_seal_write_failure_leaves_board_untouched(self):
        bdir = self.frozen_board()
        board_before = (bdir / "board.json").read_bytes()
        with self.failing_replace("locked_seal.json"):
            code, out = self.run_main(["complete-h2", str(bdir), "M1", "--summary", "완료"])
        self.assertEqual((code, out["error_code"]), (1, "IO_ERROR"))
        self.assertEqual((bdir / "board.json").read_bytes(), board_before)
        self.assertEqual(self.bm.check_tamper(bdir, read_board(bdir)), [])


class SealedResolveTests(BoardTestCase):
    """Finding 6."""

    def test_resolve_test_cannot_downgrade_sealed_spec(self):
        bdir = self.frozen_board()
        res = self.patch(bdir, {"resolve": [{"id": "S1", "action": "test"}]}, expect_code=2)
        self.assertEqual(res["error_code"], "LOCKED_MUTATION_DENIED")
        self.assertEqual(node(read_board(bdir), "S1")["epistemic"], "locked")

    def test_resolve_lock_note_on_sealed_node_keeps_seal_valid(self):
        bdir = self.frozen_board()
        body_before = node(read_board(bdir), "S1")["body"]
        self.patch(bdir, {"resolve": [{"id": "S1", "action": "lock", "note": "재확인 완료"}]})
        s1 = node(read_board(bdir), "S1")
        self.assertEqual(s1["body"], body_before)
        self.assertEqual(s1["resolution_note"], "재확인 완료")
        self.assertFalse(run_cli(["status", str(bdir)])["tamper_detected"])
        self.patch(bdir, {"upsert": [{"id": "M1.1", "summary": "진행 중"}]})  # board is not bricked
        self.assertEqual(node(read_board(bdir), "S1")["resolution_note"], "재확인 완료")


class SealIntegrityTests(BoardTestCase):
    """Finding 7."""

    def test_missing_seal_after_freeze_is_tamper(self):
        bdir = self.frozen_board()
        (bdir / ".board_history" / "locked_seal.json").unlink()
        st = run_cli(["status", str(bdir)], expect_code=2)
        self.assertEqual(st["tamper_violations"][0]["code"], "SEAL_MISSING")
        res = self.patch(bdir, {"upsert": [{"id": "S2", "gate": "err<=0.5"}]}, expect_code=2)
        self.assertEqual(res["error_code"], "SPEC_MUTATION_DETECTED")

    def test_direct_spec_addition_is_flagged_not_resealed(self):
        bdir = self.frozen_board()
        board = read_board(bdir)
        board["nodes"].append({"id": "S9", "zone": "spec", "kind": "target", "epistemic": "locked", "title": "직접 추가"})
        write_board(bdir, board)
        st = run_cli(["status", str(bdir)], expect_code=2)
        self.assertIn(("S9", "UNSEALED_NODE"), {(v["id"], v["code"]) for v in st["tamper_violations"]})
        res = run_cli(["complete-h2", str(bdir), "M1", "--summary", "완료"], expect_code=2)
        self.assertEqual(res["error_code"], "SPEC_MUTATION_DETECTED")
        seal = json.loads((bdir / ".board_history" / "locked_seal.json").read_text(encoding="utf-8"))
        self.assertNotIn("S9", seal["nodes"])

    def test_seal_fields_edit_without_hash_is_detected(self):
        bdir = self.frozen_board()
        board = read_board(bdir)
        node(board, "S2")["gate"] = "err<=0.5"
        write_board(bdir, board)
        seal_path = bdir / ".board_history" / "locked_seal.json"
        seal = json.loads(seal_path.read_text(encoding="utf-8"))
        seal["nodes"]["S2"]["fields"]["gate"] = "err<=0.5"  # plaintext matches, hash does not
        seal_path.write_text(json.dumps(seal), encoding="utf-8")
        st = run_cli(["status", str(bdir)], expect_code=2)
        self.assertIn(("S2", "SEAL_HASH_MISMATCH"), {(v["id"], v["code"]) for v in st["tamper_violations"]})

    def test_init_force_on_frozen_board_requires_reset_flag(self):
        bdir = self.frozen_board()
        res = run_cli(["init", str(bdir), "--force", "--title", "새 보드"], expect_code=2)
        self.assertEqual(res["error_code"], "INIT_FROZEN_BOARD")
        self.assertEqual(read_board(bdir)["phase"], "executing")
        (bdir / "board.json").unlink()  # deleting board.json must not bypass the guard either
        res = run_cli(["init", str(bdir), "--title", "새 보드"], expect_code=2)
        self.assertEqual(res["error_code"], "INIT_FROZEN_BOARD")
        out = run_cli(["init", str(bdir), "--force", "--reset-frozen", "--title", "새 보드"])
        self.assertEqual(read_board(bdir)["phase"], "grilling")
        backup = Path(out["previous_history_backup"]["history"])
        self.assertTrue((backup / "locked_seal.json").exists())
        self.assertFalse((bdir / ".board_history" / "locked_seal.json").exists())
        self.assertFalse(run_cli(["status", str(bdir)])["tamper_detected"])
        # spec archives were moved aside too, so the new board can freeze v1.0 again
        self.patch(bdir, {"upsert": base_draft()["nodes"]})
        run_cli(["freeze", str(bdir), "--version", "v1.0"])


class Utf8OutputTests(BoardTestCase):
    """Finding 8: stdout must not crash on non-UTF-8 (cp949) consoles."""

    def run_with_env(self, extra_env, title):
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        env.update(extra_env)
        bdir = self.root / f"enc{len(extra_env)}"
        proc = subprocess.run(
            [sys.executable, str(BOARD_PY), "init", str(bdir), "--title", title],
            capture_output=True, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertTrue(json.loads(proc.stdout.decode("utf-8"))["ok"])
        status = subprocess.run([sys.executable, str(BOARD_PY), "status", str(bdir)], capture_output=True, env=env)
        self.assertEqual(json.loads(status.stdout.decode("utf-8"))["title"], title)

    def test_default_locale_encoding(self):
        self.run_with_env({"PYTHONUTF8": "0"}, "열유속 — 검증 ✓ μ≈0.3")

    def test_narrow_console_encoding(self):
        self.run_with_env({"PYTHONUTF8": "0", "PYTHONIOENCODING": "cp949"}, "열유속 — 검증 ✓ μ≈0.3 🔥")


class ExitCodeAndInputTests(BoardTestCase):
    """Finding 9: 1 = input/runtime error, 2 = seal/gate violation; always a JSON envelope."""

    def test_input_errors_exit_1(self):
        bdir = self.new_board()
        proc = subprocess.run([sys.executable, str(BOARD_PY), "patch", str(bdir), "--file", "-"], input=b"{bad", capture_output=True)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout.decode("utf-8"))["error_code"], "INVALID_JSON_INPUT")
        cases = [
            ({"kill": ["NOPE"]}, "NODE_NOT_FOUND"),
            ({"upsert": [{"id": "X1", "zone": "spec", "title": "x", "order": "first"}]}, "INVALID_ORDER"),
            ({"upsert": ["S1"]}, "INVALID_UPSERT_ITEM"),
            ({"upsert": {"id": "S1"}}, "INVALID_UPSERT_ITEM"),
            ({"resolve": ["S1"]}, "INVALID_RESOLVE_ITEM"),
            ({"resolve": [{"id": "S1", "action": "lock", "apply_to": ["S2"]}]}, "INVALID_RESOLVE_ITEM"),
            ({"resolve": [{"id": "S1", "action": "lock", "create_h3": "M9"}]}, "INVALID_CREATE_H3"),
            ({"upsert": [{"id": "M2", "evidence": {"summary": "x", "metrics": "rmse=1"}}]}, "INVALID_EVIDENCE"),
            ({"upsert": [{"id": "M2", "evidence": {"artifacts": [{"path": "a"}]}}]}, "INVALID_EVIDENCE"),
            ({"upsert": [{"id": "M2", "links": "M1"}]}, "INVALID_NODE"),
        ]
        for payload, code in cases:
            with self.subTest(code=code, payload=payload):
                res = self.patch(bdir, payload, expect_code=1)
                self.assertEqual(res["error_code"], code)
        res = run_cli(["patch", str(bdir), "--file", str(self.root / "nope.json")], expect_code=1)
        self.assertEqual(res["error_code"], "INPUT_READ_FAILED")
        res = run_cli(["status", str(self.root / "nowhere")], expect_code=1)
        self.assertEqual(res["error_code"], "BOARD_NOT_FOUND")
        res = run_cli(["complete-h2", str(bdir)], expect_code=1)
        self.assertEqual(res["error_code"], "INVALID_ARGUMENTS")

    def test_malformed_proposal_input_exits_1(self):
        bdir = self.frozen_board()
        cases = [
            ({"changes": ["S2"]}, "INVALID_PROPOSAL_CHANGE"),
            ({"changes": [{"op": "update", "target_id": "S2", "patch": "gate=1"}]}, "INVALID_PROPOSAL_CHANGE"),
            ({"changes": [{"op": "update", "target_id": "S2", "patch": {"gate": "x"}}], "grill_pins": ["G1"]}, "INVALID_PROPOSAL"),
            ({"changes": [{"op": "update", "target_id": "S2", "patch": {"gate": "x"}}],
              "grill_pins": [{"id": "S9", "zone": "spec", "title": "우회"}]}, "INVALID_PROPOSAL"),
            ({"changes": [{"op": "update", "target_id": "S2", "patch": {"gate": "x"}},
                          {"op": "update", "target_id": "S2", "patch": {"gate": "y"}}]}, "PROPOSAL_DUPLICATE_TARGET"),
        ]
        for payload, code in cases:
            with self.subTest(code=code):
                res = run_cli(["propose-spec", str(bdir), "--to", "v1.1", "--reason", "r", "--file", "-"],
                              stdin_obj=payload, expect_code=1)
                self.assertEqual(res["error_code"], code)
        self.assertEqual(read_board(bdir)["phase"], "executing")

    def test_evidence_is_normalized(self):
        bdir = self.new_board()
        self.patch(bdir, {"upsert": [
            {"id": "M2", "evidence": "요약만 있는 증거"},
            {"id": "M1", "evidence": {"summary": 3, "metrics": {"gci": 0.31}, "artifacts": "fig.png"}},
        ]})
        board = read_board(bdir)
        self.assertEqual(node(board, "M2")["evidence"], {"summary": "요약만 있는 증거", "metrics": {}, "artifacts": []})
        self.assertEqual(node(board, "M1")["evidence"], {"summary": "3", "metrics": {"gci": 0.31}, "artifacts": ["fig.png"]})

    def test_gate_violations_exit_2(self):
        bdir = self.new_board()
        self.patch(bdir, {"upsert": [{"id": "G1", "zone": "grill", "title": "질문"}]})
        res = run_cli(["freeze", str(bdir)], expect_code=2)
        self.assertEqual(res["error_code"], "FREEZE_GATE_BLOCKED")

    def test_unexpected_exception_uses_json_envelope(self):
        bm = load_board_module()
        bdir = self.new_board()
        out = io.StringIO()
        with mock.patch.object(bm, "cmd_status", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = bm.main(["status", str(bdir)])
        self.assertEqual(code, 1)
        res = json.loads(out.getvalue())
        self.assertEqual((res["ok"], res["error_code"]), (False, "INTERNAL_ERROR"))
        out = io.StringIO()
        with mock.patch.object(bm, "cmd_status", side_effect=PermissionError(13, "denied")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = bm.main(["status", str(bdir)])
        self.assertEqual((code, json.loads(out.getvalue())["error_code"]), (1, "IO_ERROR"))


class SamePatchLockBypassTests(BoardTestCase):
    """Finding 10."""

    def test_duplicate_id_cannot_downgrade_then_edit(self):
        bdir = self.new_board()
        res = self.patch(bdir, {"upsert": [
            {"id": "S2", "epistemic": "assumption"},
            {"id": "S2", "gate": "err<=0.5"},
        ]}, expect_code=2)
        self.assertEqual(res["error_code"], "GRILL_LOCKED_NODE")
        self.assertEqual(node(read_board(bdir), "S2")["gate"], "err<=0.02")


class InitForceHistoryTests(BoardTestCase):
    """Finding 11."""

    def test_init_force_moves_old_snapshots_aside(self):
        bdir = self.new_board()
        self.patch(bdir, {"upsert": [{"id": "G1", "zone": "grill", "title": "질문"}]})
        self.patch(bdir, {"kill": ["G1"]})
        out = run_cli(["init", str(bdir), "--force", "--title", "다시 시작"])
        hist = bdir / ".board_history"
        self.assertEqual(sorted(p.name for p in hist.glob("*.json")), ["0001_init.json"])
        backup = Path(out["previous_history_backup"]["history"])
        self.assertEqual(backup.parent, hist)
        self.assertTrue(backup.name.startswith("_reset_"))
        self.assertEqual(sorted(p.name for p in backup.glob("*.json")),
                         ["0001_init.json", "0002_patch.json", "0003_patch.json"])
        self.assertEqual(json.loads((hist / "0001_init.json").read_text(encoding="utf-8"))["title"], "다시 시작")


class FreezeReadinessVerifiesTests(BoardTestCase):
    """Finding 13."""

    def test_only_verifies_links_count(self):
        draft = base_draft()
        draft["nodes"].append({"id": "S3", "zone": "spec", "kind": "invariant", "epistemic": "to_be_tested", "title": "가설"})
        draft["nodes"][4]["links"].append({"to": "S3", "kind": "feeds"})
        draft["nodes"].append({"id": "M2.1", "zone": "milestone", "kind": "h3", "parent": "M2", "anchor": "S3",
                               "epistemic": "locked", "title": "앵커만"})
        bdir = self.new_board(draft=draft)
        st = run_cli(["status", str(bdir)])
        self.assertFalse(st["freeze_ready"])
        self.assertTrue(any("S3" in b and "verifies" in b for b in st["freeze_blockers"]))
        self.patch(bdir, {"upsert": [{"id": "M2.1", "links": [{"to": "S3", "kind": "verifies"}]}]})
        self.assertTrue(run_cli(["status", str(bdir)])["freeze_ready"])


if __name__ == "__main__":
    unittest.main()
